#!/usr/bin/env bash
# Ежедневная копия SQLite (сжатая) и профилей (data/users), хранить KEEP_DAYS дней. Запускается таймером под jobbot.
# Восстановить базу: gunzip -c ~/backups-friends/app-ГГГГ-ММ-ДД.db.gz > data/app.db (при остановленной службе).
set -euo pipefail
APP_DIR="${APP_DIR:-/home/jobbot/friends}"
BACKUP_DIR="${BACKUP_DIR:-/home/jobbot/backups-friends}"
KEEP_DAYS="${KEEP_DAYS:-7}"
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
OUT="$BACKUP_DIR/app-$(date +%F).db"
sqlite3 "$APP_DIR/data/app.db" ".backup '$OUT'"
gzip -f "$OUT"
tar -czf "$BACKUP_DIR/users-$(date +%F).tgz" -C "$APP_DIR/data" users 2>/dev/null || true
# старые копии, в том числе несжатые от прежней версии скрипта
find "$BACKUP_DIR" \( -name 'app-*.db' -o -name 'app-*.db.gz' -o -name 'users-*.tgz' \) -mtime +"$KEEP_DAYS" -delete
find "$BACKUP_DIR" -name 'app-*.db' -exec gzip -f {} \;
