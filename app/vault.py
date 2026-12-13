"""Secrets from Vault Agent files, with environment variables as the fallback (commit 24).

In the cluster, Vault Agent (an init container) writes one JSON file per secret
before the app starts:

    /vault/secrets/db      {"username": "...", "password": "..."}
    /vault/secrets/admin   {"token": "..."}

Locally (docker compose with .env) and in tests those files do not exist, so
the same code falls back to POSTGRES_USER / POSTGRES_PASSWORD / ADMIN_TOKEN.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

log = logging.getLogger("booking.vault")


def secrets_dir() -> Path:
    return Path(os.getenv("VAULT_SECRETS_DIR", "/vault/secrets"))


def read_secret(name: str) -> dict | None:
    """The JSON object in <secrets dir>/<name>, or None if the file is absent.

    A file that exists but cannot be parsed is an error, not a silent fallback:
    falling back to an env var there would hide a broken Vault template.
    """
    path = secrets_dir() / name
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"secret file {path} is not valid JSON") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"secret file {path} must hold a JSON object")
    return data


def db_credentials() -> tuple[str, str | None]:
    """(user, password) for Postgres: Vault file first, then the environment."""
    vault = read_secret("db")
    if vault is not None:
        return vault["username"], vault["password"]
    return os.getenv("POSTGRES_USER", "booking"), os.getenv("POSTGRES_PASSWORD")


def admin_token() -> str:
    """Admin token for /admin: Vault file first, then ADMIN_TOKEN. Empty = admin disabled."""
    vault = read_secret("admin")
    if vault is not None:
        return str(vault.get("token") or "")
    return os.getenv("ADMIN_TOKEN", "")


def source() -> str:
    """Where secrets come from right now, for the startup log line."""
    return "vault" if (secrets_dir() / "db").exists() else "environment"
