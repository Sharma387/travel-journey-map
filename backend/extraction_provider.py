"""AI extraction providers: Omniroute (primary) → Ollama (fallback).

Omniroute is a local OpenAI-compatible gateway (default http://localhost:20128/v1).
Both providers share the same OpenAI chat-completions JSON shape, so a single
``_chat_completion`` helper serves text and vision requests.
"""

from __future__ import annotations

import base64
import asyncio
import logging
import os

import httpx

log = logging.getLogger("uvicorn.error")

OMNIROUTE_BASE_URL = os.environ.get(
    "OMNIROUTE_BASE_URL", "http://localhost:20128/v1"
).rstrip("/")
OMNIROUTE_API_KEY = os.environ.get("OMNIROUTE_API_KEY", "")
EXTRACTION_MODEL = os.environ.get("EXTRACTION_MODEL", "auto/best-fast")
VISION_MODEL = os.environ.get("VISION_MODEL", "auto/best-vision")
OLLAMA_BASE_URL = os.environ.get("LLM_BASE_URL", "http://localhost:11434").rstrip("/")
OLLAMA_VISION_MODEL = os.environ.get("OLLAMA_VISION_MODEL", "llama3.2-vision")
TIMEOUT = float(os.environ.get("LLM_TIMEOUT", "120"))


async def _chat_completion(
    base_url: str,
    model: str,
    messages: list[dict],
    api_key: str = "",
    max_tokens: int = 8192,
) -> str:
    """OpenAI-compatible chat completion → the model's text content.

    Transient 5xx responses (the Omniroute gateway is occasionally flaky) are
    retried once with a short backoff. A response truncated at the token limit
    (``finish_reason == "length"``) raises — parsing a half-finished JSON array
    would silently drop stops.
    """
    url = f"{base_url}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.0,
        "max_tokens": max_tokens,
        "stream": False,  # Omniroute defaults to SSE; require plain JSON
    }

    async def _once() -> str:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            response = await client.post(url, json=payload, headers=headers)
            response.raise_for_status()
            data = response.json()
        choice = (data.get("choices") or [{}])[0]
        if choice.get("finish_reason") == "length":
            raise RuntimeError(
                f"LLM output truncated at the {max_tokens}-token limit ({model})"
            )
        return choice.get("message", {}).get("content", "")

    try:
        return await _once()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code >= 500:
            await asyncio.sleep(1.0)
            return await _once()
        raise


# ---------------------------------------------------------------------------
# Text extraction (Omniroute)
# ---------------------------------------------------------------------------
async def query_omniroute_text(prompt: str) -> str | None:
    """Send an itinerary prompt to Omniroute; returns raw content or None."""
    try:
        return await _chat_completion(
            OMNIROUTE_BASE_URL,
            EXTRACTION_MODEL,
            [{"role": "user", "content": prompt}],
            OMNIROUTE_API_KEY,
        )
    except Exception as exc:
        log.warning("Omniroute text extraction failed (%s): %s", EXTRACTION_MODEL, exc)
        return None


# ---------------------------------------------------------------------------
# Vision extraction (screenshots / scanned docs)
# ---------------------------------------------------------------------------
def _image_messages(image_bytes: bytes, mime: str, instructions: str) -> list[dict]:
    """Vision request: the full extraction rules travel alongside the image.

    ``instructions`` is the same rule/schema text the text path uses — without
    it the model has no idea what JSON shape to return.
    """
    b64 = base64.b64encode(image_bytes).decode()
    return [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": instructions},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
            ],
        }
    ]


async def query_omniroute_vision(
    image_bytes: bytes, mime: str = "image/png", instructions: str = ""
) -> str | None:
    """Send an image + extraction instructions to Omniroute's vision model."""
    try:
        return await _chat_completion(
            OMNIROUTE_BASE_URL,
            VISION_MODEL,
            _image_messages(image_bytes, mime, instructions),
            OMNIROUTE_API_KEY,
        )
    except Exception as exc:
        log.warning("Omniroute vision extraction failed (%s): %s", VISION_MODEL, exc)
        return None


async def query_ollama_vision(
    image_bytes: bytes,
    mime: str = "image/png",
    instructions: str = "",
    model: str | None = None,
) -> str | None:
    """Fallback: Ollama's native /api/generate with an image (vision model).

    ``model`` defaults to ``OLLAMA_VISION_MODEL``; callers pass a resolved,
    actually-installed model when the configured one isn't present.
    """
    model = model or OLLAMA_VISION_MODEL
    try:
        b64 = base64.b64encode(image_bytes).decode()
        payload = {
            "model": model,
            "prompt": instructions,
            "images": [b64],
            "stream": False,
            "num_predict": 8192,
            "options": {"temperature": 0.0},
        }
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            r = await client.post(f"{OLLAMA_BASE_URL}/api/generate", json=payload)
            r.raise_for_status()
            data = r.json()
        if data.get("done_reason") == "length":
            log.warning(
                "Ollama vision output truncated (%s) — treating as failure",
                model,
            )
            return None
        return data.get("response") or None
    except Exception as exc:
        log.warning("Ollama vision extraction failed (%s): %s", model, exc)
        return None


async def omniroute_reachable() -> bool:
    """Cheap health probe of the Omniroute gateway.

    Any HTTP response counts as reachable — some gateways gate the model list
    behind auth while chat completions work fine, so a 401 still proves the
    primary is up. Only connection errors / timeouts mean unreachable.
    """
    headers = {}
    if OMNIROUTE_API_KEY:
        headers["Authorization"] = f"Bearer {OMNIROUTE_API_KEY}"
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            await client.get(f"{OMNIROUTE_BASE_URL}/models", headers=headers)
        return True
    except Exception:
        return False
