import itertools

import pytest

from acki_kg.config import Settings
from acki_kg.confidence import Signals, apply_auto_approval, compute_confidence, effective_threshold, run_review_pass
from acki_kg.store import Store
from acki_kg.types import Provenance

P = [Provenance("s1", "t1", "we chose redis for caching")]


def S(**kw):
    base = dict(quote_valid=True, flagged=False, reviewer_agrees=False, supports_claim=False,
                confirmed_in_session=False, corroborating_turns=0, type_precision=0.5)
    base.update(kw)
    return Signals(**base)


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


def on():
    return Settings(review_enabled=True, auto_approve_threshold=0.85)


def node(store, title="Use Redis", **kw):
    return store.add_node("p1", "Decision", title, "body", provenance=P, **kw)


def test_confidence_none_when_quote_invalid_or_flagged():
    assert compute_confidence(S(quote_valid=False, reviewer_agrees=True, supports_claim=True)) is None
    assert compute_confidence(S(flagged=True, reviewer_agrees=True, supports_claim=True)) is None


def test_confidence_monotonic_in_signals():
    for a, s_, c in itertools.product([False, True], repeat=3):
        for n in range(0, 5):
            for tp in (0.0, 0.5, 1.0):
                kw = dict(reviewer_agrees=a, supports_claim=s_, confirmed_in_session=c,
                          corroborating_turns=n, type_precision=tp)
                base = compute_confidence(S(**kw))
                ups = [dict(kw, reviewer_agrees=True), dict(kw, supports_claim=True),
                       dict(kw, confirmed_in_session=True), dict(kw, corroborating_turns=n + 1),
                       dict(kw, type_precision=min(1.0, tp + 0.25))]
                for u in ups:
                    assert compute_confidence(S(**u)) >= base


def test_score_in_unit_interval_and_calibration():
    for a, s_, c, n, tp in itertools.product([False, True], [False, True], [False, True],
                                             [0, 1, 3, 99], [-1, 0, 1, 2]):
        v = compute_confidence(S(reviewer_agrees=a, supports_claim=s_, confirmed_in_session=c,
                                 corroborating_turns=n, type_precision=tp))
        assert 0.0 <= v <= 1.0
    assert compute_confidence(S(reviewer_agrees=True, supports_claim=True)) < 0.85
    assert compute_confidence(S(reviewer_agrees=True, supports_claim=True, confirmed_in_session=True,
                                corroborating_turns=3, type_precision=1.0)) >= 0.85


def test_auto_approval_sets_supported_not_validated(store):
    n = node(store)
    assert apply_auto_approval(store, on(), n, 0.9) is True
    row = store.get_node(n)
    assert row.status == "supported" and row.confidence == 0.9
    h = store.status_history_for(n)[-1]
    assert h.actor == "auto:reviewer" and h.to_status == "supported"
    assert h.reason.startswith("auto_approved:") and "0.9" in h.reason


def test_auto_approval_blocked_when_review_disabled(store):
    n = node(store)
    assert apply_auto_approval(store, Settings(review_enabled=False), n, 1.0) is False
    assert store.get_node(n).status == "unverified"


def test_auto_approval_blocked_for_needs_human_node(store):
    n = node(store, needs_human=True)
    assert apply_auto_approval(store, on(), n, 1.0) is False
    assert store.get_node(n).status == "unverified" and store.get_node(n).needs_human


def test_below_threshold_stays_unverified(store):
    n = node(store)
    assert apply_auto_approval(store, on(), n, 0.84) is False
    assert apply_auto_approval(store, on(), n, None) is False
    assert store.get_node(n).status == "unverified"


def test_effective_threshold_override(store):
    s = on()
    assert effective_threshold(store, s) == 0.85
    store.set_override("auto_approve_threshold", "0.95")
    assert effective_threshold(store, s) == 0.95
    store.set_override("auto_approve_threshold", "0.5")  # overrides only ever raise
    assert effective_threshold(store, s) == 0.85
    for bad in ("abc", "", "nan", "inf"):
        store.set_override("auto_approve_threshold", bad)
        assert effective_threshold(store, s) == 0.85


def test_auto_approval_uses_override(store):
    n = node(store)
    store.set_override("auto_approve_threshold", "0.95")
    assert apply_auto_approval(store, on(), n, 0.9) is False
    assert apply_auto_approval(store, on(), n, 0.96) is True


class Fake:
    def __init__(self, resp):
        self.resp, self.calls = resp, 0

    def complete(self, prompt, *, system, model):
        self.calls += 1
        return self.resp


YES = '{"agrees": true, "supports_claim": true, "note": "ok"}'


def test_run_review_pass_noop_when_disabled(store):
    node(store)
    fake = Fake(YES)
    assert run_review_pass(store, fake, Settings(review_enabled=False), "p1") == 0
    assert fake.calls == 0


def test_run_review_pass_approves_only_confirmed_unflagged(store):
    good = node(store, title="A")
    store.set_signals(good, True, 0)
    plain = node(store, title="B")  # reviewer yes but no confirmation -> below threshold
    flagged = node(store, title="C", needs_human=True)
    store.set_signals(flagged, True, 3)
    fake = Fake(YES)
    assert run_review_pass(store, fake, on(), "p1") == 1
    assert fake.calls == 2  # flagged node is never sent to the reviewer
    assert store.get_node(good).status == "supported"
    assert store.get_node(plain).status == "unverified"
    assert store.get_node(flagged).status == "unverified"


def test_run_review_pass_invalid_output_never_approves(store):
    n = node(store)
    store.set_signals(n, True, 3)
    assert run_review_pass(store, Fake("garbage"), on(), "p1") == 0
    assert store.get_node(n).status == "unverified"


def test_type_precision_from_labels(store):
    # confirmed + agrees + supports = 0.85; precision adds 0.05*p: 0.875 at default 0.5, 0.90 at 1.0.
    # With the threshold override at 0.89 only the labeled-precision case approves.
    store.set_override("auto_approve_threshold", "0.89")
    n0 = node(store, title="target0")
    store.set_signals(n0, True, 0)
    assert run_review_pass(store, Fake(YES), on(), "p1") == 0  # fewer than 5 labels -> default 0.5
    for i in range(5):
        store.record_label(node(store, title=f"L{i}"), "correct")
    assert run_review_pass(store, Fake(YES), on(), "p1") == 1  # 5/5 correct -> precision 1.0
    assert store.get_node(n0).status == "supported"
