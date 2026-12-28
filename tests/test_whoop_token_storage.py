"""Токены WHOOP лежат на постоянном томе (/app/data), а не в слое контейнера."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from webhook import whoop_oauth

OLD = {"whoop:1": {"access_token": "old", "expires_at": 0}}


@pytest.fixture
def paths(tmp_path, monkeypatch):
    data, legacy = tmp_path / "data", tmp_path / "legacy" / "whoop_tokens.json"
    monkeypatch.setattr(whoop_oauth, "get_settings", lambda: SimpleNamespace(data_dir=data))
    monkeypatch.setattr(whoop_oauth, "_LEGACY_TOKENS_PATH", legacy)
    return data / "cache" / "whoop_tokens.json", legacy


def test_real_path_is_project_data_dir():
    root = Path(__file__).resolve().parent.parent
    assert whoop_oauth._tokens_path() == root / "data" / "cache" / "whoop_tokens.json"


def test_saves_to_data_dir(paths):
    new, legacy = paths
    whoop_oauth._store_user_tokens("7", {"access_token": "a"})
    assert "whoop:7" in json.loads(new.read_text())
    assert not legacy.exists()


def test_reads_legacy_file_and_carries_it_over(paths):
    new, legacy = paths
    legacy.parent.mkdir(parents=True)
    legacy.write_text(json.dumps(OLD))
    assert whoop_oauth.load_tokens() == OLD
    whoop_oauth._store_user_tokens("7", {"access_token": "a"})
    assert set(json.loads(new.read_text())) == {"whoop:1", "whoop:7"}


def test_new_file_wins_over_legacy(paths):
    new, legacy = paths
    for path, token in ((legacy, "old"), (new, "new")):
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"whoop:1": {"access_token": token}}))
    assert whoop_oauth.load_tokens()["whoop:1"]["access_token"] == "new"
