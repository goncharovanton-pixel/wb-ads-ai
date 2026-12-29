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
    # Провайдер — любой с API в формате OpenAI (chat/completions): OpenRouter (по умолчанию, через него и Claude,
    # и GPT, и DeepSeek), OpenAI (https://api.openai.com/v1), DeepSeek (https://api.deepseek.com/v1) и др.
    llm_base_url: str = os.getenv("LLM_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/")
    llm_api_key: str = os.getenv("LLM_API_KEY", "") or os.getenv("OPENROUTER_API_KEY", "")
    llm_model: str = os.getenv("LLM_MODEL", "anthropic/claude-opus-5.5")
    # Модель для массового разбора новостей и уведомлений WB (дешевле); пусто — LLM_MODEL
    llm_fast_model: str = os.getenv("LLM_FAST_MODEL", "")
    # Сервер-посредник для исходящих запросов (сервер в РФ: OpenRouter и Anthropic не работают с российских адресов).
    # Например socks5://tunnel:1080 (SSH-туннель из docker-compose) или http://user:pass@host:3128. Пусто — напрямую.
    llm_proxy: str = os.getenv("LLM_PROXY", "")
    # То же для API WB — обычно не нужно (WB доступен из РФ); нужно, если сервер за границей и WB отвечает 403
    wb_proxy: str = os.getenv("WB_PROXY", "")
    # ответы покупателям — их много, модель можно взять дешевле (REPLY_MODEL), по умолчанию та же
    reply_model: str = os.getenv("REPLY_MODEL", "")
    comms_minutes: int = int(os.getenv("COMMS_MINUTES", "30"))  # цикл отзывов и чатов
    # Этикетки: редактор своего дизайна наклейки. false — раздел работает как раньше
    label_editor: bool = _bool("LABEL_EDITOR", False)
    # Этикетки: перевод листа А4 (PDF пользователя) под термопринтер. false — раздела нет
    label_a4: bool = _bool("LABEL_A4", False)


settings = Settings()
