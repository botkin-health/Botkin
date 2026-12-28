# Botkin

Открытый помощник по здоровью в Telegram: еда, анализы, часы и ИИ-врач, который видит всё это вместе.

[Сайт](https://botkin.health) · [Открыть бота](https://t.me/Botkin_md_bot) · [English](README.md) · [Документация](docs/INDEX.md)

<p>
  <img src="docs/landing/assets/miniapp-diary.png" width="30%" alt="Дневник еды">
  <img src="docs/landing/assets/miniapp-state.png" width="30%" alt="Состояние">
  <img src="docs/landing/assets/miniapp-supps.png" width="30%" alt="Добавки">
</p>

## Что умеет

- **Еда по фото, голосу или тексту.** Перед сохранением показывает карточку с калориями и БЖУ.
- **Анализы из PDF или фото.** Единицы и названия приводятся к одному виду, поэтому динамика видна и между разными лабораториями.
- **Устройства.** Garmin, Apple Health (через Health Auto Export или «Команды»), Android Health Connect, Withings, Zepp, WHOOP, сенсоры глюкозы FreeStyle Libre.
- **Добавки, вес, давление.** В чате или в мини-приложении.
- **BotkinClaw, ИИ-агент.** Отвечает по твоим данным и видит только их.
- **PDF-отчёт для врача** и подключение к своему Claude через MCP.

> Botkin показывает и объясняет твои данные. Он не ставит диагнозы и не назначает лечение. Для этого есть врач.

## Запустить у себя

Нужны Docker, токен бота от [@BotFather](https://t.me/BotFather) и ключи Anthropic и OpenAI.

```bash
git clone https://github.com/botkin-health/Botkin.git
cd Botkin
cp .env.example .env        # заполни первый блок
docker compose up -d --build
docker compose logs -f bot
```

Домен для этого не нужен. Мини-приложению и приёму данных с устройств нужен публичный HTTPS-адрес: [как настроить](docs/self-hosting.md).

## Дальше

- [Руководство пользователя](docs/user_guide/ru/README.md)
- [Безопасность и приватность](docs/user_guide/ru/security.md)
- [Как участвовать](CONTRIBUTING.md) · [План развития](docs/ROADMAP.md)
- [Почему приняты такие решения](docs/architecture/decisions/README.md)

Проект в стадии альфа: им пользуются семья автора и небольшая пилотная группа. Делают Александр Лысковский с сыновьями Олегом и Игорем и [другие участники](https://github.com/botkin-health/Botkin/graphs/contributors).

Лицензия [AGPL-3.0-or-later](LICENSE). Коммерческая лицензия: lyskovsky@gmail.com, [@lyskovsky](https://t.me/lyskovsky).
