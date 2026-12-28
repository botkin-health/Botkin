"""Сбой отправки не должен обрывать анкету: вопрос отправляется повторно."""

import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "telegram-bot"))

import handlers.onboarding as ob

OK = httpx.Response(200, json={"ok": True})


@pytest.fixture
def telegram(monkeypatch):
    """telegram(ответ, ...) — что вернёт каждая попытка; список уходящих запросов."""
    requests = []

    def setup(*replies):
        queue = list(replies)

        def reply(request):
            requests.append(request)
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        real = httpx.AsyncClient
        monkeypatch.setattr(ob.httpx, "AsyncClient", lambda: real(transport=httpx.MockTransport(reply)))
        return requests

    monkeypatch.setattr(ob, "resolve_bot_token", lambda: "test-token")
    monkeypatch.setattr(ob, "SEND_RETRY_DELAY", 0)
    return setup


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [httpx.ReadError(""), httpx.ConnectTimeout(""), httpx.Response(502)])
async def test_temporary_failure_is_retried(telegram, failure, caplog):
    requests = telegram(failure, OK)
    await ob.send_message(1, "вопрос")
    assert len(requests) == 2
    assert (type(failure).__name__ if isinstance(failure, Exception) else "502") in caplog.text


@pytest.mark.asyncio
async def test_success_is_sent_once(telegram):
    requests = telegram(OK)
    await ob.send_message(1, "вопрос")
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_rejected_message_is_logged_and_not_repeated(telegram, caplog):
    requests = telegram(httpx.Response(403, text="bot was blocked by the user"))
    await ob.send_message(1, "вопрос")
    assert len(requests) == 1 and "blocked" in caplog.text


@pytest.mark.asyncio
async def test_gives_up_without_raising(telegram):
    requests = telegram(*[httpx.ReadError("")] * ob.SEND_ATTEMPTS)
    await ob.send_message(1, "вопрос")
    assert len(requests) == ob.SEND_ATTEMPTS
