"""nexcrate (its stable /api/v1, plus the Bazarr address for file paths) and TMDB."""

from __future__ import annotations

import asyncio
import re
import time
from collections import Counter
from typing import Any

import httpx

from .config import Config


class ArrError(Exception):
    """An error Tofa sees, in the shape Radarr and Sonarr use."""

    def __init__(self, status: int, message: str, code: str = "") -> None:
        super().__init__(message)
        self.status, self.message, self.code = status, message, code


def tag_label(text: str) -> str:
    """As nexcrate names a version towards Bazarr."""
    return re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-") or "version"


class Nexcrate:
    PAGE = 500
    PATHS_TTL = 30.0

    def __init__(self, config: Config, http: httpx.AsyncClient) -> None:
        self._base = config.nexcrate_url
        self._http = http
        self._headers = {"Authorization": f"Bearer {config.nexcrate_key}"}
        self._titles: dict[str, dict[str, dict[str, Any]]] = {"movie": {}, "series": {}}
        self._after = {"movie": 0, "series": 0}
        self._locks = {"movie": asyncio.Lock(), "series": asyncio.Lock()}
        self._paths: dict[str, tuple[float, list[dict[str, Any]], dict[int, str]]] = {}
        self.paths_off = False
        self._filed: dict[int, tuple[str, dict[int, int]]] = {}
        self._filed_slots = asyncio.Semaphore(4)

    async def call(self, method: str, path: str, *, json: Any = None, params: dict[str, Any] | None = None) -> Any:
        try:
            answer = await self._http.request(
                method, self._base + path, json=json, params=params, headers=self._headers
            )
        except httpx.HTTPError as exc:
            raise ArrError(503, f"nexcrate cannot be reached ({type(exc).__name__})", "unreachable") from exc
        if answer.is_success:
            if not answer.content:
                return None
            try:
                return answer.json()
            except ValueError as exc:
                raise ArrError(502, "nexcrate answered with something that is not JSON", "not_json") from exc
        try:
            body = answer.json()
        except ValueError:
            body = {}
        if isinstance(body, dict) and isinstance(body.get("detail"), dict):
            body = body["detail"]
        code = str(body.get("code") or "") if isinstance(body, dict) else ""
        message = str(body.get("message") or "") if isinstance(body, dict) else ""
        message = message or f"nexcrate answered {answer.status_code}"
        if answer.status_code in (401, 403):
            # Never 401: Tofa would take its own key for wrong.
            raise ArrError(502, f"nexcrate refused the bridge's key: {message}", code)
        if answer.status_code >= 500:
            raise ArrError(502, f"nexcrate failed: {message}", code)
        raise ArrError(404 if answer.status_code == 404 else 400, message, code)

    # --- Reading ---

    async def versions(self, kind: str) -> list[dict[str, Any]]:
        items = (await self.call("GET", "/api/v1/versions", params={"kind": kind}))["items"]
        fed = [v for v in items if any(r["code"] == "fed_by_source" for r in v["reasons"])]
        return sorted((v for v in items if v not in fed), key=lambda v: v["order"])

    async def title(self, kind: str, ref: str) -> dict[str, Any] | None:
        try:
            return await self.call("GET", f"/api/v1/titles/{kind}/{ref}")
        except ArrError as exc:
            if exc.code == "title_not_found":
                return None
            raise

    async def titles(self, kind: str) -> list[dict[str, Any]]:
        """The whole library, kept here and brought up to date with what changed since the last call."""
        async with self._locks[kind]:
            while True:
                try:
                    page = await self.call(
                        "GET",
                        "/api/v1/titles",
                        params={"kind": kind, "after": self._after[kind], "limit": self.PAGE},
                    )
                except ArrError as exc:
                    if exc.code == "marker_too_old" and self._after[kind]:
                        self._after[kind], self._titles[kind] = 0, {}
                        continue
                    raise
                for gone in page["removed"]:
                    self._titles[kind].pop(gone["ref"], None)
                for item in page["items"]:
                    self._titles[kind][item["ref"]] = item
                self._after[kind] = page["next_after"]
                if not page["more"]:
                    return list(self._titles[kind].values())

    # --- Paths, which /api/v1 never tells ---

    async def _bazarr(self, kind: str, path: str, params: dict[str, Any] | None = None) -> Any:
        part = "radarr" if kind == "movie" else "sonarr"
        try:
            found = await self.call("GET", f"/bazarr/{part}/api/v3/{path}", params=params)
        except ArrError as exc:
            if exc.code == "bazarr_off":
                self.paths_off = True
                return []
            raise
        self.paths_off = False
        return found

    async def with_paths(self, kind: str, fresh: bool = False) -> tuple[list[dict[str, Any]], dict[int, str]]:
        """Every version of every title with its path, and the label of each version definition."""
        kept = self._paths.get(kind)
        if kept is None or fresh or time.monotonic() - kept[0] > self.PATHS_TTL:
            rows, tags = await asyncio.gather(
                self._bazarr(kind, "movie" if kind == "movie" else "series"), self._bazarr(kind, "tag")
            )
            kept = (time.monotonic(), rows, {t["id"]: t["label"] for t in tags})
            self._paths[kind] = kept
        return kept[1], kept[2]

    async def located(self, kind: str, tmdb: int, names: set[str], fresh: bool = False) -> list[dict[str, Any]]:
        wanted = {tag_label(n) for n in names}
        for again in (fresh, True):
            asked = time.monotonic()
            rows, labels = await self.with_paths(kind, again)
            found = [r for r in rows if r["tmdbId"] == tmdb and labels.get(r["qualityProfileId"]) in wanted]
            # Not found in a list that is a while old: it may have come since.
            if found or self._paths[kind][0] >= asked:
                break
        return found

    async def root_folders(self, kind: str) -> list[str]:
        return [r["path"] for r in await self._bazarr(kind, "rootfolder")]

    async def episodes_with_files(self, version_row_id: int) -> list[dict[str, Any]]:
        found = await self._bazarr("series", "episode", {"seriesId": version_row_id})
        return [e for e in found if e.get("episodeFile")]

    async def filed(self, version_row_id: int, version: dict[str, Any]) -> dict[int, int]:
        """Episodes with a file by season, watched or not; /api/v1 counts the watched ones only.

        Asked again only when what nexcrate says about the version changed.
        """
        state = repr(version)
        kept = self._filed.get(version_row_id)
        if kept is None or kept[0] != state:
            async with self._filed_slots:
                found = await self.episodes_with_files(version_row_id)
            kept = (state, dict(Counter(e["seasonNumber"] for e in found)))
            self._filed[version_row_id] = kept
        return kept[1]


class Tmdb:
    """Only for series: Tofa names them by TVDB, nexcrate takes a new one by TMDB."""

    def __init__(self, config: Config, http: httpx.AsyncClient) -> None:
        self._base, self._token, self._http = config.tmdb_url, config.tmdb_token, http
        self._cache: dict[str, tuple[float, Any]] = {}

    @property
    def ready(self) -> bool:
        return bool(self._token)

    async def _get(self, path: str, **params: str) -> Any:
        if not self._token:
            raise ArrError(400, "The bridge has no TMDB_TOKEN; without it a new series cannot be matched", "no_tmdb")
        key = path + repr(sorted(params.items()))
        kept = self._cache.get(key)
        if kept and time.monotonic() - kept[0] < 3600:
            return kept[1]
        headers = {}
        if len(self._token) > 40:
            headers["Authorization"] = f"Bearer {self._token}"
        else:
            params["api_key"] = self._token
        try:
            answer = await self._http.get(self._base + path, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise ArrError(503, f"TMDB cannot be reached ({type(exc).__name__})", "tmdb") from exc
        if answer.status_code == 401:
            raise ArrError(502, "TMDB refused TMDB_TOKEN", "tmdb")
        if not answer.is_success:
            raise ArrError(404 if answer.status_code == 404 else 502, f"TMDB answered {answer.status_code}", "tmdb")
        if len(self._cache) > 500:
            self._cache.clear()
        self._cache[key] = (time.monotonic(), answer.json())
        return self._cache[key][1]

    async def series_by_tvdb(self, tvdb: int) -> dict[str, Any]:
        """The one TMDB series that carries this TVDB number, checked both ways. Never a guess."""
        found = await self._get(f"/find/{tvdb}", external_source="tvdb_id")
        hits = {r["id"] for r in found.get("tv_results") or []}
        if len(hits) != 1:
            what = "no series" if not hits else "several series"
            raise ArrError(400, f"TMDB knows {what} for TVDB {tvdb}; add it in nexcrate by hand", "no_match")
        detail = await self._get(f"/tv/{hits.pop()}", append_to_response="external_ids")
        back = (detail.get("external_ids") or {}).get("tvdb_id")
        if back != tvdb:
            raise ArrError(
                400, f"TMDB {detail['id']} points back to TVDB {back}, not {tvdb}; add it in nexcrate by hand", "no_match"
            )
        return detail
