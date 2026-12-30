#!/usr/bin/env bash
# Владелец, на своём компьютере: разрешить автовыпуск ровно этого SHA.
#   bash deploy/approve.sh <полный SHA> <ссылка на независимую проверку> [путь к SSH-ключу]
# Создаёт подписанный тег wb-release/<номер> (действует 72 часа) и отправляет его в GitHub.
# Ключ подписи не должен быть доступен агентам и серверу; задайте ему пароль.
set -euo pipefail
cd "$(dirname "$0")/.."
SHA="${1:?нужен полный SHA}"; REVIEW="${2:?нужна ссылка на независимую проверку}"
KEY="${3:-$HOME/.ssh/wb_release_ed25519}"
[[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || { echo "SHA должен быть полным (40 знаков)" >&2; exit 2; }
[ -f "$KEY" ] || { echo "нет ключа $KEY" >&2; exit 2; }
git fetch -q origin main
git merge-base --is-ancestor "$SHA" origin/main || { echo "этого SHA нет в main" >&2; exit 2; }
LAST=$(git ls-remote --tags origin 'refs/tags/wb-release/*' | sed -n 's#.*refs/tags/wb-release/\([0-9][0-9]*\)$#\1#p' | sort -n | tail -n1)
N=$(( ${LAST:-0} + 1 ))
EXPIRES=$(( $(date +%s) + 72 * 3600 ))
git -c gpg.format=ssh -c user.signingkey="$KEY" tag -s "wb-release/$N" "$SHA" \
    -m "project: wb-ads-ai
sha: $SHA
review: $REVIEW
expires: $EXPIRES"
git push -q origin "refs/tags/wb-release/$N"
echo "✓ разрешение №$N на $SHA отправлено; отозвать: git push origin :refs/tags/wb-release/$N"
