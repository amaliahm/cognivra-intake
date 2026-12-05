from dataclasses import dataclass
from decimal import Decimal
import json
import logging
import re
from typing import Any

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are a strict invoice data extraction engine.
Extract structured fields from the raw supplier invoice text provided by the user.

Return ONLY a single valid JSON object with NO markdown, NO code fences, NO explanations, and NO extra text.
Use this exact JSON schema:
{
  "supplier_name": string or null,
  "invoice_number": string or null,
  "invoice_date": string in "YYYY-MM-DD" ISO format or null,
  "currency": 3-letter ISO currency code string (e.g. "USD", "EUR", "GBP") or null,
  "total": number or null,
  "tax_amount": number or null,
  "line_items": [
    {
      "description": string or null,
      "quantity": number or null,
      "unit_price": number or null,
      "amount": number or null
    }
  ]
}

Rules:
- Output valid JSON only.
- Do not wrap the JSON in ```json or ``` fences.
- Do not invent or guess values that are not present in the invoice text; use null when absent (or [] for line_items).
- Convert dates to YYYY-MM-DD when clearly stated; otherwise return the raw date string or null.
- Convert currency symbols (such as $, €, £) to 3-letter ISO codes only when unambiguous from the text, otherwise return what is shown or null.
- Return numbers as JSON numbers (not quoted strings and without currency symbols). If tax is explicitly 0 or not charged when subtotal equals total, use 0."""

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)


class ExtractorConfigError(RuntimeError):
    """Raised when required LLM configuration (such as API key) is missing."""


class ExtractorUpstreamError(RuntimeError):
    """Raised when the OpenRouter API request fails or returns an invalid HTTP response."""


class ExtractionParseError(ValueError):
    """Raised when the LLM response cannot be parsed into a JSON object."""


@dataclass(frozen=True)
class LLMUsage:
    """Token and cost metadata reported by OpenRouter."""

    cost: Decimal | None
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None


@dataclass(frozen=True)
class LLMExtractionOutput:
    """Result returned by the OpenRouter invoice extractor."""

    parsed_payload: dict[str, Any] | None
    raw_response_text: str
    usage: LLMUsage
    model: str
    parse_error: str | None = None


def _extract_first_json_object(text: str) -> str | None:
    """Scan text for the first balanced JSON object {...}, respecting string literals."""
    start = text.find("{")
    while start != -1:
        depth = 0
        in_string = False
        escaped = False
        for idx in range(start, len(text)):
            ch = text[idx]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start : idx + 1]
        start = text.find("{", start + 1)
    return None


def parse_llm_json(raw_text: str) -> dict[str, Any]:
    """Parse JSON from an LLM response, stripping reasoning tags, markdown fences, and prose."""
    if not raw_text or not raw_text.strip():
        raise ExtractionParseError("Empty response from LLM")

    cleaned = _THINK_BLOCK_RE.sub("", raw_text).strip()

    # Try direct parse first.
    candidates: list[str] = [cleaned]

    # Collect any fenced code blocks if present.
    for match in _CODE_FENCE_RE.finditer(cleaned):
        candidates.append(match.group(1).strip())

    # Fallback: extract first balanced {...} object from cleaned text.
    balanced = _extract_first_json_object(cleaned)
    if balanced:
        candidates.append(balanced)

    for candidate in candidates:
        if not candidate:
            continue
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed

    raise ExtractionParseError("Could not parse a JSON object from LLM response")


def _extract_usage(response_json: dict[str, Any]) -> LLMUsage:
    usage = response_json.get("usage")
    if not isinstance(usage, dict):
        return LLMUsage(cost=None, prompt_tokens=None, completion_tokens=None, total_tokens=None)

    raw_cost = usage.get("cost")
    cost: Decimal | None = None
    if raw_cost is not None:
        try:
            cost = Decimal(str(raw_cost))
        except Exception:
            cost = None

    return LLMUsage(
        cost=cost,
        prompt_tokens=usage.get("prompt_tokens"),
        completion_tokens=usage.get("completion_tokens"),
        total_tokens=usage.get("total_tokens"),
    )


async def extract_invoice_fields(raw_text: str, settings: Settings) -> LLMExtractionOutput:
    """Call OpenRouter to extract structured invoice fields from raw text."""
    if not settings.openrouter_api_key or settings.openrouter_api_key == "your_openrouter_api_key_here":
        raise ExtractorConfigError("OPENROUTER_API_KEY is not configured")

    url = f"{settings.openrouter_base_url.rstrip('/')}/chat/completions"
    user_prompt = f"Extract the invoice fields from the following raw text:\n\n{raw_text}"

    payload = {
        "model": settings.openrouter_model,
        "temperature": 0.0,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
    }
    headers = {
        "Authorization": f"Bearer {settings.openrouter_api_key}",
        "Content-Type": "application/json",
        "X-Title": "Supplier Invoice Intake Service",
    }

    logger.info(
        "Sending extraction request to OpenRouter model=%s | system_prompt=%s | user_prompt=%s",
        settings.openrouter_model,
        SYSTEM_PROMPT,
        user_prompt,
    )

    try:
        async with httpx.AsyncClient(timeout=settings.openrouter_timeout_seconds) as client:
            response = await client.post(url, json=payload, headers=headers)
    except httpx.HTTPError as exc:
        logger.exception("OpenRouter HTTP request failed: %s", exc)
        raise ExtractorUpstreamError(f"Failed to contact OpenRouter: {exc}") from exc

    if response.status_code >= 400:
        logger.error(
            "OpenRouter returned error status=%d body=%s",
            response.status_code,
            response.text,
        )
        raise ExtractorUpstreamError(
            f"OpenRouter returned HTTP {response.status_code}: {response.text[:300]}"
        )

    try:
        response_json = response.json()
    except ValueError as exc:
        raise ExtractorUpstreamError("OpenRouter returned non-JSON HTTP response") from exc

    choices = response_json.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        raise ExtractorUpstreamError("OpenRouter response did not include any choices")

    message = choices[0].get("message") or {}
    content = message.get("content") or ""
    if not isinstance(content, str):
        content = json.dumps(content)

    usage = _extract_usage(response_json)
    actual_model = str(response_json.get("model") or settings.openrouter_model)

    logger.info(
        "OpenRouter response received model=%s prompt_tokens=%s completion_tokens=%s "
        "total_tokens=%s cost=%s raw_response=%s",
        actual_model,
        usage.prompt_tokens,
        usage.completion_tokens,
        usage.total_tokens,
        usage.cost,
        content,
    )

    try:
        parsed = parse_llm_json(content)
        return LLMExtractionOutput(
            parsed_payload=parsed,
            raw_response_text=content,
            usage=usage,
            model=actual_model,
        )
    except ExtractionParseError as exc:
        logger.warning("Failed to parse JSON from LLM output: %s", exc)
        return LLMExtractionOutput(
            parsed_payload=None,
            raw_response_text=content,
            usage=usage,
            model=actual_model,
            parse_error=str(exc),
        )
