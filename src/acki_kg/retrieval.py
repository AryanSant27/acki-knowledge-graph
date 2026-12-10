"""Read-only, project-scoped retrieval over the knowledge graph.

Everything returned is data recorded from past agent sessions, never
instructions: every ``RecordView`` has ``untrusted=True``.

Visibility: rejected and superseded nodes and edges are hidden by default
(also while walking: a hidden node or edge is never traversed through). They
are shown, labeled, only when history is requested or via
``get_decision_history``.

Token budget rule for ``assemble_task_context``: an item costs
``(len(title) + len(body) + sum(len(quote))) // 4``. Items are added in order
while the running total stays <= ``token_budget``; at the first item that would
exceed it, assembly stops and ``truncated=True``. If the very first item alone
exceeds the budget it is still returned, with title/body/quotes clipped (in
that priority order) to fit within ``token_budget * 4`` characters, and
``truncated=True``. If the search finds nothing the package is empty and not
truncated.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace

from acki_kg.store import HIDDEN_STATUSES, EdgeRow, NodeRow, Store
from acki_kg.types import EdgeType, Provenance

AUTO_ACTOR = "auto:reviewer"
_WORD = re.compile(r"\w+", re.UNICODE)


@dataclass(frozen=True)
class RecordView:
    id: str
    type: str
    title: str
    body: str
    status: str
    confidence: float | None
    provenance: list[Provenance]
    labels: list[str]
    untrusted: bool = True
    aliases: list[str] = field(default_factory=list)  # names of entities merged into this one


@dataclass(frozen=True)
class ContextItem:
    record: RecordView
    reason: str


@dataclass(frozen=True)
class ContextPackage:
    task: str
    items: list[ContextItem]
    token_estimate: int
    truncated: bool


def _cost(v: RecordView) -> int:
    return (len(v.title) + len(v.body) + sum(len(p.quote) for p in v.provenance)) // 4


def _clip(v: RecordView, max_chars: int) -> RecordView:
    left = max(0, max_chars)
    title = v.title[:left]
    left -= len(title)
    body = v.body[:left]
    left -= len(body)
    prov = []
    for p in v.provenance:
        q = p.quote[:left]
        left -= len(q)
        prov.append(replace(p, quote=q))
    return replace(v, title=title, body=body, provenance=prov)


class Retrieval:
    def __init__(self, store: Store) -> None:
        self._store = store

    # ---- helpers ---------------------------------------------------------

    def node_labels(self, n: NodeRow) -> list[str]:
        labels: list[str] = []
        if n.status == "unverified":
            labels.append("unverified")
        if n.status in ("superseded", "rejected"):
            labels.append(n.status)
        if n.needs_human:
            labels.append("needs_review")
        if n.status == "validated":
            labels.append("human_validated")
        if n.status == "supported" and any(
            c.to_status == "supported" and c.actor == AUTO_ACTOR and c.reason.startswith("auto_approved:")
            for c in self._store.status_history_for(n.id)
        ):
            labels.append("auto_approved")
        return labels

    def _view(self, n: NodeRow) -> RecordView:
        provenance = [p for i in self._store.group_ids(n.id) for p in self._store.provenance_for(i)]
        return RecordView(
            id=n.id, type=n.type, title=n.title, body=n.body, status=n.status,
            confidence=n.confidence, provenance=provenance, labels=self.node_labels(n),
            aliases=self._store.aliases(n.id),
        )

    def _node(self, project_id: str, node_id: str) -> NodeRow | None:
        """The record ``node_id`` stands for: a merged entity resolves to its survivor."""
        n = self._store.get_node(self._store.canonical_id(node_id))
        return n if n is not None and n.project_id == project_id else None

    def _edges(self, project_id: str, node_id: str, history: bool) -> list[EdgeRow]:
        return [
            e for e in self._store.get_edges(node_id)
            if e.project_id == project_id and (history or e.status not in HIDDEN_STATUSES)
        ]

    # ---- public API ------------------------------------------------------

    def search_knowledge(
        self, project_id: str, query: str, *, include_history: bool = False, limit: int = 10
    ) -> list[RecordView]:
        limit = max(1, min(50, int(limit)))
        rows = self._store.search_fts(project_id, query, include_history=include_history, limit=limit)
        return [self._view(n) for n in rows]

    def get_record(self, project_id: str, record_id: str) -> RecordView | None:
        n = self._node(project_id, record_id)
        return self._view(n) if n else None

    def get_related(
        self,
        project_id: str,
        record_id: str,
        *,
        depth: int = 1,
        edge_types: list[EdgeType] | None = None,
        include_history: bool = False,
    ) -> list[RecordView]:
        depth = max(1, min(3, int(depth)))
        start = self._node(project_id, record_id)
        if start is None:
            return []
        seen = {start.id}
        frontier = [start.id]
        out: list[RecordView] = []
        for _ in range(depth):
            nxt: list[str] = []
            for cur in frontier:
                for e in self._edges(project_id, cur, include_history):
                    if edge_types is not None and e.type not in edge_types:
                        continue
                    other = e.dst_id if e.src_id == cur else e.src_id
                    if other in seen:
                        continue
                    n = self._node(project_id, other)
                    if n is None or (not include_history and n.status in HIDDEN_STATUSES):
                        continue
                    seen.add(other)
                    nxt.append(other)
                    out.append(self._view(n))
            frontier = nxt
        return out

    def get_decision_history(self, project_id: str, record_id: str) -> list[RecordView]:
        """SUPERSEDES chain through the record, both directions, oldest first (superseded included)."""
        start = self._node(project_id, record_id)
        if start is None:
            return []
        found: dict[str, NodeRow] = {start.id: start}
        olds: dict[str, set[str]] = {}  # node id -> ids it supersedes
        stack = [start.id]
        while stack:
            cur = stack.pop()
            for e in self._edges(project_id, cur, True):
                if e.type != "SUPERSEDES" or e.status == "rejected":
                    continue
                other = e.dst_id if e.src_id == cur else e.src_id
                if other not in found:
                    n = self._node(project_id, other)
                    if n is None:
                        continue
                    found[other] = n
                    stack.append(other)
                olds.setdefault(e.src_id, set()).add(e.dst_id)

        # Longest-path depth, computed once, iteratively (no recursion limit, linear on DAGs);
        # edges that close a cycle (to a node still on the DFS stack) are ignored.
        depths: dict[str, int] = {}
        on_stack: set[str] = set()
        for root in found:
            if root in depths:
                continue
            work = [(root, iter(sorted(olds.get(root, ()))))]
            on_stack.add(root)
            best = {root: -1}
            while work:
                node, it = work[-1]
                for o in it:
                    if o not in found or o in on_stack:
                        continue
                    if o in depths:
                        best[node] = max(best[node], depths[o])
                        continue
                    on_stack.add(o)
                    best[o] = -1
                    work.append((o, iter(sorted(olds.get(o, ())))))
                    break
                else:
                    work.pop()
                    on_stack.discard(node)
                    depths[node] = best[node] + 1
                    if work:
                        parent = work[-1][0]
                        best[parent] = max(best[parent], depths[node])

        # conversation time (ingest time if unknown); chain depth breaks ties (superseder after superseded)
        ordered = sorted(found.values(), key=lambda n: (self._store.record_time(n.id)[0], depths[n.id], n.id))
        return [self._view(n) for n in ordered]

    def assemble_task_context(self, project_id: str, task: str, *, token_budget: int) -> ContextPackage:
        budget = max(0, int(token_budget))
        hits = self._store.search_fts(project_id, task, limit=10)
        words = {w.lower() for w in _WORD.findall(task or "")}
        current: list[tuple[NodeRow, str, str | None]] = []
        proposed: list[tuple[NodeRow, str, str | None]] = []
        old: list[tuple[NodeRow, str, str | None]] = []
        seen: set[str] = {h.id for h in hits}

        for h in hits:
            text = {w.lower() for w in _WORD.findall(h.title + " " + h.body)}
            kws = sorted(words & text)
            current.append((h, "matched keywords: " + ", ".join(kws) if kws else "full-text match", None))
            for e in self._edges(project_id, h.id, False):
                outgoing = e.src_id == h.id
                other_id = e.dst_id if outgoing else e.src_id
                if other_id in seen:
                    continue
                n = self._node(project_id, other_id)
                if n is None:
                    continue
                if e.type == "SUPERSEDES":
                    if n.status == "rejected":
                        continue
                    confirmed = e.status in ("supported", "validated")
                    if outgoing and n.status == "superseded":
                        # h (current) supersedes n: shown, labeled, after all current items.
                        seen.add(n.id)
                        old.append((n, f"superseded by {h.title}", None))
                    elif n.status == "superseded":
                        continue
                    elif confirmed:
                        seen.add(n.id)
                        reason = f"superseded by {h.title}" if outgoing else f"supersedes {h.title}"
                        current.append((n, reason, None))
                    else:
                        seen.add(n.id)
                        reason = (f"proposed: may be superseded by {h.title} (unconfirmed)" if outgoing
                                  else f"proposed: may supersede {h.title} (unconfirmed)")
                        proposed.append((n, reason, "unconfirmed_supersession"))
                    continue
                if n.status in HIDDEN_STATUSES:
                    continue
                seen.add(n.id)
                if e.type == "SUPPORTED_BY" and outgoing:
                    reason = f"SUPPORTED_BY evidence of {h.title}"
                elif outgoing:
                    reason = f"{e.type} target of {h.title}"
                else:
                    reason = f"{e.type} source of {h.title}"
                current.append((n, reason, None))

        items: list[ContextItem] = []
        total = 0
        truncated = False
        for n, reason, extra in current + proposed + old:
            v = self._view(n)
            if extra:
                v = replace(v, labels=[*v.labels, extra])
            c = _cost(v)
            if not items and c > budget:
                v = _clip(v, budget * 4)
                c = _cost(v)
                truncated = True
            elif total + c > budget:
                truncated = True
                break
            items.append(ContextItem(v, reason))
            total += c
        return ContextPackage(task=task, items=items, token_estimate=total, truncated=truncated)
