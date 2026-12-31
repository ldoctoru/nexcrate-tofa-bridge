"""nexcrate's event feed towards Tofa, as the webhooks Radarr and Sonarr send."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

import httpx

from .config import Config
from .store import Store
from .upstream import ArrError, Nexcrate

logger = logging.getLogger("nexbridge.relay")

MASK = "********"
#: An event Tofa could not take is tried again this long; Tofa reads queue and library by itself too.
GIVE_UP_SECONDS = 900


def field(body: dict[str, Any], name: str) -> Any:
    return next((f.get("value") for f in body.get("fields") or [] if f.get("name") == name), None)


class Retry(Exception):
    pass


class Relay:
    def __init__(self, config: Config, store: Store, nexcrate: Nexcrate, http: httpx.AsyncClient) -> None:
        self._store, self._nexcrate, self._http, self._pause = store, nexcrate, http, config.poll_seconds
        self._tasks: set[asyncio.Task[None]] = set()
        self._down = False

    async def send(self, hook: dict[str, Any], payload: dict[str, Any]) -> None:
        """One delivery. Raises ``Retry`` when trying again may help."""
        password = field(hook, "password")
        kwargs: dict[str, Any] = {}
        if password:
            kwargs["auth"] = (str(field(hook, "username") or ""), str(password))
            kwargs["headers"] = {"X-Tofa-Webhook-Secret": str(password)}
        try:
            answer = await self._http.post(str(field(hook, "url")), json=payload, timeout=10.0, **kwargs)
        except httpx.HTTPError as exc:
            raise Retry(type(exc).__name__) from exc
        if answer.status_code >= 500:
            raise Retry(f"status {answer.status_code}")
        if not answer.is_success:
            logger.warning("Tofa refused %s with %d", payload["eventType"], answer.status_code)

    def test_later(self, hook: dict[str, Any]) -> None:
        """Tofa registers the webhook inside a request of its own, so the test must not hold that open."""

        async def test() -> None:
            try:
                await self.send(hook, {"eventType": "Test"})
            except Retry as exc:
                logger.warning("Tofa cannot be reached at its webhook address: %s", exc)

        task = asyncio.create_task(test())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def run(self) -> None:
        while True:
            try:
                await self.once()
                if self._down:
                    logger.info("Events flow again")
                self._down = False
            except (ArrError, Retry) as exc:
                if not self._down:
                    logger.warning("Events wait: %s", exc)
                self._down = True
            except Exception:
                logger.exception("Events: unexpected")
            await asyncio.sleep(self._pause)

    async def once(self) -> None:
        cursor = self._store.get("cursor")
        try:
            page = await self._nexcrate.call(
                "GET", "/api/v1/events", params={"after": cursor or 0, "limit": 1 if cursor is None else 200}
            )
        except ArrError as exc:
            if exc.code == "marker_too_old":
                self._store._all("DELETE FROM meta WHERE name = 'cursor'")
            raise
        if cursor is None:
            self._store.set("cursor", str(page["latest"]))
            return
        read: set[str] = set()  # kinds whose paths were read anew in this round
        for event in page["items"]:
            hooks = self._store.webhooks()
            if hooks and event["title"] and event["title"]["kind"] in ("movie", "series"):
                try:
                    kind = event["title"]["kind"]
                    payloads = await self.translate(event, kind not in read)
                    if event["type"] == "download.imported":
                        read.add(kind)
                    for payload in payloads:
                        for _number, conn, hook in hooks:
                            app, _slash, pinned = conn.partition("/")
                            if app == ("radarr" if event["title"]["kind"] == "movie" else "sonarr") and (
                                not pinned or event["version_id"] in (None, pinned)
                            ):
                                await self.send(hook, payload)
                                logger.info("Told Tofa: %s %s", payload["eventType"], event["title"]["ref"])
                except Retry:
                    at = datetime.fromisoformat(event["at"])
                    age = datetime.now(UTC) - (at if at.tzinfo else at.replace(tzinfo=UTC))
                    if age.total_seconds() < GIVE_UP_SECONDS:
                        raise
                    logger.warning("Event %d given up", event["seq"])
            self._store.set("cursor", str(event["seq"]))
        if page["items"] == []:
            self._store.set("cursor", str(page["next_after"]))

    async def translate(self, event: dict[str, Any], fresh: bool) -> list[dict[str, Any]]:
        kind, ref = event["title"]["kind"], event["title"]["ref"]
        if not ref or not ref.startswith("tmdb:"):
            return []
        tmdb, movie = int(ref[5:]), kind == "movie"
        names = {
            "download.started": "Grab",
            "title.added": "MovieAdded" if movie else "SeriesAdd",
            "title.removed": "MovieDelete" if movie else "SeriesDelete",
            "download.imported": "Download",
        }
        name = names.get(event["type"])
        if name is None:
            return []
        payload: dict[str, Any] = {"eventType": name}
        if movie:
            payload["movie"] = {"id": tmdb, "tmdbId": tmdb, "title": event["title"]["name"] or ""}
        else:
            tvdb = await self._tvdb(tmdb)
            if tvdb is None:
                return []
            payload["series"] = {"id": tvdb, "tvdbId": tvdb, "title": event["title"]["name"] or ""}
        if name == "Grab" and not movie:
            seasons = {e["season"] for e in (event.get("series") or {}).get("episodes") or []}
            payload["episodes"] = [{"seasonNumber": s} for s in sorted(seasons)]
        if name == "Download":
            return await self._imported(event, payload, tmdb, movie, fresh)
        return [payload]

    async def _tvdb(self, tmdb: int) -> int | None:
        known = self._store.tvdb(tmdb)
        if known is None:
            title = await self._nexcrate.title("series", f"tmdb:{tmdb}")
            refs = [r for r in (title or {}).get("refs", []) if r.startswith("tvdb:")]
            known = int(refs[0][5:]) if refs else None
            if known:
                self._store.remember_tvdb(tmdb, known)
        return known

    async def _imported(
        self, event: dict[str, Any], payload: dict[str, Any], tmdb: int, movie: bool, fresh: bool
    ) -> list[dict[str, Any]]:
        kind = "movie" if movie else "series"
        versions = await self._nexcrate.versions(kind)
        names = {v["name"] for v in versions if v["version_id"] == event["version_id"]}
        rows = await self._nexcrate.located(kind, tmdb, names, fresh)
        out: list[dict[str, Any]] = []
        if movie:
            for row in rows:
                if row.get("movieFile"):
                    out.append({**payload, "movie": {**payload["movie"], "folderPath": row["path"]},
                                "movieFile": {"path": row["movieFile"]["path"]}})  # fmt: skip
        else:
            wanted = {(e["season"], e["episode"]) for e in (event.get("series") or {}).get("episodes") or []}
            for row in rows:
                files: dict[str, int] = {}
                for episode in await self._nexcrate.episodes_with_files(row["id"]):
                    if not wanted or (episode["seasonNumber"], episode["episodeNumber"]) in wanted:
                        files[episode["episodeFile"]["path"]] = episode["seasonNumber"]
                for path, season in files.items():
                    out.append({**payload, "series": {**payload["series"], "path": row["path"]},
                                "episodes": [{"seasonNumber": season}],
                                "episodeFile": {"path": path, "seasonNumber": season}})  # fmt: skip
        if not out:
            logger.warning("Import of %s: no path to tell Tofa%s", event["title"]["ref"],
                           " (nexcrate's switch 'Bazarr and Lingarr' is off)" if self._nexcrate.paths_off else "")  # fmt: skip
        return out
