#!/bin/sh
# SOCKS5-прокси на :1080 через SSH до сервера-посредника. Обрыв — переподключение (restart: always).
set -e
[ -n "$PROXY_HOST" ] || { echo "Не задан PROXY_HOST в .env"; sleep 60; exit 1; }
mkdir -p /root/.ssh
cp /key/id /root/.ssh/id && chmod 600 /root/.ssh/id
echo "Туннель до $PROXY_USER@$PROXY_HOST:$PROXY_PORT"
exec ssh -N -D 0.0.0.0:1080 -i /root/.ssh/id -p "$PROXY_PORT" \
  -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes \
  -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=/root/.ssh/known_hosts \
  "$PROXY_USER@$PROXY_HOST"
