"""Вызов языковой модели: любой провайдер с API в формате OpenAI (OpenRouter, OpenAI, DeepSeek...).

Промпты и память менеджера от модели не зависят: смена LLM_MODEL / LLM_BASE_URL ничего не теряет."""
import httpx

from .config import settings


async def chat(system: str, messages: list[dict], max_tokens: int = 1500, model: str = "") -> str:
    """Ответ модели. Пустой ответ (бывает у провайдера) повторяется один раз, потом — понятная ошибка."""
    if not settings.llm_api_key:
        raise RuntimeError("Не задан ключ ИИ: LLM_API_KEY (или OPENROUTER_API_KEY)")
    reason = None
    for _ in range(2):
        try:
            async with httpx.AsyncClient(timeout=180, proxy=settings.llm_proxy or None) as http:
                # у OpenAI новые модели принимают только max_completion_tokens
                limit = "max_completion_tokens" if "api.openai.com" in settings.llm_base_url else "max_tokens"
                resp = await http.post(
                    settings.llm_base_url + "/chat/completions",
                    headers={"Authorization": f"Bearer {settings.llm_api_key}"},
                    json={"model": model or settings.llm_model, limit: max_tokens,
                          "messages": [{"role": "system", "content": system}] + messages})
        except (httpx.ConnectError, httpx.ProxyError) as e:
            where = f"сервер-посредник {settings.llm_proxy.split('@')[-1]}" if settings.llm_proxy else settings.llm_base_url
            raise RuntimeError(f"Нет связи с ИИ-сервисом: не отвечает {where} ({e}). "
                               "Сервер в РФ? Задайте LLM_PROXY — см. docs/deploy.md") from e
        if resp.status_code >= 400:
            raise RuntimeError(f"ИИ-сервис ответил {resp.status_code}: {resp.text[:300]}")
        choices = resp.json().get("choices") or []
        text = (choices[0].get("message", {}).get("content") or "").strip() if choices else ""
        if text:
            return text
        reason = choices[0].get("finish_reason") if choices else "нет вариантов ответа"
    raise RuntimeError(f"ИИ-сервис дважды вернул пустой ответ ({reason}). Попробуйте ещё раз через минуту.")


def provider() -> str:
    """Название провайдера для экрана: openrouter.ai, api.openai.com, api.deepseek.com..."""
    return settings.llm_base_url.split("//", 1)[-1].split("/", 1)[0]
