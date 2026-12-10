"""Human review decisions, shared by the terminal loop (``acki review``) and the web viewer.

One implementation of the rules, so the two entry points can never drift apart. Every function
checks that the actor is a human, that the record belongs to the project, and that the
decision is allowed from the record's current status, then writes only through Store methods
(``status_history`` / ``events``). Refusals are returned as ``ActionResult``; unexpected
exceptions propagate (a failing multi-step action rolls back as a whole).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .scanner import scan
from .store import HUMAN_ACTOR_PREFIX, EdgeRow, MatchRow, NodeRow, Store

Code = Literal["ok", "not_found", "wrong_project", "refused", "conflict"]
_DONE = ("rejected", "superseded")  # terminal statuses: no further decisions
STRUCTURAL_EDGE = "MADE_IN"


@dataclass(frozen=True)
class ActionResult:
    ok: bool
    code: Code
    message: str


def _ok(message: str) -> ActionResult:
    return ActionResult(True, "ok", message)


def _no(code: Code, message: str) -> ActionResult:
    return ActionResult(False, code, message)


def _human(actor: str) -> ActionResult | None:
    if not actor.startswith(HUMAN_ACTOR_PREFIX):
        return _no("refused", "only human review actors may decide")
    return None


def _node(store: Store, project_id: str, node_id: str) -> tuple[NodeRow | None, ActionResult | None]:
    node = store.get_node(node_id)
    if node is None:
        return None, _no("not_found", "record not found")
    if node.project_id != project_id:
        return None, _no("wrong_project", "record not found")
    return node, None


def _edge(store: Store, project_id: str, edge_id: str) -> tuple[EdgeRow | None, ActionResult | None]:
    edge = store.get_edge(edge_id)
    if edge is None:
        return None, _no("not_found", "relationship not found")
    if edge.project_id != project_id:
        return None, _no("wrong_project", "relationship not found")
    return edge, None


def _set_node(store: Store, project_id: str, node_id: str, actor: str, to_status: str, reason: str,
              message: str, allowed: tuple[str, ...]) -> ActionResult:
    if (bad := _human(actor)) is not None:
        return bad
    with store.transaction():
        node, err = _node(store, project_id, node_id)
        if err is not None or node is None:
            return err or _no("not_found", "record not found")
        if node.status not in allowed:
            return _no("refused", _status_refusal(node.status, to_status))
        store.set_status(node.id, to_status, actor=actor, reason=reason)  # type: ignore[arg-type]
    return _ok(message)


def _status_refusal(status: str, to_status: str) -> str:
    if status == "validated":
        return "already validated; press r to reject or s to skip"
    return f"record is {status}; no action"


def approve_node(store: Store, project_id: str, node_id: str, *, actor: str) -> ActionResult:
    return _set_node(store, project_id, node_id, actor, "supported", "human_approved",
                     "approved -> supported", ("unverified", "supported"))


def reject_node(store: Store, project_id: str, node_id: str, *, actor: str) -> ActionResult:
    return _set_node(store, project_id, node_id, actor, "rejected", "human_rejected",
                     "rejected", ("unverified", "supported", "validated", "superseded"))


def validate_node(store: Store, project_id: str, node_id: str, *, actor: str) -> ActionResult:
    # validated -> validated is a deliberate re-affirmation (it records a human decision, which is how
    # a re-flagged validated record leaves the queue); approve never downgrades a validation.
    return _set_node(store, project_id, node_id, actor, "validated", "human_validated",
                     "validated", ("unverified", "supported", "validated"))


def edit_node(store: Store, project_id: str, node_id: str, title: str | None, body: str | None,
              *, actor: str) -> ActionResult:
    """Edit title/body (``None`` keeps the current value). Refuses text that still contains a scanner
    flag; an edit alone is not a decision (the node stays in the review queue)."""
    if (bad := _human(actor)) is not None:
        return bad
    node, err = _node(store, project_id, node_id)
    if err is not None or node is None:
        return err or _no("not_found", "record not found")
    if node.status == "rejected":  # a superseded record may still be redacted
        return _no("refused", _status_refusal(node.status, node.status))
    new_title = node.title if title is None else title
    new_body = node.body if body is None else body
    if (new_title, new_body) == (node.title, node.body):
        return _ok("no change")
    if not new_title.strip() or not new_body.strip():
        return _no("refused", "title and body must be non-empty")
    kinds = sorted({f.kind for f in scan(new_title) + scan(new_body)})
    if kinds:
        return _no("refused", f"edit refused: new text still contains flagged content ({', '.join(kinds)}); old text kept")
    store.update_node_text(node.id, new_title, new_body, actor=actor, project_id=project_id)
    return _ok("text updated")


def _pending_problem(store: Store, edge: EdgeRow) -> str | None:
    if edge.type == STRUCTURAL_EDGE:
        return "structural links are not reviewed"
    if edge.status != "unverified":
        return f"relationship is already {edge.status}"
    for end in (store.get_node(edge.src_id), store.get_node(edge.dst_id)):
        if end is None or end.status == "rejected":
            return "a record this relationship connects is rejected"
    return None


def _decide_edge(store: Store, project_id: str, edge_id: str, actor: str, to_status: str,
                 reason: str, message: str) -> ActionResult:
    if (bad := _human(actor)) is not None:
        return bad
    with store.transaction():
        edge, err = _edge(store, project_id, edge_id)
        if err is not None or edge is None:
            return err or _no("not_found", "relationship not found")
        if to_status == "supported" and edge.type == "SUPERSEDES":
            return _no("refused", "supersedes relationships are confirmed with confirm supersession, "
                                  "which also marks the older decision superseded")
        if (problem := _pending_problem(store, edge)) is not None:
            return _no("refused", problem)
        store.set_status(edge.id, to_status, actor=actor, reason=reason)  # type: ignore[arg-type]
    return _ok(message)


def approve_edge(store: Store, project_id: str, edge_id: str, *, actor: str) -> ActionResult:
    return _decide_edge(store, project_id, edge_id, actor, "supported", "human_approved",
                        "relationship approved -> supported")


def reject_edge(store: Store, project_id: str, edge_id: str, *, actor: str) -> ActionResult:
    return _decide_edge(store, project_id, edge_id, actor, "rejected", "human_rejected",
                        "relationship rejected")


def _title(store: Store, node_id: str) -> str:
    node = store.get_node(node_id)
    return node.title if node else node_id


def _merge(store: Store, project_id: str, a_id: str, b_id: str, actor: str) -> ActionResult:
    try:
        survivor, merged = store.merge_entities(project_id, a_id, b_id, actor=actor)
    except ValueError as exc:
        return _no("refused", str(exc))
    return _ok(f"merged: '{_title(store, merged)}' is now part of '{_title(store, survivor)}'")


def merge(store: Store, project_id: str, a_id: str, b_id: str, *, actor: str) -> ActionResult:
    """Make two entities one (the older survives)."""
    if (bad := _human(actor)) is not None:
        return bad
    return _merge(store, project_id, a_id, b_id, actor)


def unmerge(store: Store, project_id: str, node_id: str, *, actor: str) -> ActionResult:
    if (bad := _human(actor)) is not None:
        return bad
    try:
        parent = store.unmerge_entity(project_id, node_id, actor=actor)
    except ValueError as exc:
        return _no("refused", str(exc))
    return _ok(f"unmerged: '{_title(store, node_id)}' is separate from '{_title(store, parent)}' again")


def _proposed(store: Store, project_id: str, match_id: str) -> tuple[MatchRow | None, ActionResult | None]:
    match = store.get_match(match_id)
    if match is None:
        return None, _no("not_found", "proposed match not found")
    if match.project_id != project_id:
        return None, _no("wrong_project", "proposed match not found")
    if match.status != "proposed":
        return None, _no("conflict", f"this match is already {match.status}")
    return match, None


def confirm_match(store: Store, project_id: str, match_id: str, *, actor: str) -> ActionResult:
    """The two entities are the same thing: merge them."""
    if (bad := _human(actor)) is not None:
        return bad
    with store.transaction():
        match, err = _proposed(store, project_id, match_id)
        if err is not None or match is None:
            return err or _no("not_found", "proposed match not found")
        result = _merge(store, project_id, match.node_id, match.target_id, actor)
        if result.ok:
            store.set_match_status(match.id, "confirmed", actor=actor)
    return result


def reject_match(store: Store, project_id: str, match_id: str, *, actor: str) -> ActionResult:
    """They are different things; the pair is never proposed again."""
    if (bad := _human(actor)) is not None:
        return bad
    with store.transaction():
        match, err = _proposed(store, project_id, match_id)
        if err is not None or match is None:
            return err or _no("not_found", "proposed match not found")
        store.set_match_status(match.id, "rejected", actor=actor)
    return _ok("kept separate")


def confirm_supersession(store: Store, project_id: str, edge_id: str, *, actor: str) -> ActionResult:
    """Confirm a SUPERSEDES edge (newer -> older): the edge becomes ``supported`` and the older decision
    ``superseded``, in one transaction. The newer decision's status is unchanged."""
    if (bad := _human(actor)) is not None:
        return bad
    with store.transaction():  # BEGIN IMMEDIATE: the checks below see the state we then write
        edge, err = _edge(store, project_id, edge_id)
        if err is not None or edge is None:
            return err or _no("not_found", "relationship not found")
        if edge.type != "SUPERSEDES":
            return _no("refused", "not a supersedes relationship")
        if edge.status == "supported":
            return _no("conflict", "this supersession is already confirmed")
        if edge.status != "unverified":
            return _no("refused", f"relationship is already {edge.status}")
        new, old = store.get_node(edge.src_id), store.get_node(edge.dst_id)
        if new is None or old is None or new.id == old.id:
            return _no("refused", "a decision cannot supersede itself")
        if new.type != "Decision" or old.type != "Decision":
            return _no("refused", "only a decision can supersede another decision")
        if "rejected" in (new.status, old.status):
            return _no("refused", "a record this relationship connects is rejected")
        if old.status == "superseded":
            return _no("conflict", f"'{old.title}' is already superseded")
        store.set_status(edge.id, "supported", actor=actor, reason="supersession_confirmed")
        store.set_status(old.id, "superseded", actor=actor, reason=f"supersession_confirmed:{edge.id}")
    return _ok(f"supersession confirmed: '{old.title}' is now superseded by '{new.title}'")
