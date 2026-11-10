import json
import sqlite3
import threading

import pytest

from acki_kg.store import EdgeRow, NodeRow, QueuedSession, StatusChange, Store
from acki_kg.types import Provenance

P = [Provenance("s1", "t1", "we chose redis for caching")]


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


def _node(store, title="Use Redis", body="We chose redis for the cache layer", *, project="p1", type="Decision", **kw):
    return store.add_node(project, type, title, body, provenance=P, **kw)


def _events(store):
    return store._conn.execute("SELECT kind, record_id, actor, at, detail FROM events ORDER BY id").fetchall()


def test_add_node_requires_provenance(store):
    with pytest.raises(ValueError):
        store.add_node("p1", "Decision", "t", "b", provenance=[])
    nid = _node(store)
    assert nid.startswith("n_")
    row = store.get_node(nid)
    assert isinstance(row, NodeRow)
    assert (row.project_id, row.type, row.title, row.status) == ("p1", "Decision", "Use Redis", "unverified")
    assert row.needs_human is False and row.confidence is None
    assert row.created_at and row.updated_at
    assert store.provenance_for(nid) == P


def test_edge_cross_project_rejected(store):
    a = _node(store, project="p1")
    b = _node(store, project="p2")
    with pytest.raises(ValueError):
        store.add_edge("p1", a, "AFFECTS", b, provenance=P)
    with pytest.raises(ValueError):
        store.add_edge("p1", a, "AFFECTS", "n_missing", provenance=P)
    c = _node(store, project="p1", type="Entity", title="cache")
    with pytest.raises(ValueError):
        store.add_edge("p1", a, "AFFECTS", c, provenance=[])
    eid = store.add_edge("p1", a, "AFFECTS", c, provenance=P)
    assert eid.startswith("e_")
    (edge,) = store.get_edges(a, direction="out")
    assert isinstance(edge, EdgeRow)
    assert (edge.src_id, edge.type, edge.dst_id, edge.status) == (a, "AFFECTS", c, "unverified")
    assert store.get_edges(a, direction="in") == []
    assert store.get_edges(c, direction="in") == [edge]
    assert store.get_edges(c) == [edge]
    assert store.provenance_for(eid) == P


def test_validated_requires_human_or_check(store):
    nid = _node(store)
    with pytest.raises(PermissionError):
        store.set_status(nid, "validated", actor="auto:reviewer", reason="looks right")
    assert store.get_node(nid).status == "unverified"
    with pytest.raises(PermissionError):
        _node(store, status="validated", actor="auto:extractor")
    store.set_status(nid, "supported", actor="auto:reviewer", reason="ai ok")
    store.set_status(nid, "validated", actor="human:me", reason="confirmed")
    assert store.get_node(nid).status == "validated"
    hist = store.status_history_for(nid)
    assert all(isinstance(h, StatusChange) for h in hist)
    assert [(h.from_status, h.to_status, h.actor) for h in hist][-2:] == [
        ("unverified", "supported", "auto:reviewer"),
        ("supported", "validated", "human:me"),
    ]
    # edges carry status too; check: actors may validate
    other = _node(store, type="Entity", title="cache")
    eid = store.add_edge("p1", nid, "AFFECTS", other, provenance=P)
    store.set_status(eid, "validated", actor="check:pytest", reason="test passed")
    assert store.get_edges(nid, direction="out")[0].status == "validated"
    with pytest.raises(ValueError):
        store.set_status("n_nope", "supported", actor="human:me", reason="x")


def test_status_history_append_only(store):
    nid = _node(store)
    store.set_status(nid, "supported", actor="human:me", reason="ok")
    conn = store._conn
    for sql in (
        "UPDATE status_history SET reason='tampered'",
        "DELETE FROM status_history",
        "UPDATE events SET actor='tampered'",
        "DELETE FROM events",
    ):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql)


def test_every_mutation_logged_in_events(store):
    a = _node(store, actor="auto:extractor")
    b = _node(store, type="Entity", title="cache")
    e = store.add_edge("p1", a, "AFFECTS", b, provenance=P, actor="auto:extractor")
    store.set_status(a, "supported", actor="human:me", reason="ok")
    store.set_signals(a, confirmed=True, corroborating=3)
    store.enqueue_session("p1", "s1", "/tmp/s1.jsonl")
    store.record_label(a, "correct")
    store.set_override("auto_approve", "off")
    store.mark_session_done("s1")
    rows = _events(store)
    kinds = [(r[0], r[1]) for r in rows]
    assert kinds == [
        ("add_node", a),
        ("add_node", b),
        ("add_edge", e),
        ("set_status", a),
        ("set_signals", a),
        ("enqueue", "s1"),
        ("label", a),
        ("override", "auto_approve"),
        ("session_done", "s1"),
    ]
    assert rows[0][2] == "auto:extractor"
    assert rows[3][2] == "human:me"
    for r in rows:
        assert r[3]  # timestamp
        assert isinstance(json.loads(r[4]), dict)
    assert json.loads(rows[3][4]) == {"from": "unverified", "to": "supported", "reason": "ok"}
    # idempotent re-enqueue changes nothing, so logs nothing
    store.enqueue_session("p1", "s2", "/tmp/s2.jsonl")
    n = len(_events(store))
    store.enqueue_session("p1", "s2", "/tmp/s2.jsonl")
    assert len(_events(store)) == n


def test_signals_and_overrides(store):
    nid = _node(store)
    row = store.get_node(nid)
    assert row.confirmed_in_session is False and row.corroborating_turns == 0
    store.set_signals(nid, confirmed=True, corroborating=2)
    row = store.get_node(nid)
    assert row.confirmed_in_session is True and row.corroborating_turns == 2
    with pytest.raises(ValueError):
        store.set_signals("n_nope", confirmed=False, corroborating=0)
    assert store.get_override("auto_approve") is None
    store.set_override("auto_approve", "on")
    store.set_override("auto_approve", "off")
    assert store.get_override("auto_approve") == "off"


def test_fts_finds_title_and_body_and_hides_history_by_default(store):
    t = _node(store, title="Adopt Postgres", body="relational store")
    b = _node(store, title="Queue choice", body="we picked kafka for streaming")
    r = _node(store, title="Postgres tuning", body="rejected idea")
    s = _node(store, title="Old postgres plan", body="superseded idea")
    store.set_status(r, "rejected", actor="human:me", reason="no")
    store.set_status(s, "superseded", actor="human:me", reason="newer")
    assert [n.id for n in store.search_fts("p1", "postgres")] == [t]
    assert [n.id for n in store.search_fts("p1", "kafka")] == [b]
    hist = {n.id for n in store.search_fts("p1", "postgres", include_history=True)}
    assert hist == {t, r, s}
    # FTS stays in sync after a status change back
    store.set_status(r, "unverified", actor="human:me", reason="reopen")
    assert {n.id for n in store.search_fts("p1", "postgres")} == {t, r}
    assert len(store.search_fts("p1", "postgres", include_history=True, limit=1)) == 1


def test_fts_punctuation_safe(store):
    _node(store, title="Use Redis", body="cache")
    for q in ['"redis" AND (', "redis*", "NOT", "", "   ", "((", '"', "title:redis", "-redis", "a OR", "^redis", "NEAR(redis"]:
        store.search_fts("p1", q)
    assert [n.title for n in store.search_fts("p1", '"redis" AND (')] == ["Use Redis"]


def test_search_scoped_to_project(store):
    a = _node(store, project="p1", title="Use Redis")
    _node(store, project="p2", title="Use Redis")
    assert [n.id for n in store.search_fts("p1", "redis")] == [a]
    assert store.search_fts("p3", "redis") == []


def test_traverse_depth_and_cycle(store):
    a = _node(store, title="A")
    b = _node(store, title="B")
    c = _node(store, title="C")
    d = _node(store, title="D")
    x = _node(store, project="p2", title="X")
    store.add_edge("p1", a, "REFERENCES", b, provenance=P)
    store.add_edge("p1", b, "REFERENCES", a, provenance=P)
    store.add_edge("p1", b, "AFFECTS", c, provenance=P)
    store.add_edge("p1", c, "REFERENCES", d, provenance=P)
    store.add_edge("p2", x, "REFERENCES", _node(store, project="p2", title="Y"), provenance=P)
    got = {n.id: depth for n, depth in store.traverse("p1", a)}
    assert got == {b: 1, c: 2, d: 3}
    got = {n.id: depth for n, depth in store.traverse("p1", a, max_depth=2)}
    assert got == {b: 1, c: 2}
    got = {n.id: depth for n, depth in store.traverse("p1", a, edge_types=["REFERENCES"])}
    assert got == {b: 1}
    assert store.traverse("p1", x) == []


def test_enqueue_idempotent_and_cursor_roundtrip(store):
    store.enqueue_session("p1", "s1", "/a/s1.jsonl")
    store.enqueue_session("p1", "s1", "/a/s1.jsonl")
    store.enqueue_session("p1", "s2", "/a/s2.jsonl")
    pending = store.pending_sessions()
    assert all(isinstance(q, QueuedSession) for q in pending)
    assert [(q.session_id, q.project_id, q.transcript_path) for q in pending] == [
        ("s1", "p1", "/a/s1.jsonl"),
        ("s2", "p1", "/a/s2.jsonl"),
    ]
    store.mark_session_done("s1")
    assert [q.session_id for q in store.pending_sessions()] == ["s2"]
    assert store.get_cursor("s1") == 0
    store.set_cursor("s1", 42)
    store.set_cursor("s1", 57)
    assert store.get_cursor("s1") == 57


def test_review_queue_and_labels(store):
    a = _node(store, title="A")
    b = _node(store, title="B", needs_human=True)
    c = _node(store, title="C")
    d = _node(store, title="D", needs_human=True)
    store.set_status(b, "supported", actor="auto:reviewer", reason="ai")
    store.set_status(c, "supported", actor="auto:reviewer", reason="ai")
    store.set_status(d, "rejected", actor="human:me", reason="no")
    assert {n.id for n in store.review_queue("p1")} == {a, b}
    store.record_label(a, "noise")
    store.record_label(a, "wrong")
    assert store._conn.execute("SELECT label FROM labels WHERE record_id=?", (a,)).fetchone()[0] == "wrong"
    with pytest.raises(ValueError):
        store.record_label(a, "maybe")
    with pytest.raises(ValueError):
        store.record_label("n_nope", "correct")


def test_transaction_commits_and_rolls_back(store):
    with store.transaction():
        a = _node(store, title="kept")
    assert store.get_node(a) is not None
    with pytest.raises(RuntimeError):
        with store.transaction():
            b = _node(store, title="gone")
            raise RuntimeError("boom")
    assert store.get_node(b) is None
    assert all(r[1] != b for r in _events(store))


def test_two_connections_concurrent_cursor(tmp_path):
    path = tmp_path / "kg.db"
    s1, s2 = Store(path), Store(path)
    errors = []

    def work(s, base):
        try:
            for i in range(200):
                s.set_cursor("sess", base + i)
                with s.transaction():
                    s.set_cursor("other", s.get_cursor("other") + 1)
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    t1 = threading.Thread(target=work, args=(s1, 0))
    t2 = threading.Thread(target=work, args=(s2, 1000))
    t1.start(); t2.start(); t1.join(); t2.join()
    assert errors == []
    assert s1.get_cursor("other") == 400
    s2.set_cursor("sess", 7)
    assert s1.get_cursor("sess") == 7
    assert s1._conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert s1._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    s1.close(); s2.close()
