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


@pytest.mark.parametrize("table", ["events", "status_history"])
def test_append_only_rejects_insert_or_replace(store, table):
    _node(store)
    conn = store._conn
    before = conn.execute(f"SELECT * FROM {table} WHERE id = 1").fetchone()
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
    values = list(before)
    for i, c in enumerate(cols):
        if c in ("actor", "reason"):
            values[i] = "tampered"
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            f"INSERT OR REPLACE INTO {table}({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", values
        )
    assert conn.execute(f"SELECT * FROM {table} WHERE id = 1").fetchone() == before


def test_provenance_never_deleted(store):
    nid = _node(store)
    with pytest.raises(sqlite3.IntegrityError):
        store._conn.execute("DELETE FROM provenance")
    assert store.provenance_for(nid) == P


def _boom(*a, **k):
    raise sqlite3.OperationalError("simulated failure after the record insert")


def test_failed_add_node_inside_outer_transaction_is_atomic(store, monkeypatch):
    with store.transaction():
        kept = _node(store, title="kept")
        monkeypatch.setattr(store, "_insert_provenance", _boom)
        with pytest.raises(sqlite3.OperationalError):
            _node(store, title="half")
        monkeypatch.undo()
        kept2 = _node(store, title="kept2")
    titles = [r[0] for r in store._conn.execute("SELECT title FROM nodes ORDER BY seq")]
    assert titles == ["kept", "kept2"]
    assert store._conn.execute(
        "SELECT COUNT(*) FROM provenance WHERE record_id NOT IN (?, ?)", (kept, kept2)
    ).fetchone()[0] == 0
    assert [r[0] for r in _events(store)] == ["add_node", "add_node"]


def test_failed_add_edge_inside_outer_transaction_is_atomic(store, monkeypatch):
    a = _node(store, title="A")
    b = _node(store, title="B")
    with store.transaction():
        monkeypatch.setattr(store, "_insert_provenance", _boom)
        with pytest.raises(sqlite3.OperationalError):
            store.add_edge("p1", a, "REFERENCES", b, provenance=P)
        monkeypatch.undo()
        e = store.add_edge("p1", a, "AFFECTS", b, provenance=P)
    assert [x.id for x in store.get_edges(a)] == [e]
    assert store._conn.execute("SELECT COUNT(*) FROM provenance WHERE record_id LIKE 'e_%'").fetchone()[0] == 1


@pytest.mark.parametrize("bad", [
    Provenance(None, "t", "q"),
    Provenance("s", None, "q"),
    Provenance("s", "t", None),
    Provenance("", "t", "q"),
    Provenance("s", " ", "q"),
    Provenance("s", "t", "   "),
    Provenance(1, "t", "q"),
    ("s", "t", "q"),
])
def test_invalid_provenance_rejected_before_any_write(store, bad):
    a = _node(store, title="A")
    b = _node(store, title="B")
    counts = lambda: [store._conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                      for t in ("nodes", "edges", "provenance", "events", "status_history")]
    before = counts()
    with store.transaction():
        with pytest.raises(ValueError):
            store.add_node("p1", "Decision", "t", "b", provenance=[bad])
        with pytest.raises(ValueError):
            store.add_edge("p1", a, "AFFECTS", b, provenance=[P[0], bad])
    assert counts() == before


def test_v1_database_upgraded_with_new_guards(tmp_path):
    path = tmp_path / "old.db"
    with Store(path) as s:
        for t in ("events_no_replace", "status_history_no_replace", "provenance_no_delete", "provenance_no_replace"):
            s._conn.execute(f"DROP TRIGGER {t}")
        s._conn.execute("DELETE FROM schema_version")
        s._conn.execute("INSERT INTO schema_version VALUES (1)")
    with Store(path) as s:
        names = {r[0] for r in s._conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        assert {"events_no_replace", "status_history_no_replace", "provenance_no_delete"} <= names
        assert s._conn.execute("SELECT version FROM schema_version").fetchall() == [(5,)]


def test_find_node_by_normalized_title_is_project_scoped(store):
    nid = _node(store, title="Use  Redis\nfor cache")
    assert store.find_node("p1", "Decision", "  use redis FOR CACHE ").id == nid
    assert store.find_node("p1", "Decision", "use redis for caches") is None
    assert store.find_node("p1", "Entity", "use redis for cache") is None
    assert store.find_node("p2", "Decision", "use redis for cache") is None
    assert store.find_node("p1", "Decision", "x' OR '1'='1") is None


def test_find_edge_and_add_provenance(store):
    a = _node(store)
    b = _node(store, type="Entity", title="cache")
    eid = store.add_edge("p1", a, "AFFECTS", b, provenance=P)
    assert store.find_edge("p1", a, "AFFECTS", b).id == eid
    assert store.find_edge("p1", b, "AFFECTS", a) is None
    assert store.find_edge("p2", a, "AFFECTS", b) is None
    extra = Provenance("s2", "t9", "redis again for the cache", "run-2")
    assert store.add_provenance(a, [extra, P[0]]) == 1  # exact duplicate of an existing row is skipped
    assert store.provenance_for(a) == [P[0], extra]
    assert store.add_provenance(eid, [extra]) == 1
    assert store.provenance_for(eid) == [P[0], extra]
    with pytest.raises(ValueError):
        store.add_provenance("n_missing", [extra])
    with pytest.raises(ValueError):
        store.add_provenance(a, [])
    assert _events(store)[-1][0] == "add_provenance"


def test_mark_needs_human(store):
    nid = _node(store)
    store.mark_needs_human(nid, reason="flagged evidence merged")
    assert store.get_node(nid).needs_human is True
    assert _events(store)[-1][:2] == ("needs_human", nid)
    with pytest.raises(ValueError):
        store.mark_needs_human("n_missing", reason="x")


def test_label_counts_by_type_is_project_scoped(store):
    a = _node(store, title="A")
    b = _node(store, title="B")
    c = _node(store, title="C", type="Observation")
    other = _node(store, title="Z", project="p2")
    store.record_label(a, "correct")
    store.record_label(b, "wrong")
    store.record_label(c, "noise")
    store.record_label(other, "correct")
    assert store.label_counts_by_type("p1") == {"Decision": (1, 2), "Observation": (0, 1)}
    assert store.label_counts_by_type("nope") == {}


def test_labeled_and_unlabeled_scored_nodes_are_project_scoped_and_ordered(store):
    a = _node(store, title="A")
    b = _node(store, title="B")
    c = _node(store, title="C")
    d = _node(store, title="D")
    other = _node(store, title="Z", project="p2")
    for nid, conf in ((a, 0.5), (b, 0.6), (c, 0.7), (other, 0.9)):
        store.set_confidence(nid, conf)  # d keeps NULL confidence
    store.record_label(c, "wrong", source="audit")
    store.record_label(a, "correct")
    store.record_label(other, "correct")
    assert [(n.id, lab) for n, lab in store.labeled_nodes("p1")] == [(a, "correct"), (c, "wrong")]
    assert [(n.id, lab) for n, lab in store.labeled_nodes("p1", source="audit")] == [(c, "wrong")]
    assert [n.id for n, _ in store.labeled_nodes("p2")] == [other]
    assert store.labeled_nodes("nope") == []
    assert [n.id for n in store.unlabeled_scored_nodes("p1")] == [b]  # not d (NULL), not a/c (labeled)
    assert [n.id for n in store.unlabeled_scored_nodes("p2")] == []
    with pytest.raises(ValueError):
        store.record_label(b, "correct", source="bogus")


def test_v3_database_upgraded_with_label_source(tmp_path):
    path = tmp_path / "v3.db"
    with Store(path) as s:
        a = _node(s)
        s._conn.execute("DROP TABLE labels")
        s._conn.execute("CREATE TABLE labels (record_id TEXT PRIMARY KEY, label TEXT NOT NULL "
                        "CHECK (label IN ('correct','wrong','noise')), at TEXT NOT NULL)")
        s._conn.execute("INSERT INTO labels VALUES (?, 'correct', 't')", (a,))
        s._conn.execute("DELETE FROM schema_version")
        s._conn.execute("INSERT INTO schema_version VALUES (3)")
    with Store(path) as s:
        assert s._conn.execute("SELECT source FROM labels").fetchall() == [("sample",)]
        s.record_label(a, "wrong", source="audit")
        assert s._conn.execute("SELECT label, source FROM labels").fetchall() == [("wrong", "audit")]
        assert s._conn.execute("SELECT version FROM schema_version").fetchall() == [(5,)]
    with Store(path):  # idempotent re-open
        pass


def _make_v3_db(path):
    with Store(path) as s:
        a = _node(s)
        s._conn.execute("DROP TABLE labels")
        s._conn.execute("CREATE TABLE labels (record_id TEXT PRIMARY KEY, label TEXT NOT NULL "
                        "CHECK (label IN ('correct','wrong','noise')), at TEXT NOT NULL)")
        s._conn.execute("INSERT INTO labels VALUES (?, 'correct', 't')", (a,))
        s._conn.execute("DELETE FROM schema_version")
        s._conn.execute("INSERT INTO schema_version VALUES (3)")
    return a


def _label_cols(path):
    conn = sqlite3.connect(str(path))
    try:
        return [r[1] for r in conn.execute("PRAGMA table_info(labels)")]
    finally:
        conn.close()


def test_v4_migration_rechecks_column_under_write_lock(tmp_path):
    """Deterministic race: opener A sees no labels.source, then another opener adds it first."""
    import threading
    import time

    path = tmp_path / "v3.db"
    _make_v3_db(path)
    other = sqlite3.connect(str(path), isolation_level=None)
    other.execute("BEGIN IMMEDIATE")  # holds the write lock while A starts
    errors: list[BaseException] = []

    def open_a():
        try:
            Store(path).close()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=open_a)
    t.start()
    time.sleep(0.5)  # A has read the old schema and is waiting for the lock
    other.execute("ALTER TABLE labels ADD COLUMN source TEXT NOT NULL DEFAULT 'sample' "
                  "CHECK (source IN ('sample','audit'))")
    other.execute("COMMIT")
    other.close()
    t.join(20)
    assert not t.is_alive()
    assert errors == []
    assert _label_cols(path).count("source") == 1


def test_v4_migration_concurrent_first_openers(tmp_path):
    import threading

    for round_ in range(3):
        path = tmp_path / f"v3_{round_}.db"
        _make_v3_db(path)
        barrier = threading.Barrier(4, timeout=20)
        errors: list[BaseException] = []

        def opener():
            try:
                barrier.wait()
                Store(path).close()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=opener) for _ in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(30)
        assert errors == []
        assert _label_cols(path).count("source") == 1
        with Store(path) as s:
            assert s._conn.execute("SELECT version FROM schema_version").fetchall() == [(5,)]


def test_set_confidence(store):
    a = _node(store)
    store.set_confidence(a, 0.9)
    assert store.get_node(a).confidence == 0.9
    with pytest.raises(ValueError):
        store.set_confidence(a, 1.5)
    with pytest.raises(ValueError):
        store.set_confidence("n_nope", 0.5)


def test_review_log_roundtrip(store):
    a = _node(store)
    assert store.get_review_fingerprint(a) is None
    store.record_review(a, "f1")
    assert store.get_review_fingerprint(a) == "f1"
    store.record_review(a, "f2")
    assert store.get_review_fingerprint(a) == "f2"
    with pytest.raises(ValueError):
        store.record_review("n_nope", "x")


def test_v2_database_upgraded_with_review_log(tmp_path):
    path = tmp_path / "v2.db"
    with Store(path) as s:
        s._conn.execute("DROP TABLE review_log")
        s._conn.execute("DELETE FROM schema_version")
        s._conn.execute("INSERT INTO schema_version VALUES (2)")
    with Store(path) as s:
        a = _node(s)
        s.record_review(a, "f")
        assert s.get_review_fingerprint(a) == "f"
        assert s._conn.execute("SELECT version FROM schema_version").fetchall() == [(5,)]


def test_decisions_sharing_entity_is_project_scoped_and_filtered(store):
    ent = _node(store, "cache", type="Entity")
    other_ent = _node(store, "queue", type="Entity")
    new = _node(store, "New")
    old1 = _node(store, "Old1")
    old2 = _node(store, "Old2")
    rej = _node(store, "Rejected")
    unrelated = _node(store, "Unrelated")
    foreign_ent = _node(store, "cache", type="Entity", project="p2")
    foreign = _node(store, "Foreign", project="p2")
    for d in (new, old1, old2, rej):
        store.add_edge("p1", d, "AFFECTS", ent, provenance=P)
    store.add_edge("p1", old1, "AFFECTS", other_ent, provenance=P)  # second shared path must not duplicate
    store.add_edge("p1", new, "AFFECTS", other_ent, provenance=P)
    store.add_edge("p1", unrelated, "AFFECTS", other_ent, provenance=P)
    store.add_edge("p2", foreign, "AFFECTS", foreign_ent, provenance=P)
    store.set_status(rej, "rejected", actor="human", reason="no")
    got = [n.id for n in store.decisions_sharing_entity("p1", new)]
    assert got == [unrelated, old2, old1]
    assert store.decisions_sharing_entity("p2", new) == []


# ---- review queue: human action vs AI actors (Task 11) ----------------------

def _queue_ids(store, project="p1"):
    return {n.id for n in store.review_queue(project)}


def test_human_action_removes_node_from_review_queue_but_keeps_flag(store):
    approved = _node(store, title="Approved", needs_human=True)
    validated = _node(store, title="Validated", needs_human=True)
    edited = _node(store, title="Edited", needs_human=True)
    untouched = _node(store, title="Untouched", needs_human=True)
    plain = _node(store, title="Plain")  # unverified, unflagged
    assert _queue_ids(store) == {approved, validated, edited, untouched, plain}

    store.set_status(approved, "supported", actor="human:cli", reason="human_approved")
    store.set_status(validated, "validated", actor="human:cli", reason="human_validated")
    store.update_node_text(edited, "Edited title", "edited body", actor="human:cli")
    store.set_status(plain, "unverified", actor="human:cli", reason="looked at it")

    # A text edit alone is not a decision: the edited node stays queued (final review item 4).
    assert _queue_ids(store) == {untouched, edited}
    store.set_status(edited, "supported", actor="human:cli", reason="human_approved")
    assert _queue_ids(store) == {untouched}
    for nid in (approved, validated, edited):
        assert store.get_node(nid).needs_human is True  # the flag itself is preserved


def test_text_edit_alone_keeps_node_in_review_queue(store):
    flagged = _node(store, title="Flagged", needs_human=True)
    plain = _node(store, title="Plain")
    store.update_node_text(flagged, "Flagged edited", "masked body", actor="human:cli")
    store.update_node_text(plain, "Plain edited", "plain body", actor="human:cli")
    assert _queue_ids(store) == {flagged, plain}


def test_session_stubs_are_not_in_review_queue_unless_flagged(store):
    sess = _node(store, title="sess-1", body="Claude Code session sess-1", type="Session")
    flagged_sess = _node(store, title="sess-2", body="Claude Code session sess-2", type="Session",
                         needs_human=True)
    dec = _node(store, title="Decision")
    # Unflagged Session stubs never ask a human; a flagged one (secret in the first user turn)
    # still goes to the human queue, because flagged items always do.
    assert _queue_ids(store) == {dec, flagged_sess}
    assert sess not in _queue_ids(store)


def test_ai_actor_does_not_remove_node_from_review_queue(store):
    flagged = _node(store, title="Flagged", needs_human=True)
    plain = _node(store, title="Plain")
    store.set_status(flagged, "supported", actor="auto:reviewer", reason="ai")
    store.set_status(plain, "unverified", actor="system", reason="noop")
    store.set_status(flagged, "unverified", actor="check:tests", reason="objective check is not a human review")
    store.record_label(flagged, "correct", actor="human:cli")  # a label is not a review action
    assert _queue_ids(store) == {flagged, plain}
    with pytest.raises(PermissionError):
        store.update_node_text(plain, "x", "y", actor="auto:reviewer")
    assert _queue_ids(store) == {flagged, plain}


def test_new_flag_or_evidence_after_human_review_requeues_node(store):
    a = _node(store, title="A", needs_human=True)
    b = _node(store, title="B")
    store.set_status(a, "supported", actor="human:cli", reason="human_approved")
    store.update_node_text(b, "B", "seen body", actor="human:cli")
    store.set_status(b, "unverified", actor="human:cli", reason="seen")
    assert _queue_ids(store) == set()
    store.add_provenance(a, [Provenance("s2", "t9", "fresh evidence from a later session")])
    store.mark_needs_human(b, reason="later flagged evidence")
    assert _queue_ids(store) == {a, b}
    # Project scoping: another project's human action never touches this queue.
    other = _node(store, title="A", project="p2", needs_human=True)
    assert _queue_ids(store, "p2") == {other}


def test_update_node_text_requires_human_logs_event_and_updates_fts(store):
    nid = _node(store, title="Use Redis", body="We chose redis for the cache layer")
    for actor in ("auto:reviewer", "system", "extractor", "check:tests", "human"):
        with pytest.raises(PermissionError):
            store.update_node_text(nid, "x", "y", actor=actor)
    assert store.get_node(nid).title == "Use Redis"

    store.update_node_text(nid, "Use Memcached", "We chose memcached instead", actor="human:me")
    row = store.get_node(nid)
    assert (row.title, row.body, row.status) == ("Use Memcached", "We chose memcached instead", "unverified")
    assert [n.id for n in store.search_fts("p1", "memcached")] == [nid]
    assert store.search_fts("p1", "redis") == []
    kind, rec, actor, _, detail = _events(store)[-1]
    assert (kind, rec, actor) == ("edit_text", nid, "human:me")
    d = json.loads(detail)
    assert d["old_title"] == "Use Redis" and d["new_title"] == "Use Memcached"

    with pytest.raises(ValueError):
        store.update_node_text("n_nope", "x", "y", actor="human:me")
    with pytest.raises(ValueError):  # project-scoped: wrong project never updates
        store.update_node_text(nid, "x", "y", actor="human:me", project_id="p2")
    assert store.get_node(nid).title == "Use Memcached"


def test_update_node_text_refuses_flagged_text(store):
    nid = _node(store)
    key = "sk-ant-api03-" + "B" * 40
    with pytest.raises(ValueError):
        store.update_node_text(nid, "Use Redis", "the key is " + key, actor="human:me")
    with pytest.raises(ValueError):
        store.update_node_text(nid, "", "body", actor="human:me")
    assert store.get_node(nid).body == "We chose redis for the cache layer"
    dump = "\n".join(store._conn.iterdump())
    assert key not in dump


def test_node_counts_by_status_and_queued_session(store):
    a = _node(store, title="A")
    _node(store, title="B")
    _node(store, title="C", project="p2")
    store.set_status(a, "supported", actor="human:me", reason="ok")
    assert store.node_counts_by_status("p1") == {"supported": 1, "unverified": 1}
    assert store.queued_session("s9") is None
    store.enqueue_session("p1", "s9", "/t/s9.jsonl")
    q = store.queued_session("s9")
    assert (q.session_id, q.project_id, q.transcript_path, q.state) == ("s9", "p1", "/t/s9.jsonl", "pending")
    store.mark_session_done("s9")
    assert store.queued_session("s9").state == "done"


def test_log_review_action(store):
    a = _node(store)
    store.log_review_action(a, "skip", actor="human:cli")
    kind, rec, actor, _, detail = _events(store)[-1]
    assert (kind, rec, actor, json.loads(detail)) == ("review_action", a, "human:cli", {"action": "skip"})
    assert a in _queue_ids(store)  # skipping is not a review decision
    with pytest.raises(ValueError):
        store.log_review_action("n_nope", "skip", actor="human:cli")


def test_drop_session_marks_done_and_logs(store):
    store.enqueue_session("p1", "s-gone", "/t/s-gone.jsonl")
    store.drop_session("s-gone", reason="transcript_missing", actor="cli")
    assert store.queued_session("s-gone").state == "done"
    assert store.pending_sessions() == []
    kinds = [(k, r, a, json.loads(d)) for k, r, a, _, d in _events(store)]
    assert ("session_dropped", "s-gone", "cli", {"reason": "transcript_missing"}) in kinds
    with pytest.raises(ValueError):
        store.drop_session("s-never-queued", reason="transcript_missing", actor="cli")
