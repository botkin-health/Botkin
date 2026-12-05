"""Защита передачи пароля в pg_dump и HTTP-контракт ручного бэкапа."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

MALICIOUS_PW = "p'; rm -rf / #$(whoami)"


@pytest.fixture
def admin_client(monkeypatch, tmp_path):
    from webhook import admin

    monkeypatch.setattr(admin, "BACKUPS_DIR", tmp_path)
    monkeypatch.setenv("POSTGRES_PASSWORD", MALICIOUS_PW)
    spawn = AsyncMock(return_value=AsyncMock(returncode=0, wait=AsyncMock(return_value=0)))
    monkeypatch.setattr(admin.asyncio, "create_subprocess_exec", spawn)

    app = FastAPI()
    app.include_router(admin.router)
    app.dependency_overrides[admin.admin_auth] = lambda: "admin"
    with TestClient(app) as client:
        yield client, spawn


def test_backup_success_returns_filename(admin_client):
    client, _ = admin_client
    response = client.post("/admin/api/backups")
    assert response.status_code == 200
    assert response.json()["name"].endswith(".sql.gz")


def test_password_not_interpolated_into_shell(admin_client):
    client, spawn = admin_client
    assert client.post("/admin/api/backups").status_code == 200

    dump, compressor = spawn.await_args_list
    assert dump.args[0] == "pg_dump"
    assert compressor.args[0] == "gzip"
    assert all(MALICIOUS_PW not in arg for call in (dump, compressor) for arg in call.args)
    assert dump.kwargs["env"]["PGPASSWORD"] == MALICIOUS_PW
    assert dump.kwargs["stderr"] == asyncio.subprocess.DEVNULL
    assert compressor.kwargs["stderr"] == asyncio.subprocess.DEVNULL


def test_backup_processes_receive_only_required_environment(admin_client, monkeypatch):
    client, spawn = admin_client
    monkeypatch.setenv("PATH", "/test/bin")
    monkeypatch.setenv("BOT_TOKEN", "test-token")
    assert client.post("/admin/api/backups").status_code == 200

    dump, compressor = spawn.await_args_list
    assert dump.kwargs["env"] == {"PATH": "/test/bin", "PGPASSWORD": MALICIOUS_PW}
    assert compressor.kwargs["env"] == {"PATH": "/test/bin"}


def test_backup_decodes_password_from_migrations_url(admin_client, monkeypatch):
    client, spawn = admin_client
    monkeypatch.delenv("POSTGRES_PASSWORD")
    monkeypatch.delenv("PGPASSWORD", raising=False)
    monkeypatch.setenv("MIGRATIONS_DATABASE_URL", "postgresql://test:p%40ss%3Aword+%25@localhost/test")
    assert client.post("/admin/api/backups").status_code == 200

    dump = spawn.await_args_list[0]
    assert dump.kwargs["env"]["PGPASSWORD"] == "p@ss:word+%"
