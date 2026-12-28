#!/bin/bash
# ─────────────────────────────────────────────────────────────────────────────
# Botkin / HealthVault — резервное копирование БД (local + offsite + GFS).
#
# Деплоится на прод-сервер как /usr/local/bin/healthvault_backup.sh
# Cron: 30 3 * * *  /usr/local/bin/healthvault_backup.sh
#
# Делает:
#   1) pg_dump | gzip → /opt/backups/healthvault_<TS>.sql.gz
#   1b) файлы пользователей (data/uploads — сканы из /doc и сохранённые
#       документы профиля; data/kb — их список documents[]) → botkin_files_<TS>.tar.gz
#   2) локальная ротация — 14 последних
#   3) offsite-копия на Google Drive (rclone remote gdrive:) — daily
#   4) GFS: по воскресеньям → weekly, 1-го числа → monthly
#   5) облачная ротация: daily 30д, weekly 56д, monthly 365д
#
# Дамп сначала пишется во временный файл и проверяется (код pg_dump, gzip -t,
# маркер конца дампа). Не прошёл — выход 1, старые копии не трогаем нигде.
# Не удалась выгрузка или архив файлов — облако не ротируем, в конце выход 1.
#
# Правило 3-2-1: 3 копии (БД + локальный .gz + облако), 2 носителя, 1 offsite.
# ─────────────────────────────────────────────────────────────────────────────
set -uo pipefail

TS=$(date +%Y%m%d_%H%M%S)
DOW=$(date +%u)   # 1..7 (7 = воскресенье)
DOM=$(date +%d)   # 01..31

# Пути переопределяются переменными окружения — для тестов и своей установки.
LOCAL_DIR=${BOTKIN_BACKUP_DIR:-/opt/backups}
# Offsite — в ЛИЧНЫЙ «Мой диск» Александра, папка FamilyHealth/_backups_db
# (там же ручные снимки + README, синкается на мак).
# ВАЖНО: remote gdrive: по умолчанию скоупнут на КОРПОРАТИВНЫЙ корень iFarm
# (root_folder_id=1Uetbu…). Чтобы попасть в личный My Drive, переопределяем
# root на "root" (алиас My Drive в Drive API). Без этой строки бэкапы уезжают
# в чужой корпоративный FamilyHealth — прецедент 06.06.2026.
export RCLONE_DRIVE_ROOT_FOLDER_ID=root
# GFS идёт в подпапки daily/weekly/monthly; ротация бьёт только по ним,
# ручные дампы в корне _backups_db не трогаются.
RCLONE_REMOTE="gdrive:FamilyHealth/_backups_db"
LOG=${BOTKIN_BACKUP_LOG:-/var/log/healthvault_backup.log}
KEEP_LOCAL=14

BACKUP="$LOCAL_DIR/healthvault_${TS}.sql.gz"
FILES_BACKUP="$LOCAL_DIR/botkin_files_${TS}.tar.gz"
DATA_DIR=${BOTKIN_DATA_DIR:-/opt/botkin/data}
FAILED=0

log() { echo "$(date -Iseconds) $*" >> "$LOG"; }

mkdir -p "$LOCAL_DIR"

# 1) dump ─────────────────────────────────────────────────────────────────────
# Имя с .tmp не попадает ни под маску ротации, ни в «последний бэкап».
TMP_BACKUP="$BACKUP.tmp"
trap 'rm -f "$TMP_BACKUP"' EXIT

abort() {
    log "ERROR: $* — прерываю, старые бэкапы не трогаю"
    exit 1
}

# pipefail: код конвейера ненулевой, если упал pg_dump, а не только gzip.
docker exec healthvault_postgres pg_dump -U healthvault healthvault 2>>"$LOG" | gzip > "$TMP_BACKUP" \
    || abort "pg_dump или gzip завершился с ошибкой"
gzip -t "$TMP_BACKUP" 2>>"$LOG" || abort "архив дампа повреждён"
# pg_dump пишет эту строку последней: без неё дамп оборван.
gzip -dc "$TMP_BACKUP" | tail -n 20 | grep "PostgreSQL database dump complete" >/dev/null \
    || abort "в дампе нет маркера конца, он неполный"
mv "$TMP_BACKUP" "$BACKUP" || abort "не удалось сохранить $BACKUP"
SIZE=$(ls -lh "$BACKUP" | awk '{print $5}')
log "backup created: $(basename "$BACKUP") ($SIZE)"

# 1b) файлы пользователей ───────────────────────────────────────────────────────
# До 23.09.2026 в бэкап попадала только БД: сканы из /doc и kb_<id>.json с их
# списком жили на диске сервера без копии. Сбой архива файлов НЕ отменяет
# бэкап БД — пишем ошибку в лог и идём дальше.
if tar -czf "$FILES_BACKUP" -C "$DATA_DIR" uploads kb 2>>"$LOG" && [ -s "$FILES_BACKUP" ]; then
    log "files backup created: $(basename "$FILES_BACKUP") ($(ls -lh "$FILES_BACKUP" | awk '{print $5}'))"
else
    log "ERROR: архив файлов не создан ($FILES_BACKUP)"
    rm -f "$FILES_BACKUP"
    FAILED=1
fi

# 2) локальная ротация — KEEP_LOCAL последних ───────────────────────────────────
ls -t "$LOCAL_DIR"/healthvault_*.sql.gz 2>/dev/null | tail -n +$((KEEP_LOCAL + 1)) | xargs -r rm -f
ls -t "$LOCAL_DIR"/botkin_files_*.tar.gz 2>/dev/null | tail -n +$((KEEP_LOCAL + 1)) | xargs -r rm -f

# 3) offsite — daily ───────────────────────────────────────────────────────────
offsite() {  # offsite <файл> <daily|weekly|monthly>
    if rclone copy "$1" "$RCLONE_REMOTE/$2/" 2>>"$LOG"; then
        log "offsite $2 OK → $RCLONE_REMOTE/$2/$(basename "$1")"
    else
        log "ERROR: offsite $2 upload FAILED (rclone): $(basename "$1")"
        FAILED=1
    fi
}

# 4) GFS: weekly (воскресенье) / monthly (1-е число) ────────────────────────────
TIERS="daily"
[ "$DOW" = "7" ] && TIERS="$TIERS weekly"
[ "$DOM" = "01" ] && TIERS="$TIERS monthly"
for tier in $TIERS; do
    offsite "$BACKUP" "$tier"
    [ -s "$FILES_BACKUP" ] && offsite "$FILES_BACKUP" "$tier"
done

# 5) облачная ротация по возрасту ───────────────────────────────────────────────
# Только после полностью удачного прогона: иначе при долгом сбое выгрузки
# ротация по возрасту удалила бы последние живые копии.
if [ "$FAILED" -ne 0 ]; then
    log "ERROR: прогон с ошибками, облачная ротация пропущена"
    exit 1
fi
rclone delete --min-age 30d  "$RCLONE_REMOTE/daily/"   2>>"$LOG"
rclone delete --min-age 56d  "$RCLONE_REMOTE/weekly/"  2>>"$LOG"
rclone delete --min-age 365d "$RCLONE_REMOTE/monthly/" 2>>"$LOG"

log "done"
