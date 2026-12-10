"""Finished /duel sessions as a second ingest source.

Reads the files the collab gateway writes (contract acki.event/v1). Nothing is imported from that
project: the files are the whole interface. Their content is untrusted.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from .types import NodeType

SCHEMA_ID = "acki.event/v1"
MAX_BYTES = 10 * 1024 * 1024
TITLE_CHARS = 120
_SAFE_ROOM_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class DuelError(Exception):
    pass


@dataclass(frozen=True)
class DuelMessage:
    event_id: str
    author: str
    kind: str
    text: str


@dataclass(frozen=True)
class Duel:
    room_id: str
    topic: str
    topic_event_id: str
    brief: str
    messages: tuple[DuelMessage, ...]
    resolution: dict | None
    closed_event_id: str | None
    lost: bool
    workspace: str | None
    participants: tuple[str, ...]
    line_count: int

    @property
    def finished(self) -> bool:
        return self.resolution is not None or self.lost


def list_duel_dirs(root: Path) -> list[Path]:
    root = Path(root)
    if not root.is_dir():
        return []
    return [d for d in sorted(root.iterdir())
            if _SAFE_ROOM_ID.match(d.name) and not d.is_symlink()
            and (d / "events.ndjson").is_file()]


def _message_text(m: dict) -> str:
    parts = [str(m.get("body") or "")]
    if m.get("summary"):
        parts.append(f"Summary: {m['summary']}")
    for label, key in (("Claim", "claims"), ("Question", "asks"), ("Evidence", "evidence_refs")):
        parts += [f"{label}: {v}" for v in (m.get(key) or [])]
    return "\n\n".join(p for p in parts if p.strip()).replace("\r\n", "\n")


def read_duel(room_dir: Path) -> Duel:
    room_dir = Path(room_dir)
    room_id = room_dir.name
    if not _SAFE_ROOM_ID.match(room_id):
        raise DuelError("unsafe room id")
    path = room_dir / "events.ndjson"
    if room_dir.is_symlink() or path.is_symlink():
        raise DuelError("links are not followed")
    try:
        if path.stat().st_size > MAX_BYTES:
            raise DuelError("record is too large")
        lines = [l for l in path.read_text(encoding="utf-8").split("\n") if l.strip()]
        events = [json.loads(l) for l in lines]
    except (OSError, ValueError, RecursionError) as exc:
        raise DuelError(f"cannot read events ({type(exc).__name__})") from exc
    if not events:
        raise DuelError("no events")

    topic = brief = topic_event_id = ""
    workspace = resolution = closed_id = None
    messages: dict[int, DuelMessage] = {}
    participants: list[str] = []
    try:
        for ev in events:
            if ev["schema"] != SCHEMA_ID or ev["room_id"] != room_id:
                raise DuelError("not an event of this room")
            payload, type_, eid = ev["payload"], ev["type"], str(ev["id"])
            actor = ev.get("actor_label")
            if actor and actor not in participants and type_ != "room.closed":
                participants.append(str(actor))
            if type_ in ("room.opened", "room.joined"):
                workspace = workspace or payload.get("workspace")
            if type_ == "room.opened":
                topic, brief, topic_event_id = str(payload["topic"]), str(payload["brief"] or ""), eid
            elif type_ == "message.posted":
                m = payload["message"]
                messages[int(m["seq"])] = DuelMessage(eid, str(m["author_label"]), str(m["kind"]),
                                                      _message_text(m))
            elif type_ == "room.closed":
                resolution, closed_id = dict(payload["resolution"]), eid
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise DuelError(f"malformed event ({type(exc).__name__})") from exc
    if not topic_event_id:
        raise DuelError("no room.opened event")
    return Duel(
        room_id=room_id, topic=topic, topic_event_id=topic_event_id, brief=brief,
        messages=tuple(messages[s] for s in sorted(messages)), resolution=resolution,
        closed_event_id=closed_id, lost=(room_dir / "lost").is_file(),
        workspace=str(workspace) if workspace else None,
        participants=tuple(participants), line_count=len(lines),
    )


@dataclass(frozen=True)
class Conclusion:
    type: NodeType  # "Decision" or "Task"
    title: str
    body: str
    quote: str
    event_id: str


def map_conclusion(duel: Duel) -> Conclusion:
    """The one record a duel's ending produces, without an LLM. Unmasked: the caller masks it."""
    res = duel.resolution or {}
    if res.get("error") == "undecryptable":
        raise DuelError("resolution is undecryptable")
    text = str(res.get("text") or "").strip()
    outcome = str(res.get("outcome") or ("room lost" if duel.lost else "not closed"))
    dissent = [str(d) for d in (res.get("dissent") or [])]
    agreed = bool(text) and outcome == "agreed" and res.get("peer_acknowledged") is True and not dissent
    lines = [text or "No conclusion was recorded."]
    if res.get("basis"):
        lines.append(f"Basis: {res['basis']}")
    lines.append(f"Duel outcome: {outcome}; concluded by {res.get('concluded_by_label') or '-'}; "
                 f"participants: {', '.join(duel.participants) or '-'}")
    lines += [f"Dissent: {d}" for d in dissent]
    title = text.split("\n")[0] if agreed else f"Open question: {duel.topic}"
    return Conclusion(
        type="Decision" if agreed else "Task", title=title[:TITLE_CHARS], body="\n\n".join(lines),
        quote=text or duel.topic,
        event_id=duel.closed_event_id if text and duel.closed_event_id else duel.topic_event_id,
    )
