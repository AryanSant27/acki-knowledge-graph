"""Schema-validated extraction. No status field exists; extra keys are rejected.

The prompt offers only in-session edge types; MADE_IN is added by the pipeline, not the model.
"""
from __future__ import annotations

import dataclasses
import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .llm import LlmClient
from .prompts import EXTRACT_SYSTEM, render_extract_prompt
from .types import EdgeType, Turn


class ExtractionError(Exception):
    pass


class ExtractedRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    local_id: str
    type: Literal["Decision", "Observation", "Alternative", "Evidence", "Artifact", "Entity", "Task"]
    title: str
    body: str
    quote: str
    turn_uuid: str
    confidence: float = Field(ge=0, le=1)


class ExtractedEdge(BaseModel):
    model_config = ConfigDict(extra="forbid")
    src_local_id: str
    type: EdgeType
    dst_local_id: str
    quote: str
    turn_uuid: str


class ExtractionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    records: list[ExtractedRecord]
    edges: list[ExtractedEdge]


def _split_paragraphs(text: str, max_chars: int) -> list[str]:
    pieces: list[str] = []
    cur = ""
    for para in text.split("\n\n"):
        while len(para) > max_chars:  # single paragraph too long: hard split
            if cur:
                pieces.append(cur)
                cur = ""
            pieces.append(para[:max_chars])
            para = para[max_chars:]
        cand = f"{cur}\n\n{para}" if cur else para
        if len(cand) > max_chars:
            pieces.append(cur)
            cur = para
        else:
            cur = cand
    if cur:
        pieces.append(cur)
    return pieces


def chunk_turns(turns: list[Turn], max_chars: int) -> list[list[Turn]]:
    units: list[Turn] = []
    for t in turns:
        if len(t.text) > max_chars:
            units.extend(dataclasses.replace(t, text=p) for p in _split_paragraphs(t.text, max_chars))
        else:
            units.append(t)
    chunks: list[list[Turn]] = []
    cur: list[Turn] = []
    size = 0
    for u in units:
        if cur and size + len(u.text) > max_chars:
            chunks.append(cur)
            cur, size = [], 0
        cur.append(u)
        size += len(u.text)
    if cur:
        chunks.append(cur)
    return chunks


_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def _parse(raw: str) -> ExtractionResult:
    text = raw.strip()
    m = _FENCE.search(text)
    if m:
        text = m.group(1).strip()
    return ExtractionResult.model_validate(json.loads(text))


def extract_chunk(client: LlmClient, chunk: list[Turn], model: str) -> ExtractionResult:
    prompt = render_extract_prompt(chunk)
    last: Exception | None = None
    for _ in range(2):
        raw = client.complete(prompt, system=EXTRACT_SYSTEM, model=model)
        try:
            return _parse(raw)
        except (json.JSONDecodeError, ValidationError) as e:
            last = e
    raise ExtractionError(f"invalid extractor output after retry: {last}")
