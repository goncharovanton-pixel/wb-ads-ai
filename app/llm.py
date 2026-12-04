"""Вызов языковой модели через OpenRouter."""
import httpx

from .config import settings


async def chat(system: str, messages: list[dict], max_tokens: int = 1500) -> str:
    if not settings.llm_api_key:
        raise RuntimeError("Не задан OPENROUTER_API_KEY")
    async with httpx.AsyncClient(timeout=120) as http:
        resp = await http.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            json={"model": settings.llm_model, "max_tokens": max_tokens,
                  "messages": [{"role": "system", "content": system}] + messages})
    if resp.status_code >= 400:
        raise RuntimeError(f"ИИ-сервис ответил {resp.status_code}: {resp.text[:300]}")
    choices = resp.json().get("choices") or []
    if not choices:
        raise RuntimeError("ИИ-сервис вернул пустой ответ")
    return choices[0].get("message", {}).get("content") or ""
