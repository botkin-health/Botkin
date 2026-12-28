#!/bin/bash
# Диагностика своего сервера Botkin по SSH. Секреты не печатает.
#   ./scripts/util/diagnose_server.sh bot.example.com
#   SERVER_HOST=bot.example.com ./scripts/util/diagnose_server.sh
SERVER_HOST="${1:-${SERVER_HOST:-}}"
SERVER_USER="${SERVER_USER:-root}"

if [ -z "$SERVER_HOST" ]; then
    echo "Укажи адрес сервера: $0 <host> или переменная SERVER_HOST" >&2
    exit 1
fi

echo "🔍 Connecting to $SERVER_HOST..."

ssh -o ConnectTimeout=10 "${SERVER_USER}@${SERVER_HOST}" bash -s <<'REMOTE'
    echo '=== 1. DOCKER CONTAINERS ==='
    docker ps -a --format 'table {{.ID}}\t{{.Names}}\t{{.Status}}\t{{.Ports}}' </dev/null

    echo -e '\n=== 2. DOCKER NETWORKS ==='
    docker network ls </dev/null

    echo -e '\n=== 3. BOT LOGS (Last 20 lines) ==='
    docker logs --tail 20 healthvault_bot 2>&1 </dev/null

    echo -e '\n=== 4. POSTGRES LOGS (Last 20 lines) ==='
    docker logs --tail 20 healthvault_postgres 2>&1 </dev/null

    echo -e '\n=== 5. ENV VARS CHECK (Bot) ==='
    # Само значение не выводим: в нём пароль базы.
    docker exec healthvault_bot sh -c \
        'if [ -n "$DATABASE_URL" ]; then echo "DATABASE_URL: задан"; else echo "DATABASE_URL: не задан"; fi' \
        </dev/null || echo 'Bot container not running or exec failed'

    echo -e '\n=== 6. PING CHECK (Bot -> Postgres) ==='
    docker exec healthvault_bot ping -c 1 postgres </dev/null || echo 'Ping failed'
REMOTE
