"""Настройки из переменных окружения."""
import os
from dataclasses import dataclass


def _bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    database_url: str = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///./wbads.db")
    # Ключ Fernet для шифрования токенов WB: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    secret_key: str = os.getenv("SECRET_KEY", "")
    # Пароль панели и API (заголовок X-Admin-Token)
    admin_token: str = os.getenv("ADMIN_TOKEN", "")
    # DRY_RUN=true: ставки в WB не отправляются никогда, даже по кнопке «Применить»
    dry_run: bool = _bool("DRY_RUN", True)
    # Как часто собирать данные и пересчитывать ставки
    cycle_minutes: int = int(os.getenv("CYCLE_MINUTES", "30"))
    # быстрый цикл ставок: свежие ставки и расход за сегодня, темп бюджета (XWAY — 10–20 мин)
    bid_cycle_minutes: int = int(os.getenv("BID_CYCLE_MINUTES", "10"))
    # ИИ-советник через OpenRouter (необязательно). Название модели — как на openrouter.ai/models
    llm_api_key: str = os.getenv("OPENROUTER_API_KEY", "")
    llm_model: str = os.getenv("LLM_MODEL", "anthropic/claude-opus-5.5")
    # ответы покупателям — их много, модель можно взять дешевле (REPLY_MODEL), по умолчанию та же
    reply_model: str = os.getenv("REPLY_MODEL", "")
    comms_minutes: int = int(os.getenv("COMMS_MINUTES", "30"))  # цикл отзывов и чатов


settings = Settings()
