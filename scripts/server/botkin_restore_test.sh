#!/bin/bash
# ─────────────────────────────────────────────────────────────────────────────
# Botkin / HealthVault — ежемесячный drill восстановления.
#
# Деплоится на прод как /usr/local/bin/healthvault_restore_test.sh
# Cron: 0 4 1 * *  /usr/local/bin/healthvault_restore_test.sh
#
# Берёт свежий локальный дамп, разворачивает в одноразовую БД ВНУТРИ того же
# postgres-контейнера, проверяет что таблицы/строки на месте, затем удаляет
# тестовую БД. Непроверенный бэкап = лотерея — этот скрипт убирает лотерею.
# Результат пишется в тот же лог, что и бэкап. Сбой → выход 1.
# ─────────────────────────────────────────────────────────────────────────────
set -uo pipefail

LOCAL_DIR=${BOTKIN_BACKUP_DIR:-/opt/backups}
LOG=${BOTKIN_BACKUP_LOG:-/var/log/healthvault_backup.log}
PG=healthvault_postgres
log() { echo "$(date -Iseconds) [restore-test] $*" >> "$LOG"; }

NEWEST=$(ls -t "$LOCAL_DIR"/healthvault_*.sql.gz 2>/dev/null | head -1)
if [ -z "$NEWEST" ]; then
    log "ERROR: бэкапы не найдены в $LOCAL_DIR"
    exit 1
fi

TESTDB="restore_test_$(date +%s)"
ERRORS=$(mktemp)

# Тестовую БД удаляем всегда, чем бы проверка ни кончилась.
cleanup() {
    docker exec "$PG" psql -U healthvault -c "DROP DATABASE IF EXISTS $TESTDB;" >/dev/null 2>>"$LOG" \
        || log "ERROR: тестовая БД $TESTDB не удалена"
    rm -f "$ERRORS"
}
trap cleanup EXIT

fail() {
    log "ERROR: restore FAILED from $(basename "$NEWEST"): $*"
    exit 1
}

docker exec "$PG" psql -v ON_ERROR_STOP=1 -U healthvault -c "CREATE DATABASE $TESTDB;" >/dev/null 2>>"$LOG" \
    || fail "не создана тестовая БД"

# Загрузка дампа. ON_ERROR_STOP здесь не ставим намеренно: на другом кластере нет
# наших ролей и расширений, и проверка обрывалась бы на безобидном GRANT. Вместо
# этого разбираем все ошибки SQL: безобидные считаем, на остальных падаем.
gzip -dc "$NEWEST" 2>>"$LOG" | docker exec -i "$PG" psql -U healthvault -d "$TESTDB" >/dev/null 2>"$ERRORS" \
    || fail "загрузка дампа оборвалась: $(tail -n 1 "$ERRORS")"

HARMLESS='role "[^"]*" does not exist|extension "[^"]*" (already exists|is not available|does not exist)|schema "public" already exists|must be owner of extension'
TOTAL=$(grep -c 'ERROR:' "$ERRORS")
REAL=$(grep 'ERROR:' "$ERRORS" | grep -Evc "$HARMLESS")
[ "$REAL" -eq 0 ] || fail "ошибок SQL $REAL (всего $TOTAL), первая: $(grep 'ERROR:' "$ERRORS" | grep -Ev "$HARMLESS" | head -n 1)"

q() { docker exec "$PG" psql -U healthvault -d "$TESTDB" -tAc "$1" 2>>"$LOG" | tr -d '[:space:]'; }
TBLS=$(q "SELECT count(*) FROM information_schema.tables WHERE table_schema='public';")
USERS=$(q "SELECT count(*) FROM users;")
NUTR=$(q "SELECT count(*) FROM nutrition_log;")

if [ "${TBLS:-0}" -ge 10 ] && [ "${USERS:-0}" -ge 1 ]; then
    log "restore OK from $(basename "$NEWEST"): tables=$TBLS users=$USERS nutrition=$NUTR harmless_errors=$TOTAL"
else
    fail "tables=$TBLS users=$USERS nutrition=$NUTR"
fi
