"""Ручного бэкапа в админке нет: бэкапы делает cron на сервере (03:30).

Админка только показывает список файлов из /opt/backups.
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture
def admin_client(monkeypatch, tmp_path):
    from webhook import admin

    monkeypatch.setattr(admin, "BACKUPS_DIR", tmp_path)
    app = FastAPI()
    app.include_router(admin.router)
    app.dependency_overrides[admin.admin_auth] = lambda: "admin"
    with TestClient(app) as client:
        yield client, tmp_path


def test_manual_backup_endpoint_is_gone(admin_client):
    client, tmp_path = admin_client
    response = client.post("/admin/api/backups")
    assert response.status_code == 405
    assert list(tmp_path.iterdir()) == []


def test_backup_list_shows_cron_dumps(admin_client):
    client, tmp_path = admin_client
    (tmp_path / "healthvault_20261219_033000.sql.gz").write_bytes(b"x" * 10)
    (tmp_path / "notes.txt").write_text("not a dump")
    response = client.get("/admin/api/backups")
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 1
    assert body["backups"][0]["name"] == "healthvault_20261219_033000.sql.gz"


def test_admin_page_has_no_manual_backup_button():
    from webhook import admin

    assert "makeBackup" not in admin.ADMIN_HTML
    assert "bkp-btn" not in admin.ADMIN_HTML
    assert "Сделать бэкап" not in admin.ADMIN_HTML
