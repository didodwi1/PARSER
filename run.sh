#!/usr/bin/env bash
# Запуск бота на сервере (создаёт окружение и ставит библиотеки сам).
set -e
cd "$(dirname "$0")"

if [ ! -f .env ] && [ -z "$BOT_TOKEN" ]; then
  echo "Нет токена: переименуй env.example в .env и впиши BOT_TOKEN"
  exit 1
fi

[ -d venv ] || python3 -m venv venv
./venv/bin/pip install -q -r requirements.txt
exec ./venv/bin/python bot.py
