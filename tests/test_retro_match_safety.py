"""Ретро-матч: опечатка в ID не превращается в прогон по всем, детали питания не печатаются.

Лог GitHub Actions публичного репозитория виден всем.
"""

import subprocess
from pathlib import Path

import pytest
import yaml

import database
import scripts.retro_match_verified_products as rm
from tests.test_retro_match_script import OTHER, USER, _add_log, _add_solvie_product, _seed_user, _solvie_item

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "retro-match-verified-products.yml"


@pytest.fixture
def db(test_db, monkeypatch):
    monkeypatch.setattr(test_db, "close", lambda: None)
    monkeypatch.setattr(rm, "SessionLocal", lambda: test_db)
    monkeypatch.setattr(database, "SessionLocal", lambda: test_db)
    for uid in (USER, OTHER):
        _seed_user(test_db, uid)
        _add_solvie_product(test_db, uid)
        _add_log(test_db, [_solvie_item(1.8)], uid=uid)
    return test_db


def _main(monkeypatch, *args):
    monkeypatch.setattr("sys.argv", ["retro", *args])
    return rm.main()


def _fiber(db):
    db.expire_all()
    return {r.user_id: r.items[0]["fiber"] for r in db.query(rm.NutritionLog)}


@pytest.mark.parametrize("args", [["--apply"], [], ["--user", "55x", "--apply"], ["--user", "", "--apply"]])
def test_requires_valid_user_or_explicit_all(db, monkeypatch, args):
    with pytest.raises(SystemExit) as e:
        _main(monkeypatch, *args)
    assert e.value.code == 2
    assert _fiber(db) == {USER: 1.8, OTHER: 1.8}


def test_user_and_all_are_exclusive(db, monkeypatch):
    with pytest.raises(SystemExit):
        _main(monkeypatch, "--user", str(USER), "--all")


def test_unknown_user_is_error(db, monkeypatch):
    assert _main(monkeypatch, "--user", "999999", "--apply") != 0
    assert _fiber(db) == {USER: 1.8, OTHER: 1.8}


def test_single_user(db, monkeypatch):
    assert _main(monkeypatch, "--user", str(USER), "--apply") == 0
    assert _fiber(db) == {USER: 11.4, OTHER: 1.8}


def test_all_users_with_flag(db, monkeypatch):
    assert _main(monkeypatch, "--all", "--apply") == 0
    assert _fiber(db) == {USER: 11.4, OTHER: 11.4}


def test_output_has_no_food_details_by_default(db, monkeypatch, capsys):
    _main(monkeypatch, "--all")
    out = capsys.readouterr().out
    assert "С исправлениями:   2" in out
    for private in ("Solvie", "батончик", "11.4", "2026-06-01", str(USER), str(OTHER)):
        assert private not in out, private


def test_details_flag(db, monkeypatch, capsys):
    _main(monkeypatch, "--user", str(USER), "--details")
    assert "Solvie Protein Barre" in capsys.readouterr().out


# ── workflow ─────────────────────────────────────────────────────────────────


def _step(name):
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["retro-match"]["steps"]
    return next(s for s in steps if s.get("name") == name)


def _run_workflow(tmp_path, **env):
    ssh = tmp_path / "ssh"
    ssh.write_text('#!/bin/bash\necho "$*" > "$SSH_ARGS"\n')
    ssh.chmod(0o755)
    args = tmp_path / "args"
    base = {"SSH_TARGET": "u@h", "TARGET": "dev", "APPLY": "true", "USER_ID": "", "ALL_USERS": "false"}
    r = subprocess.run(
        ["bash", "-e", "-c", _step("Run retro-match on server")["run"]],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", "SSH_ARGS": str(args), **base, **env},
        capture_output=True,
        text=True,
        timeout=10,
    )
    return r, args.read_text() if args.exists() else None


@pytest.mark.parametrize(
    "env",
    [
        {"USER_ID": "12x"},
        {"USER_ID": "12\n34"},
        {"USER_ID": "12; rm -rf /"},
        {"USER_ID": ""},
        {"USER_ID": "123", "ALL_USERS": "true"},
    ],
)
def test_workflow_rejects_bad_scope(tmp_path, env):
    r, ssh_args = _run_workflow(tmp_path, **env)
    assert r.returncode != 0
    assert ssh_args is None, "до сервера дойти не должно"


def test_workflow_single_user(tmp_path):
    r, ssh_args = _run_workflow(tmp_path, USER_ID="123")
    assert r.returncode == 0, r.stderr
    assert "--apply" in ssh_args and "--user 123" in ssh_args and "--all" not in ssh_args
    assert "123" not in r.stdout


def test_workflow_all_users(tmp_path):
    r, ssh_args = _run_workflow(tmp_path, ALL_USERS="true", APPLY="false")
    assert r.returncode == 0, r.stderr
    assert "--all" in ssh_args and "--apply" not in ssh_args


def test_workflow_masks_user_id_and_hides_details():
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["retro-match"]["steps"]
    assert "::add-mask::" in steps[0]["run"], "ID маскируется до первого вывода окружения"
    assert "env" not in steps[0]
    assert "--details" not in _step("Run retro-match on server")["run"]
