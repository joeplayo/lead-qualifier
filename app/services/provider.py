import json
import math
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import httpx

from app.config import settings

class ProviderError(RuntimeError):
    pass


class ProviderRateLimitError(ProviderError):
    def __init__(self, retry_after_seconds: float):
        super().__init__("Groq rate limit reached. Scoring will resume automatically.")
        self.retry_after_seconds = retry_after_seconds


def _retry_after_seconds(value: str | None) -> float:
    if not value:
        return 60.0
    try:
        seconds = float(value)
        if not math.isfinite(seconds):
            return 60.0
        return min(2592000.0, max(1.0, seconds))
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            return min(2592000.0, max(1.0, (retry_at - datetime.now(timezone.utc)).total_seconds()))
        except (ValueError, TypeError, OverflowError):
            return 60.0

def _extract_json(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, flags=re.S)
        if not match:
            raise ProviderError("Model did not return JSON")
        return json.loads(match.group(0))

class GroqProvider:
    endpoint = "https://api.groq.com/openai/v1/chat/completions"

    def complete_json(self, system: str, user: str) -> dict:
        if not settings.groq_api_key:
            raise ProviderError("GROQ_API_KEY is not configured")

        payload = {
            "model": settings.groq_model,
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        headers = {
            "Authorization": f"Bearer {settings.groq_api_key}",
            "Content-Type": "application/json",
        }
        try:
            with httpx.Client(timeout=settings.qualification_timeout_seconds) as client:
                response = client.post(self.endpoint, headers=headers, json=payload)
                if response.status_code == 429:
                    raise ProviderRateLimitError(_retry_after_seconds(response.headers.get("Retry-After")))
                response.raise_for_status()
        except httpx.HTTPError as exc:
            raise ProviderError(f"LLM provider request failed: {exc}") from exc

        data = response.json()
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError("Unexpected LLM provider response") from exc
        return _extract_json(content)
