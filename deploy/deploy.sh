#!/usr/bin/env bash
# Выкладка на сервер с Mac: ./deploy/deploy.sh [root@IP]
# Берёт закоммиченную версию (git HEAD), прогоняет тесты, копирует на сервер, собирает и перезапускает.
# База, .env и копии на сервере не трогаются. Перед перезапуском сервер сам делает копию базы.
set -euo pipefail
cd "$(dirname "$0")/.."
SERVER="${1:-${WB_SERVER:-root@95.179.138.36}}"
if [ -n "$(git status --porcelain -- app tests requirements.txt Dockerfile docker-compose.yml deploy)" ]; then
  echo "Есть незакоммиченные изменения — сначала закоммитьте." >&2; exit 1
fi
.venv/bin/python -m pytest -q
git archive --format=tar HEAD | ssh "$SERVER" 'cd /root/wb-ads-ai && tar -xf - && chown -R 1000 data && docker compose build -q app && docker compose up -d && sleep 20 && docker compose ps'
curl -fsS --max-time 20 "https://$(ssh "$SERVER" 'grep ^SITE_ADDRESS= /root/wb-ads-ai/.env | cut -d= -f2')/api/health" && echo " — сервис отвечает"
