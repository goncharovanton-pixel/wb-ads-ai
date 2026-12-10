"""Логи в файлы рядом с базой: переживают перезапуск и пересборку контейнера (логи Docker при
пересоздании контейнера пропадают). logs/app.log — всё; logs/wb_limits.log — только лимиты WB (429,
«осталось 0»). Новый файл каждые сутки (UTC), старые сжимаются gzip и хранятся APP_DAYS / LIMITS_DAYS дней."""
import gzip
import re
import logging
import os
import shutil
import time
from logging.handlers import TimedRotatingFileHandler

from .config import settings

APP_DAYS = 365
LIMITS_DAYS = 3650
FMT = "%(asctime)sZ %(levelname)s %(name)s: %(message)s"


def log_dir() -> str:
    url = settings.database_url
    base = url.split("///", 1)[1] if url.startswith("sqlite") and "///" in url else "."
    return os.path.join(os.path.dirname(base) or ".", "logs")


def _gzip_rotator(src: str, dst: str):
    with open(src, "rb") as f, gzip.open(dst, "wb") as g:
        shutil.copyfileobj(f, g)
    os.remove(src)


def _file(path: str, days: int) -> logging.Handler:
    h = TimedRotatingFileHandler(path, when="midnight", utc=True, backupCount=days, encoding="utf-8")
    h.namer = lambda name: name + ".gz"
    h.rotator = _gzip_rotator
    f = logging.Formatter(FMT, "%Y-%m-%d %H:%M:%S")
    f.converter = time.gmtime
    h.setFormatter(f)
    h.addFilter(Redact())
    return h


class Redact(logging.Filter):
    """Вырезает секреты из строк лога: токен Telegram-бота в адресе запроса (httpx пишет полный URL)."""
    PATTERNS = [(re.compile(r"/bot\d+:[\w-]+"), "/bot***"), (re.compile(r"(?i)(authorization|api-key|token)=([^&\s\"']+)"), r"\1=***")]

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        clean = msg
        for rx, sub in self.PATTERNS:
            clean = rx.sub(sub, clean)
        if clean != msg:
            record.msg, record.args = clean, ()
        return True


def setup():
    logging.basicConfig(level=logging.INFO)  # в консоль (логи Docker) — как раньше
    for h in logging.getLogger().handlers:
        h.addFilter(Redact())
    import sys
    if "pytest" in sys.modules:  # тесты не пишут логи в папку проекта
        return
    try:
        d = log_dir()
        os.makedirs(d, exist_ok=True)
        root = logging.getLogger()
        if any(getattr(h, "baseFilename", "").endswith("app.log") for h in root.handlers):
            return
        root.addHandler(_file(os.path.join(d, "app.log"), APP_DAYS))
        logging.getLogger("wbads.limits").addHandler(_file(os.path.join(d, "wb_limits.log"), LIMITS_DAYS))
    except OSError as e:  # нет прав на папку — работаем с логами только в консоли
        logging.getLogger("app").warning("логи в файл не пишутся: %s", e)
