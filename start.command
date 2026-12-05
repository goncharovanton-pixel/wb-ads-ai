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
# недостающие настройки дописываются в .env (файл может уже быть, например только с WB_TOKEN)
touch .env && chmod 600 .env
python - <<'PY'
import secrets
from cryptography.fernet import Fernet
text = open(".env").read()
have = {l.split("=", 1)[0].strip() for l in text.splitlines() if "=" in l and not l.lstrip().startswith("#")}
need = {"ADMIN_TOKEN": secrets.token_urlsafe(18), "SECRET_KEY": Fernet.generate_key().decode(),
        "DRY_RUN": "true", "CYCLE_MINUTES": "30"}
add = [f"{k}={v}" for k, v in need.items() if k not in have]
if add:
    with open(".env", "a") as f:
        f.write(("" if not text or text.endswith("\n") else "\n") + "\n".join(add) + "\n")
PY
set -a; . ./.env; set +a
echo
echo "Панель: http://127.0.0.1:8000"
echo "Первый вход: логин admin, пароль $ADMIN_TOKEN"
echo "Режим советов (DRY_RUN=$DRY_RUN): ставки в WB не отправляются."
echo "Остановить: Ctrl+C"
echo
(sleep 4; open "http://127.0.0.1:8000") &
exec uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
