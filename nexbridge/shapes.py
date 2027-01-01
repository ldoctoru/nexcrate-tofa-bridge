"""nexcrate's titles in the shape of Radarr v3 and Sonarr v3, as far as Tofa reads them."""

from __future__ import annotations

from typing import Any

HAS_FILE = ("available", "upgrade", "incomplete")
QUEUE_STATES = {
    "queued": ("queued", "downloading"),
    "downloading": ("downloading", "downloading"),
    "paused": ("paused", "downloading"),
    "completed": ("completed", "importPending"),
    "importing": ("completed", "importPending"),
    "problem": ("warning", "importBlocked"),
    "failed": ("failed", "failed"),
    "imported": ("completed", "imported"),
    "removed": ("completed", "ignored"),
}


def profile_id(version_id: str) -> int:
    """The version as a number that stays the same without being stored: its fixed id is ``v_`` and hex digits."""
    return (int(version_id.removeprefix("v_"), 16) & 0x7FFFFFFF) or 1


def ref_number(title: dict[str, Any], source: str) -> int | None:
    for ref in title["refs"]:
        if ref.startswith(source + ":") and ref[len(source) + 1 :].isdigit():
            return int(ref[len(source) + 1 :])
    return None


def imdb(title: dict[str, Any]) -> str | None:
    return next((r[5:] for r in title["refs"] if r.startswith("imdb:")), None)


def percent(have: int, of: int) -> float:
    return round(have / of * 100, 1) if of else 0.0


def poster(path: str | None) -> list[dict[str, Any]]:
    if not path:
        return []
    url = "https://image.tmdb.org/t/p/w500/" + path.lstrip("/")
    return [{"coverType": "poster", "url": url, "remoteUrl": url}]


def folder(place: dict[str, Any] | None) -> str | None:
    """The title's own folder. None when nexcrate knows none, or names a whole library folder instead."""
    path = ((place or {}).get("path") or "").rstrip("/")
    return path if path and path != ((place or {}).get("rootFolderPath") or "").rstrip("/") else None


def _common(
    title: dict[str, Any], chosen: dict[str, Any] | None, root: str | None, place: dict[str, Any] | None
) -> dict[str, Any]:
    name = title["name"] or title["ref"]
    return {
        "title": name,
        "sortTitle": name.casefold(),
        "year": title["year"] or 0,
        "imdbId": imdb(title),
        "overview": (title.get("about") or {}).get("overview"),
        "monitored": bool(chosen and chosen["monitored"]),
        "path": folder(place),
        "rootFolderPath": (place or {}).get("rootFolderPath") or root,
        "qualityProfileId": profile_id(chosen["version_id"]) if chosen else 0,
        "tags": [],
        "added": (chosen or {}).get("imported_at") or "1970-01-01T00:00:00Z",
        "images": poster(title["poster_path"]),
    }


def movie(
    title: dict[str, Any],
    versions: list[dict[str, Any]],
    chosen: dict[str, Any] | None,
    root: str | None,
    place: dict[str, Any] | None = None,
) -> dict[str, Any]:
    tmdb = ref_number(title, "tmdb")
    file = (place or {}).get("movieFile")
    # As in Radarr after a profile change: the movie has a file while a better one is still wanted.
    size = sum(v["size_bytes"] or 0 for v in versions)
    has_file = size > 0 or any(v["state"] in HAS_FILE for v in versions)
    out = {
        "id": tmdb,
        "tmdbId": tmdb,
        "titleSlug": str(tmdb),
        "hasFile": has_file,
        "folderName": None,
        "minimumAvailability": "released",
        "sizeOnDisk": size,
        "status": "released",
        "isAvailable": True,
        "statistics": {"movieFileCount": int(has_file), "sizeOnDisk": size},
        **_common(title, chosen, root, place),
    }
    if has_file and file:
        # One file per movie is shown, so the movie's number serves for it too.
        out["movieFileId"] = tmdb
        out["movieFile"] = {"id": tmdb, "movieId": tmdb}
        out["movieFile"] |= {k: file[k] for k in ("path", "relativePath", "size")}
    return out


def with_files(counts: dict[str, int], files: int | None) -> tuple[int, int]:
    """Sonarr's two counts: episodes with a file, and those plus the watched ones that aired without one."""
    if files is None:
        return counts["have"], counts["aired"]
    return files, files + max(0, counts["aired"] - counts["have"])


def series(
    title: dict[str, Any],
    chosen: dict[str, Any] | None,
    root: str | None,
    place: dict[str, Any] | None = None,
    filed: dict[int, int] | None = None,
) -> dict[str, Any]:
    tvdb = ref_number(title, "tvdb")
    seasons = []
    total = 0
    for season in (title.get("series") or {}).get("seasons") or []:
        row = next((v for v in season["versions"] if chosen and v["version_id"] == chosen["version_id"]), None)
        counts = row["counts"] if row else {"have": 0, "aired": 0}
        total += season["episodes"] if season["season"] else 0
        have, of = with_files(counts, None if filed is None else filed.get(season["season"], 0))
        seasons.append(
            {
                "seasonNumber": season["season"],
                "monitored": bool(row and row["monitored"]),
                "statistics": {
                    "episodeFileCount": have,
                    "episodeCount": of,
                    "totalEpisodeCount": season["episodes"],
                    "sizeOnDisk": (row or {}).get("size_bytes") or 0,
                    "percentOfEpisodes": percent(have, of),
                },
            }
        )
    counts = ((chosen or {}).get("series") or {}).get("counts") or {"have": 0, "aired": 0}
    # Without the specials, as nexcrate counts.
    have, of = with_files(counts, None if filed is None else sum(n for s, n in filed.items() if s))
    block = title.get("series") or {}
    ended = (block.get("status") or "").casefold() in ("ended", "canceled", "cancelled")
    return {
        "id": tvdb,
        "tvdbId": tvdb,
        "tmdbId": ref_number(title, "tmdb"),
        "titleSlug": str(tvdb),
        "languageProfileId": 1,
        "seriesType": block.get("type") or "standard",
        "seasonFolder": True,
        "network": None,
        "status": "ended" if ended else "continuing",
        "seasons": seasons,
        "statistics": {
            "seasonCount": sum(1 for s in seasons if s["seasonNumber"]),
            "episodeFileCount": have,
            "episodeCount": of,
            "totalEpisodeCount": total,
            "sizeOnDisk": (chosen or {}).get("size_bytes") or 0,
            "percentOfEpisodes": percent(have, of),
        },
        **_common(title, chosen, root, place),
    }


def queue_item(item: dict[str, Any], arr_id: int, episode_id: int | None) -> dict[str, Any]:
    status, tracked = QUEUE_STATES.get(item["state"], ("unknown", "downloading"))
    size = item["size_bytes"] or 0
    left = item["remaining_bytes"]
    if left is None:
        left = int(size * (100 - (item["progress"] or 0)) / 100)
    seconds = item["remaining_seconds"]
    is_movie = item["title"]["kind"] == "movie"
    out = {
        "id": item["download_id"],
        "title": item["release"] or item["title"]["name"] or "",
        "status": status,
        "trackedDownloadState": tracked,
        "size": size,
        "sizeleft": max(0, left),
        "movieId": arr_id if is_movie else None,
        "seriesId": None if is_movie else arr_id,
        "episodeId": episode_id,
        "seasonNumber": (item.get("series") or {}).get("season"),
        "downloadId": str(item["download_id"]),
        "protocol": item["protocol"],
        "downloadClient": item.get("client") or "",
        "added": item["grabbed_at"],
    }
    if seconds is not None:
        out["timeleft"] = f"{seconds // 3600:02}:{seconds % 3600 // 60:02}:{seconds % 60:02}"
    if item["problem"]:
        out["errorMessage"] = item["problem"]["message"]
    return out
