"""Чем заменены внешние сервисы в сквозных тестах: Telegram и ИИ. Больше ничего."""

from __future__ import annotations

import json
from itertools import count
from typing import Any

import httpx
import requests
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    EditMessageReplyMarkup,
    EditMessageText,
    GetFile,
    SendMessage,
)
from aiogram.types import File, Message

# Время сообщения боту не важно, но поле обязательное.
_DATE = 1_790_000_000


class FakeTelegram(BaseSession):
    """Сервер Telegram в памяти: хранит чаты такими, какими их видит пользователь.

    Незнакомый метод роняет тест: значит, бот стал пользоваться чем-то новым и
    подделку нужно дополнить осознанно.
    """

    _SILENT = {"SendChatAction"}

    def __init__(self):
        super().__init__()
        # Номера не повторяются и между тестами: бот помнит обработанные сообщения.
        self._ids = count(1000)
        self.reset()

    def reset(self) -> None:
        self.messages: dict[tuple[int, int], dict] = {}
        self.alerts: list[tuple[str, str]] = []  # (id нажатия, текст всплывашки)
        self.unknown: list[str] = []

    def next_id(self) -> int:
        return next(self._ids)

    def put(self, chat_id: int, *, from_bot: bool, **fields: Any) -> dict:
        message = {
            "message_id": self.next_id(),
            "date": _DATE,
            "chat": {"id": chat_id, "type": "private"},
            "from": {"id": 1 if from_bot else chat_id, "is_bot": from_bot, "first_name": "Тест"},
            **fields,
        }
        self.messages[(chat_id, message["message_id"])] = message
        return message

    def bot_messages(self, chat_id: int) -> list[dict]:
        return [m for (chat, _), m in self.messages.items() if chat == chat_id and m["from"]["is_bot"]]

    async def make_request(self, bot, method, timeout=None):
        def as_message(raw: dict) -> Message:
            return Message.model_validate(raw, context={"bot": bot})

        def existing() -> dict:
            found = self.messages.get((int(method.chat_id), method.message_id))
            if found is None:
                raise TelegramBadRequest(method=method, message="Bad Request: message not found")
            return found

        markup = getattr(method, "reply_markup", None)
        keyboard = markup.model_dump(exclude_none=True) if hasattr(markup, "inline_keyboard") else None

        if isinstance(method, SendMessage):
            fields = {"reply_markup": keyboard} if keyboard else {}
            return as_message(self.put(int(method.chat_id), from_bot=True, text=method.text, **fields))
        if isinstance(method, (EditMessageText, EditMessageReplyMarkup)):
            message = existing()
            text = method.text if isinstance(method, EditMessageText) else message.get("text")
            if (text, keyboard) == (message.get("text"), message.get("reply_markup")):
                raise TelegramBadRequest(method=method, message="Bad Request: message is not modified")
            message["text"] = text
            message.pop("reply_markup", None)
            if keyboard:
                message["reply_markup"] = keyboard
            return as_message(message)
        if isinstance(method, DeleteMessage):
            existing()
            del self.messages[(int(method.chat_id), method.message_id)]
            return True
        if isinstance(method, AnswerCallbackQuery):
            self.alerts.append((method.callback_query_id, method.text or ""))
            return True
        if isinstance(method, GetFile):
            return File(file_id=method.file_id, file_unique_id=method.file_id, file_path=f"photos/{method.file_id}")

        name = type(method).__name__
        if name not in self._SILENT:
            self.unknown.append(name)
            raise NotImplementedError(f"FakeTelegram не умеет {name}")
        return True

    async def stream_content(self, url, headers=None, timeout=30, chunk_size=65536, raise_for_status=True):
        yield b"\xff\xd8\xff\xe0 fake jpeg \xff\xd9"

    async def close(self):
        pass


class FakeAI:
    """Ответы модели по фрагменту текста пользователя.

    Подменяется HTTP, а не функции бота: настоящими остаются сборка запроса, разбор
    ответа, проверка схемы и вся арифметика после ИИ. Запрос, для которого ответа
    нет, — и любой другой выход в интернет — роняет тест.
    """

    def __init__(self):
        self._answers: list[tuple[str, dict]] = []
        self.asked: list[str] = []
        self.unexpected: list[str] = []

    def answers(self, fragment: str, answer: dict) -> None:
        self._answers.append((fragment, answer))

    def _reply(self, url: str, raw_body: bytes) -> dict:
        body = json.loads(raw_body or b"{}")
        if "api.anthropic.com" in url:
            said = " ".join(b.get("text", "") for b in body["messages"][-1]["content"] if isinstance(b, dict))
            for fragment, answer in self._answers:
                if fragment in said:
                    self.asked.append(fragment)
                    content = [{"type": "text", "text": json.dumps(answer, ensure_ascii=False)}]
                    return {"content": content, "usage": {"input_tokens": 1, "output_tokens": 1}}
            self.unexpected.append(f"{url}: {said[-200:]}")
        # Каждое фото сначала проверяют «не экран ли это весов» — отвечаем, что нет.
        elif "generativelanguage.googleapis.com" in url and "is_body_metrics" in json.dumps(body):
            text = '{"is_body_metrics": false}'
            return {"candidates": [{"content": {"parts": [{"text": text}]}}]}
        elif "api.openai.com" in url and "is_body_metrics" in json.dumps(body):
            message = {"role": "assistant", "content": '{"is_body_metrics": false}'}
            return {
                "id": "x",
                "object": "chat.completion",
                "created": 0,
                "model": "fake",
                "choices": [{"index": 0, "finish_reason": "stop", "message": message}],
            }
        else:
            self.unexpected.append(url)
        raise ConnectionError(f"Сквозной тест: неожиданный запрос наружу {url}")

    def install(self, monkeypatch) -> None:
        def via_requests(_adapter, request, **_kwargs):
            body = request.body or b""
            answer = self._reply(request.url, body.encode() if isinstance(body, str) else body)
            response = requests.Response()
            response.status_code = 200
            response._content = json.dumps(answer).encode()
            response.request, response.url = request, request.url
            return response

        def via_httpx(_transport, request):
            return httpx.Response(200, json=self._reply(str(request.url), request.read()), request=request)

        async def via_async_httpx(_transport, request):
            return httpx.Response(200, json=self._reply(str(request.url), await request.aread()), request=request)

        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", via_requests)
        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", via_httpx)
        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", via_async_httpx)
