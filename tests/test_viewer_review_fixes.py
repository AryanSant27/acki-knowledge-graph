"""Final-review fix pass: query index, per-port cookie, real two-entry-point parity, supersession
visibility in retrieval, and queue corners (a flagged record can always be decided)."""

import re

import pytest
from starlette.testclient import TestClient

from acki_kg import review_actions as ra
from acki_kg.retrieval import Retrieval
from acki_kg.reviewloop import review_loop
from acki_kg.store import Store
from acki_kg.types import Provenance
from acki_kg.viewer.security import IdleMonitor, csrf_token
from acki_kg.viewer.server import create_app

P = [Provenance("s1", "t1", "we chose redis for caching")]
HUMAN = "human:web"


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


def _n(store, title, *, project="p1", type="Decision"):
    return store.add_node(project, type, title, "body text", provenance=P)


# ---- 1. query cost -----------------------------------------------------------------------

def test_events_record_index_exists_and_the_queue_subquery_uses_it(store):
    assert store._conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_events_record'").fetchone()
    plan = " ".join(str(r) for r in store._conn.execute(
        "EXPLAIN QUERY PLAN SELECT MAX(a.id) FROM events a WHERE a.record_id = 'n_x' AND a.kind IN ('a', 'b')"))
    assert "idx_events_record" in plan


def test_is_pending_node_and_edge_match_the_queues(store):
    a, b = _n(store, "a"), _n(store, "b")
    e = store.add_edge("p1", a, "SUPPORTED_BY", b, provenance=P)
    assert store.is_pending_node("p1", a) and store.is_pending_edge("p1", e)
    assert not store.is_pending_node("p2", a) and not store.is_pending_edge("p2", e)
    assert not store.is_pending_node("p1", "n_missing")
    ra.approve_node(store, "p1", a, actor=HUMAN)
    ra.approve_edge(store, "p1", e, actor=HUMAN)
    assert not store.is_pending_node("p1", a) and not store.is_pending_edge("p1", e)
    assert {n.id for n in store.review_queue("p1")} == {b}


# ---- 2. cookie scoped per port -----------------------------------------------------------

def _app(tmp_path, port, token, name):
    db = tmp_path / name
    with Store(db) as s:
        s.add_node("p1", "Decision", "Use Valkey", "body", provenance=P)
    return create_app(db, token=token, port=port, monitor=IdleMonitor(0), initial_project_id="p1")


def test_cookie_name_is_per_port_so_two_viewers_coexist(tmp_path):
    app1, app2 = _app(tmp_path, 8765, "a" * 43, "1.db"), _app(tmp_path, 8766, "b" * 43, "2.db")
    c1 = TestClient(app1, base_url="http://127.0.0.1:8765")
    r = c1.get("/?t=" + "a" * 43, follow_redirects=False)
    assert "acki_token_8765=" in r.headers["set-cookie"]
    # one browser jar holds both viewers' cookies (cookies ignore ports)
    c1.cookies.set("acki_token_8765", "a" * 43)
    c1.cookies.set("acki_token_8766", "b" * 43)
    assert c1.get("/api/projects").status_code == 200
    c2 = TestClient(app2, base_url="http://127.0.0.1:8766")
    c2.cookies.set("acki_token_8765", "a" * 43)
    c2.cookies.set("acki_token_8766", "b" * 43)
    assert c2.get("/api/projects").status_code == 200
    only_other = TestClient(app1, base_url="http://127.0.0.1:8765")
    only_other.cookies.set("acki_token_8766", "b" * 43)
    assert only_other.get("/api/projects").status_code == 401


# ---- 3. the same scenario through the terminal loop and the HTTP routes ------------------

def _build(path):
    s = Store(path)
    ids = {}
    ids["a"] = _n(s, "Alpha")
    ids["b"] = _n(s, "Bravo")
    ids["c"] = _n(s, "Charlie")
    ids["e1"] = s.add_edge("p1", ids["a"], "SUPPORTED_BY", ids["c"], provenance=P)
    ids["e2"] = s.add_edge("p1", ids["a"], "AFFECTS", ids["c"], provenance=P)
    ids["e3"] = s.add_edge("p1", ids["c"], "SUPERSEDES", ids["a"], provenance=P)
    return s, ids


def _rows(path):
    with Store(path) as s:
        hist = [(h[0], h[1], re.sub(r"e_[0-9a-f]{32}", "E", h[2])) for h in s._conn.execute(
            "SELECT from_status, to_status, reason FROM status_history ORDER BY rowid")]
        events = [r[0] for r in s._conn.execute("SELECT kind FROM events WHERE kind != 'review_action' ORDER BY id")]
        actors = {r[0] for r in s._conn.execute("SELECT actor FROM status_history WHERE reason LIKE 'human%' OR reason LIKE 'supersession%'")}
    return hist, events, actors


def test_terminal_loop_and_http_routes_produce_the_same_rows(tmp_path):
    term_db, web_db = tmp_path / "term.db", tmp_path / "web.db"
    s, _ = _build(term_db)
    keys = iter(["a", "r", "v", "a", "r", "a"])  # approve a, reject b, validate c; approve e1, reject e2, confirm e3
    review_loop(s, "p1", ask=lambda prompt: next(keys), show=lambda text: None)
    s.close()
    w, ids = _build(web_db)
    w.close()
    app = create_app(web_db, token="t" * 43, port=8765, monitor=IdleMonitor(0), initial_project_id="p1")
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    client.cookies.set("acki_token_8765", "t" * 43)
    hdr = {"X-Acki-CSRF": csrf_token("t" * 43), "Origin": "http://127.0.0.1:8765"}
    plan = [("record", "a", "approve"), ("record", "b", "reject"), ("record", "c", "validate"),
            ("edge", "e1", "approve"), ("edge", "e2", "reject"), ("edge", "e3", "confirm-supersession")]
    for kind, key, action in plan:
        r = client.post(f"/api/{kind}/{ids[key]}/{action}", json={"project": "p1"}, headers=hdr)
        assert r.status_code == 200, (key, action, r.text)
    t_hist, t_events, t_actors = _rows(term_db)
    w_hist, w_events, w_actors = _rows(web_db)
    assert (t_hist, t_events) == (w_hist, w_events)
    assert t_actors == {"human:cli"} and w_actors == {"human:web"}
    assert t_hist[-1][1] == "superseded" or any(h[1] == "superseded" for h in t_hist)


# ---- 4. a confirmed supersession is visible in retrieval ---------------------------------

def test_confirmed_supersession_hides_old_decision_from_default_search(store):
    new, old = _n(store, "Use Valkey caching"), _n(store, "Use Redis caching")
    e = store.add_edge("p1", new, "SUPERSEDES", old, provenance=P)
    assert old in {n.id for n in store.search_fts("p1", "redis")}  # before: both visible
    assert ra.confirm_supersession(store, "p1", e, actor=HUMAN).ok
    assert old not in {n.id for n in store.search_fts("p1", "redis")}
    assert old in {n.id for n in store.search_fts("p1", "redis", include_history=True)}
    chain = [v.id for v in Retrieval(store).get_decision_history("p1", new)]
    assert chain == [old, new] or set(chain) == {old, new}
    labels = {v.id: v.labels for v in Retrieval(store).get_decision_history("p1", new)}
    assert "superseded" in labels[old]


# ---- 5. a flagged record can always be decided (terminal behaviour not stricter than before) --

@pytest.mark.parametrize("status", ["unverified", "supported", "validated", "superseded"])
def test_flagged_record_in_any_live_status_can_leave_the_queue(store, status):
    n = _n(store, "flagged")
    if status != "unverified":
        store.set_status(n, status, actor=HUMAN, reason="r")
    store.mark_needs_human(n, reason="test")
    assert n in {x.id for x in store.review_queue("p1")}
    results = [fn(store, "p1", n, actor="human:cli") for fn in (ra.approve_node, ra.validate_node, ra.reject_node)]
    assert any(r.ok for r in results), [r.message for r in results]
    assert n not in {x.id for x in store.review_queue("p1")}


def test_reject_is_allowed_from_superseded_and_approve_is_not(store):
    n = _n(store, "old decision")
    store.set_status(n, "superseded", actor=HUMAN, reason="r")
    assert not ra.approve_node(store, "p1", n, actor=HUMAN).ok  # never silently un-supersedes
    assert not ra.validate_node(store, "p1", n, actor=HUMAN).ok
    assert ra.reject_node(store, "p1", n, actor=HUMAN).ok
    assert store.get_node(n).status == "rejected"


def test_validate_on_validated_is_a_reaffirmation_that_dequeues(store):
    n = _n(store, "validated then re-flagged")
    store.set_status(n, "validated", actor=HUMAN, reason="r")
    store.mark_needs_human(n, reason="test")
    assert n in {x.id for x in store.review_queue("p1")}
    r = ra.validate_node(store, "p1", n, actor="human:cli")
    assert r.ok and r.message == "validated"
    assert store.get_node(n).status == "validated" and n not in {x.id for x in store.review_queue("p1")}
    assert not ra.approve_node(store, "p1", n, actor="human:cli").ok  # approve still never downgrades


def test_edit_is_allowed_on_a_superseded_flagged_record_but_not_a_rejected_one(store):
    n = _n(store, "old")
    store.set_status(n, "superseded", actor=HUMAN, reason="r")
    assert ra.edit_node(store, "p1", n, "old (redacted)", None, actor=HUMAN).ok
    r = _n(store, "gone")
    store.set_status(r, "rejected", actor=HUMAN, reason="r")
    assert not ra.edit_node(store, "p1", r, "x", None, actor=HUMAN).ok
