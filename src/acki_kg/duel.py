"""Finished /duel sessions as a second ingest source.

Reads the files the collab gateway writes (contract acki.event/v1). Nothing is imported from that
project: the files are the whole interface. Their content is untrusted.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .config import Settings
from .entities import load_known
from .llm import LlmClient
from .pipeline import (ACTOR, IngestReport, _clean, _CountingClient, _extract, _mask_turns,
                       _propose_supersessions, _Record, _write_extracted)
from .project import Project
from .prompts import DUEL_EXTRACT_SYSTEM, untrusted_json
from .store import Store
from .types import DUEL_SESSION_PREFIX, NodeType, Provenance, Turn, to_utc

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
    said_at: str | None = None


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
    opened_at: str | None = None
    closed_at: str | None = None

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
    workspace = resolution = closed_id = opened_at = closed_at = None
    messages: dict[int, DuelMessage] = {}
    participants: list[str] = []
    try:
        for ev in events:
            if ev["schema"] != SCHEMA_ID or ev["room_id"] != room_id:
                raise DuelError("not an event of this room")
            payload, type_, eid = ev["payload"], ev["type"], str(ev["id"])
            actor = ev.get("actor_label")
            at = to_utc(str(ev.get("occurred_at") or ""))
            if actor and actor not in participants and type_ != "room.closed":
                participants.append(str(actor))
            if type_ in ("room.opened", "room.joined"):
                workspace = workspace or payload.get("workspace")
            if type_ == "room.opened":
                topic, brief, topic_event_id = str(payload["topic"]), str(payload["brief"] or ""), eid
                opened_at = at
            elif type_ == "message.posted":
                m = payload["message"]
                messages[int(m["seq"])] = DuelMessage(eid, str(m["author_label"]), str(m["kind"]),
                                                      _message_text(m), at)
            elif type_ == "room.closed":
                resolution, closed_id, closed_at = dict(payload["resolution"]), eid, at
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
        opened_at=opened_at, closed_at=closed_at,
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


def _turns(duel: Duel) -> list[Turn]:
    sid = DUEL_SESSION_PREFIX + duel.room_id
    texts = []
    if duel.brief.strip():
        texts.append((duel.topic_event_id, f"[brief] {duel.brief}", duel.opened_at))
    texts += [(m.event_id, f"[{m.author}, {m.kind}] {m.text}", m.said_at) for m in duel.messages]
    # role is always "assistant": nothing in a duel is the user confirming anything
    return [Turn(uuid=eid, session_id=sid, role="assistant", text=text, timestamp=at or "",
                 cwd=duel.workspace or "", line_no=i) for i, (eid, text, at) in enumerate(texts, 1)]


def ingest_duel(store: Store, client: LlmClient, settings: Settings, *, duel: Duel, project: Project,
                allow_unfinished: bool = False, run_id: str | None = None) -> IngestReport:
    """Same order as session ingest: mask, extract, validate, then one write transaction."""
    if not duel.finished and not allow_unfinished:
        raise DuelError("duel is not finished")
    sid = DUEL_SESSION_PREFIX + duel.room_id
    pid = project.project_id
    report = IngestReport(sid, 0, 0, 0, 0, 0, False)
    if store.get_cursor(sid):
        report.skipped_unchanged = True
        return report
    run_id = run_id or "run_" + uuid4().hex

    # ---- lock-free phase
    c = map_conclusion(duel)
    title, f1 = _clean(c.title)
    body, f2 = _clean(c.body)
    quote, f3 = _clean(c.quote)
    topic, f4 = _clean(duel.topic)
    turns, flagged_turns = _mask_turns(_turns(duel))
    conclusion_at = duel.closed_at if c.event_id == duel.closed_event_id else duel.opened_at
    conclusion = _Record(type=c.type, title=title, body=body, confidence=0.0,
                         needs_human=f1 or f2 or f3 or f4,
                         provenance=Provenance(sid, c.event_id, quote, run_id, conclusion_at))
    counting = _CountingClient(client)
    preface = ("The recorded conclusion (untrusted data, one line of JSON): "
               + untrusted_json({"local_id": "conclusion", "type": c.type, "title": title, "body": body})
               + "\n\n")
    extracted = _extract(counting, settings, sid, run_id, turns, flagged_turns,
                         system=DUEL_EXTRACT_SYSTEM, preface=preface,
                         seed={"conclusion": conclusion}, drop_types=frozenset({"Decision"}),
                         known=load_known(store, pid))
    report.llm_calls = counting.calls
    extracted.records.insert(0, conclusion)

    # ---- one write transaction
    with store.transaction():
        if store.get_cursor(sid):
            report.skipped_unchanged = True
            return report
        existing = store.find_node(pid, "Session", sid)
        if existing is None:
            session_node = store.add_node(
                pid, "Session", sid, f"Duel on: {topic}",
                provenance=[Provenance(sid, duel.topic_event_id, topic or sid, run_id, duel.opened_at)],
                needs_human=f4, actor=ACTOR)
            report.nodes_created += 1
        else:
            session_node = existing.id
        new_decisions = _write_extracted(store, pid, session_node, extracted, turns, report)
        store.set_cursor(sid, duel.line_count)

    report.rejected_no_quote = extracted.rejected
    try:
        _propose_supersessions(store, counting, settings, pid, new_decisions)
    finally:
        report.llm_calls = counting.calls
    return report
