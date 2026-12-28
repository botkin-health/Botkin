"""Настройки сохраняются по одному полю: устаревшее окно не возвращает чужие значения.

Главный случай: в одном окне пользователь запретил команде читать диалоги, а
второе, открытое раньше, при смене веса присылало старое согласие «true».
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.crud import get_user_settings, upsert_user_settings
from database.models import Base, User

UID = 111111
JS = Path(__file__).resolve().parent.parent / "telegram-bot" / "webapp" / "settings.js"


@pytest.fixture
def db(monkeypatch):
    import database

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    session.add(User(telegram_id=UID, agent_review_consent=False))
    session.commit()
    monkeypatch.setattr(session, "close", lambda: None)
    monkeypatch.setattr(database, "SessionLocal", lambda: session)
    return session


@pytest.fixture
def client(db):
    from webhook.apple_health import app, get_tg_user

    app.dependency_overrides[get_tg_user] = lambda: {"id": UID}
    yield TestClient(app)
    app.dependency_overrides.pop(get_tg_user)


def _consent(db):
    db.expire_all()
    return db.get(User, UID).agent_review_consent


def test_only_sent_fields_change(client, db):
    upsert_user_settings(
        db,
        user_id=UID,
        show_calorie_budget_bar=False,
        calorie_goal_pct=5,
        bmr_override=1500,
        supplements=[{"name": "X", "slot": "evening"}],
    )
    assert client.post("/api/settings", json={"target_weight_kg": 70}).status_code == 200
    s = get_user_settings(db, UID)
    assert s.target_weight_kg == 70
    assert s.show_calorie_budget_bar is False
    assert s.calorie_goal_pct == 5
    assert s.bmr_override == 1500
    assert s.supplements == [{"name": "X", "slot": "evening"}]
    assert _consent(db) is False


def test_explicit_null_clears_field(client, db):
    upsert_user_settings(db, user_id=UID, target_weight_kg=70)
    assert client.post("/api/settings", json={"target_weight_kg": None}).status_code == 200
    assert get_user_settings(db, UID).target_weight_kg is None


def test_consent_alone_does_not_touch_settings(client, db):
    upsert_user_settings(db, user_id=UID, calorie_goal_pct=5)
    assert client.post("/api/settings", json={"agent_review_consent": True}).status_code == 200
    assert _consent(db) is True
    assert get_user_settings(db, UID).calorie_goal_pct == 5


def test_invalid_time_still_rejected(client, db):
    assert client.post("/api/settings", json={"supplement_reminder_time": "xx"}).status_code == 400


# ── мини-приложение ──────────────────────────────────────────────────────────

HARNESS = """
let settings = {agent_review_consent: true, target_weight_kg: 80};
const API = '/api/settings', tg = {initData: 'x'};
const pill = {classList: {toggle() {}, add() {}, remove() {}}};
const document = {getElementById: () => pill};
const bodies = [], timers = [];
let online = true;
const setTimeout = (fn, ms) => { timers.push([fn, ms]); return timers.length; };
const clearTimeout = (id) => { if (id) timers[id - 1] = null; };
const fetch = async (url, opts) => { bodies.push(JSON.parse(opts.body)); return {ok: online, status: online ? 200 : 500}; };
console.error = () => {};
%s
(async () => { %s; process.stdout.write(JSON.stringify(bodies)); })();
"""


def _run_js(scenario):
    node = shutil.which("node")
    if not node:
        pytest.skip("node не установлен")
    src = JS.read_text(encoding="utf-8")
    code = src[src.index("// ── Autosave infrastructure") : src.index("// Flush any text inputs")]
    out = subprocess.run([node, "-e", HARNESS % (code, scenario)], capture_output=True, text=True, timeout=10)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_js_sends_only_changed_field():
    assert _run_js("await autosave({target_weight_kg: 70})") == [{"target_weight_kg": 70}]


def test_js_does_not_resend_saved_fields():
    bodies = _run_js("await autosave({target_weight_kg: 70}); await autosave({calorie_goal_pct: 0})")
    assert bodies == [{"target_weight_kg": 70}, {"calorie_goal_pct": 0}]


def test_js_keeps_failed_field_until_saved():
    """Новое сохранение отменяет повтор прежнего, поэтому неотправленное едет вместе с ним."""
    bodies = _run_js(
        "online = false; await autosave({agent_review_consent: false});"
        "online = true; await autosave({target_weight_kg: 70}); await autosave({calorie_goal_pct: 0})"
    )
    assert bodies == [
        {"agent_review_consent": False},
        {"agent_review_consent": False, "target_weight_kg": 70},
        {"calorie_goal_pct": 0},
    ]


def test_js_retry_sends_pending_field():
    bodies = _run_js(
        "online = false; await autosave({target_weight_kg: 70});"
        "online = true; await timers.filter(t => t && t[1] === 5000)[0][0]()"
    )
    assert bodies == [{"target_weight_kg": 70}] * 2
