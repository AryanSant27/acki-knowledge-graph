"""Claude Code transcript reader.

This is the ONLY module that knows the transcript JSONL format, which is not a
stable public contract.
"""
import json
import re
from dataclasses import dataclass
from pathlib import Path

from acki_kg.types import Turn

_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)


@dataclass(frozen=True)
class ReadResult:
    turns: list[Turn]
    next_line: int
    skipped_lines: int


@dataclass(frozen=True)
class SessionMeta:
    session_id: str
    cwd: str
    git_branch: str | None
    first_ts: str
    last_ts: str


def _lines(path: Path) -> tuple[list[str], bool]:
    """Return (lines, last_line_terminated). Handles LF and CRLF."""
    text = Path(path).read_bytes().decode("utf-8", errors="replace")
    if not text:
        return [], True
    parts = text.split("\n")
    terminated = parts[-1] == ""
    if terminated:
        parts.pop()
    return [p[:-1] if p.endswith("\r") else p for p in parts], terminated


def _extract_text(role: str, content) -> str:
    if isinstance(content, str):
        pieces = [content]
    elif isinstance(content, list):
        pieces = [b.get("text", "") for b in content
                  if isinstance(b, dict) and b.get("type") == "text"
                  and isinstance(b.get("text"), str)]
    else:
        return ""
    text = "\n\n".join(pieces)
    if role == "user":
        text = _REMINDER_RE.sub("", text)
    return text.strip()


def _to_turn(rec: dict, line_no: int) -> Turn | None:
    rtype = rec.get("type")
    if rtype not in ("user", "assistant"):
        return None
    if rec.get("isMeta") or rec.get("isSidechain"):
        return None
    msg = rec.get("message")
    if not isinstance(msg, dict):
        return None
    text = _extract_text(rtype, msg.get("content"))
    if not text:
        return None
    return Turn(
        uuid=str(rec.get("uuid", "")),
        session_id=str(rec.get("sessionId", "")),
        role=rtype,
        text=text,
        timestamp=str(rec.get("timestamp", "")),
        cwd=str(rec.get("cwd", "")),
        line_no=line_no,
    )


def read_transcript(path: Path, *, start_line: int = 0) -> ReadResult:
    lines, terminated = _lines(path)
    turns: list[Turn] = []
    skipped = 0
    next_line = start_line
    for i in range(start_line, len(lines)):
        raw = lines[i]
        is_last_unterminated = i == len(lines) - 1 and not terminated
        if not raw.strip():
            next_line = i + 1
            continue
        try:
            rec = json.loads(raw)
            if not isinstance(rec, dict):
                raise ValueError("not an object")
        except ValueError:
            if is_last_unterminated:
                break  # still being written; retry next time
            skipped += 1
            next_line = i + 1
            continue
        next_line = i + 1
        turn = _to_turn(rec, i)
        if turn is not None:
            turns.append(turn)
    return ReadResult(turns=turns, next_line=next_line, skipped_lines=skipped)


def read_session_meta(path: Path) -> SessionMeta:
    lines, _ = _lines(path)
    session_id = cwd = ""
    git_branch: str | None = None
    first_ts = last_ts = ""
    for raw in lines:
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        if not session_id and rec.get("sessionId"):
            session_id = str(rec["sessionId"])
        if not cwd and rec.get("cwd"):
            cwd = str(rec["cwd"])
        if git_branch is None and rec.get("gitBranch"):
            git_branch = str(rec["gitBranch"])
        ts = rec.get("timestamp")
        if isinstance(ts, str) and ts:
            first_ts = first_ts or ts
            last_ts = ts
    return SessionMeta(session_id, cwd, git_branch, first_ts, last_ts)
