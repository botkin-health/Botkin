"""Поведение ручного бэкапа с подменёнными pg_dump и gzip."""

import asyncio
import errno
import gzip
import os

import httpx
import pytest
from fastapi import FastAPI

_SQL = b"SELECT 1;\n"


class BackupProcess:
    def __init__(self):
        self.done = asyncio.Event()
        self.returncode = None
        self.killed = False
        self.waited = False

    def exit(self, returncode):
        self.returncode = returncode
        self.done.set()

    async def wait(self):
        await self.done.wait()
        self.waited = True
        return self.returncode

    def kill(self):
        self.killed = True
        self.exit(-9)


@pytest.fixture
def backup(monkeypatch, tmp_path):
    from webhook import admin

    monkeypatch.setattr(admin, "BACKUPS_DIR", tmp_path)
    monkeypatch.delenv("ADMIN_BACKUP_RETENTION", raising=False)

    app = FastAPI()
    app.include_router(admin.router)
    app.dependency_overrides[admin.admin_auth] = lambda: "admin"

    @app.get("/health")
    async def health():
        return {"ok": True}

    return admin, httpx.ASGITransport(app=app)


def mock_pipeline(monkeypatch, *, hold=False, gzip_returncode=0):
    dump = BackupProcess()
    compressor = BackupProcess()
    started = asyncio.Event()
    calls = []

    async def create_process(program, *args, **kwargs):
        calls.append(program)
        if program == "pg_dump":
            os.write(kwargs["stdout"], _SQL)
            if not hold:
                dump.exit(0)
            return dump

        assert program == "gzip"
        payload = os.read(kwargs["stdin"], len(_SQL))
        os.write(kwargs["stdout"], gzip.compress(payload))
        if not hold or gzip_returncode:
            compressor.exit(gzip_returncode)
        started.set()
        return compressor

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    return started, dump, compressor, calls


@pytest.mark.asyncio
async def test_backup_keeps_other_requests_responsive_and_rejects_duplicate(backup, monkeypatch, tmp_path):
    _, transport = backup
    started, dump, compressor, calls = mock_pipeline(monkeypatch, hold=True)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        pending = asyncio.create_task(client.post("/admin/api/backups"))
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            assert not pending.done()
            health = await asyncio.wait_for(client.get("/health"), timeout=1)
            assert health.json() == {"ok": True}
            duplicate = await asyncio.wait_for(client.post("/admin/api/backups"), timeout=1)
            assert duplicate.status_code == 409
            assert "уже выполняется" in duplicate.json()["detail"]
            assert calls == ["pg_dump", "gzip"]
            assert (await client.get("/admin/api/backups")).json()["backups"] == []
            assert len(list(tmp_path.glob(".admin-backup-*.tmp"))) == 1
        finally:
            dump.exit(0)
            compressor.exit(0)
            result = await pending

    assert result.status_code == 200
    archive = tmp_path / result.json()["name"]
    assert gzip.decompress(archive.read_bytes()) == _SQL
    assert result.json()["size_bytes"] == archive.stat().st_size
    assert set(tmp_path.iterdir()) == {archive}


@pytest.mark.asyncio
async def test_backup_timeout_kills_reaps_and_cleans_up(backup, monkeypatch, tmp_path):
    admin, transport = backup
    monkeypatch.setattr(admin, "_BACKUP_TIMEOUT", 0.02)
    _, dump, compressor, _ = mock_pipeline(monkeypatch, hold=True)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        result = await client.post("/admin/api/backups")
        assert result.status_code == 504
        assert dump.killed and dump.waited
        assert compressor.killed and compressor.waited
        assert list(tmp_path.iterdir()) == []
        mock_pipeline(monkeypatch)
        assert (await client.post("/admin/api/backups")).status_code == 200


@pytest.mark.asyncio
async def test_failed_compressor_kills_dump_and_removes_partial_output(backup, monkeypatch, tmp_path):
    _, transport = backup
    _, dump, compressor, _ = mock_pipeline(monkeypatch, hold=True, gzip_returncode=1)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        result = await asyncio.wait_for(client.post("/admin/api/backups"), timeout=1)

    assert result.status_code == 500
    assert dump.killed and dump.waited
    assert compressor.waited
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_cancelled_backup_kills_processes_and_removes_partial_output(backup, monkeypatch, tmp_path):
    _, transport = backup
    started, dump, compressor, _ = mock_pipeline(monkeypatch, hold=True)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        pending = asyncio.create_task(client.post("/admin/api/backups"))
        await asyncio.wait_for(started.wait(), timeout=1)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending

    assert dump.killed and dump.waited
    assert compressor.killed and compressor.waited
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_retention_prunes_only_old_admin_backups(backup, monkeypatch, tmp_path):
    _, transport = backup
    monkeypatch.setenv("ADMIN_BACKUP_RETENTION", "2")
    old_admin = tmp_path / "healthvault_admin_20010101_123000_000001.sql.gz"
    newer_admin = tmp_path / "healthvault_admin_20010102_123000_000002.sql.gz"
    nightly = tmp_path / "healthvault_20010101_033000.sql.gz"
    unrelated = tmp_path / "healthvault_admin_notes.sql.gz"
    for path in (old_admin, newer_admin, nightly, unrelated):
        path.write_bytes(b"old archive")

    mock_pipeline(monkeypatch)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        result = await client.post("/admin/api/backups")

    assert result.status_code == 200
    archive = tmp_path / result.json()["name"]
    assert set(tmp_path.iterdir()) == {archive, newer_admin, nightly, unrelated}


@pytest.mark.asyncio
async def test_read_only_storage_fails_before_pg_dump(backup, monkeypatch, tmp_path, caplog):
    admin, transport = backup
    _, _, _, calls = mock_pipeline(monkeypatch)

    def read_only(*args, **kwargs):
        raise OSError(errno.EROFS, "sensitive internal details")

    monkeypatch.setattr(admin.tempfile, "NamedTemporaryFile", read_only)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        result = await client.post("/admin/api/backups")

    assert result.status_code == 503
    assert "недоступно для записи" in result.json()["detail"]
    assert "sensitive internal details" not in result.text
    assert "sensitive internal details" not in caplog.text
    assert calls == []
    assert list(tmp_path.iterdir()) == []
