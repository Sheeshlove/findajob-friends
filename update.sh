#!/usr/bin/env bash
# Обновление бота прямо на сервере (запускать под jobbot): свежий код с GitHub → зависимости → миграции → перезапуск.
# Если служба не поднялась — откат на прошлую версию.
set -euo pipefail
cd "$(dirname "$0")"
PREV="$(git rev-parse HEAD)"

restart() {
  .venv/bin/pip install -q --no-cache-dir -r requirements.txt
  # Chromium для карьерных страниц, которые без JavaScript пустые (не для hh). Скачивается один раз в
  # ~/.cache/ms-playwright; не вышло — бот работает без него, такие страницы просто остаются пустыми.
  .venv/bin/python -m playwright install --only-shell chromium >/dev/null 2>&1 \
    || .venv/bin/python -m playwright install chromium >/dev/null 2>&1 \
    || echo "⚠ Chromium не скачался — JS-страницы пока без браузера" >&2
  .venv/bin/python -m app migrate
  # Кэш pip копится с каждым обновлением; базу и временные папки чистит сам бот раз в сутки (app/cleanup.py)
  .venv/bin/pip cache purge >/dev/null 2>&1 || true
  sudo -n /usr/bin/systemctl restart job-friends
  sleep 5
  sudo -n /usr/bin/systemctl is-active --quiet job-friends
}

git pull -q --ff-only
NEW="$(git rev-parse --short HEAD)"
if restart; then
  echo "Готово: бот работает, версия $NEW"
else
  echo "!!! Бот не поднялся на $NEW — возвращаю ${PREV:0:7}" >&2
  journalctl -u job-friends -n 30 --no-pager || true
  git checkout -q "$PREV"
  restart && echo "Откат выполнен, работает ${PREV:0:7}. Напиши Claude, что случилось." >&2
  exit 1
fi
