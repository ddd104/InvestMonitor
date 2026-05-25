from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any

import requests

from common import HTTP_HEADERS


TRUE_VALUES = {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class LLMConfig:
    enabled: bool
    api_key: str
    api_base: str
    model: str
    timeout_seconds: int
    temperature: float
    json_mode: bool


class LLMClientError(RuntimeError):
    pass


def env_bool(name: str, default: bool = False) -> bool:
    raw_value = os.getenv(name)
    if raw_value is None:
        return default
    return raw_value.strip().casefold() in TRUE_VALUES


def load_llm_config() -> LLMConfig:
    return LLMConfig(
        enabled=env_bool("LLM_ANALYSIS_ENABLED", False),
        api_key=os.getenv("LLM_API_KEY", "").strip(),
        api_base=os.getenv("LLM_API_BASE", "https://api.openai.com/v1").strip().rstrip("/"),
        model=os.getenv("LLM_MODEL", "gpt-4o-mini").strip(),
        timeout_seconds=int(os.getenv("LLM_TIMEOUT_SECONDS", "60")),
        temperature=float(os.getenv("LLM_TEMPERATURE", "0.1")),
        json_mode=env_bool("LLM_JSON_MODE", True),
    )


def parse_json_content(content: str) -> dict[str, Any]:
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", content, flags=re.DOTALL)
        if not match:
            raise LLMClientError("LLM response is not JSON")
        data = json.loads(match.group(0))
    if not isinstance(data, dict):
        raise LLMClientError("LLM JSON response must be an object")
    return data


def chat_json(system_prompt: str, user_payload: dict[str, Any], config: LLMConfig | None = None) -> dict[str, Any]:
    config = config or load_llm_config()
    if not config.enabled:
        raise LLMClientError("LLM analysis is disabled")
    if not config.api_key:
        raise LLMClientError("LLM_API_KEY is not configured")
    if not config.model:
        raise LLMClientError("LLM_MODEL is not configured")

    payload: dict[str, Any] = {
        "model": config.model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
        ],
        "temperature": config.temperature,
    }
    if config.json_mode:
        payload["response_format"] = {"type": "json_object"}

    url = f"{config.api_base}/chat/completions"
    headers = {
        **HTTP_HEADERS,
        "Authorization": f"Bearer {config.api_key}",
        "Content-Type": "application/json",
    }

    response = requests.post(url, headers=headers, json=payload, timeout=config.timeout_seconds)
    if response.status_code == 400 and "response_format" in payload:
        payload.pop("response_format", None)
        response = requests.post(url, headers=headers, json=payload, timeout=config.timeout_seconds)
    if not 200 <= response.status_code < 300:
        raise LLMClientError(f"LLM request failed: HTTP {response.status_code} {response.text[:300]}")

    try:
        data = response.json()
        content = data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise LLMClientError("LLM response format is invalid") from exc
    return parse_json_content(str(content))
