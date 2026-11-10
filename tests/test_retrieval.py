import pytest

from acki_kg.retrieval import ContextPackage, RecordView, Retrieval
from acki_kg.store import Store
from acki_kg.types import Provenance

P = [Provenance("s1", "t1", "we chose redis for caching")]


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


@pytest.fixture
def r(store):
    return Retrieval(store)


def N(store, title, body="body text", *, project="p1", type="Decision", **kw):
    return store.add_node(project, type, title, body, provenance=P, **kw)


def test_results_scoped_to_project(store, r):
    a = N(store, "redis cache", project="p1")
    N(store, "redis cache", project="p2")
    res = r.search_knowledge("p1", "redis")
    assert [v.id for v in res] == [a]
    assert r.search_knowledge("p3", "redis") == []
    e = N(store, "ent", project="p1", type="Entity")
    assert r.get_related("p2", e) == []


def test_unverified_record_labeled(store, r):
    a = N(store, "redis cache")
    v = r.get_record("p1", a)
    assert "unverified" in v.labels and v.status == "unverified"
    b = N(store, "redis two", needs_human=True)
    assert "needs_review" in r.get_record("p1", b).labels
    c = N(store, "redis three", status="validated", actor="human:me")
    assert "human_validated" in r.get_record("p1", c).labels


def test_auto_approved_labeled(store, r):
    a = N(store, "redis cache")
    store.set_status(a, "supported", actor="auto:reviewer", reason="auto_approved: score 0.9")
    v = r.get_record("p1", a)
    assert "auto_approved" in v.labels and "unverified" not in v.labels
    b = N(store, "redis b")
    store.set_status(b, "supported", actor="human:me", reason="ok")
    assert "auto_approved" not in r.get_record("p1", b).labels


def test_rejected_and_superseded_hidden_by_default_shown_with_history(store, r):
    ok = N(store, "redis ok")
    rej = N(store, "redis rejected")
    sup = N(store, "redis superseded")
    store.set_status(rej, "rejected", actor="human:me", reason="x")
    store.set_status(sup, "superseded", actor="human:me", reason="x")
    assert [v.id for v in r.search_knowledge("p1", "redis")] == [ok]
    res = r.search_knowledge("p1", "redis", include_history=True)
    assert {v.id for v in res} == {ok, rej, sup}
    by = {v.id: v for v in res}
    assert "rejected" in by[rej].labels and "superseded" in by[sup].labels
    # hidden nodes are not walked through or returned
    ent = N(store, "ent", type="Entity")
    store.add_edge("p1", ok, "AFFECTS", ent, provenance=P)
    store.add_edge("p1", rej, "AFFECTS", ent, provenance=P)
    assert [v.id for v in r.get_related("p1", ent)] == [ok]
    assert {v.id for v in r.get_related("p1", ent, include_history=True)} == {ok, rej}


def test_decision_history_orders_chain(store, r):
    d1 = N(store, "first")
    d2 = N(store, "second")
    d3 = N(store, "third")
    store.add_edge("p1", d2, "SUPERSEDES", d1, provenance=P)
    store.add_edge("p1", d3, "SUPERSEDES", d2, provenance=P)
    store.set_status(d1, "superseded", actor="human:me", reason="x")
    store.set_status(d2, "superseded", actor="human:me", reason="x")
    other = N(store, "unrelated")
    for start in (d1, d2, d3):
        h = r.get_decision_history("p1", start)
        assert [v.id for v in h] == [d1, d2, d3]
    assert "superseded" in r.get_decision_history("p1", d3)[0].labels
    assert [v.id for v in r.get_decision_history("p1", other)] == [other]
    assert r.get_decision_history("p2", d1) == []


def test_related_follows_edge_types_and_depth(store, r):
    d = N(store, "dec")
    ev = N(store, "evidence", type="Evidence")
    ent = N(store, "entity", type="Entity")
    art = N(store, "artifact", type="Artifact")
    store.add_edge("p1", d, "SUPPORTED_BY", ev, provenance=P)
    store.add_edge("p1", d, "AFFECTS", ent, provenance=P)
    store.add_edge("p1", ent, "IMPLEMENTED_IN", art, provenance=P)
    assert {v.id for v in r.get_related("p1", d)} == {ev, ent}
    assert {v.id for v in r.get_related("p1", d, depth=2)} == {ev, ent, art}
    assert [v.id for v in r.get_related("p1", d, edge_types=["SUPPORTED_BY"], depth=3)] == [ev]
    assert {v.id for v in r.get_related("p1", d, depth=99)} == {ev, ent, art}
    assert {v.id for v in r.get_related("p1", d, depth=0)} == {ev, ent}


def test_context_respects_budget_and_sets_truncated(store, r):
    for i in range(5):
        N(store, f"redis choice {i}", "x" * 400)
    full = r.assemble_task_context("p1", "redis choice", token_budget=100000)
    assert not full.truncated and len(full.items) == 5
    pkg = r.assemble_task_context("p1", "redis choice", token_budget=250)
    assert pkg.truncated and 0 < len(pkg.items) < 5
    assert pkg.token_estimate <= 250
    # first item alone exceeds budget: returned clipped, truncated
    tiny = r.assemble_task_context("p1", "redis choice", token_budget=20)
    assert len(tiny.items) == 1 and tiny.truncated and tiny.token_estimate <= 20
    assert tiny.items[0].record.provenance and tiny.items[0].record.untrusted
    empty = r.assemble_task_context("p1", "zzzz nothing", token_budget=10)
    assert empty.items == [] and not empty.truncated
    assert isinstance(r.assemble_task_context("p1", '!!! ??? "(', token_budget=10), ContextPackage)


def test_context_prefers_current_over_superseded(store, r):
    old = N(store, "legacy store", "memcached old")
    new = N(store, "redis cache", "redis new")
    store.add_edge("p1", new, "SUPERSEDES", old, provenance=P)
    store.set_status(old, "superseded", actor="human:me", reason="x")
    other = N(store, "caching strategy redis notes")
    pkg = r.assemble_task_context("p1", "redis cache", token_budget=10000)
    ids = [i.record.id for i in pkg.items]
    assert ids.index(old) == len(ids) - 1 and other in ids
    item = pkg.items[-1]
    assert "superseded" in item.record.labels and "superseded by redis cache" in item.reason
    # a superseded node not reached via SUPERSEDES from a current decision is excluded
    stray = N(store, "redis stray")
    store.set_status(stray, "superseded", actor="human:me", reason="x")
    ids2 = [i.record.id for i in r.assemble_task_context("p1", "redis stray", token_budget=10000).items]
    assert stray not in ids2


def test_every_item_has_reason_and_provenance(store, r):
    d = N(store, "redis cache")
    ev = N(store, "benchmark", type="Evidence")
    store.add_edge("p1", d, "SUPPORTED_BY", ev, provenance=P)
    pkg = r.assemble_task_context("p1", "use redis", token_budget=10000)
    assert len(pkg.items) == 2
    for it in pkg.items:
        assert it.reason and it.record.provenance
    assert pkg.items[0].reason.startswith("matched keywords: redis")
    assert pkg.items[1].reason == "SUPPORTED_BY evidence of redis cache"


def test_all_views_untrusted_true(store, r):
    a = N(store, "redis cache")
    b = N(store, "redis rej")
    store.set_status(b, "rejected", actor="human:me", reason="x")
    ent = N(store, "ent", type="Entity")
    store.add_edge("p1", a, "AFFECTS", ent, provenance=P)
    views = (
        r.search_knowledge("p1", "redis", include_history=True)
        + [r.get_record("p1", b)]
        + r.get_related("p1", a)
        + r.get_decision_history("p1", a)
        + [i.record for i in r.assemble_task_context("p1", "redis", token_budget=1000).items]
    )
    assert views and all(isinstance(v, RecordView) and v.untrusted is True for v in views)


def test_get_record_other_project_returns_none(store, r):
    a = N(store, "redis cache", project="p1")
    assert r.get_record("p2", a) is None
    assert r.get_record("p1", "n_missing") is None


def test_unverified_supersession_marked_unconfirmed_and_ordered_last(store, r):
    new = N(store, "redis cache", "redis new")
    cand = N(store, "memcached", "older candidate")
    conf = N(store, "redis evidence", type="Evidence")
    store.add_edge("p1", new, "SUPERSEDES", cand, provenance=P)  # unverified
    store.add_edge("p1", new, "SUPPORTED_BY", conf, provenance=P)
    pkg = r.assemble_task_context("p1", "redis cache", token_budget=10000)
    ids = [i.record.id for i in pkg.items]
    assert ids.index(cand) > ids.index(conf)
    it = pkg.items[ids.index(cand)]
    assert it.reason == "proposed: may be superseded by redis cache (unconfirmed)"
    assert "unconfirmed_supersession" in it.record.labels


def test_unverified_supersession_mirror_wording(store, r):
    old = N(store, "redis cache", "redis old")
    newer = N(store, "memcached swap", "newer candidate")
    store.add_edge("p1", newer, "SUPERSEDES", old, provenance=P)
    pkg = r.assemble_task_context("p1", "redis cache", token_budget=10000)
    it = next(i for i in pkg.items if i.record.id == newer)
    assert it.reason == "proposed: may supersede redis cache (unconfirmed)"
    assert "unconfirmed_supersession" in it.record.labels


def test_supported_supersession_keeps_confirmed_wording(store, r):
    new = N(store, "redis cache", "redis new")
    cand = N(store, "memcached", "older candidate")
    store.add_edge("p1", new, "SUPERSEDES", cand, provenance=P, status="supported")
    it = next(i for i in r.assemble_task_context("p1", "redis cache", token_budget=10000).items
              if i.record.id == cand)
    assert it.reason == "superseded by redis cache"
    assert "unconfirmed_supersession" not in it.record.labels


def test_history_long_chain_no_recursion_error(store, r):
    ids = [N(store, "d0")]
    for i in range(1, 1500):
        ids.append(N(store, f"d{i}"))
        store.add_edge("p1", ids[-1], "SUPERSEDES", ids[-2], provenance=P)
    h = r.get_decision_history("p1", ids[700])
    assert [v.id for v in h] == ids


def test_history_diamonds_terminate(store, r):
    top = N(store, "top")
    prev = top
    all_ids = [top]
    for i in range(30):
        a, b, join = N(store, f"a{i}"), N(store, f"b{i}"), N(store, f"j{i}")
        for x in (a, b):
            store.add_edge("p1", x, "SUPERSEDES", prev, provenance=P)
            store.add_edge("p1", join, "SUPERSEDES", x, provenance=P)
        all_ids += [a, b, join]
        prev = join
    h = r.get_decision_history("p1", top)
    assert len(h) == len(all_ids) == len({v.id for v in h})


def test_history_cycle_terminates(store, r):
    a, b = N(store, "a"), N(store, "b")
    store.add_edge("p1", a, "SUPERSEDES", b, provenance=P)
    store.add_edge("p1", b, "SUPERSEDES", a, provenance=P)
    assert {v.id for v in r.get_decision_history("p1", a)} == {a, b}


def test_keyword_reason_falls_back_to_full_text_match(store, r, monkeypatch):
    n = N(store, "caching layer", "uses caches")
    row = store.get_node(n)
    monkeypatch.setattr(store, "search_fts", lambda *a, **k: [row])  # e.g. a prefix/stem-style match
    pkg = r.assemble_task_context("p1", "cach", token_budget=10000)
    assert pkg.items[0].reason == "full-text match"


def test_search_punctuation_and_limit_clamp(store, r):
    for i in range(3):
        N(store, f"redis {i}")
    assert r.search_knowledge("p1", "!!! ??? \"(") == []
    assert len(r.search_knowledge("p1", "redis", limit=-5)) == 1
    assert len(r.search_knowledge("p1", "redis", limit=0)) == 1
    assert len(r.search_knowledge("p1", "redis", limit=500)) == 3
