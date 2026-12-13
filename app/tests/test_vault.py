"""Secrets from Vault Agent files with env fallback (commit 24)."""

import json

import pytest

from app import db, vault
from app.tests.conftest import ADMIN_TOKEN


@pytest.fixture
def secrets_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("VAULT_SECRETS_DIR", str(tmp_path))
    return tmp_path


def write(dir_, name, obj):
    (dir_ / name).write_text(json.dumps(obj) if not isinstance(obj, str) else obj)


def test_db_credentials_from_vault_file(secrets_dir, monkeypatch):
    monkeypatch.setenv("POSTGRES_USER", "env-user")
    monkeypatch.setenv("POSTGRES_PASSWORD", "env-pass")
    write(secrets_dir, "db", {"username": "vault-user", "password": "vault-pass"})
    s = db.settings()
    assert (s["user"], s["password"]) == ("vault-user", "vault-pass")
    assert vault.source() == "vault"


def test_db_credentials_fall_back_to_env(secrets_dir, monkeypatch):
    monkeypatch.setenv("POSTGRES_USER", "env-user")
    monkeypatch.setenv("POSTGRES_PASSWORD", "env-pass")
    s = db.settings()
    assert (s["user"], s["password"]) == ("env-user", "env-pass")
    assert vault.source() == "environment"


def test_broken_secret_file_is_an_error_not_a_fallback(secrets_dir, monkeypatch):
    monkeypatch.setenv("POSTGRES_PASSWORD", "env-pass")
    write(secrets_dir, "db", "map[password:x username:y]")  # Vault's default, un-templated format
    with pytest.raises(RuntimeError, match="not valid JSON"):
        db.settings()


def test_admin_token_from_vault_file_replaces_env(client, secrets_dir):
    write(secrets_dir, "admin", {"token": "from-vault"})
    assert client.get("/admin/state", headers={"Authorization": "Bearer from-vault"}).status_code == 200
    # The env token no longer works once the Vault file is there.
    assert client.get("/admin/state", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"}).status_code == 401


def test_empty_vault_admin_token_disables_admin(client, secrets_dir):
    write(secrets_dir, "admin", {"token": ""})
    assert client.get("/admin/state", headers={"Authorization": "Bearer "}).status_code == 401
