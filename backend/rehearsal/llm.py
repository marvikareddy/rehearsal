"""Minimal client for OpenAI-compatible endpoints, with fallback, retries and cost accounting."""
import json
import random
import time
from dataclasses import dataclass

import httpx
from pydantic import BaseModel, SecretStr

from .config import settings


class ModelConfig(BaseModel):
    name: str
    base_url: str
    model: str
    api_key: SecretStr = SecretStr("")
    usd_per_million_input: float | None = None
    usd_per_million_output: float | None = None
    timeout_seconds: float = 90


@dataclass
class Call:
    provider: str
    model: str
    ok: bool
    latency_ms: int
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None
    error: str | None = None


class ModelUnavailable(RuntimeError):
    pass


def configured() -> list[ModelConfig]:
    return [ModelConfig(**m) for m in json.loads(settings().models)]


def complete_json(messages: list[dict], models: list[ModelConfig], record,
                  transport: httpx.BaseTransport | None = None, sleep=time.sleep) -> dict:
    """Return the first valid JSON object. Each provider gets three tries for transient errors."""
    problems = []
    for config in models:
        key = config.api_key.get_secret_value()
        headers = {"Authorization": f"Bearer {key}"} if key else {}  # local servers need no key
        for attempt in range(3):
            begun, call, retry = time.monotonic(), Call(config.name, config.model, False, 0), False
            try:
                with httpx.Client(timeout=config.timeout_seconds, transport=transport) as client:
                    response = client.post(
                        config.base_url.rstrip("/") + "/chat/completions",
                        headers=headers,
                        json={"model": config.model, "messages": messages, "temperature": 0.2,
                              "response_format": {"type": "json_object"}})
                if response.status_code == 429 or response.status_code >= 500:
                    retry = True
                    raise ModelUnavailable(f"HTTP {response.status_code}")
                if response.status_code >= 400:
                    raise ModelUnavailable(f"HTTP {response.status_code}")
                body = response.json()
                usage = body.get("usage") or {}
                call.input_tokens, call.output_tokens = usage.get("prompt_tokens"), usage.get("completion_tokens")
                if None not in (config.usd_per_million_input, config.usd_per_million_output,
                                call.input_tokens, call.output_tokens):
                    call.cost_usd = (call.input_tokens * config.usd_per_million_input
                                     + call.output_tokens * config.usd_per_million_output) / 1e6
                result = json.loads(body["choices"][0]["message"]["content"])
                if not isinstance(result, dict):
                    raise ValueError("model did not return an object")
                call.ok = True
                return result
            except (httpx.TransportError, ValueError, KeyError, IndexError, TypeError) as e:
                retry, call.error = True, f"{type(e).__name__}: {e}"[:300]
            except ModelUnavailable as e:
                call.error = str(e)
            finally:
                call.latency_ms = int((time.monotonic() - begun) * 1000)
                record(call)
            problems.append(f"{config.name}: {call.error}")
            if not retry:
                break
            if attempt < 2:
                sleep(2**attempt + random.random())
    raise ModelUnavailable("; ".join(problems) or "no model is configured")
