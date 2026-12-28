"""diagnose_server.sh: адрес только от пользователя, пароль базы не печатается."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "util" / "diagnose_server.sh"
SECRET = "postgresql://u:p4ssw0rd@postgres/db"

# ssh выполняет присланный скрипт локально, docker exec — команду с окружением «контейнера».
SSH = '#!/bin/bash\necho "$*" >> "$STUB_CALLS"\nwhile [ $# -gt 0 ] && [ "$1" != bash ]; do shift; done\nexec "$@"\n'
DOCKER = """#!/bin/bash
[ "$1" = exec ] || exit 0
shift 2
[ "$1" = ping ] && exit 0
DATABASE_URL="$STUB_DB_URL" exec "$@"
"""


@pytest.fixture
def run(tmp_path):
    for name, body in (("ssh", SSH), ("docker", DOCKER)):
        (tmp_path / name).write_text(body)
        (tmp_path / name).chmod(0o755)
    calls = tmp_path / "calls"
    calls.touch()

    def _run(*args, **env):
        base = {k: v for k, v in os.environ.items() if k not in ("SERVER_HOST", "SERVER_USER", "DATABASE_URL")}
        base.update(PATH=f"{tmp_path}:{os.environ['PATH']}", STUB_CALLS=str(calls), STUB_DB_URL=SECRET)
        r = subprocess.run(
            ["bash", str(SCRIPT), *args], env={**base, **env}, capture_output=True, text=True, timeout=20
        )
        return r, calls.read_text()

    return _run


def test_no_address_no_connection(run):
    r, calls = run()
    assert r.returncode != 0
    assert "SERVER_HOST" in r.stderr
    assert calls == ""


def test_address_from_argument_or_env(run):
    assert "root@a.example.org" in run("a.example.org")[1]
    assert "me@b.example.org" in run(SERVER_HOST="b.example.org", SERVER_USER="me")[1]


def test_database_url_is_not_printed(run):
    r, _ = run("a.example.org")
    assert "DATABASE_URL: задан" in r.stdout
    assert "p4ssw0rd" not in r.stdout + r.stderr
    assert "PING CHECK" in r.stdout, "скрипт должен дойти до конца"


def test_missing_database_url(run):
    assert "DATABASE_URL: не задан" in run("a.example.org", STUB_DB_URL="")[0].stdout
