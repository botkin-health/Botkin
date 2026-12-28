# Разработка Botkin с Claude Code

Эта страница нужна, если ты пишешь код с Claude Code. Обычный путь разработчика: [CONTRIBUTING.md](../CONTRIBUTING.md).

---

## 1. Claude Code — агентский тулинг

### 1.1. Клонировать и встать на рабочую ветку

```bash
git clone git@github.com:botkin-health/Botkin.git
cd Botkin
git checkout dev
```

### 1.2. Открыть в Claude Code и доверить папку

Открой репозиторий в Claude Code и подтверди **Trust this folder**. Claude Code прочитает
закоммиченный `.claude/settings.json` и предложит установить объявленные плагины — согласись.

Если плагины не подтянулись автоматически — поставь руками:

```bash
claude plugin marketplace add clamp-sh/analytics-skills

claude plugin install posthog@claude-plugins-official
claude plugin install chrome-devtools-mcp@claude-plugins-official
claude plugin install analytics-skills@clamp-sh

claude plugin list   # проверка: все 3 enabled
```

> Плагины ставятся на **user-scope** (`~/.claude`), не в репозиторий. Это нормально:
> `.claude/settings.json` лишь декларирует, *что* включить, чтобы конфиг был
> воспроизводимым из git. Сам код плагинов в репу не коммитится.

### 1.3. Что уже приедет с git и заработает без действий

- проектные скиллы `.claude/skills/**` (prepare-task, complete-task, to-issues, handoff, …);
- конфиг engineering-скиллов: `docs/agents/*` + блок `## Agent skills` в `CLAUDE.md`;
- `CLAUDE.md`, ADR в `docs/architecture/decisions/`.

### 1.4. Внешние инструменты, от которых зависят скиллы

| Инструмент | Зачем | Установка |
|---|---|---|
| **`gh` CLI** + `gh auth login` | скиллы `to-issues`/`to-prd`/`prepare-task` пишут в GitHub Issues (`botkin-health/Botkin`) | `brew install gh` |
| **Google Chrome** | `chrome-devtools-mcp` (браузерная отладка, скриншоты) | — |
| **Node.js** | часть плагинов/MCP запускается через npx | `brew install node` |

---

## 2. Бот и тесты

- Тесты и линтер: [CONTRIBUTING.md](../CONTRIBUTING.md). Ключи и база не нужны.
- Запуск бота: [self-hosting.md](self-hosting.md) с отдельным тестовым токеном.
- Выкладка на botkin.health: [DEPLOYMENT.md](DEPLOYMENT.md), только через GitHub Actions.

---

## Куда дальше

- [docs/INDEX.md](INDEX.md) — карта документации
- [CLAUDE.md](../CLAUDE.md) — архитектура, источники данных, команды
- [docs/ROADMAP.md](ROADMAP.md) — NOW / NEXT / LATER / DONE

---

[← Документация Botkin — Index](INDEX.md)
