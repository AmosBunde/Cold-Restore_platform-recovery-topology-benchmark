"""Settings read from the environment. Secrets are read from files, never from variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _secret(name: str) -> str:
    """Return the secret named by NAME_FILE, or an empty string if none is configured."""
    path = os.environ.get(f"{name}_FILE")
    if path:
        return Path(path).read_text().strip()
    return ""


@dataclass(frozen=True)
class Settings:
    pg_host: str
    pg_port: int
    pg_database: str
    pg_user: str
    pg_password: str
    version: str
    allow_fault_injection: bool
    pool_min: int
    pool_max: int

    @classmethod
    def from_env(cls) -> Settings:
        env = os.environ
        return cls(
            pg_host=env.get("PGHOST", "localhost"),
            pg_port=int(env.get("PGPORT", "5432")),
            pg_database=env.get("PGDATABASE", "meridian"),
            pg_user=env.get("PGUSER", "postgres"),
            pg_password=_secret("PGPASSWORD"),
            version=env.get("APP_VERSION", "dev"),
            allow_fault_injection=env.get("ALLOW_FAULT_INJECTION", "0") == "1",
            pool_min=int(env.get("POOL_MIN", "2")),
            pool_max=int(env.get("POOL_MAX", "10")),
        )
