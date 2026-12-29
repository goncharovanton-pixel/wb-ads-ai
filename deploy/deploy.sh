#!/usr/bin/env bash
# Выкладка на сервер с Mac: ./deploy/deploy.sh [root@IP]
# Берёт закоммиченную версию (git HEAD), прогоняет тесты, копирует на сервер, собирает и перезапускает.
# База, .env и копии на сервере не трогаются. Перед обновлением скрипт делает проверенную копию базы.
set -euo pipefail
cd "$(dirname "$0")/.."
SERVER="${1:-${WB_SERVER:-root@95.179.138.36}}"
if [ -n "$(git status --porcelain -- app tests requirements.txt Dockerfile docker-compose.yml deploy)" ]; then
  echo "Есть незакоммиченные изменения — сначала закоммитьте." >&2; exit 1
fi
.venv/bin/python -m pytest -q
# Копия базы ДО новой версии (она меняет схему при запуске). Не получилась или повреждена — не выкладываем.
ssh "$SERVER" 'cd /root/wb-ads-ai && docker compose exec -T app python -' <<'PY'
import os, sqlite3, time
path = f"/srv/data/backups/before-deploy-{time.strftime('%Y%m%d-%H%M%S')}.db"
os.makedirs("/srv/data/backups", exist_ok=True)
src, dst = sqlite3.connect("file:/srv/data/wbads.db?mode=ro", uri=True), sqlite3.connect(path)
src.backup(dst)
result = dst.execute("PRAGMA integrity_check").fetchone()[0]
dst.close(); src.close()
os.chmod(path, 0o600)
print("копия базы:", path, result)
raise SystemExit(0 if result == "ok" else 1)
PY
git archive --format=tar HEAD | ssh "$SERVER" 'cd /root/wb-ads-ai && tar -xf - && chown -R 1000 data && docker compose build -q app && docker compose up -d && sleep 20 && docker compose ps'
curl -fsS --max-time 20 "https://$(ssh "$SERVER" 'grep ^SITE_ADDRESS= /root/wb-ads-ai/.env | cut -d= -f2')/api/health" && echo " — сервис отвечает"
ssh "$SERVER" 'cd /root/wb-ads-ai && docker compose exec -T app python -c "from app.config import settings; print(\"DRY_RUN =\", settings.dry_run)"'
