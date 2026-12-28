"""Гайды, сайт и справка не ссылаются на команды, которых в боте нет, и на устаревшее число вопросов."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEXTS = [
    *sorted((ROOT / "docs/user_guide/ru").glob("*.md")),
    *sorted((ROOT / "docs/landing").glob("*.html")),
    ROOT / "telegram-bot/webapp/index.html",
]
COMMAND = re.compile(r"(?:<code>|<td>|`|\s)/([a-z][a-z_]+)(?=[`<\s,.)])")
CODE = re.compile(r"<(style|script).*?</\1>|<!--.*?-->", re.S)
# Адреса сервера, а не команды.
NOT_COMMANDS = {"admin", "apple_health", "opt"}


def _registered() -> set[str]:
    source = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "telegram-bot").rglob("*.py"))
    found = set()
    for call in re.findall(r"Command\(([^)]*)\)", source):
        found |= set(re.findall(r"[\"']([a-z_]+)[\"']", call))
    return found | {"start", "setup"}


def test_guides_mention_only_real_commands():
    known = _registered() | NOT_COMMANDS
    unknown = {
        f"{path.name}: /{name}"
        for path in TEXTS
        for name in COMMAND.findall(CODE.sub("", path.read_text(encoding="utf-8")))
        if name not in known
    }
    assert not unknown, f"В текстах есть команды, которых нет в боте: {sorted(unknown)}"


def test_labs_are_sent_without_a_command():
    """/doc остаётся запасным входом: в меню, справке и мини-аппе его не советуем."""
    for path in ("telegram-bot/webapp/index.html", "docs/landing/user_guide.html", "docs/landing/index.html"):
        assert "/doc" not in re.sub(r"/docs?/", "", (ROOT / path).read_text(encoding="utf-8")), path
    assert 'command="doc"' not in (ROOT / "telegram-bot/bot.py").read_text(encoding="utf-8")


def test_number_of_questions_is_current():
    for path in TEXTS:
        assert not re.search(r"10 (вопросов|шагов)", path.read_text(encoding="utf-8")), path.name
