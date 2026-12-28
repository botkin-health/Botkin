# Запустить Botkin у себя

Для запуска нужны Docker, токен бота от [@BotFather](https://t.me/BotFather) и ключи Anthropic и OpenAI.

## 1. Запуск

```bash
git clone https://github.com/botkin-health/Botkin.git
cd Botkin
cp .env.example .env
```

Заполни в `.env` блок «Обязательно» и запусти:

```bash
docker compose up -d --build
docker compose logs -f bot
```

Поднимаются три контейнера: Postgres, разовый запуск миграций и бот. Бот сам опрашивает Telegram, поэтому домен не нужен. Открой своего бота и отправь `/start`.

Проверка сервера: `curl http://localhost:8081/health`. Если порт занят, задай в `.env` другой: `BOTKIN_PORT=8090`.

## 2. Мини-приложение и устройства

Telegram открывает мини-приложения только по HTTPS, а Apple Health и Health Connect присылают данные на публичный адрес. Для них нужны домен с сертификатом и прокси на `127.0.0.1:8081`.

```dotenv
BOTKIN_PUBLIC_URL=https://health.example.com
```

Пример настройки nginx: [nginx-botkin.health.conf](operations/nginx-botkin.health.conf). Замени в нём домен.

Чтобы получать сообщения через webhook вместо опроса, убери `BOTKIN_FORCE_POLLING` из `docker-compose.yml` и задай:

```dotenv
TELEGRAM_WEBHOOK_URL=https://health.example.com/telegram/webhook
TELEGRAM_WEBHOOK_SECRET=<openssl rand -hex 32>
```

> Не включай webhook, пока не задан свой `TELEGRAM_WEBHOOK_URL`.

## 3. Если пользователей несколько

В простом запуске бот подключается к базе как её владелец. Код фильтрует данные по пользователю, но второй рубеж, политики строк Postgres, для владельца не действует. Создай отдельную роль приложения скриптом `scripts/ops/db_roles.sh`. Зачем это нужно: [ADR-0014](architecture/decisions/0014-db-runtime-role-and-rls.md).

## 4. Обновление и копии

```bash
docker compose exec postgres pg_dump -U healthvault healthvault > botkin-backup.sql
git pull
docker compose up -d --build
```

Миграции применяются при каждом запуске. Файлы пользователей лежат в томе `bot_data`, их копируй отдельно. Дамп содержит медицинские данные: храни его зашифрованным.

`docker compose down` останавливает бота и сохраняет данные. `docker compose down -v` удаляет их безвозвратно.

---

[← Документация](INDEX.md) · [Боевой сервер botkin.health](DEPLOYMENT.md)
