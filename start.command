#!/bin/bash
# Запуск на Mac: двойной щелчок по файлу. Первый запуск ставит зависимости (1–3 минуты).
cd "$(dirname "$0")" || exit 1
set -e
if ! command -v python3 >/dev/null; then
  echo "Не найден python3. Установите Python с python.org и запустите файл снова."; read -r; exit 1
fi
[ -d .venv ] || python3 -m venv .venv
. .venv/bin/activate
pip install -q --upgrade pip
pip install -q -r requirements.txt
if [ ! -f .env ]; then
  python - > .env <<'PY'
import secrets
from cryptography.fernet import Fernet
print("ADMIN_TOKEN=" + secrets.token_urlsafe(18))
print("SECRET_KEY=" + Fernet.generate_key().decode())
print("DRY_RUN=true")
print("CYCLE_MINUTES=30")
PY
  chmod 600 .env
fi
set -a; . ./.env; set +a
echo
echo "Панель: http://127.0.0.1:8000"
echo "Первый вход: логин admin, пароль $ADMIN_TOKEN"
echo "Режим советов (DRY_RUN=$DRY_RUN): ставки в WB не отправляются."
echo "Остановить: Ctrl+C"
echo
(sleep 4; open "http://127.0.0.1:8000") &
exec uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
