"""Ask a model for JSON that must fit a schema; show it its own mistakes and let it repair them.

The answer is parsed and validated by pydantic. If it does not fit, the model gets the exact
validation errors and tries again, a limited number of times (failure profile F4). Works the same
with every provider, because nothing depends on a provider-specific JSON mode.
"""

import json
import re

from pydantic import BaseModel, ValidationError

from .client import LLM, LLMError, Message, Meter


class LLMOutputError(LLMError):
    """No valid answer after every repair attempt."""

    def __init__(self, message: str, attempts: list[str]):
        super().__init__(message)
        self.attempts = attempts


def ask[T: BaseModel](
    llm: LLM,
    system: str,
    prompt: str,
    schema: type[T],
    meter: Meter | None = None,
    repairs: int = 2,
) -> T:
    """The model's answer as a validated `schema` object."""
    instructions = (
        f"{system}\n\nAnswer with one JSON object only, no other text. It must match this JSON schema:\n"
        f"{json.dumps(schema.model_json_schema(), separators=(',', ':'))}"
    )
    messages = [Message("user", prompt)]
    attempts = []
    for _ in range(repairs + 1):
        reply = llm.complete(instructions, messages)
        if meter is not None:
            meter.add(reply)
        attempts.append(reply.text)
        try:
            return schema.model_validate_json(_json_part(reply.text))
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(map(str, e['loc'])) or 'answer'}: {e['msg']}" for e in exc.errors()[:10]
            )
        messages += [
            Message("assistant", reply.text),
            Message("user", f"That answer is not valid ({problems}). Send the corrected JSON object only."),
        ]
    raise LLMOutputError(f"no valid {schema.__name__} after {repairs + 1} attempts", attempts)


def _json_part(text: str) -> str:
    """Models often wrap JSON in ```json fences or add a sentence; keep only the object."""
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fenced:
        text = fenced[1]
    start, end = text.find("{"), text.rfind("}")
    return text[start : end + 1] if 0 <= start < end else text
