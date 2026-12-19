#!/usr/bin/env bash
# Ежедневная копия SQLite и профилей (data/users), хранить 14 дней. Запускается таймером под jobbot.
set -euo pipefail
APP_DIR="${APP_DIR:-/home/jobbot/friends}"
BACKUP_DIR="${BACKUP_DIR:-/home/jobbot/backups-friends}"
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
sqlite3 "$APP_DIR/data/app.db" ".backup '$BACKUP_DIR/app-$(date +%F).db'"
tar -czf "$BACKUP_DIR/users-$(date +%F).tgz" -C "$APP_DIR/data" users 2>/dev/null || true
find "$BACKUP_DIR" \( -name 'app-*.db' -o -name 'users-*.tgz' \) -mtime +14 -delete
