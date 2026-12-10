"""Terminal review loop over the human review queue (``acki review``).

Shows masked text only. The one exception is the explicit, human-initiated ``o`` action, which
reads the ORIGINAL turn from the transcript (if it still exists) and shows it; it is never written
anywhere. Every action goes through Store methods, so it lands in events/status_history.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from . import review_actions
from .config import get_settings
from .reader import read_transcript
from .store import EdgeRow, MatchRow, NodeRow, Store
from .types import DUEL_SESSION_PREFIX, Provenance, is_duel_session

ACTOR = "human:cli"
GONE = "original transcript no longer available; deciding on masked text only"
HELP = ("actions: [a]pprove  [r]eject  [e]dit text  [v]alidate  [o]riginal span  [s]kip  [q]uit")
_SAFE_SESSION_ID = re.compile(r"^[A-Za-z0-9_.\-]{1,128}$")
_MARKER_KIND = re.compile(r"\[REDACTED:([a-z_]{1,32})\]")


class _Quit(Exception):
    pass


def search_claude_projects(session_id: str, projects_dir: Path | None = None) -> Path | None:
    """<projects_dir>/*/<session_id>.jsonl, or None. Ids with path/glob characters are never globbed."""
    if not _SAFE_SESSION_ID.match(session_id) or not session_id.strip("."):
        return None
    base = Path(projects_dir) if projects_dir is not None else get_settings().claude_projects_dir
    if not base.is_dir():
        return None
    for p in sorted(base.glob(f"*/{session_id}.jsonl")):
        if p.is_file():
            return p
    return None


def find_transcript(store: Store, session_id: str, projects_dir: Path | None = None) -> Path | None:
    """Locate a session's transcript: the queued path first, then the Claude projects dir."""
    q = store.queued_session(session_id)
    if q is not None and q.transcript_path and Path(q.transcript_path).is_file():
        return Path(q.transcript_path)
    return search_claude_projects(session_id, projects_dir)


def _said(p: Provenance) -> str:
    return f"said {p.said_at[:10] if p.said_at else 'date unknown'}"


def _render(store: Store, node: NodeRow, index: int, total: int) -> str:
    prov = store.provenance_for(node.id)
    text = node.title + "\n" + node.body + "\n" + "\n".join(p.quote for p in prov)
    kinds = sorted(set(_MARKER_KIND.findall(text)))
    flags = []
    if node.needs_human:
        flags.append("needs_human (sensitive content was flagged and masked; publishing needs care)")
    if kinds:
        flags.append("masked: " + ", ".join(kinds))
    conf = "-" if node.confidence is None else f"{node.confidence:.2f}"
    lines = [
        f"--- [{index}/{total}] {node.type} {node.id}",
        f"status: {node.status}   confidence: {conf}",
        f"flags: {'; '.join(flags) if flags else 'none'}",
        f"title: {node.title}",
        f"body:  {node.body}",
    ]
    for p in prov:
        lines.append(f'quote (masked): "{p.quote}"  [session {p.session_id}, turn {p.turn_uuid}, {_said(p)}]')
    return "\n".join(lines)


def _show_original(store: Store, node: NodeRow, show: Callable[[str], None], projects_dir: Path | None) -> None:
    found_any = False
    for p in store.provenance_for(node.id):
        if is_duel_session(p.session_id):
            room = p.session_id.removeprefix(DUEL_SESSION_PREFIX)
            show(f"[{p.session_id}] original is in {get_settings().duel_sessions_dir / room / 'transcript.md'}")
            continue
        path = find_transcript(store, p.session_id, projects_dir)
        text = None
        if path is not None:
            try:
                turns = read_transcript(path).turns
            except OSError:
                turns = []
            text = next((t.text for t in turns if t.uuid == p.turn_uuid), None)
        if text is None:
            show(f"[session {p.session_id}, turn {p.turn_uuid}] {GONE}")
        else:
            found_any = True
            show(f"[session {p.session_id}, turn {p.turn_uuid}] ORIGINAL (unmasked, not stored):\n{text}")
    store.log_review_action(node.id, "view_original", actor=ACTOR, detail={"found": found_any})


def _edit(store: Store, project_id: str, node: NodeRow, ask: Callable[[str], str],
          show: Callable[[str], None]) -> bool:
    """Returns True if the text was changed."""
    title = ask("new title (blank keeps current): ").strip() or None
    body = ask("new body (blank keeps current): ").strip() or None
    result = review_actions.edit_node(store, project_id, node.id, title, body, actor=ACTOR)
    show(result.message)
    return result.ok and result.message == "text updated"


def _review_one(store: Store, project_id: str, node: NodeRow, index: int, total: int, *,
                ask: Callable[[str], str], show: Callable[[str], None], projects_dir: Path | None) -> None:
    show(_render(store, node, index, total))
    while True:
        try:
            choice = ask("action [a/r/e/v/o/s/q]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            raise _Quit from None
        if choice in ("a", "r", "v"):
            decide = {"a": review_actions.approve_node, "r": review_actions.reject_node,
                      "v": review_actions.validate_node}[choice]
            result = decide(store, project_id, node.id, actor=ACTOR)
            show(result.message)
            if result.ok:
                return
            continue
        if choice == "e":
            try:
                changed = _edit(store, project_id, node, ask, show)
            except (EOFError, KeyboardInterrupt):
                raise _Quit from None
            if changed:
                fresh = store.get_node(node.id)
                if fresh is not None:
                    node = fresh
                show(_render(store, node, index, total))
            continue
        if choice == "o":
            _show_original(store, node, show, projects_dir)
            continue
        if choice == "s":
            store.log_review_action(node.id, "skip", actor=ACTOR)
            return
        if choice == "q":
            store.log_review_action(node.id, "quit", actor=ACTOR)
            raise _Quit
        show(HELP)


EDGE_HELP = "actions: [a]pprove  [r]eject  [s]kip  [q]uit"


def _render_edge(store: Store, edge: EdgeRow, index: int, total: int) -> str:
    src, dst = store.get_node(edge.src_id), store.get_node(edge.dst_id)
    s_txt = f"[{src.type}] {src.title}" if src else edge.src_id
    d_txt = f"[{dst.type}] {dst.title}" if dst else edge.dst_id
    lines = [f"--- [{index}/{total}] relationship {edge.id}: {edge.type}", f"from: {s_txt}", f"to:   {d_txt}"]
    for p in store.provenance_for(edge.id):
        lines.append(f'quote (masked): "{p.quote}"  [session {p.session_id}, turn {p.turn_uuid}, {_said(p)}]')
    if edge.type == "SUPERSEDES" and dst is not None:
        lines.append(f"approving confirms the supersession: it marks '{dst.title}' as superseded")
    return "\n".join(lines)


def _review_edges(store: Store, project_id: str, edges: list[EdgeRow], *, ask: Callable[[str], str],
                  show: Callable[[str], None]) -> bool:
    """False if the reviewer stopped."""
    show(f"{len(edges)} relationship(s) to review. {EDGE_HELP}")
    for i, listed in enumerate(edges, 1):
        edge = store.get_edge(listed.id)
        if edge is None or edge.project_id != project_id or edge.status != "unverified":
            continue
        show(_render_edge(store, edge, i, len(edges)))
        while True:
            try:
                choice = ask("action [a/r/s/q]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                show("review stopped")
                return False
            if choice in ("a", "r"):
                if choice == "r":
                    result = review_actions.reject_edge(store, project_id, edge.id, actor=ACTOR)
                elif edge.type == "SUPERSEDES":
                    result = review_actions.confirm_supersession(store, project_id, edge.id, actor=ACTOR)
                else:
                    result = review_actions.approve_edge(store, project_id, edge.id, actor=ACTOR)
                show(result.message)
                if result.ok:
                    break
                continue
            if choice == "s":
                store.log_review_action(edge.id, "skip", actor=ACTOR)
                break
            if choice == "q":
                store.log_review_action(edge.id, "quit", actor=ACTOR)
                show("review stopped")
                return False
            show(EDGE_HELP)
    show("end of relationship review")
    return True


MATCH_HELP = "actions: [a] same thing, merge  [r] keep separate  [s]kip  [q]uit"


def _render_match(store: Store, match: MatchRow, index: int, total: int) -> str:
    lines = [f"--- [{index}/{total}] possibly the same thing"]
    for node_id in (match.node_id, match.target_id):
        node = store.get_node(node_id)
        if node is None:
            continue
        lines += [f"[{node.type}] {node.title}", f"body:  {node.body}"]
        for p in store.provenance_for(node.id):
            lines.append(f'quote (masked): "{p.quote}"  [session {p.session_id}, turn {p.turn_uuid}, {_said(p)}]')
    return "\n".join(lines)


def _review_matches(store: Store, project_id: str, *, ask: Callable[[str], str],
                    show: Callable[[str], None]) -> None:
    listed = store.pending_matches(project_id)
    show(f"{len(listed)} proposed match(es) to review. {MATCH_HELP}")
    for i, item in enumerate(listed, 1):
        # re-read: an earlier merge can change or settle a later proposal
        match = next((m for m in store.pending_matches(project_id) if m.id == item.id), None)
        if match is None:
            continue
        show(_render_match(store, match, i, len(listed)))
        while True:
            try:
                choice = ask("action [a/r/s/q]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                show("review stopped")
                return
            if choice in ("a", "r"):
                decide = review_actions.confirm_match if choice == "a" else review_actions.reject_match
                result = decide(store, project_id, match.id, actor=ACTOR)
                show(result.message)
                if result.ok:
                    break
                continue
            if choice == "s":
                store.log_review_action(match.node_id, "skip", actor=ACTOR)
                break
            if choice == "q":
                store.log_review_action(match.node_id, "quit", actor=ACTOR)
                show("review stopped")
                return
            show(MATCH_HELP)
    show("end of match review")


def review_loop(
    store: Store,
    project_id: str,
    *,
    ask: Callable[[str], str],
    show: Callable[[str], None],
    projects_dir: Path | None = None,
) -> None:
    queue = store.review_queue(project_id)
    edges = store.pending_edges(project_id)
    if not queue and not edges and not store.pending_matches(project_id):
        show("review queue is empty; nothing to review")
        return
    if queue:
        show(f"{len(queue)} record(s) to review. {HELP}")
        for i, node in enumerate(queue, 1):
            current = store.get_node(node.id)
            if current is None or current.project_id != project_id:
                continue
            try:
                _review_one(store, project_id, current, i, len(queue), ask=ask, show=show, projects_dir=projects_dir)
            except _Quit:
                show("review stopped")
                return
        show("end of review queue")
    if edges and not _review_edges(store, project_id, store.pending_edges(project_id), ask=ask, show=show):
        return
    if store.pending_matches(project_id):
        _review_matches(store, project_id, ask=ask, show=show)
