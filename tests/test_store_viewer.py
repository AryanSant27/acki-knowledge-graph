"""Store additions for the viewer: human-only superseded, pending edges, projects, bulk reads."""

import sqlite3
import threading

import pytest

from acki_kg.store import EdgeRow, ProjectCounts, ProjectRow, Store
from acki_kg.types import Provenance

P = [Provenance("s1", "t1", "we chose redis for caching")]


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


def _n(store, title="Use Redis", *, project="p1", type="Decision", **kw):
    return store.add_node(project, type, title, "body text", provenance=P, **kw)


def _e(store, src, dst, type="SUPPORTED_BY", *, project="p1", **kw):
    return store.add_edge(project, src, type, dst, provenance=P, **kw)


def test_superseded_requires_human_actor(store):
    a = _n(store)
    for actor in ("auto:reviewer", "system", "check:ci"):
        with pytest.raises(PermissionError):
            store.set_status(a, "superseded", actor=actor, reason="x")
    store.set_status(a, "superseded", actor="human:web", reason="ok")
    assert store.get_node(a).status == "superseded"
    with pytest.raises(PermissionError):
        _n(store, "other", status="superseded", actor="system")
    b = _n(store, "b")
    c = _n(store, "c")
    e = _e(store, b, c)
    with pytest.raises(PermissionError):
        store.set_status(e, "superseded", actor="auto:reviewer", reason="x")


def test_pending_edges_definition(store):
    a, b, c, d = _n(store, "a"), _n(store, "b"), _n(store, "c"), _n(store, "d")
    pend = _e(store, a, b, "SUPPORTED_BY")
    done = _e(store, a, c, "AFFECTS")
    store.set_status(done, "supported", actor="human:cli", reason="r")
    rej = _e(store, a, d, "REFERENCES")
    store.set_status(rej, "rejected", actor="human:cli", reason="r")
    _e(store, a, b, "MADE_IN")  # structural: never pending
    store.set_status(c, "rejected", actor="human:cli", reason="r")  # end rejected
    _e(store, c, d, "CONSIDERED")
    other = _n(store, "o", project="p2")
    other2 = _n(store, "o2", project="p2")
    _e(store, other, other2, project="p2")
    ids = [e.id for e in store.pending_edges("p1")]
    assert ids == [pend]
    assert all(isinstance(e, EdgeRow) for e in store.pending_edges("p1"))
    assert [e.id for e in store.pending_edges("p2")] != []
    assert store.pending_edges("nope") == []


def test_get_edge_roundtrip_and_missing(store):
    a, b = _n(store, "a"), _n(store, "b")
    e = _e(store, a, b)
    row = store.get_edge(e)
    assert (row.id, row.src_id, row.dst_id, row.type, row.status) == (e, a, b, "SUPPORTED_BY", "unverified")
    assert store.get_edge("e_missing") is None


def test_projects_table_upsert_list_order(store):
    assert store.list_projects() == []
    store.upsert_project("p_a", "alpha", "C:/a")
    store.upsert_project("p_b", "beta", None)
    store.upsert_project("p_a", "alpha2", "C:/a2")
    rows = store.list_projects()
    assert [r.project_id for r in rows] == ["p_a", "p_b"]  # most recently seen first
    assert isinstance(rows[0], ProjectRow)
    assert (rows[0].name, rows[0].root) == ("alpha2", "C:/a2")
    assert rows[1].root is None


def test_v4_database_upgraded_to_v5_with_projects(tmp_path):
    path = tmp_path / "old.db"
    with Store(path) as s:
        _n(s)
        s._conn.execute("DROP TABLE projects")
        s._conn.execute("DELETE FROM schema_version")
        s._conn.execute("INSERT INTO schema_version VALUES (4)")
    with Store(path) as s:
        assert s._conn.execute("SELECT version FROM schema_version").fetchall() == [(6,)]
        s.upsert_project("p_x", "x", None)
        assert [r.name for r in s.list_projects()] == ["x"]
        assert s._conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0] == 1
    with Store(path) as s:  # reopening is a no-op
        assert s._conn.execute("SELECT version FROM schema_version").fetchall() == [(6,)]


def test_v4_upgrade_concurrent_first_open(tmp_path):
    path = tmp_path / "old.db"
    with Store(path) as s:
        s._conn.execute("DROP TABLE projects")
        s._conn.execute("DELETE FROM schema_version")
        s._conn.execute("INSERT INTO schema_version VALUES (4)")
    errors = []

    def go():
        try:
            with Store(path) as s:
                s.upsert_project("p", "n", None)
        except Exception as exc:  # noqa: BLE001 - the test reports any failure
            errors.append(exc)

    threads = [threading.Thread(target=go) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []


def test_latest_active_project_id_without_projects_rows(store):
    assert store.latest_active_project_id() is None
    _n(store, "a", project="p1")
    _n(store, "b", project="p2")
    assert store.latest_active_project_id() == "p2"


def test_project_counts_use_review_queue_and_pending_edges(store):
    a, b, c = _n(store, "a"), _n(store, "b"), _n(store, "c")
    store.set_status(c, "supported", actor="human:cli", reason="r")
    _e(store, a, b)
    counts = store.project_counts("p1")
    assert isinstance(counts, ProjectCounts)
    assert counts.pending_records == len(store.review_queue("p1")) == 2
    assert counts.pending_relationships == len(store.pending_edges("p1")) == 1
    assert counts.total_nodes == 3


def test_list_nodes_status_filter_limit_order(store):
    ids = [_n(store, f"n{i}") for i in range(4)]
    store.set_status(ids[0], "supported", actor="human:cli", reason="r")
    # explicit timestamps: the Windows clock can tie within one tick
    store._conn.execute("UPDATE nodes SET updated_at = '2999-01-01T00:00:00' WHERE id = ?", (ids[0],))
    allrows = store.list_nodes("p1")
    assert [r.id for r in allrows][0] == ids[0]  # most recently updated first
    assert len(store.list_nodes("p1", limit=2)) == 2
    assert {r.id for r in store.list_nodes("p1", statuses=["supported"])} == {ids[0]}
    assert store.list_nodes("p2") == []


def test_list_edges_among_only_inner_edges_and_chunking(store):
    a, b, c = _n(store, "a"), _n(store, "b"), _n(store, "c")
    e1 = _e(store, a, b)
    _e(store, b, c)
    assert [e.id for e in store.list_edges_among("p1", [a, b])] == [e1]
    assert store.list_edges_among("p1", []) == []
    big = [a, b] + [f"n_fake{i}" for i in range(5000)]
    assert [e.id for e in store.list_edges_among("p1", big)] == [e1]
    assert store.list_edges_among("p1", [a, b], statuses=["rejected"]) == []
    assert store.list_edges_among("p2", [a, b]) == []


def test_neighbour_ids_one_hop_hides_history_by_default(store):
    a, b, c, d = _n(store, "a"), _n(store, "b"), _n(store, "c"), _n(store, "d")
    _e(store, a, b)
    _e(store, c, a)
    e3 = _e(store, a, d)
    store.set_status(d, "rejected", actor="human:cli", reason="r")
    assert store.neighbour_ids("p1", [a]) == {b, c}
    assert store.neighbour_ids("p1", [a], include_history=True) == {b, c, d}
    store.set_status(e3, "rejected", actor="human:cli", reason="r")
    assert store.neighbour_ids("p1", [a], include_history=True) == {b, c}  # rejected edges never walked
    assert store.neighbour_ids("p2", [a]) == set()
    assert store.neighbour_ids("p1", []) == set()


def test_project_ids_with_nodes(store):
    assert store.project_ids_with_nodes() == []
    _n(store, "a", project="p1")
    _n(store, "b", project="p2")
    _n(store, "c", project="p2")
    assert sorted(store.project_ids_with_nodes()) == ["p1", "p2"]


def test_no_raw_sql_injection_via_ids(store):
    a = _n(store)
    assert store.neighbour_ids("p1", ["x' OR '1'='1", a]) == set()
    with pytest.raises(sqlite3.Error):
        store._conn.execute("INSERT INTO projects VALUES (NULL, NULL, NULL, NULL)")
