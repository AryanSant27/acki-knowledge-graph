"""One shared parser for model replies that must be a single JSON object of a known schema.

Candidates are tried in order: the whole reply, the first ```/```json fenced block, and the slice
from the first ``{`` to the last ``}`` (which also recovers a fenced reply whose JSON strings
contain fences, and JSON wrapped in prose). The first candidate that decodes AND validates wins.
"""
from __future__ import annotations

import json
import re
from typing import TypeVar

from pydantic import BaseModel, ValidationError

M = TypeVar("M", bound=BaseModel)

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


class ParseError(ValueError):
    """The reply held no JSON object that validates against the expected model."""


def parse_json_model(raw: str, model: type[M]) -> M:
    text = (raw or "").strip()
    candidates = [text]
    m = _FENCE.search(text)
    if m:
        candidates.append(m.group(1).strip())
    a, b = text.find("{"), text.rfind("}")
    if 0 <= a < b:
        candidates.append(text[a : b + 1])
    first: Exception | None = None
    for c in candidates:
        try:
            return model.model_validate(json.loads(c))
        except (json.JSONDecodeError, ValidationError) as e:
            first = first or e
    raise ParseError(f"no valid {model.__name__} JSON object in model output: {first}")
