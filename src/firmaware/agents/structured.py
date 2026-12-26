"""JSON-envelope structured generation over `firmaware.rag.generate.Generator`.

Azure AI Foundry serves Llama-3.3-70B-Instruct with `Tool calling: No` and
`Response formats: Text` (passing `response_format` returns HTTP 422). Rather
than coupling agents to Anthropic `tool_choice`, every structured agent call
uses this shared JSON-envelope parser with schema validation and one repair
retry, failing closed on a malformed envelope.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

from ..rag.generate import Generator
from .contracts import StructuredResult

_JSON_BLOCK = re.compile(r"\{.*\}", re.DOTALL)


def _extract_json(raw: str) -> tuple[dict[str, Any] | None, str | None]:
    match = _JSON_BLOCK.search(raw)
    if not match:
        return None, "no JSON object found in model reply"
    try:
        parsed = json.loads(match.group(0))
    except json.JSONDecodeError as error:
        return None, f"invalid JSON: {error.msg}"
    if not isinstance(parsed, dict):
        return None, "parsed JSON value is not an object"
    return parsed, None


def _validate_fields(
    data: dict[str, Any],
    required_fields: dict[str, type | tuple[type, ...]],
) -> list[str]:
    errors: list[str] = []
    for name, expected in required_fields.items():
        if name not in data:
            errors.append(f"missing required field '{name}'")
            continue
        value = data[name]
        # bool is a subclass of int in Python; keep boolean and numeric types distinct.
        if expected is int and isinstance(value, bool):
            errors.append(f"field '{name}' must be int, got bool")
        elif not isinstance(value, expected):
            errors.append(
                f"field '{name}' expected {expected}, got {type(value).__name__}"
            )
    return errors


def generate_structured(
    generator: Generator,
    system_prompt: str,
    user_prompt: str,
    required_fields: dict[str, type | tuple[type, ...]],
    validator: Callable[[dict[str, Any]], list[str]] | None = None,
    max_retries: int = 1,
) -> StructuredResult:
    """Call `generator`, parse a JSON object, validate fields, and retry once on failure."""
    prompt = user_prompt
    last_raw: str | None = None
    last_error = "generation did not run"
    attempts = 0

    for attempt in range(max_retries + 1):
        attempts = attempt + 1
        generation = generator.generate(system_prompt, prompt)
        if generation.text is None:
            return StructuredResult(
                data=None,
                error=f"{generator.name}: {generation.stop_reason}",
                raw_text=None,
                attempts=attempts,
            )
        last_raw = generation.text
        parsed, parse_error = _extract_json(generation.text)
        if parse_error is not None or parsed is None:
            errors = [parse_error or "invalid JSON"]
        else:
            errors = _validate_fields(parsed, required_fields)
            if not errors and validator is not None:
                errors = validator(parsed)
            if not errors:
                return StructuredResult(
                    data=parsed, error=None, raw_text=last_raw, attempts=attempts
                )

        last_error = "; ".join(errors)
        prompt = (
            f"{user_prompt}\n\n"
            f"Your previous reply failed validation ({last_error}). "
            "Reply again with ONLY a valid JSON object matching the required schema."
        )

    return StructuredResult(
        data=None,
        error=f"structured output failed after {attempts} attempt(s): {last_error}",
        raw_text=last_raw,
        attempts=attempts,
    )
