#!/bin/bash
# Проверка связи с WB без запуска панели. Только чтение.
cd "$(dirname "$0")" || exit 1
set -e
[ -d .venv ] || python3 -m venv .venv
. .venv/bin/activate
pip install -q -r requirements.txt
python -m app.check
echo; echo "Готово. Окно можно закрыть."; read -r
