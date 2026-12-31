"""Settings, from the environment only."""

from __future__ import annotations

import os
from dataclasses import dataclass


class ConfigError(SystemExit):
    pass


def _bool(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on")


def _paths(value: str) -> tuple[str, ...]:
    return tuple(p.strip().rstrip("/") or "/" for p in value.split(",") if p.strip())


@dataclass(frozen=True)
class Config:
    nexcrate_url: str
    nexcrate_key: str
    bridge_key: str
    tmdb_token: str = ""
    movie_roots: tuple[str, ...] = ()
    series_roots: tuple[str, ...] = ()
    allow_delete_files: bool = False
    data_dir: str = "/data"
    poll_seconds: float = 5.0
    tmdb_url: str = "https://api.themoviedb.org/3"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Config:
        env = dict(os.environ) if env is None else env

        def need(name: str) -> str:
            value = env.get(name, "").strip()
            if not value:
                raise ConfigError(f"Missing required environment variable {name}")
            return value

        bridge_key = need("BRIDGE_API_KEY")
        if len(bridge_key) < 16:
            raise ConfigError("BRIDGE_API_KEY must have at least 16 characters")
        return cls(
            nexcrate_url=need("NEXCRATE_URL").rstrip("/"),
            nexcrate_key=need("NEXCRATE_API_KEY"),
            bridge_key=bridge_key,
            tmdb_token=env.get("TMDB_TOKEN", "").strip(),
            movie_roots=_paths(env.get("MOVIE_ROOTS", "")),
            series_roots=_paths(env.get("SERIES_ROOTS", "")),
            allow_delete_files=_bool(env.get("ALLOW_DELETE_FILES", "false")),
            data_dir=env.get("DATA_DIR", "/data"),
            poll_seconds=max(1.0, float(env.get("POLL_SECONDS", "5"))),
            tmdb_url=env.get("TMDB_URL", cls.tmdb_url).rstrip("/"),
        )
