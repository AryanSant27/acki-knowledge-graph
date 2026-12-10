"""Read API for the viewer: pure functions returning JSON-serializable dicts.

Every string is the masked text exactly as stored (titles, bodies, quotes come from past sessions and
are untrusted: the front end must render them as text, never as markup). Every function is
project-scoped; a record or relationship of another project is treated as missing.
"""
from __future__ import annotations

from typing import Any, Literal

from ..retrieval import Retrieval
from ..store import EdgeRow, NodeRow, Store

DEFAULT_CAP = 500
_LIVE = ("unverified", "supported", "validated")  # shown without "history"
_REJECTED = "rejected"


def _node_dict(n: NodeRow, retrieval: Retrieval, pending: set[str]) -> dict[str, Any]:
    return {
        "id": n.id, "type": n.type, "title": n.title, "status": n.status,
        "labels": retrieval.node_labels(n), "needs_human": n.needs_human,
        "pending": n.id in pending, "confidence": n.confidence,
    }


def _edge_dict(e: EdgeRow, pending: set[str]) -> dict[str, Any]:
    return {"id": e.id, "src": e.src_id, "dst": e.dst_id, "type": e.type, "status": e.status,
            "pending": e.id in pending}


def _prov(store: Store, record_id: str) -> list[dict[str, str | None]]:
    return [{"session_id": p.session_id, "turn_uuid": p.turn_uuid, "quote": p.quote, "said_at": p.said_at}
            for p in store.provenance_for(record_id)]


def _history(store: Store, record_id: str) -> list[dict[str, Any]]:
    return [{"from_status": h.from_status, "to_status": h.to_status, "actor": h.actor,
             "reason": h.reason, "at": h.at} for h in store.status_history_for(record_id)]


def graph_payload(store: Store, project_id: str, *, filter: Literal["pending", "all"] = "pending",
                  history: bool = False, cap: int = DEFAULT_CAP) -> dict[str, Any]:
    retrieval = Retrieval(store)
    queue = store.review_queue(project_id)
    pend_edges = store.pending_edges(project_id)
    pending_nodes = {n.id for n in queue}
    pending_edge_ids = {e.id for e in pend_edges}
    universe = {n.id: n for n in store.list_nodes(project_id, statuses=None if history else _LIVE)}
    # Order: pending records (queue order), then everything else most recently updated first.
    first = [n.id for n in queue if n.id in universe]
    if filter == "all":
        scope = list(universe)
    else:
        base = set(first) | {x for e in pend_edges for x in (e.src_id, e.dst_id) if x in universe}
        near = store.neighbour_ids(project_id, base, include_history=history)
        wanted = base | {i for i in near if i in universe}
        scope = [i for i in universe if i in wanted]
    in_scope, in_first = set(scope), set(first)
    ordered = list(dict.fromkeys([i for i in first if i in in_scope] + [i for i in scope if i not in in_first]))
    cap = max(1, int(cap))
    shown = ordered[:cap]
    edges = store.list_edges_among(project_id, shown, statuses=None if history else list(_LIVE))
    return {
        "nodes": [_node_dict(universe[i], retrieval, pending_nodes) for i in shown],
        "edges": [_edge_dict(e, pending_edge_ids) for e in edges],
        "total_nodes": len(ordered), "shown_nodes": len(shown), "truncated": len(ordered) > len(shown),
        "pending_records": len(queue), "pending_relationships": len(pend_edges),
    }


def _matches(store: Store, project_id: str, record_id: str) -> list[dict[str, str]]:
    out = []
    for m in store.pending_matches(project_id):
        if record_id not in (m.node_id, m.target_id):
            continue
        other = store.get_node(m.target_id if record_id == m.node_id else m.node_id)
        if other is not None:
            out.append({"match_id": m.id, "other_id": other.id, "other_title": other.title, "quote": m.quote})
    return out


def record_payload(store: Store, retrieval: Retrieval, project_id: str, record_id: str) -> dict[str, Any] | None:
    view = retrieval.get_record(project_id, record_id)
    if view is None:
        return None
    record_id = view.id  # a merged entity is shown as its survivor
    node = store.get_node(record_id)
    if node is None:
        return None
    merged = [store.get_node(i) for i in store.group_ids(record_id)[1:]]
    connections = []
    for e in store.get_edges(record_id):
        if e.project_id != project_id:
            continue
        out = e.src_id == record_id
        other = store.get_node(e.dst_id if out else e.src_id)
        connections.append({
            "edge_id": e.id, "type": e.type, "direction": "out" if out else "in", "status": e.status,
            "other_id": other.id if other else (e.dst_id if out else e.src_id),
            "other_title": other.title if other else "", "other_type": other.type if other else "",
        })
    return {
        "id": view.id, "type": view.type, "title": view.title, "body": view.body, "status": view.status,
        "confidence": view.confidence, "labels": view.labels, "needs_human": node.needs_human,
        "pending": store.is_pending_node(project_id, record_id),
        "flag_note": "sensitive content was flagged and masked; publishing needs care" if node.needs_human else "",
        "provenance": [p for i in store.group_ids(record_id) for p in _prov(store, i)],
        "connections": connections, "history": _history(store, record_id),
        "aliases": view.aliases, "matches": _matches(store, project_id, record_id),
        "merged": [{"id": n.id, "title": n.title} for n in merged if n is not None],
    }


def edge_payload(store: Store, project_id: str, edge_id: str) -> dict[str, Any] | None:
    e = store.get_edge(edge_id)
    if e is None or e.project_id != project_id:
        return None
    src, dst = store.get_node(e.src_id), store.get_node(e.dst_id)

    def end(n: NodeRow | None, fallback: str) -> dict[str, str]:
        return {"id": n.id if n else fallback, "title": n.title if n else "", "type": n.type if n else "",
                "status": n.status if n else ""}

    would_do = f"marks {dst.title} as superseded" if e.type == "SUPERSEDES" and dst is not None else None
    return {
        "id": e.id, "type": e.type, "status": e.status, "src": end(src, e.src_id), "dst": end(dst, e.dst_id),
        "pending": store.is_pending_edge(project_id, e.id),
        "provenance": _prov(store, e.id), "history": _history(store, e.id), "would_do": would_do,
    }


def _chain(store: Store, retrieval: Retrieval, project_id: str, record_id: str) -> tuple[list[str], list[str]]:
    ids = [v.id for v in retrieval.get_decision_history(project_id, record_id)]
    edges = [e.id for e in store.list_edges_among(project_id, ids) if e.type == "SUPERSEDES" and e.status != _REJECTED]
    return ids, edges


def path_payload(store: Store, retrieval: Retrieval, project_id: str, record_id: str,
                 kind: Literal["why", "history", "affecting"]) -> dict[str, Any]:
    node = store.get_node(record_id)
    if node is None or node.project_id != project_id:
        return {"node_ids": [], "edge_ids": [], "note": "record not found"}
    nodes: dict[str, None] = {node.id: None}
    edges: dict[str, None] = {}
    note = ""
    if kind == "why":
        if node.type != "Decision":
            note = "the why chain applies to decisions"
        else:
            for e in store.get_edges(node.id):
                if e.project_id != project_id or e.status == _REJECTED:
                    continue
                other = store.get_node(e.dst_id if e.src_id == node.id else e.src_id)
                if other is None or other.status == _REJECTED:
                    continue
                nodes[other.id] = None
                edges[e.id] = None
            ids, chain_edges = _chain(store, retrieval, project_id, node.id)
            nodes.update(dict.fromkeys(ids))
            edges.update(dict.fromkeys(chain_edges))
    elif kind == "history":
        ids, chain_edges = _chain(store, retrieval, project_id, node.id)
        nodes.update(dict.fromkeys(ids))
        edges.update(dict.fromkeys(chain_edges))
        note = "dashed links are proposals nobody has confirmed yet"
    else:  # affecting
        if node.type != "Entity":
            note = "select a component (Entity) to see the decisions that affect it"
        else:
            for e in store.get_edges(node.id):
                if e.project_id != project_id or e.type != "AFFECTS" or e.dst_id != node.id or e.status == _REJECTED:
                    continue
                src = store.get_node(e.src_id)
                if src is None or src.status == _REJECTED:
                    continue
                nodes[src.id] = None
                edges[e.id] = None
    return {"node_ids": list(nodes), "edge_ids": list(edges), "note": note}


def search_payload(store: Store, project_id: str, q: str, *, limit: int = 20) -> dict[str, Any]:
    return {"ids": [n.id for n in store.search_fts(project_id, q, include_history=False, limit=max(1, min(50, limit)))]}


def projects_payload(store: Store) -> list[dict[str, Any]]:
    named = {p.project_id: p for p in store.list_projects()}
    out: list[dict[str, Any]] = []
    for pid in list(named) + [i for i in store.project_ids_with_nodes() if i not in named]:
        row = named.get(pid)
        counts = store.project_counts(pid)
        out.append({
            "project_id": pid, "name": row.name if row else pid[:10], "root": row.root if row else None,
            "pending_records": counts.pending_records, "pending_relationships": counts.pending_relationships,
            "total_nodes": counts.total_nodes,
        })
    return out
