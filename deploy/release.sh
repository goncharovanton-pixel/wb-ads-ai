#!/usr/bin/env bash
# Короткий вход: bash deploy/release.sh install|dry-run|status|run|disable|ack — см. docs/auto-release.md
exec python3 "$(dirname "$0")/release.py" "$@"
