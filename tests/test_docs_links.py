"""Относительные ссылки в документации ведут на файлы, которые есть в git."""

import re
import subprocess
from pathlib import Path
from urllib.parse import unquote

import pytest

ROOT = Path(__file__).resolve().parents[1]
_LINK = re.compile(r'\]\(([^)\s]+)\)|(?:href|src)="([^"]+)"')
_EXTERNAL = re.compile(r"[a-z][a-z0-9+.-]*:|//|/|\{|\$", re.I)


def test_relative_links_resolve():
    listed = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True)
    if listed.returncode:
        pytest.skip("нет git")
    tracked = {f for f in listed.stdout.splitlines() if (ROOT / f).exists()}
    folders = {str(p) for f in tracked for p in Path(f).parents}
    broken = []
    for name in sorted(f for f in tracked if f.endswith((".md", ".html"))):
        text = re.sub(r"```.*?```", "", (ROOT / name).read_text(encoding="utf-8"), flags=re.S)
        for md, html in _LINK.findall(text):
            target = unquote(re.split(r"[#?]", md or html)[0])
            if not target or _EXTERNAL.match(target):
                continue
            path = (ROOT / name).parent.joinpath(target).resolve()
            rel = str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else target
            if rel not in tracked and rel not in folders:
                broken.append(f"{name} → {target}")
    assert not broken, "Битые ссылки:\n" + "\n".join(broken)
