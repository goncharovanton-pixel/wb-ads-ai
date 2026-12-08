"""Ежедневная резервная копия базы SQLite: онлайн-копия средствами sqlite3, хранится BACKUP_KEEP дней.

Для Postgres копию делает сервер БД (pg_dump), здесь ничего не делается.
"""
import logging
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

from .config import settings

log = logging.getLogger("backup")
BACKUP_DIR = Path(os.getenv("BACKUP_DIR", "backups"))
BACKUP_KEEP = int(os.getenv("BACKUP_KEEP", "14"))


def sqlite_path(url: str) -> Optional[Path]:
    """sqlite+aiosqlite:///./wbads.db -> ./wbads.db; для других баз — None."""
    if not url.startswith("sqlite"):
        return None
    path = url.split("///", 1)[1] if "///" in url else ""
    return Path(path) if path and path != ":memory:" else None


def make_backup(db: Path, folder: Path = BACKUP_DIR, keep: int = BACKUP_KEEP) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"wbads-{datetime.now().strftime('%Y-%m-%d_%H%M')}.db"
    src, dst = sqlite3.connect(db), sqlite3.connect(target)
    try:
        src.backup(dst)  # безопасно при работающем приложении
    finally:
        dst.close()
        src.close()
    os.chmod(target, 0o600)  # в базе зашифрованный токен WB
    for old in sorted(folder.glob("wbads-*.db"))[:-keep]:
        old.unlink()
    return target


def run() -> Optional[Path]:
    db = sqlite_path(settings.database_url)
    if db is None or not db.exists():
        return None
    path = make_backup(db)
    log.info("резервная копия базы: %s", path)
    return path
