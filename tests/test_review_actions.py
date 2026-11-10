"""Shared human review actions: node decisions, relationship decisions, supersession confirmation."""

import re

import pytest

from acki_kg import review_actions as ra
from acki_kg.review_actions import ActionResult
from acki_kg.store import Store
from acki_kg.types import Provenance

P = [Provenance("s1", "t1", "we chose redis for caching")]
HUMAN = "human:web"


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


def _n(store, title="Use Redis", *, project="p1", type="Decision", **kw):
    return store.add_node(project, type, title, "body text", provenance=P, **kw)


def _e(store, src, dst, type="SUPPORTED_BY", *, project="p1"):
    return store.add_edge(project, src, type, dst, provenance=P)


def _hist(store, rid):
    return [(r[0], r[1], r[2], r[3]) for r in store._conn.execute(
        "SELECT from_status, to_status, actor, reason FROM status_history WHERE record_id = ? ORDER BY rowid", (rid,))]


def test_action_result_shape(store):
    a = _n(store)
    r = ra.approve_node(store, "p1", a, actor=HUMAN)
    assert isinstance(r, ActionResult) and r.ok and r.code == "ok" and r.message == "approved -> supported"


def test_approve_reject_validate_rules(store):
    a = _n(store)
    assert ra.validate_node(store, "p1", a, actor=HUMAN).message == "validated"
    r = ra.approve_node(store, "p1", a, actor=HUMAN)
    assert (r.ok, r.code) == (False, "refused") and "already validated" in r.message
    assert store.get_node(a).status == "validated"
    assert ra.reject_node(store, "p1", a, actor=HUMAN).ok  # a human may reject a validated record
    assert store.get_node(a).status == "rejected"
    for fn in (ra.approve_node, ra.reject_node, ra.validate_node):  # terminal states refuse
        res = fn(store, "p1", a, actor=HUMAN)
        assert (res.ok, res.code) == (False, "refused")
    sup = _n(store, "old")
    store.set_status(sup, "superseded", actor=HUMAN, reason="r")
    assert not ra.approve_node(store, "p1", sup, actor=HUMAN).ok
    assert not ra.validate_node(store, "p1", sup, actor=HUMAN).ok


def test_not_found_and_wrong_project(store):
    a = _n(store, project="p1")
    assert ra.approve_node(store, "p1", "n_missing", actor=HUMAN).code == "not_found"
    assert ra.approve_node(store, "p2", a, actor=HUMAN).code == "wrong_project"
    assert store.get_node(a).status == "unverified"
    assert ra.approve_edge(store, "p1", "e_missing", actor=HUMAN).code == "not_found"


def test_edit_node_refuses_flagged_text_and_keeps_old_text(store):
    a = _n(store)
    key = "sk-ant-api03-" + "A" * 40
    r = ra.edit_node(store, "p1", a, "new title", f"token {key}", actor=HUMAN)
    assert (r.ok, r.code) == (False, "refused")
    assert r.message.startswith("edit refused: new text still contains flagged content (")
    assert r.message.endswith("); old text kept") and key not in r.message
    assert store.get_node(a).title == "Use Redis"


def test_edit_alone_leaves_node_queued_and_none_keeps_current(store):
    a = _n(store)
    assert ra.edit_node(store, "p1", a, None, None, actor=HUMAN).message == "no change"
    r = ra.edit_node(store, "p1", a, "Use Valkey", None, actor=HUMAN)
    assert r.ok and r.message == "text updated"
    row = store.get_node(a)
    assert (row.title, row.body) == ("Use Valkey", "body text")
    assert a in [n.id for n in store.review_queue("p1")]
    assert not ra.edit_node(store, "p1", a, "  ", None, actor=HUMAN).ok


def test_ai_actor_cannot_use_actions(store):
    a, b = _n(store), _n(store, "b")
    e = _e(store, a, b, "SUPERSEDES")
    for actor in ("auto:reviewer", "system", "check:ci", ""):
        for res in (
            ra.approve_node(store, "p1", a, actor=actor), ra.reject_node(store, "p1", a, actor=actor),
            ra.validate_node(store, "p1", a, actor=actor), ra.edit_node(store, "p1", a, "x", None, actor=actor),
            ra.approve_edge(store, "p1", e, actor=actor), ra.reject_edge(store, "p1", e, actor=actor),
            ra.confirm_supersession(store, "p1", e, actor=actor),
        ):
            assert (res.ok, res.code) == (False, "refused")
    assert store.get_node(a).status == "unverified" and store.get_edge(e).status == "unverified"


def test_approve_edge_requires_pending(store):
    a, b, c, d = _n(store, "a"), _n(store, "b"), _n(store, "c"), _n(store, "d")
    e = _e(store, a, b)
    assert ra.approve_edge(store, "p1", e, actor=HUMAN).message == "relationship approved -> supported"
    assert store.get_edge(e).status == "supported"
    assert not ra.approve_edge(store, "p1", e, actor=HUMAN).ok  # already decided
    mi = _e(store, a, c, "MADE_IN")
    assert not ra.approve_edge(store, "p1", mi, actor=HUMAN).ok and not ra.reject_edge(store, "p1", mi, actor=HUMAN).ok
    store.set_status(d, "rejected", actor=HUMAN, reason="r")
    e2 = _e(store, a, d)
    assert not ra.approve_edge(store, "p1", e2, actor=HUMAN).ok
    e3 = _e(store, b, c, "AFFECTS")
    assert ra.reject_edge(store, "p1", e3, actor=HUMAN).message == "relationship rejected"
    assert store.get_edge(e3).status == "rejected"
    sup = _e(store, a, c, "SUPERSEDES")
    res = ra.approve_edge(store, "p1", sup, actor=HUMAN)
    assert not res.ok and "confirm" in res.message.lower()  # supersession has its own action


def test_confirm_supersession_marks_old_superseded_atomically(store):
    new, old = _n(store, "Use Valkey"), _n(store, "Use Redis")
    e = _e(store, new, old, "SUPERSEDES")
    r = ra.confirm_supersession(store, "p1", e, actor=HUMAN)
    assert r.ok and "Use Redis" in r.message and "Use Valkey" in r.message
    assert store.get_edge(e).status == "supported"
    assert store.get_node(old).status == "superseded" and store.get_node(new).status == "unverified"
    assert _hist(store, old)[-1] == ("unverified", "superseded", HUMAN, f"supersession_confirmed:{e}")
    assert _hist(store, e)[-1][1:3] == ("supported", HUMAN)
    kinds = [r[0] for r in store._conn.execute("SELECT kind FROM events WHERE record_id IN (?, ?)", (e, old))]
    assert kinds.count("set_status") >= 2


def test_confirm_supersession_rolls_back_on_midway_failure(store, monkeypatch):
    new, old = _n(store, "new"), _n(store, "old")
    e = _e(store, new, old, "SUPERSEDES")
    real = store.set_status

    def flaky(record_id, to_status, **kw):
        if record_id == old:
            raise RuntimeError("boom")
        return real(record_id, to_status, **kw)

    monkeypatch.setattr(store, "set_status", flaky)
    with pytest.raises(RuntimeError):
        ra.confirm_supersession(store, "p1", e, actor=HUMAN)
    assert store.get_edge(e).status == "unverified" and store.get_node(old).status == "unverified"


def test_confirm_supersession_preconditions(store):
    new, old, ent, rej = _n(store, "new"), _n(store, "old"), _n(store, "ent", type="Entity"), _n(store, "rej")
    not_sup = _e(store, new, old, "AFFECTS")
    assert not ra.confirm_supersession(store, "p1", not_sup, actor=HUMAN).ok
    non_decision = _e(store, new, ent, "SUPERSEDES")
    assert not ra.confirm_supersession(store, "p1", non_decision, actor=HUMAN).ok
    selfloop = _e(store, new, new, "SUPERSEDES")
    assert not ra.confirm_supersession(store, "p1", selfloop, actor=HUMAN).ok
    store.set_status(rej, "rejected", actor=HUMAN, reason="r")
    to_rej = _e(store, new, rej, "SUPERSEDES")
    assert not ra.confirm_supersession(store, "p1", to_rej, actor=HUMAN).ok
    good = _e(store, new, old, "SUPERSEDES")
    assert ra.confirm_supersession(store, "p1", good, actor=HUMAN).ok
    again = ra.confirm_supersession(store, "p1", good, actor=HUMAN)  # double submit
    assert (again.ok, again.code) == (False, "conflict")
    other = _n(store, "newer")
    second = _e(store, other, old, "SUPERSEDES")  # old already superseded
    assert ra.confirm_supersession(store, "p1", second, actor=HUMAN).code == "conflict"
    assert store.get_edge(second).status == "unverified"
    assert ra.confirm_supersession(store, "p2", good, actor=HUMAN).code == "wrong_project"


def test_confirm_supersession_of_validated_old_decision_keeps_history(store):
    new, old = _n(store, "new"), _n(store, "old")
    store.set_status(old, "validated", actor=HUMAN, reason="r")
    e = _e(store, new, old, "SUPERSEDES")
    assert ra.confirm_supersession(store, "p1", e, actor=HUMAN).ok
    assert [h[1] for h in _hist(store, old)][-2:] == ["validated", "superseded"]


def _scenario(actor):
    s = Store(":memory:")
    a, b, c = _n(s, "a"), _n(s, "b"), _n(s, "c")
    e1, e2 = _e(s, a, b, "SUPERSEDES"), _e(s, b, c, "AFFECTS")
    ra.approve_node(s, "p1", a, actor=actor)
    ra.validate_node(s, "p1", a, actor=actor)
    ra.edit_node(s, "p1", b, "b2", None, actor=actor)
    ra.confirm_supersession(s, "p1", e1, actor=actor)
    ra.reject_edge(s, "p1", e2, actor=actor)
    ra.reject_node(s, "p1", c, actor=actor)
    rows = [(r[0], r[1], re.sub(r"e_[0-9a-f]{32}", "E", r[2])) for r in s._conn.execute("SELECT from_status, to_status, reason FROM status_history ORDER BY rowid")]
    ev = [r[0] for r in s._conn.execute("SELECT kind FROM events ORDER BY id")]
    s.close()
    return rows, ev


def test_terminal_and_web_actor_produce_same_rows():
    assert _scenario("human:cli") == _scenario("human:web")
