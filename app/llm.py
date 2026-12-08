"""Вызов языковой модели через OpenRouter."""
import httpx

from .config import settings


async def chat(system: str, messages: list[dict], max_tokens: int = 1500, model: str = "") -> str:
    """Ответ модели. Пустой ответ (бывает у провайдера) повторяется один раз, потом — понятная ошибка."""
    if not settings.llm_api_key:
        raise RuntimeError("Не задан OPENROUTER_API_KEY")
    reason = None
    for _ in range(2):
        try:
            async with httpx.AsyncClient(timeout=180, proxy=settings.llm_proxy or None) as http:
                resp = await http.post(
                    "https://openrouter.ai/api/v1/chat/completions",
                    headers={"Authorization": f"Bearer {settings.llm_api_key}"},
                    json={"model": model or settings.llm_model, "max_tokens": max_tokens,
                          "messages": [{"role": "system", "content": system}] + messages})
        except (httpx.ConnectError, httpx.ProxyError) as e:
            where = f"сервер-посредник {settings.llm_proxy.split('@')[-1]}" if settings.llm_proxy else "openrouter.ai"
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
