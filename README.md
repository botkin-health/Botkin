<p align="center"><img src="docs/landing/assets/botkin-icon-128.png" width="88" alt="Botkin"></p>
<h1 align="center">Botkin</h1>
<p align="center">
  Open-source health companion in Telegram: food, labs, wearables and an AI doctor that sees them together.<br>
  <a href="https://botkin.health">Website</a> · <a href="https://t.me/Botkin_md_bot">Try the bot</a> · <a href="README.ru.md">По-русски</a> · <a href="docs/INDEX.md">Docs</a>
</p>
<p align="center">
  <a href="https://github.com/botkin-health/Botkin/actions/workflows/test.yml"><img src="https://github.com/botkin-health/Botkin/actions/workflows/test.yml/badge.svg?branch=main" alt="Tests"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-blue.svg" alt="License: AGPL-3.0"></a>
  <img src="https://img.shields.io/badge/python-3.11+-yellow.svg" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/status-alpha-orange.svg" alt="Status: alpha">
</p>

<p align="center">
  <img src="docs/landing/assets/miniapp-diary.png" width="30%" alt="Food diary">
  <img src="docs/landing/assets/miniapp-state.png" width="30%" alt="Health overview">
  <img src="docs/landing/assets/miniapp-supps.png" width="30%" alt="Supplements">
</p>

Health data usually lives in seven places: a watch app, a scale app, a folder of lab PDFs, a food diary.
Botkin puts it into one Postgres database you control and lets you ask questions about all of it at once.

## What it does

- **Food by photo, voice or text.** You confirm a card with calories and macros before anything is saved.
- **Lab results from PDF or photo.** Units and marker names are normalised, so trends work across laboratories.
- **Wearables and devices.** Garmin, Apple Health (through Health Auto Export or iOS Shortcuts), Android Health Connect, Withings, Zepp, WHOOP and FreeStyle Libre glucose sensors.
- **Supplements, weight, blood pressure.** Logged in chat or in the Telegram mini app.
- **BotkinClaw, the AI agent.** Answers with your own data through 40+ tools, each limited to your account.
- **PDF report for a doctor** and an **MCP connector** for your own Claude.

> [!IMPORTANT]
> Botkin shows and explains your data. It does not diagnose or prescribe. For clinical decisions, see a doctor.

## How it works

```mermaid
flowchart LR
  U([You]) --> TG[Telegram bot<br>and mini app]
  D[Watches, scales,<br>glucose sensors] --> API[FastAPI webhooks<br>and scheduled sync]
  TG --> CORE[Core logic<br>food, labs, calculations]
  API --> DB[(PostgreSQL<br>row-level security)]
  CORE --> DB
  CORE <--> LLM[LLM providers]
  AGENT[BotkinClaw agent] --> TOOLS[Agent tools<br>JWT per user] --> DB
  TG --> AGENT
  AGENT <--> LLM
  MCP[Your own Claude] -->|MCP| TOOLS
```

| Folder | Contents |
|---|---|
| `telegram-bot/` | Bot handlers, FastAPI webhooks, mini app, dashboard |
| `core/` | Food parsing, lab normalisation, health calculations, agent |
| `services/` | Reports and summaries |
| `database/` | SQLAlchemy models, Alembic migrations, row-level security |
| `scripts/` | Device importers, server jobs, evaluation of food recognition |
| `tests/` | 3,000+ unit tests that run in under a minute without API keys |

Worth reading if you want to see how decisions are made here:
[architecture decision records](docs/architecture/decisions/README.md),
[choosing a food model on 111 real cases](docs/architecture/decisions/0009-food-parsing-model-and-prompt.md),
[database roles and row-level security](docs/architecture/decisions/0014-db-runtime-role-and-rls.md).

## Run your own copy

You need Docker, a bot token from [@BotFather](https://t.me/BotFather), and Anthropic and OpenAI API keys.

```bash
git clone https://github.com/botkin-health/Botkin.git
cd Botkin
cp .env.example .env        # fill in the first block
docker compose up -d --build
docker compose logs -f bot
```

This starts Postgres, applies migrations and runs the bot in polling mode, so no domain is needed.
The mini app and device webhooks need a public HTTPS address: see [self-hosting](docs/self-hosting.md).

## Where data goes

Records live in your Postgres. Photos, voice, documents and agent questions are sent to the LLM providers
whose keys you configure. Read [security and privacy](docs/user_guide/ru/security.md) (in Russian) before storing real medical data.

## Status

Alpha. The author's family and a small pilot group use it; the interface is in Russian. The schema may change
between versions, with migrations provided. Plans are in the [roadmap](docs/ROADMAP.md).

## Contributing

Bug reports, device integrations and translations are welcome. Start with [CONTRIBUTING.md](CONTRIBUTING.md).
Report vulnerabilities privately, as described in [SECURITY.md](SECURITY.md).

Built by [Aleksandr Lyskovsky](https://github.com/Lyskovsky) with his sons Oleg and Igor and
[other contributors](https://github.com/botkin-health/Botkin/graphs/contributors).
Named after [Sergey Botkin](https://en.wikipedia.org/wiki/Sergey_Botkin), the physician who treated the patient rather than the disease.

## License

[AGPL-3.0-or-later](LICENSE). If you run a modified version as a network service, you must offer its source code to its users.
For a commercial license, write to lyskovsky@gmail.com.
