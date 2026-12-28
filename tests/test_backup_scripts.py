"""Скрипты бэкапа: сбой не считается успехом и не удаляет старые копии.

docker и rclone подменены заглушками в PATH, пути — временные.
"""

import gzip
import os
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts" / "server"
MARKER = "--\n-- PostgreSQL database dump complete\n--\n"

# Заглушка docker: pg_dump печатает $STUB_DUMP и выходит с $STUB_DUMP_RC;
# psql с дампом на stdin печатает $STUB_RESTORE_ERR и выходит с $STUB_RESTORE_RC.
DOCKER = """#!/bin/bash
echo "docker $*" >> "$STUB_CALLS"
case "$*" in
  *pg_dump*) printf '%s' "$STUB_DUMP"; exit "${STUB_DUMP_RC:-0}" ;;
  "exec -i"*) cat >/dev/null; printf '%s' "${STUB_RESTORE_ERR:-}" >&2; exit "${STUB_RESTORE_RC:-0}" ;;
  *information_schema*) echo "${STUB_TABLES:-30}" ;;
  *"count(*)"*) echo 5 ;;
esac
"""
RCLONE = """#!/bin/bash
echo "rclone $*" >> "$STUB_CALLS"
[ "$1" = copy ] && exit "${STUB_COPY_RC:-0}"
exit 0
"""


@pytest.fixture
def env(tmp_path):
    bin_dir, backups, data = tmp_path / "bin", tmp_path / "backups", tmp_path / "data"
    for d in (bin_dir, backups, data / "uploads", data / "kb"):
        d.mkdir(parents=True)
    for name, body in (("docker", DOCKER), ("rclone", RCLONE)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    (tmp_path / "calls").touch()
    return {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "BOTKIN_BACKUP_DIR": str(backups),
        "BOTKIN_BACKUP_LOG": str(tmp_path / "log"),
        "BOTKIN_DATA_DIR": str(data),
        "STUB_CALLS": str(tmp_path / "calls"),
        "STUB_DUMP": "CREATE TABLE t (id int);\n" + MARKER,
    }


def _run(script, env, **extra):
    rc = subprocess.run(["bash", str(SCRIPTS / script)], env={**env, **extra}, capture_output=True, timeout=30)
    return rc.returncode, Path(env["STUB_CALLS"]).read_text(), Path(env["BOTKIN_BACKUP_LOG"]).read_text()


def _old_backups(env, n=20):
    """Больше, чем хранит локальная ротация (14)."""
    for i in range(n):
        path = Path(env["BOTKIN_BACKUP_DIR"]) / f"healthvault_20260101_{i:06d}.sql.gz"
        path.write_bytes(gzip.compress(MARKER.encode()))
        os.utime(path, (1_700_000_000 + i, 1_700_000_000 + i))


def _dumps(env):
    return sorted(p.name for p in Path(env["BOTKIN_BACKUP_DIR"]).glob("healthvault_*"))


# ── бэкап ────────────────────────────────────────────────────────────────────


def test_backup_ok(env):
    _old_backups(env)
    rc, calls, log = _run("botkin_backup.sh", env)
    assert rc == 0, log
    dumps = _dumps(env)
    assert len(dumps) == 14
    assert not [d for d in dumps if d.endswith(".tmp")]
    newest = Path(env["BOTKIN_BACKUP_DIR"]) / dumps[-1]
    assert MARKER in gzip.decompress(newest.read_bytes()).decode()
    assert "rclone copy" in calls and "rclone delete --min-age 30d" in calls


@pytest.mark.parametrize(
    "broken",
    [
        {"STUB_DUMP_RC": "1"},  # pg_dump упал, хотя вывод выглядит целым
        {"STUB_DUMP_RC": "1", "STUB_DUMP": ""},  # упал сразу: gzip даёт непустой архив из пустоты
        {"STUB_DUMP": "CREATE TABLE t (id int);\n"},  # оборван без маркера конца
    ],
)
def test_failed_dump_keeps_everything(env, broken):
    _old_backups(env)
    before = _dumps(env)
    rc, calls, log = _run("botkin_backup.sh", env, **broken)
    assert rc == 1
    assert _dumps(env) == before
    assert "rclone" not in calls
    assert "ERROR" in log


def test_failed_upload_skips_cloud_rotation(env):
    rc, calls, _ = _run("botkin_backup.sh", env, STUB_COPY_RC="1")
    assert rc == 1
    assert "rclone copy" in calls and "rclone delete" not in calls
    assert len(_dumps(env)) == 1  # локальная копия при этом осталась


def test_failed_files_archive_keeps_db_backup(env):
    rc, calls, _ = _run("botkin_backup.sh", env, BOTKIN_DATA_DIR="/nonexistent")
    assert rc == 1
    assert len(_dumps(env)) == 1
    assert "rclone copy" in calls and "rclone delete" not in calls


# ── проверка восстановления ──────────────────────────────────────────────────


def _restore(env, **extra):
    _old_backups(env, 1)
    rc, calls, log = _run("botkin_restore_test.sh", env, **extra)
    assert calls.rstrip().splitlines()[-1].count("DROP DATABASE") == 1, "тестовая БД должна удаляться всегда"
    return rc, log


def test_restore_ok(env):
    rc, log = _restore(env)
    assert rc == 0
    assert "restore OK" in log


def test_restore_tolerates_missing_roles(env):
    err = 'ERROR:  role "hv_app" does not exist\nERROR:  extension "pgcrypto" is not available\n'
    rc, log = _restore(env, STUB_RESTORE_ERR=err)
    assert rc == 0
    assert "harmless_errors=2" in log


@pytest.mark.parametrize(
    "broken",
    [
        {"STUB_RESTORE_RC": "2"},
        {"STUB_RESTORE_ERR": 'ERROR:  relation "users" does not exist\n'},
        {"STUB_TABLES": "3"},
    ],
)
def test_restore_failure_exits_1(env, broken):
    rc, log = _restore(env, **broken)
    assert rc == 1
    assert "ERROR: restore FAILED" in log


def test_restore_corrupted_archive_exits_1(env):
    path = Path(env["BOTKIN_BACKUP_DIR"]) / "healthvault_20260102_000000.sql.gz"
    path.write_bytes(gzip.compress(os.urandom(5000))[:2000])
    rc, _, log = _run("botkin_restore_test.sh", env)
    assert rc == 1
    assert "restore FAILED" in log
