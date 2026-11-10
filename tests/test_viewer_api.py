"""Viewer read API: pure functions returning JSON-serializable dicts of masked, stored text."""

import json

import pytest

from acki_kg.retrieval import Retrieval
from acki_kg.store import Store
from acki_kg.types import Provenance
from acki_kg.viewer import api

HUMAN = "human:web"
KEY = "sk-ant-api03-" + "Q" * 40  # fake planted secret; stored text is always masked


def prov(quote="we chose valkey for caching"):
    return [Provenance("sess-1", "t1", quote)]


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


def node(store, title, type="Decision", *, project="p1", body="body text", quote="we chose valkey for caching", **kw):
    return store.add_node(project, type, title, body, provenance=prov(quote), **kw)


def edge(store, src, dst, type, *, project="p1", quote="we chose valkey for caching"):
    return store.add_edge(project, src, type, dst, provenance=prov(quote))


@pytest.fixture
def g(store):
    ids = {}
    ids["new"] = node(store, "Use Valkey")
    ids["old"] = node(store, "Use Redis")
    store.set_status(ids["old"], "supported", actor=HUMAN, reason="r")
    ids["ev"] = node(store, "Benchmark", "Evidence")
    ids["alt"] = node(store, "Memcached", "Alternative")
    ids["ent"] = node(store, "cache layer", "Entity")
    ids["sess"] = node(store, "sess-1", "Session")
    ids["far"] = node(store, "Unrelated decision")
    store.set_status(ids["far"], "supported", actor=HUMAN, reason="r")
    ids["e_ev"] = edge(store, ids["new"], ids["ev"], "SUPPORTED_BY")
    ids["e_alt"] = edge(store, ids["new"], ids["alt"], "CONSIDERED")
    ids["e_aff_new"] = edge(store, ids["new"], ids["ent"], "AFFECTS")
    ids["e_aff_old"] = edge(store, ids["old"], ids["ent"], "AFFECTS")
    ids["e_sup"] = edge(store, ids["new"], ids["old"], "SUPERSEDES")
    ids["e_mi_new"] = edge(store, ids["new"], ids["sess"], "MADE_IN")
    ids["e_mi_old"] = edge(store, ids["old"], ids["sess"], "MADE_IN")
    return ids


def by_id(items):
    return {i["id"]: i for i in items}


def test_graph_pending_equals_review_queue(store, g):
    out = api.graph_payload(store, "p1", filter="all")
    pending = {n["id"] for n in out["nodes"] if n["pending"]}
    assert pending == {n.id for n in store.review_queue("p1")}
    assert out["pending_records"] == len(pending)
    assert out["pending_relationships"] == len(store.pending_edges("p1"))
    assert {e["id"] for e in out["edges"] if e["pending"]} == {e.id for e in store.pending_edges("p1")}


def test_graph_default_filter_is_pending_plus_neighbours(store, g):
    out = api.graph_payload(store, "p1")
    ids = {n["id"] for n in out["nodes"]}
    assert g["new"] in ids and g["old"] in ids  # old is a neighbour of pending nodes
    assert g["far"] not in ids
    assert g["far"] in {n["id"] for n in api.graph_payload(store, "p1", filter="all")["nodes"]}
    assert out["truncated"] is False and out["shown_nodes"] == len(out["nodes"])


def test_graph_cap_order_and_truncation(store):
    pend = [node(store, f"pending {i}") for i in range(4)]
    decided = [node(store, f"decided {i}") for i in range(10)]
    for d in decided:
        store.set_status(d, "supported", actor=HUMAN, reason="r")
    out = api.graph_payload(store, "p1", filter="all", cap=5)
    assert out["shown_nodes"] == 5 and out["total_nodes"] == 14 and out["truncated"] is True
    assert set(pend) <= {n["id"] for n in out["nodes"]}  # pending always first
    big = Store(":memory:")
    for i in range(600):
        node(big, f"n{i}")
    r = api.graph_payload(big, "p1")
    assert r["shown_nodes"] == 500 and r["truncated"] is True and r["total_nodes"] == 600
    big.close()


def test_graph_edges_only_between_returned_nodes(store, g):
    out = api.graph_payload(store, "p1", filter="all", cap=3)
    shown = {n["id"] for n in out["nodes"]}
    assert all(e["src"] in shown and e["dst"] in shown for e in out["edges"])


def test_graph_empty_and_session_only_project(store):
    empty = api.graph_payload(store, "nope")
    assert empty["nodes"] == [] and empty["edges"] == [] and empty["truncated"] is False
    node(store, "sess-x", "Session", project="p9")
    assert api.graph_payload(store, "p9")["nodes"] == []  # stub is not pending
    assert len(api.graph_payload(store, "p9", filter="all")["nodes"]) == 1


def test_graph_self_loop_and_duplicate_edges_do_not_break(store):
    a, b = node(store, "a"), node(store, "b")
    edge(store, a, a, "REFERENCES")
    edge(store, a, b, "REFERENCES")
    edge(store, a, b, "REFERENCES")
    out = api.graph_payload(store, "p1", filter="all")
    assert len(out["edges"]) == 3 and len({e["id"] for e in out["edges"]}) == 3
    json.dumps(out)


def test_graph_history_toggle_counts_toward_cap(store):
    ids = [node(store, f"n{i}") for i in range(4)]
    store.set_status(ids[0], "rejected", actor=HUMAN, reason="r")
    assert ids[0] not in {n["id"] for n in api.graph_payload(store, "p1", filter="all")["nodes"]}
    out = api.graph_payload(store, "p1", filter="all", history=True, cap=3)
    assert out["total_nodes"] == 4 and out["shown_nodes"] == 3
    full = api.graph_payload(store, "p1", filter="all", history=True)
    assert by_id(full["nodes"])[ids[0]]["status"] == "rejected"


def test_hostile_text_is_returned_verbatim_as_strings(store):
    hostile = '<img src=x onerror="alert(1)"></script>`rm -rf`\u202e'
    a = node(store, hostile, body=hostile, quote=hostile + " quoted text here")
    out = api.graph_payload(store, "p1", filter="all")
    assert by_id(out["nodes"])[a]["title"] == hostile
    rec = api.record_payload(store, Retrieval(store), "p1", a)
    assert rec["title"] == hostile and rec["body"] == hostile
    assert rec["provenance"][0]["quote"].startswith(hostile)
    assert json.loads(json.dumps(rec)) == rec


def test_record_payload_masks_and_includes_connections_and_history(store, g):
    store.mark_needs_human(g["new"], reason="test")
    rec = api.record_payload(store, Retrieval(store), "p1", g["new"])
    assert rec["id"] == g["new"] and rec["status"] == "unverified" and rec["pending"] is True
    assert "needs_review" in rec["labels"] and rec["flag_note"]
    kinds = {c["type"] for c in rec["connections"]}
    assert {"SUPPORTED_BY", "CONSIDERED", "AFFECTS", "SUPERSEDES", "MADE_IN"} <= kinds
    sup = next(c for c in rec["connections"] if c["type"] == "SUPERSEDES")
    assert sup["direction"] == "out" and sup["other_title"] == "Use Redis" and sup["edge_id"] == g["e_sup"]
    assert rec["provenance"][0]["session_id"] == "sess-1"
    assert rec["history"][0]["to_status"] == "unverified"
    old = api.record_payload(store, Retrieval(store), "p1", g["old"])
    assert old["pending"] is False and old["history"][-1]["actor"] == HUMAN


def test_record_payload_other_project_is_none(store, g):
    assert api.record_payload(store, Retrieval(store), "p2", g["new"]) is None
    assert api.record_payload(store, Retrieval(store), "p1", "n_missing") is None
    assert api.edge_payload(store, "p2", g["e_sup"]) is None


def test_edge_payload_would_do_for_supersedes(store, g):
    out = api.edge_payload(store, "p1", g["e_sup"])
    assert out["type"] == "SUPERSEDES" and out["pending"] is True
    assert out["would_do"] == "marks Use Redis as superseded"
    assert out["src"]["title"] == "Use Valkey" and out["dst"]["title"] == "Use Redis"
    assert out["provenance"][0]["quote"]
    assert api.edge_payload(store, "p1", g["e_ev"])["would_do"] is None


def test_path_why_history_affecting(store, g):
    why = api.path_payload(store, Retrieval(store), "p1", g["new"], "why")
    assert {g["new"], g["ev"], g["alt"], g["ent"], g["old"], g["sess"]} <= set(why["node_ids"])
    assert {g["e_ev"], g["e_alt"], g["e_aff_new"], g["e_sup"]} <= set(why["edge_ids"])
    hist = api.path_payload(store, Retrieval(store), "p1", g["old"], "history")
    assert set(hist["node_ids"]) == {g["new"], g["old"]} and hist["edge_ids"] == [g["e_sup"]]
    aff = api.path_payload(store, Retrieval(store), "p1", g["ent"], "affecting")
    assert set(aff["node_ids"]) == {g["ent"], g["new"], g["old"]}
    assert set(aff["edge_ids"]) == {g["e_aff_new"], g["e_aff_old"]}
    wrong = api.path_payload(store, Retrieval(store), "p1", g["ev"], "affecting")
    assert wrong["node_ids"] == [g["ev"]] and wrong["note"]
    assert api.path_payload(store, Retrieval(store), "p2", g["new"], "why")["node_ids"] == []


def test_search_punctuation_safe(store):
    assert api.search_payload(store, "p1", '"( AND ) OR *')["ids"] == []
    hit = node(store, "Quartz scheduler", body="uses quartz jobs")
    assert api.search_payload(store, "p1", "quartz")["ids"] == [hit]
    assert api.search_payload(store, "p2", "quartz")["ids"] == []


def test_projects_payload_names_and_fallback(store, g):
    store.upsert_project("p1", "my-repo", "C:/repo")
    node(store, "x", project="p_abcdefghijklmnop")
    out = {p["project_id"]: p for p in api.projects_payload(store)}
    assert out["p1"]["name"] == "my-repo" and out["p1"]["pending_records"] == len(store.review_queue("p1"))
    assert out["p_abcdefghijklmnop"]["name"] == "p_abcdefgh"
    assert out["p_abcdefghijklmnop"]["total_nodes"] == 1


def test_planted_secret_never_in_any_payload(store):
    a = node(store, "Config", body="key [REDACTED:api_key] stored", quote="we set [REDACTED:api_key] in config")
    b = node(store, "Other")
    e = edge(store, a, b, "REFERENCES", quote="see [REDACTED:api_key] usage here")
    blob = json.dumps([
        api.graph_payload(store, "p1", filter="all"), api.record_payload(store, Retrieval(store), "p1", a),
        api.edge_payload(store, "p1", e), api.path_payload(store, Retrieval(store), "p1", a, "why"),
        api.search_payload(store, "p1", "config"), api.projects_payload(store),
    ])
    assert KEY not in blob and "[REDACTED:api_key]" in blob
