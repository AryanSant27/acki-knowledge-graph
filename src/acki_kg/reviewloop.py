"""Terminal review loop over the human review queue (``acki review``).

Shows masked text only. The one exception is the explicit, human-initiated ``o`` action, which
reads the ORIGINAL turn from the transcript (if it still exists) and shows it; it is never written
anywhere. Every action goes through Store methods, so it lands in events/status_history.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from .config import get_settings
from .reader import read_transcript
from .scanner import scan
from .store import NodeRow, Store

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
        lines.append(f'quote (masked): "{p.quote}"  [session {p.session_id}, turn {p.turn_uuid}]')
    return "\n".join(lines)


def _show_original(store: Store, node: NodeRow, show: Callable[[str], None], projects_dir: Path | None) -> None:
    found_any = False
    for p in store.provenance_for(node.id):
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
    title = ask("new title (blank keeps current): ").strip() or node.title
    body = ask("new body (blank keeps current): ").strip() or node.body
    if (title, body) == (node.title, node.body):
        show("no change")
        return False
    kinds = sorted({f.kind for f in scan(title) + scan(body)})
    if kinds:
        show(f"edit refused: new text still contains flagged content ({', '.join(kinds)}); old text kept")
        return False
    store.update_node_text(node.id, title, body, actor=ACTOR, project_id=project_id)
    show("text updated")
    return True


def _review_one(store: Store, project_id: str, node: NodeRow, index: int, total: int, *,
                ask: Callable[[str], str], show: Callable[[str], None], projects_dir: Path | None) -> None:
    show(_render(store, node, index, total))
    while True:
        try:
            choice = ask("action [a/r/e/v/o/s/q]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            raise _Quit from None
        if choice == "a":
            if node.status == "validated":  # a human validation is never downgraded by approve
                show("already validated; press r to reject or s to skip")
                continue
            store.set_status(node.id, "supported", actor=ACTOR, reason="human_approved")
            show("approved -> supported")
            return
        if choice == "r":
            store.set_status(node.id, "rejected", actor=ACTOR, reason="human_rejected")
            show("rejected")
            return
        if choice == "v":
            store.set_status(node.id, "validated", actor=ACTOR, reason="human_validated")
            show("validated")
            return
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


def review_loop(
    store: Store,
    project_id: str,
    *,
    ask: Callable[[str], str],
    show: Callable[[str], None],
    projects_dir: Path | None = None,
) -> None:
    queue = store.review_queue(project_id)
    if not queue:
        show("review queue is empty; nothing to review")
        return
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
