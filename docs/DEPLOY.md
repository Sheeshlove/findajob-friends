# Выкладка на сервер (рядом с личным ботом)

Бот для друзей живёт на том же сервере Timeweb, под тем же пользователем `jobbot`, но в отдельной папке
`/home/jobbot/friends`, с отдельной службой `job-friends`, своей БД и **своим ботом в Telegram**.
Личный бот (`job-assistant`) это не трогает.

Каждую команду с `sudo` Claude сначала показывает Егору.

## 1. Новый бот в Telegram

@BotFather → `/newbot` → имя (например, «Поиск работы для друзей») → токен. Токен — только в `.env` на сервере.

## 2. Код

```sh
# под jobbot
cd ~ && git clone git@github.com:Sheeshlove/findajob-friends.git friends && cd friends
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m playwright install --only-shell chromium   # для страниц со скриптами (getmatch, vc.ru); можно позже
cp config.example.yaml config.yaml
cp .env.example .env && chmod 600 .env && nano .env
```

В `.env`: `TELEGRAM_BOT_TOKEN` (новый бот), `OWNER_CHAT_ID` (твой chat_id, тот же, что у личного бота),
`GIGACHAT_CREDENTIALS` (можно тот же ключ — лимиты GigaChat тогда общие с личным ботом), по желанию `SUPERJOB_API_KEY`.

Сертификат Минцифры уже лежит в `~/certs/` от личного бота — пропиши в `config.yaml` (`llm.gigachat.ca_bundle_file`) тот же путь, что в `~/app/config.yaml`.

## 3. Проверка

```sh
.venv/bin/python -m app check      # токен, GigaChat, каталог
.venv/bin/python -m app channels   # какие каналы каталога читаются (без ИИ, ~170 каналов × 4 с ≈ 12 мин)
.venv/bin/python -m app pages      # какие доски открываются
```

Каналы с «✗» бот и так пропускает на неделю, но лучше показать список Claude — уберём их из каталога.

## 4. Служба (нужен sudo — показать Егору)

```sh
sudo cp deploy/job-friends.service /etc/systemd/system/
sudo install -m 440 deploy/sudoers-jobbot-friends /etc/sudoers.d/jobbot-friends && sudo visudo -c
sudo cp deploy/job-friends-backup.service deploy/job-friends-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now job-friends job-friends-backup.timer
```

Логи: `journalctl -u job-friends -n 100`. Обновление: `./update.sh` под jobbot (git pull → зависимости → миграции → перезапуск, откат при сбое).

## 5. Первый запуск

1. Сам напиши новому боту `/start` — тебя он пускает без одобрения. Пройди анкету (можно быстро, для проверки) — увидишь, что увидят друзья.
2. Кинь ссылку на бота друзьям. На каждую заявку тебе придёт «✅ Пустить / ⛔ Отказать».
3. Поиск идёт каждый день в 09:00 МСК. Запустить сейчас — `/run` (это долго: паузы 10 с к hh и 4 с к сайтам).
4. Твои команды в боте: `/users` — кто где в анкете, `/run` — сбор сейчас, `/sources` — что не читается.

## Место на диске (автоочистка)

Бот сам чистит своё раз в сутки в 04:00 (до копии базы в 04:30) — `app/cleanup.py`, настройки в разделе
`cleanup:` в `config.yaml` (по умолчанию включено, можно не трогать):
- в базе — текст уже разобранных постов, страниц и писем старше 14 дней (сама отметка «уже видел» остаётся),
  кэш ответов ИИ старше 30 дней, журнал прогонов старше 90 дней; потом VACUUM, если освободилось много;
- WAL-файл базы не растёт больше 64 МБ;
- временные папки Chromium/Playwright, которые остаются после падений браузера;
- копии базы в `~/backups*` — теперь сжатые (`.db.gz`) и хранятся 7 дней (было 14 несжатых);
- `./update.sh` чистит кэш pip.

Если свободно меньше `cleanup.warn_free_gb` (3 ГБ) — бот напишет об этом владельцу.

Посмотреть, что занимает место, и что удалится (ничего не меняет):

```sh
cd ~/friends && .venv/bin/python -m app cleanup --dry-run
```

Почистить сейчас, не дожидаясь ночи: `.venv/bin/python -m app cleanup` (лучше не во время сбора).

Системный журнал (journald) бот почистить не может — это делает root. Один раз:

```sh
sudo journalctl --vacuum-size=300M
sudo mkdir -p /etc/systemd/journald.conf.d
printf '[Journal]\nSystemMaxUse=300M\n' | sudo tee /etc/systemd/journald.conf.d/size.conf
sudo systemctl restart systemd-journald
```

Найти, что ещё занимает место на сервере: `sudo du -xh --max-depth=2 / 2>/dev/null | sort -h | tail -25`.

## Нагрузка и лимиты

- hh: по 2–4 запроса на человека (свой город + удалёнка) × до 2 страниц, плюс страница вакансии только для
  тех, что прошли быстрый фильтр и идут на оценку ИИ (до `scoring.max_llm_per_user` = 60 в день на человека).
  На 10 человек — порядка 100–700 запросов к hh в день с паузой 10 с, то есть от 20 минут до 2 часов.
- GigaChat: разбор постов каналов (общий на всех) + до 60 оценок на человека + письма по кнопке.
  Общий потолок за прогон — `llm.max_calls_per_run` (1500). Если GigaChat общий с личным ботом, следи за балансом.
