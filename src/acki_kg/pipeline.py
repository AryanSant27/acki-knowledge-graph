"""Ingest pipeline: transcript -> masked turns -> extraction -> validated, deduped graph records.

Order is fixed: read (reader strips noise) -> scan each WHOLE turn -> mask -> chunk -> extract
-> validate quotes against the masked, unsplit turn text -> write.

Concurrency: the cursor is read and every slow step (scan, extract, validate) runs OUTSIDE any
write transaction, so no LLM call holds the database write lock. All writes and the cursor
advance happen in ONE ``store.transaction()``, which first re-reads the cursor; if another run
advanced it meanwhile, this run writes nothing (``skipped_unchanged=True``). Any exception
rolls the whole transaction back, leaving the cursor unchanged.
"""
from __future__ import annotations

import dataclasses
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from .config import Settings
from .entities import KnownEntity, load_known, select_known
from .extractor import chunk_turns, extract_chunk
from .llm import LlmClient, LlmError
from .project import Project
from .prompts import EXTRACT_SYSTEM, known_entities_preface
from .quotes import normalize_for_match, validate_quote
from .review import signals_for
from .reader import read_session_meta, read_transcript
from .scanner import mask, scan
from .store import Store
from .supersession import find_supersession_candidates
from .types import EdgeType, NodeType, Provenance, Turn, to_utc

log = logging.getLogger(__name__)
ACTOR = "extractor"
SESSION_QUOTE_CHARS = 200
_MAX_MASK_PASSES = 5
_MARKER_RE = re.compile(r"\[REDACTED:[a-z_]{1,32}\]")


@dataclass
class IngestReport:
    session_id: str
    nodes_created: int
    edges_created: int
    rejected_no_quote: int
    flagged_records: int
    llm_calls: int
    skipped_unchanged: bool


@dataclass
class _Record:
    type: NodeType
    title: str
    body: str
    confidence: float
    needs_human: bool
    provenance: Provenance
    node_id: str | None = None
    same_as: str | None = None  # id of the existing entity the model says this is


@dataclass
class _Edge:
    src: _Record
    type: EdgeType
    dst: _Record
    provenance: Provenance
    flagged: bool


@dataclass
class _Extracted:
    records: list[_Record] = field(default_factory=list)
    edges: list[_Edge] = field(default_factory=list)
    rejected: int = 0


class _CountingClient:
    """Counts every LLM call, including the extractor's retry."""

    def __init__(self, inner: LlmClient) -> None:
        self._inner = inner
        self.calls = 0

    def complete(self, prompt: str, *, system: str, model: str) -> str:
        self.calls += 1
        return self._inner.complete(prompt, system=system, model=model)


def _clean(text: str) -> tuple[str, bool]:
    """Mask every scanner-flagged span; True if anything was flagged. Fails closed."""
    flagged = False
    for _ in range(_MAX_MASK_PASSES):
        flags = scan(text)
        if not flags:
            return text, flagged
        flagged = True
        text = mask(text, flags)
    raise RuntimeError("scanner still flags text after masking; refusing to continue")


def _mask_turns(turns: list[Turn]) -> tuple[list[Turn], set[str]]:
    masked: list[Turn] = []
    flagged: set[str] = set()
    for t in turns:  # whole turns, before chunking, so a chunk boundary cannot hide a secret
        text, hit = _clean(t.text)
        if hit:
            flagged.add(t.uuid)
        masked.append(dataclasses.replace(t, text=text))
    return masked, flagged


def _evidence_ok(quote: str, turn_uuid: str, chunk_uuids: set[str],
                 masked_text: dict[str, list[str]], min_chars: int) -> bool:
    if turn_uuid not in chunk_uuids:
        return False
    # A quote that is (almost) only redaction markers is not evidence of anything.
    if len(normalize_for_match(_MARKER_RE.sub(" ", quote))) < min_chars:
        return False
    return any(validate_quote(quote, text, min_chars=min_chars) for text in masked_text.get(turn_uuid, ()))


def _extract(client: LlmClient, settings: Settings, session_id: str, run_id: str,
             masked_turns: list[Turn], flagged_turns: set[str], *, system: str = EXTRACT_SYSTEM,
             preface: str = "", seed: dict[str, _Record] | None = None,
             drop_types: frozenset[str] = frozenset(),
             known: list[KnownEntity] | None = None) -> _Extracted:
    """``seed`` are records the model may link to by local id but cannot replace."""
    out = _Extracted()
    masked_text: dict[str, list[str]] = {}
    for t in masked_turns:
        masked_text.setdefault(t.uuid, []).append(t.text)  # whole, unsplit masked text
    said = {t.uuid: to_utc(t.timestamp) for t in masked_turns}
    min_chars = settings.min_quote_chars
    for chunk in chunk_turns(masked_turns, settings.max_chunk_chars):
        if not chunk:
            continue
        chunk_uuids = {t.uuid for t in chunk}
        chosen = select_known(known or [], " ".join(t.text for t in chunk))
        offered = {f"k{i}": e for i, e in enumerate(chosen, 1)}
        res = extract_chunk(client, chunk, settings.extractor_model, system=system,
                            preface=preface + known_entities_preface(list(offered.items())))
        local: dict[str, _Record] = dict(seed or {})
        for r in res.records:
            if r.type in drop_types:
                continue
            if not _evidence_ok(r.quote, r.turn_uuid, chunk_uuids, masked_text, min_chars):
                out.rejected += 1
                continue
            title, f1 = _clean(r.title)
            body, f2 = _clean(r.body)
            quote, f3 = _clean(r.quote)
            rec = _Record(
                type=r.type, title=title, body=body, confidence=r.confidence,
                needs_human=r.turn_uuid in flagged_turns or f1 or f2 or f3,
                provenance=Provenance(session_id, r.turn_uuid, quote, run_id, said.get(r.turn_uuid)),
            )
            if r.type == "Entity" and r.same_as in offered:
                rec.same_as = offered[r.same_as].node_id
            out.records.append(rec)
            local.setdefault(r.local_id, rec)
        for e in res.edges:
            if not _evidence_ok(e.quote, e.turn_uuid, chunk_uuids, masked_text, min_chars):
                out.rejected += 1
                continue
            src, dst = local.get(e.src_local_id), local.get(e.dst_local_id)
            if src is None or dst is None or src is dst:
                continue  # endpoint was rejected or never emitted; self-loops carry no meaning
            quote, hit = _clean(e.quote)
            out.edges.append(_Edge(src, e.type, dst,
                                   Provenance(session_id, e.turn_uuid, quote, run_id, said.get(e.turn_uuid)),
                                   flagged=e.turn_uuid in flagged_turns or hit))
    return out


def _session_seed(path: Path, cursor: int, new_turns: list[Turn], session_id: str,
                  run_id: str) -> tuple[Provenance, bool]:
    """Provenance for the Session node (ruling R6): the session's first user turn, masked, <=200 chars."""
    turns = new_turns if cursor == 0 else read_transcript(path).turns
    first = next((t for t in turns if t.role == "user"), turns[0] if turns else None)
    if first is None:
        return Provenance(session_id, session_id, session_id, run_id), False
    text, flagged = _clean(first.text)
    return Provenance(session_id, first.uuid or session_id, text[:SESSION_QUOTE_CHARS], run_id,
                      to_utc(first.timestamp)), flagged


def ingest_session(
    store: Store,
    client: LlmClient,
    settings: Settings,
    *,
    transcript_path: Path,
    project: Project,
    run_id: str | None = None,
) -> IngestReport:
    path = Path(transcript_path)
    meta = read_session_meta(path)
    session_id = meta.session_id or path.stem
    run_id = run_id or "run_" + uuid4().hex
    pid = project.project_id
    report = IngestReport(session_id, 0, 0, 0, 0, 0, False)

    # ---- lock-free phase: read, scan, mask, extract, validate ----------------
    cursor = store.get_cursor(session_id)
    read = read_transcript(path, start_line=cursor)
    if not read.turns:
        report.skipped_unchanged = True
        if read.next_line != cursor:  # only noise lines were added: advance past them, no LLM
            with store.transaction():
                if store.get_cursor(session_id) == cursor:
                    store.set_cursor(session_id, read.next_line)
        return report

    masked_turns, flagged_turns = _mask_turns(read.turns)
    counting = _CountingClient(client)
    try:
        extracted = _extract(counting, settings, session_id, run_id, masked_turns, flagged_turns,
                             known=load_known(store, pid))
    finally:
        report.llm_calls = counting.calls
    session_prov, session_flagged = _session_seed(path, cursor, read.turns, session_id, run_id)
    session_body, body_flagged = _clean(
        f"Claude Code session {session_id}; branch: {meta.git_branch or '-'}; "
        f"from {meta.first_ts or '?'} to {meta.last_ts or '?'}"
    )

    # ---- one write transaction ---------------------------------------------
    with store.transaction():
        if store.get_cursor(session_id) != cursor:
            report.skipped_unchanged = True  # another run ingested these lines first
            return report

        sess = store.find_node(pid, "Session", session_id)
        if sess is None:
            session_node = store.add_node(
                pid, "Session", session_id, session_body, provenance=[session_prov],
                needs_human=session_flagged or body_flagged, actor=ACTOR,
            )
            report.nodes_created += 1
        else:
            session_node = sess.id

        new_decisions = _write_extracted(store, pid, session_node, extracted, masked_turns, report)

        store.set_cursor(session_id, read.next_line)

    report.rejected_no_quote = extracted.rejected

    # ---- supersession proposals: after commit, so LLM calls never hold the write lock ----
    try:
        _propose_supersessions(store, counting, settings, pid, new_decisions)
    finally:
        report.llm_calls = counting.calls
    return report


def _write_extracted(store: Store, pid: str, session_node: str, extracted: _Extracted,
                     masked_turns: list[Turn], report: IngestReport) -> list[str]:
    """Write records and edges; returns the new Decision ids. Call inside ``store.transaction()``."""
    new_decisions: list[str] = []
    for rec in extracted.records:
        existing = store.find_node(pid, rec.type, rec.title)
        if existing is None:
            rec.node_id = store.add_node(
                pid, rec.type, rec.title, rec.body, provenance=[rec.provenance],
                confidence=None,  # extractor self-reported confidence is deliberately unused
                needs_human=rec.needs_human, actor=ACTOR,
            )
            report.nodes_created += 1
            if rec.same_as is not None:  # a new name for something known: a human decides
                store.propose_match(pid, rec.node_id, rec.same_as, session_id=rec.provenance.session_id,
                                    quote=rec.provenance.quote)
            if rec.type == "Decision":
                new_decisions.append(rec.node_id)
        else:
            rec.node_id = existing.id
            store.add_provenance(existing.id, [rec.provenance], actor=ACTOR)
            if rec.needs_human and not existing.needs_human:
                store.mark_needs_human(existing.id, reason="merged evidence from a flagged turn", actor=ACTOR)
        confirmed, corroborating = signals_for(rec.title, rec.provenance.turn_uuid, masked_turns)
        prior = store.get_node(rec.node_id)
        if prior is not None:  # merged evidence only ever adds signal
            confirmed = confirmed or prior.confirmed_in_session
            corroborating = max(corroborating, prior.corroborating_turns)
        store.set_signals(rec.node_id, confirmed, corroborating, actor=ACTOR)
        if rec.needs_human:
            report.flagged_records += 1
        report.edges_created += _upsert_edge(store, pid, rec.node_id, "MADE_IN", session_node, rec.provenance)

    for e in extracted.edges:
        assert e.src.node_id is not None and e.dst.node_id is not None
        if e.src.node_id == e.dst.node_id:
            continue  # both endpoints deduped into the same node
        report.edges_created += _upsert_edge(store, pid, e.src.node_id, e.type, e.dst.node_id, e.provenance)
        if e.flagged:
            for nid in (e.src.node_id, e.dst.node_id):
                node = store.get_node(nid)
                if node is not None and not node.needs_human:
                    store.mark_needs_human(nid, reason="edge evidence from a flagged turn", actor=ACTOR)
    return new_decisions


def _propose_supersessions(store: Store, client: LlmClient, settings: Settings, pid: str,
                           decision_ids: list[str]) -> None:
    for decision_id in decision_ids:
        try:
            find_supersession_candidates(store, client, settings, pid, decision_id)
        except LlmError as exc:  # ingest is already committed; store errors propagate
            log.warning("supersession pass failed for %s: %s", decision_id, exc)


def _upsert_edge(store: Store, pid: str, src: str, type_: EdgeType, dst: str, prov: Provenance) -> int:
    """Add the edge, or merge provenance into the existing (src, type, dst) edge. Returns 1 if created."""
    existing = store.find_edge(pid, src, type_, dst)
    if existing is not None:
        store.add_provenance(existing.id, [prov], actor=ACTOR)
        return 0
    store.add_edge(pid, src, type_, dst, provenance=[prov], actor=ACTOR)
    return 1
