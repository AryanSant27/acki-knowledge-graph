"""Schema-validated extraction. No status field exists; extra keys are rejected.

The prompt offers only in-session edge types; MADE_IN is added by the pipeline, not the model.
"""
from __future__ import annotations

import dataclasses
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .jsonparse import ParseError, parse_json_model
from .llm import LlmClient
from .prompts import EXTRACT_SYSTEM, render_extract_prompt
from .types import Turn


class ExtractionError(Exception):
    pass


class _Evidenced(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("quote", check_fields=False)
    @classmethod
    def _quote_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("quote must not be blank")
        return v


class ExtractedRecord(_Evidenced):
    local_id: str = Field(min_length=1)
    type: Literal["Decision", "Observation", "Alternative", "Evidence", "Artifact", "Entity", "Task"]
    title: str
    body: str
    quote: str = Field(min_length=1)
    turn_uuid: str = Field(min_length=1)
    confidence: float = Field(ge=0, le=1)
    same_as: str | None = None  # id of a known entity; only meaningful for Entity records

    @field_validator("same_as", mode="before")
    @classmethod
    def _bad_same_as_is_ignored(cls, v: object) -> str | None:
        return v if isinstance(v, str) and v else None


class ExtractedEdge(_Evidenced):
    src_local_id: str = Field(min_length=1)
    type: Literal["CONSIDERED", "SUPPORTED_BY", "AFFECTS", "IMPLEMENTED_IN", "SUPERSEDES", "REFERENCES"]
    dst_local_id: str = Field(min_length=1)
    quote: str = Field(min_length=1)
    turn_uuid: str = Field(min_length=1)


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


def extract_chunk(client: LlmClient, chunk: list[Turn], model: str, *,
                  system: str = EXTRACT_SYSTEM, preface: str = "") -> ExtractionResult:
    if not chunk:
        return ExtractionResult(records=[], edges=[])
    prompt = preface + render_extract_prompt(chunk)
    last: Exception | None = None
    for _ in range(2):
        raw = client.complete(prompt, system=system, model=model)
        try:
            return parse_json_model(raw, ExtractionResult)
        except ParseError as e:
            last = e
    raise ExtractionError(f"invalid extractor output after retry: {last}")
