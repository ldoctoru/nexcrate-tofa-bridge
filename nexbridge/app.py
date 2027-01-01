"""nexcrate towards Tofa: a Radarr below ``/radarr`` and a Sonarr below ``/sonarr``.

``/radarr`` offers every movie version of nexcrate as a quality profile. ``/radarr/<version id>`` offers one version
only, so that HD and 4K can be two connections. A movie's number is its TMDB number, a series' its TVDB number.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Body, Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse

from . import shapes
from .config import Config
from .relay import MASK, Relay, field
from .store import Store
from .upstream import ArrError, Nexcrate, Tmdb, tag_label

logger = logging.getLogger("nexbridge")

ORIGIN = "tofa"
Json = dict[str, Any]
Places = dict[int, dict[str, Json]]


class Bridge:
    def __init__(self, config: Config, http: httpx.AsyncClient) -> None:
        self.config = config
        self.store = Store(Path(config.data_dir) / "state.db")
        self.nexcrate = Nexcrate(config, http)
        self.tmdb = Tmdb(config, http)
        self.relay = Relay(config, self.store, self.nexcrate, http)


@dataclass
class Conn:
    """One connection of Tofa: which half of nexcrate, and which of its versions."""

    bridge: Bridge
    kind: str
    pinned: str | None

    @property
    def name(self) -> str:
        app = "radarr" if self.kind == "movie" else "sonarr"
        return f"{app}/{self.pinned}" if self.pinned else app

    async def versions(self) -> list[Json]:
        found = await self.bridge.nexcrate.versions(self.kind)
        if self.pinned:
            found = [v for v in found if v["version_id"] == self.pinned]
            if not found:
                raise ArrError(404, f"nexcrate has no {self.kind} version {self.pinned}")
        return found

    async def by_profile(self, number: int) -> Json:
        for version in await self.versions():
            if shapes.profile_id(version["version_id"]) == number:
                return version
        raise ArrError(400, "Unknown quality profile; open the connection in Tofa and pick the profile again")

    def of(self, title: Json) -> list[Json]:
        """The title's versions this connection may see."""
        return [v for v in title["versions"] if v["version_id"] and self.pinned in (None, v["version_id"])]

    def chosen(self, title: Json, selected: dict[int, str]) -> Json | None:
        """The version shown as the title's profile: the one Tofa last asked for, else the first."""
        rows = self.of(title)
        last = selected.get(shapes.ref_number(title, "tmdb") or 0)
        return next((v for v in rows if v["version_id"] == last), rows[0] if rows else None)

    async def roots(self) -> list[str]:
        config = self.bridge.config
        found = list(config.movie_roots if self.kind == "movie" else config.series_roots)
        found += [r for r in await self.bridge.nexcrate.root_folders(self.kind) if r.rstrip("/") not in found]
        return found

    async def places(self) -> Places:
        """Where nexcrate keeps every title, by TMDB number and version."""
        rows, labels = await self.bridge.nexcrate.with_paths(self.kind)
        ids = {tag_label(v["name"]): v["version_id"] for v in await self.versions()}
        found: Places = {}
        for row in rows:
            version = ids.get(labels.get(row["qualityProfileId"], ""))
            if version:
                found.setdefault(row["tmdbId"], {})[version] = row
        return found

    async def show(self, title: Json, roots: list[str] | None = None, selected: dict[int, str] | None = None,
                   places: Places | None = None) -> Json:  # fmt: skip
        roots = await self.roots() if roots is None else roots
        selected = self.bridge.store.selected(self.kind) if selected is None else selected
        places = await self.places() if places is None else places
        chosen, root = self.chosen(title, selected), roots[0] if roots else None
        known = places.get(shapes.ref_number(title, "tmdb") or 0, {})
        place = known.get(chosen["version_id"]) if chosen else None
        if self.kind == "movie":
            if not (place or {}).get("movieFile"):
                # "Has a file" counts every version, so the path comes from the one that has it.
                place = next((row for row in known.values() if row.get("movieFile")), place)
            return shapes.movie(title, self.of(title), chosen, root, place)
        tvdb, tmdb = shapes.ref_number(title, "tvdb"), shapes.ref_number(title, "tmdb")
        if tvdb and tmdb:
            self.bridge.store.remember_tvdb(tmdb, tvdb)
        filed = await self.bridge.nexcrate.filed(place["id"], chosen) if place and chosen else None
        return shapes.series(title, chosen, root, place, filed)

    async def find(self, number: int) -> Json | None:
        ref = f"tmdb:{number}" if self.kind == "movie" else f"tvdb:{number}"
        title = await self.bridge.nexcrate.title(self.kind, ref)
        return title if title is not None and self.of(title) else None

    async def need(self, number: int) -> Json:
        title = await self.find(number)
        if title is None:
            raise ArrError(404, "nexcrate does not have this title")
        return title

    async def everything(self) -> list[Json]:
        source = "tmdb" if self.kind == "movie" else "tvdb"
        found = [t for t in await self.bridge.nexcrate.titles(self.kind) if self.of(t)]
        return [t for t in found if shapes.ref_number(t, source)]

    async def request(self, tmdb: int, version: Json, *, seasons: list[int] | None = None, whole: bool = False,
                      search: bool = True) -> Json:  # fmt: skip
        body: Json = {
            "kind": self.kind,
            "ref": f"tmdb:{tmdb}",
            "versions": [version["version_id"]],
            "search_now": search,
            "origin": ORIGIN,
        }
        if self.kind == "series":
            body["series"] = {"seasons": "all" if whole else seasons or [], "future_seasons": whole}
        try:
            answer = await self.bridge.nexcrate.call("POST", "/api/v1/requests", json=body)
        except ArrError as exc:
            if exc.status == 404:
                raise ArrError(400, f"TMDB has no {self.kind} {tmdb}, so nexcrate cannot add it") from exc
            raise
        self.bridge.store.select(self.kind, tmdb, version["version_id"])
        for note in answer["notes"]:
            logger.warning("Request %s tmdb:%d taken, but %s %s", self.kind, tmdb, note["code"], note["params"])
        logger.info("Request %s tmdb:%d version %s: %s, search %s", self.kind, tmdb, version["name"],
                    [v["outcome"] for v in answer["versions"]], answer["search"])  # fmt: skip
        return answer["title"]

    async def write(self, title: Json, what: str, body: Json) -> Any:
        method = "PUT" if what == "monitoring" else "POST"
        return await self.bridge.nexcrate.call(method, f"/api/v1/titles/{self.kind}/{title['ref']}/{what}", json=body)


    async def switch_off(self, title: Json, version_ids: list[str], what: str, extra: Json) -> None:
        """Take back or freeze whole versions of a title.

        nexcrate 1.14.0 answers a whole series with success and changes nothing when only some of its seasons were
        requested (``writing.switch_off`` compares with the rule, which is ``none`` already). So what is still watched
        afterwards is named season by season.
        """
        await self.write(title, what, {"versions": version_ids, **extra})
        if self.kind == "movie":
            return
        left = await self.bridge.nexcrate.title("series", title["ref"])
        for version_id in version_ids:
            seasons = [
                s["season"]
                for s in ((left or {}).get("series") or {}).get("seasons") or []
                for v in s["versions"]
                if v["version_id"] == version_id and (v["monitored"] or v["counts"]["expected"])
            ]
            if left and seasons:
                await self.write(left, what, {"versions": [version_id], "series": {"seasons": seasons}, **extra})


# --- Who asks ---


def connection(request: Request, version: str | None = None) -> Conn:
    bridge: Bridge = request.app.state.bridge
    offered = request.headers.get("x-api-key") or request.query_params.get("apikey") or ""
    if not hmac.compare_digest(offered.encode(), bridge.config.bridge_key.encode()):
        raise ArrError(401, "Unauthorized")
    kind = "movie" if request.url.path.startswith("/radarr") else "series"
    return Conn(bridge, kind, version)


C = Annotated[Conn, Depends(connection)]
B = Annotated[Json, Body()]
both, movies, shows = APIRouter(), APIRouter(), APIRouter()


# --- Both ---


@both.get("/system/status")
async def status(conn: C) -> Json:
    versions = await conn.versions()
    movie = conn.kind == "movie"
    return {
        "appName": "Radarr" if movie else "Sonarr",
        "version": "5.0.0.0" if movie else "4.0.0.0",
        "instanceName": f"nexcrate {versions[0]['name']}" if conn.pinned else "nexcrate",
        "isProduction": True,
    }


@both.get("/qualityprofile")
async def profiles(conn: C) -> list[Json]:
    found = await conn.versions()
    for version in found:
        if not version["ready"]:
            logger.warning("Version %s is not ready: %s", version["name"], [r["code"] for r in version["reasons"]])
    return [{"id": shapes.profile_id(v["version_id"]), "name": v["name"]} for v in found]


@both.get("/rootfolder")
async def root_folders(conn: C) -> list[Json]:
    free: dict[str, int] = {}
    with contextlib.suppress(ArrError):
        for row in (await conn.bridge.nexcrate.call("GET", "/api/v1/storage"))["items"]:
            if row["kind"] == conn.kind and row["free_bytes"] is not None:
                free[row["version_id"]] = row["free_bytes"]
    least = min(free.values()) if free else None
    return [
        {"id": conn.bridge.store.number("root", path), "path": path, "freeSpace": least, "accessible": True}
        for path in await conn.roots()
    ]


@both.get("/tag")
async def tags(conn: C) -> list[Json]:
    return [{"id": i, "label": label} for i, label in conn.bridge.store.keys("tag")]


@both.post("/tag", status_code=201)
async def add_tag(conn: C, body: B) -> Json:
    label = str(body.get("label") or "").strip().lower()
    if not label:
        raise ArrError(400, "label is required")
    return {"id": conn.bridge.store.number("tag", label), "label": label}


@both.get("/languageprofile")
async def language_profiles(conn: C) -> list[Json]:
    return []


@both.get("/queue")
async def queue(
    conn: C, page: Annotated[int, Query(ge=1)] = 1, size: Annotated[int, Query(alias="pageSize", ge=1)] = 10
) -> Json:
    items = (await conn.bridge.nexcrate.call("GET", "/api/v1/queue", params={"kind": conn.kind}))["items"]
    records = []
    for item in items:
        ref = item["title"]["ref"]
        if not ref or (conn.pinned and item["version_id"] != conn.pinned):
            continue
        tmdb = int(ref.removeprefix("tmdb:"))
        number = tmdb if conn.kind == "movie" else await tvdb_of(conn, tmdb)
        if number is None:
            continue
        episodes = (item.get("series") or {}).get("episodes") or []
        episode = None
        if len(episodes) == 1:
            episode = episode_number(conn, tmdb, item["version_id"], episodes[0]["season"], episodes[0]["episode"])
        records.append(shapes.queue_item(item, number, episode))
    start = (page - 1) * size
    return {"page": page, "pageSize": size, "totalRecords": len(records), "records": records[start : start + size]}


async def tvdb_of(conn: Conn, tmdb: int) -> int | None:
    known = conn.bridge.store.tvdb(tmdb)
    if known is None:
        title = await conn.bridge.nexcrate.title("series", f"tmdb:{tmdb}")
        known = shapes.ref_number(title, "tvdb") if title else None
        if known:
            conn.bridge.store.remember_tvdb(tmdb, known)
    return known


@both.delete("/queue/{number}")
async def delete_queue(conn: C, number: int, blocklist: bool = False) -> Json:
    path = f"/api/v1/downloads/{number}/remove"
    await conn.bridge.nexcrate.call("POST", path, json={"search_again": blocklist})
    return {}


HISTORY = {"grabbed": "grabbed", "imported": "downloadFolderImported", "failed": "downloadFailed"}


async def history(conn: Conn, number: int, season: int | None) -> list[Json]:
    title = await conn.need(number)
    path = f"/api/v1/titles/{conn.kind}/{title['ref']}/history"
    movie = conn.kind == "movie"
    out = []
    for item in (await conn.bridge.nexcrate.call("GET", path))["items"]:
        if conn.pinned and item["version_id"] != conn.pinned:
            continue
        episodes = (item.get("series") or {}).get("episodes") or []
        if season is not None and season not in {e["season"] for e in episodes}:
            continue
        event = HISTORY.get(item["type"])
        if event is None:
            event = {"deleted": "movieFileDeleted" if movie else "episodeFileDeleted",
                     "renamed": "movieFileRenamed" if movie else "episodeFileRenamed"}.get(item["type"])  # fmt: skip
        if event is None:
            continue
        out.append(
            {
                "id": conn.bridge.store.number("history", f"{item['entry_id']}|{item['download_id'] or ''}"),
                "eventType": event,
                "date": item["at"],
                "downloadId": str(item["download_id"]) if item["download_id"] else None,
                "sourceTitle": title["name"] or "",
                "movieId": number if movie else None,
                "seriesId": None if movie else number,
                "episodeId": None,
            }
        )
    return out


@both.post("/history/failed/{number}")
async def history_failed(conn: C, number: int) -> Json:
    download = (conn.bridge.store.key("history", number) or "|").partition("|")[2]
    if not download:
        raise ArrError(404, "nexcrate has no download for this history entry")
    path = f"/api/v1/downloads/{download}/remove"
    await conn.bridge.nexcrate.call("POST", path, json={"search_again": True})
    return {}


@both.post("/command", status_code=201)
async def command(conn: C, body: B) -> Json:
    name = str(body.get("name") or "")
    numbers = body.get("movieIds") or [body.get("movieId") or body.get("seriesId")]
    if name in ("MoviesSearch", "SeriesSearch", "SeasonSearch", "MissingMoviesSearch"):
        for number in numbers:
            if number:
                title = await conn.need(int(number))
                wanted: Json = {"versions": [v["version_id"] for v in conn.of(title) if v["monitored"]]}
                if wanted["versions"]:
                    await conn.bridge.nexcrate.call(
                        "POST", f"/api/v1/titles/{conn.kind}/{title['ref']}/search", json=None
                    )
    elif name == "EpisodeSearch":
        refs = {parse_episode(conn, int(i))[0] for i in body.get("episodeIds") or []}
        for tmdb in refs:
            await conn.bridge.nexcrate.call("POST", f"/api/v1/titles/series/tmdb:{tmdb}/search", json=None)
    elif name not in ("RefreshMonitoredDownloads", "RefreshMovie", "RefreshSeries", "RescanMovie", "RescanSeries"):
        raise ArrError(400, f"Unsupported command: {name}")
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    number = int(datetime.now(UTC).timestamp()) & 0x7FFFFFFF
    return {"id": number, "name": name, "status": "completed", "queued": now, "started": now, "ended": now}


async def remove(conn: Conn, number: int, delete_files: bool) -> Json:
    """Take back. Only what Tofa brought, when it brought anything; files stay unless the owner allowed otherwise."""
    title = await conn.need(number)
    rows = conn.of(title)
    ours = [v for v in rows if (v["origin"] or "") == ORIGIN]
    versions = [v["version_id"] for v in ours or rows]
    if delete_files and not conn.bridge.config.allow_delete_files:
        logger.warning("Tofa asked to delete files of %s; ALLOW_DELETE_FILES is off, so they stay", title["ref"])
        delete_files = False
    await conn.switch_off(title, versions, "withdraw", {"delete_files": delete_files})
    logger.info("Withdrawn: %s %s", conn.kind, title["ref"])
    return {}


# --- Webhooks ---


def masked(body: Json) -> Json:
    fields = [{**f, "value": MASK} if f.get("name") == "password" and f.get("value") else f
              for f in body.get("fields") or []]  # fmt: skip
    return {**body, "fields": fields}


def checked_hook(body: Json, stored: Json | None = None) -> Json:
    if not str(field(body, "url") or "").startswith(("http://", "https://")):
        raise ArrError(400, "The webhook needs an http or https url")
    kept = field(stored or {}, "password")
    for item in body.get("fields") or []:
        if item.get("name") == "password" and item.get("value") == MASK:
            item["value"] = kept
    return body


@both.get("/notification")
async def hooks(conn: C) -> list[Json]:
    return [masked(body) for _i, _c, body in conn.bridge.store.webhooks(conn.name)]


@both.get("/notification/schema")
async def hook_schema(conn: C) -> list[Json]:
    return []


@both.post("/notification", status_code=201)
async def add_hook(conn: C, body: B) -> Json:
    body = checked_hook(body)
    number = conn.bridge.store.add_webhook(conn.name, body)
    conn.bridge.relay.test_later(body)
    return masked({**body, "id": number})


@both.post("/notification/test")
async def test_hook(conn: C, body: B) -> Json:
    conn.bridge.relay.test_later(checked_hook(body))
    return {}


@both.put("/notification/{number}", status_code=202)
async def change_hook(conn: C, number: int, body: B) -> Json:
    stored = {i: b for i, _c, b in conn.bridge.store.webhooks(conn.name)}
    if number not in stored:
        raise ArrError(404, "Unknown notification")
    body = checked_hook(body, stored[number])
    conn.bridge.store.set_webhook(conn.name, number, body)
    conn.bridge.relay.test_later(body)
    return masked({**body, "id": number})


@both.delete("/notification/{number}")
async def drop_hook(conn: C, number: int) -> Json:
    if not conn.bridge.store.drop_webhook(conn.name, number):
        raise ArrError(404, "Unknown notification")
    return {}


# --- Movies ---


def number_in(term: str, source: str) -> int | None:
    name, _colon, value = term.strip().partition(":")
    return int(value) if name.strip().lower() == source and value.strip().isdigit() else None


async def listing(conn: Conn) -> list[Json]:
    roots, selected = await conn.roots(), conn.bridge.store.selected(conn.kind)
    places = await conn.places()
    return list(await asyncio.gather(*(conn.show(t, roots, selected, places) for t in await conn.everything())))


@movies.get("/movie")
async def list_movies(conn: C, tmdb: Annotated[int | None, Query(alias="tmdbId")] = None) -> list[Json]:
    if tmdb is not None:
        title = await conn.find(tmdb)
        return [await conn.show(title)] if title else []
    return await listing(conn)


@movies.get("/movie/lookup")
async def lookup_movie(conn: C, term: str = "") -> list[Json]:
    tmdb = number_in(term, "tmdb")
    if not tmdb:
        return []
    title = await conn.find(tmdb)
    if title:
        return [await conn.show(title)]
    found = await conn.bridge.nexcrate.call(
        "POST", "/api/v1/preview", json={"kind": "movie", "ref": f"tmdb:{tmdb}", "search": False}
    )
    bare = {"ref": f"tmdb:{tmdb}", "refs": [f"tmdb:{tmdb}"], "name": found["name"], "year": found["year"],
            "poster_path": None}  # fmt: skip
    return [{**shapes.movie(bare, [], None, None), "id": 0}]


@movies.get("/movie/{number}")
async def one_movie(conn: C, number: int) -> Json:
    return await conn.show(await conn.need(number))


@movies.post("/movie", status_code=201)
async def add_movie(conn: C, body: B) -> Json:
    tmdb = int(body.get("tmdbId") or 0)
    if tmdb <= 0:
        raise ArrError(400, "tmdbId is required")
    version = await conn.by_profile(int(body.get("qualityProfileId") or 0))
    watch = body.get("monitored") is not False
    search = watch and bool((body.get("addOptions") or {}).get("searchForMovie"))
    title = await conn.request(tmdb, version, search=search)
    if not watch:
        await conn.switch_off(title, [version["version_id"]], "monitoring", {"monitored": False})
        title = await conn.need(tmdb)
    return await conn.show(title)


@movies.put("/movie/{number}", status_code=202)
async def change_movie(conn: C, number: int, body: B) -> Json:
    title = await conn.need(number)
    shown = conn.chosen(title, conn.bridge.store.selected("movie"))
    wanted = int(body.get("qualityProfileId") or 0)
    version = await conn.by_profile(wanted) if wanted else shown
    assert version is not None
    row = next((v for v in conn.of(title) if v["version_id"] == version["version_id"]), None)
    if body.get("monitored") is False:
        if row and row["monitored"]:
            await conn.switch_off(title, [row["version_id"]], "monitoring", {"monitored": False})
    elif row is None or not row["monitored"]:
        named = next(v for v in await conn.versions() if v["version_id"] == version["version_id"])
        await conn.request(number, named)
    else:
        conn.bridge.store.select("movie", number, row["version_id"])
    return await conn.show(await conn.need(number))


@movies.delete("/movie/{number}")
async def delete_movie(conn: C, number: int, files: Annotated[bool, Query(alias="deleteFiles")] = False) -> Json:
    return await remove(conn, number, files)


@movies.get("/history/movie")
async def movie_history(conn: C, number: Annotated[int, Query(alias="movieId")]) -> list[Json]:
    return await history(conn, number, None)


# --- Series ---


def episode_number(conn: Conn, tmdb: int, version: str | None, season: int, episode: int) -> int:
    return conn.bridge.store.number("episode", f"{tmdb}|{version or ''}|{season}|{episode}")


def parse_episode(conn: Conn, number: int) -> tuple[int, str, int, int]:
    key = conn.bridge.store.key("episode", number)
    if key is None:
        raise ArrError(404, "Unknown episode")
    tmdb, version, season, episode = key.split("|")
    return int(tmdb), version, int(season), int(episode)


@shows.get("/series")
async def list_series(conn: C, tvdb: Annotated[int | None, Query(alias="tvdbId")] = None) -> list[Json]:
    if tvdb is not None:
        title = await conn.find(tvdb)
        return [await conn.show(title)] if title else []
    return await listing(conn)


@shows.get("/series/lookup")
async def lookup_series(conn: C, term: str = "") -> list[Json]:
    tvdb = number_in(term, "tvdb")
    if not tvdb:
        return []
    title = await conn.find(tvdb)
    if title:
        return [await conn.show(title)]
    try:
        found = await conn.bridge.tmdb.series_by_tvdb(tvdb)
    except ArrError as exc:
        if exc.code == "no_match":
            logger.warning("Lookup: %s", exc.message)
            return []
        raise
    year = (found.get("first_air_date") or "")[:4]
    bare = {
        "ref": f"tmdb:{found['id']}",
        "refs": [f"tmdb:{found['id']}", f"tvdb:{tvdb}"],
        "name": found.get("name"),
        "year": int(year) if year.isdigit() else None,
        "poster_path": found.get("poster_path"),
        "about": {"overview": found.get("overview")},
        "series": {
            "status": found.get("status"),
            "seasons": [
                {"season": s["season_number"], "episodes": s.get("episode_count") or 0, "versions": []}
                for s in found.get("seasons") or []
            ],
        },
    }
    return [{**shapes.series(bare, None, None), "id": 0}]


@shows.get("/series/{number}")
async def one_series(conn: C, number: int) -> Json:
    return await conn.show(await conn.need(number))


def watched(body: Json) -> dict[int, bool]:
    return {int(s["seasonNumber"]): bool(s.get("monitored")) for s in body.get("seasons") or []}


@shows.post("/series", status_code=201)
async def add_series(conn: C, body: B) -> Json:
    tvdb = int(body.get("tvdbId") or 0)
    if tvdb <= 0:
        raise ArrError(400, "tvdbId is required")
    version = await conn.by_profile(int(body.get("qualityProfileId") or 0))
    # Any version counts here: a title nexcrate has needs no matching.
    known = await conn.bridge.nexcrate.title("series", f"tvdb:{tvdb}")
    tmdb = shapes.ref_number(known, "tmdb") if known else (await conn.bridge.tmdb.series_by_tvdb(tvdb))["id"]
    seasons = watched(body)
    on = sorted(n for n, wanted in seasons.items() if wanted)
    search = bool((body.get("addOptions") or {}).get("searchForMissingEpisodes")) and body.get("monitored") is not False
    title = await conn.request(tmdb, version, seasons=on, whole=not seasons, search=search)
    conn.bridge.store.remember_tvdb(tmdb, tvdb)
    if body.get("monitored") is False:
        await conn.switch_off(title, [version["version_id"]], "monitoring", {"monitored": False})
        title = await conn.need(tvdb)
    return await conn.show(title)


@shows.put("/series/{number}", status_code=202)
async def change_series(conn: C, number: int, body: B) -> Json:
    title = await conn.need(number)
    tmdb = shapes.ref_number(title, "tmdb")
    assert tmdb is not None
    shown = conn.chosen(title, conn.bridge.store.selected("series"))
    wanted = int(body.get("qualityProfileId") or 0)
    target = await conn.by_profile(wanted) if wanted else shown
    assert target is not None
    version = next(v for v in await conn.versions() if v["version_id"] == target["version_id"])
    row = next((v for v in conn.of(title) if v["version_id"] == version["version_id"]), None)
    if body.get("monitored") is False:
        if row and row["monitored"]:
            await conn.switch_off(title, [row["version_id"]], "monitoring", {"monitored": False})
        return await conn.show(await conn.need(number))
    now = {
        s["season"]: any(v["monitored"] for v in s["versions"] if v["version_id"] == version["version_id"])
        for s in title["series"]["seasons"] or []
    }
    asked = watched(body)
    on = sorted(n for n, wish in asked.items() if wish and not now.get(n, False))
    # Off only for the version Tofa was shown: for another one it never saw the switches.
    same = shown is not None and shown["version_id"] == version["version_id"]
    off = sorted(n for n, wish in asked.items() if not wish and now.get(n, False)) if same else []
    if on:
        await conn.request(tmdb, version, seasons=on)
    if off:
        await conn.write(title, "withdraw", {"versions": [version["version_id"]], "series": {"seasons": off}})
    if row:
        conn.bridge.store.select("series", tmdb, version["version_id"])
    return await conn.show(await conn.need(number))


@shows.delete("/series/{number}")
async def delete_series(conn: C, number: int, files: Annotated[bool, Query(alias="deleteFiles")] = False) -> Json:
    return await remove(conn, number, files)


@shows.get("/episode")
async def episodes(
    conn: C,
    number: Annotated[int, Query(alias="seriesId")],
    only: Annotated[int | None, Query(alias="seasonNumber")] = None,
) -> list[Json]:
    title = await conn.need(number)
    tmdb = shapes.ref_number(title, "tmdb")
    chosen = conn.chosen(title, conn.bridge.store.selected("series"))
    assert tmdb is not None and chosen is not None
    files = {(f["seasonNumber"], e): f["id"] for f in await files_of(conn, title, chosen) for e in f["episodes"]}
    out = []
    for season in title["series"]["seasons"] or []:
        if only is not None and season["season"] != only:
            continue
        found = await conn.bridge.nexcrate.call(
            "GET", f"/api/v1/titles/series/{title['ref']}/seasons/{season['season']}"
        )
        for episode in found["episodes"]:
            row = next((v for v in episode["versions"] if v["version_id"] == chosen["version_id"]), None)
            day = episode["air_date"]
            out.append(
                {
                    "id": episode_number(conn, tmdb, chosen["version_id"], season["season"], episode["episode"]),
                    "seriesId": number,
                    "seasonNumber": season["season"],
                    "episodeNumber": episode["episode"],
                    "title": episode["name"],
                    "airDate": day,
                    "airDateUtc": f"{day}T00:00:00Z" if day else None,
                    "monitored": bool(row and row["monitored"]),
                    "hasFile": bool(row and row["files"]),
                    "episodeFileId": files.get((season["season"], episode["episode"]), 0),
                }
            )
    return out


@shows.put("/episode/monitor", status_code=202)
async def monitor_episodes(conn: C, body: B) -> Json:
    groups: dict[tuple[int, str], list[Json]] = {}
    for number in body.get("episodeIds") or []:
        tmdb, version, season, episode = parse_episode(conn, int(number))
        groups.setdefault((tmdb, version), []).append({"season": season, "episode": episode})
    for (tmdb, version), wanted in groups.items():
        await conn.bridge.nexcrate.call(
            "PUT",
            f"/api/v1/titles/series/tmdb:{tmdb}/monitoring",
            json={"monitored": bool(body.get("monitored")), "versions": [version], "series": {"episodes": wanted}},
        )
    return {}


async def files_of(conn: Conn, title: Json, chosen: Json) -> list[Json]:
    """The files of the version shown, each once, with the episodes it holds."""
    names = {v["name"] for v in await conn.versions() if v["version_id"] == chosen["version_id"]}
    tmdb = shapes.ref_number(title, "tmdb") or 0
    found: dict[int, Json] = {}
    for row in await conn.bridge.nexcrate.located("series", tmdb, names):
        for episode in await conn.bridge.nexcrate.episodes_with_files(row["id"]):
            file = episode["episodeFile"]
            entry = found.setdefault(
                file["id"],
                {
                    "id": conn.bridge.store.number("episodefile", str(file["id"])),
                    "seriesId": shapes.ref_number(title, "tvdb"),
                    "seasonNumber": episode["seasonNumber"],
                    "path": file["path"],
                    "relativePath": file["relativePath"],
                    "size": file["size"],
                    "episodes": [],
                },
            )
            entry["episodes"].append(episode["episodeNumber"])
    return list(found.values())


@shows.get("/episodefile")
async def episode_files(conn: C, number: Annotated[int, Query(alias="seriesId")]) -> list[Json]:
    title = await conn.need(number)
    chosen = conn.chosen(title, conn.bridge.store.selected("series"))
    assert chosen is not None
    return [{k: v for k, v in f.items() if k != "episodes"} for f in await files_of(conn, title, chosen)]


@shows.get("/history/series")
async def series_history(
    conn: C,
    number: Annotated[int, Query(alias="seriesId")],
    season: Annotated[int | None, Query(alias="seasonNumber")] = None,
) -> list[Json]:
    return await history(conn, number, season)


# --- The app ---


def create_app(config: Config) -> FastAPI:
    @contextlib.asynccontextmanager
    async def life(app: FastAPI) -> AsyncIterator[None]:
        async with httpx.AsyncClient(timeout=30.0) as http:
            bridge = app.state.bridge = Bridge(config, http)
            task = asyncio.create_task(bridge.relay.run())
            if not bridge.tmdb.ready:
                logger.warning("TMDB_TOKEN is not set: new series cannot be requested, movies can")
            try:
                yield
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                bridge.store.close()

    app = FastAPI(title="nexcrate-tofa-bridge", lifespan=life, docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(ArrError)
    async def arr_error(request: Request, exc: ArrError) -> JSONResponse:
        if exc.status not in (401, 404):
            logger.warning("%s %s: %d %s", request.method, request.url.path, exc.status, exc.message)
        if exc.status == 400:
            return JSONResponse([{"propertyName": "", "errorMessage": exc.message, "severity": "error"}], 400)
        return JSONResponse({"message": exc.message}, exc.status)

    @app.exception_handler(RequestValidationError)
    @app.exception_handler(ValueError)
    async def bad_input(request: Request, _exc: Exception) -> JSONResponse:
        logger.warning("%s %s: input not understood", request.method, request.url.path)
        return JSONResponse([{"propertyName": "", "errorMessage": "Invalid input", "severity": "error"}], 400)

    @app.get("/healthz")
    async def alive() -> PlainTextResponse:
        return PlainTextResponse("ok")

    @app.get("/check")
    async def check(request: Request) -> Json:
        """What the owner has to know after setting up. Needs the bridge's key."""
        connection(request)
        bridge: Bridge = request.app.state.bridge
        out: Json = {"problems": []}
        try:
            system = await bridge.nexcrate.call("GET", "/api/v1/system")
        except ArrError as exc:
            return {"problems": [exc.message]}
        out["nexcrate"] = system["version"]
        if "request" not in system["scopes"]:
            out["problems"].append("The nexcrate key lacks the scope request")
        if "operate" not in system["scopes"]:
            out["note"] = "Without the scope operate Tofa cannot remove a download from the queue"
        for kind, app_name in (("movie", "radarr"), ("series", "sonarr")):
            conn = Conn(bridge, kind, None)
            out[app_name] = [
                {"name": v["name"], "address": f"/{app_name}/{v['version_id']}", "ready": v["ready"],
                 "reasons": [r["code"] for r in v["reasons"]]}
                for v in await conn.versions()
            ]  # fmt: skip
            if not await conn.roots():
                name = "MOVIE_ROOTS" if kind == "movie" else "SERIES_ROOTS"
                out["problems"].append(f"No root folder for {app_name}: set {name}")
        if bridge.nexcrate.paths_off:
            out["problems"].append("nexcrate's switch 'Bazarr and Lingarr' is off: Tofa is not told about new files")
        if not bridge.tmdb.ready:
            out["problems"].append("TMDB_TOKEN is not set: new series cannot be requested")
        out["webhooks"] = len(bridge.store.webhooks())
        return out

    for base in ("/api/v3", "/{version}/api/v3"):
        app.include_router(both, prefix="/radarr" + base)
        app.include_router(movies, prefix="/radarr" + base)
        app.include_router(both, prefix="/sonarr" + base)
        app.include_router(shows, prefix="/sonarr" + base)

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
    async def unknown(request: Request, path: str) -> JSONResponse:
        # Worth a line: a Tofa update that asks for more shows up here.
        logger.warning("Not supported: %s /%s", request.method, path[:200])
        return JSONResponse({"message": "Not supported by the bridge"}, 404)

    return app


def main() -> None:
    import uvicorn

    level = os.environ.get("LOG_LEVEL", "info").lower()
    logging.basicConfig(level=level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Its lines carry whole addresses, TMDB's short key among them.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    uvicorn.run(create_app(Config.from_env()), host="0.0.0.0", port=int(os.environ.get("PORT", "8080")),
                access_log=level == "debug")  # fmt: skip


if __name__ == "__main__":
    main()
