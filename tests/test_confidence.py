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
    # exactly the documented value at precision 0.0 (no float dust), and it clears 0.85
    assert compute_confidence(S(reviewer_agrees=True, supports_claim=True, confirmed_in_session=True,
                                type_precision=0.0)) == 0.85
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
    for i in range(5):
        store.record_label(node(store, title=f"L{i}"), "correct")
    assert run_review_pass(store, Fake(YES), on(), "p1") == 1  # 5/5 correct -> precision 1.0
    assert store.get_node(n0).status == "supported"
    with Store(":memory:") as other:  # no labels -> default precision 0.5 -> 0.875 < 0.89
        other.set_override("auto_approve_threshold", "0.89")
        m = other.add_node("p1", "Decision", "t", "b", provenance=P)
        other.set_signals(m, True, 0)
        assert run_review_pass(other, Fake(YES), on(), "p1") == 0


def _ready(store, title="A", **kw):
    n = node(store, title=title, **kw)
    store.set_signals(n, True, 0)
    return n


def test_computed_score_stored_even_when_not_approved(store):
    plain = node(store, title="B")  # no confirmation: 0.65 + 0.025 = 0.675
    flagged = node(store, title="C", needs_human=True)
    run_review_pass(store, Fake(YES), on(), "p1")
    assert store.get_node(plain).status == "unverified"
    assert store.get_node(plain).confidence == pytest.approx(0.675)
    assert store.get_node(flagged).confidence is None  # hard-gated: never scored


def test_second_pass_makes_no_llm_calls_for_unchanged_node(store):
    node(store, title="B")
    fake = Fake(YES)
    run_review_pass(store, fake, on(), "p1")
    assert fake.calls == 1
    run_review_pass(store, fake, on(), "p1")
    assert fake.calls == 1


def test_no_answer_is_not_reasked(store):
    n = _ready(store)
    no = '{"agrees": false, "supports_claim": false, "note": "no"}'
    fake = Fake(no)
    assert run_review_pass(store, fake, on(), "p1") == 0
    fake.resp = YES
    assert run_review_pass(store, fake, on(), "p1") == 0
    assert fake.calls == 1 and store.get_node(n).status == "unverified"


def test_changed_provenance_or_signals_trigger_rereview(store):
    n = node(store, title="B")
    fake = Fake(YES)
    run_review_pass(store, fake, on(), "p1")
    store.add_provenance(n, [Provenance("s1", "t2", "another supporting quote here")])
    run_review_pass(store, fake, on(), "p1")
    assert fake.calls == 2
    store.set_signals(n, True, 2)
    run_review_pass(store, fake, on(), "p1")
    assert fake.calls == 3
    run_review_pass(store, fake, on(), "p1")
    assert fake.calls == 3


def test_review_cap_limits_calls_oldest_first(store):
    ids = [node(store, title=f"T{i}") for i in range(5)]
    fake = Fake(YES)
    s = Settings(review_enabled=True, review_max_per_pass=2)
    run_review_pass(store, fake, s, "p1")
    assert fake.calls == 2
    assert [store.get_node(i).confidence is not None for i in ids] == [True, True, False, False, False]
    run_review_pass(store, fake, s, "p1")
    assert fake.calls == 4


# ---- fail-closed threshold handling (final review, item 1) -------------------

NAN, INF = float("nan"), float("inf")


def test_effective_threshold_ignores_out_of_range_and_nonfinite_override(store):
    s = on()
    for bad in ("nan", "-1", "2", "1.5", "-inf", "inf", "NaN"):
        store.set_override("auto_approve_threshold", bad)
        assert effective_threshold(store, s) == 0.85, bad
    store.set_override("auto_approve_threshold", "1.0")
    assert effective_threshold(store, s) == 1.0


@pytest.mark.parametrize("base", [NAN, -1.0, 2.0, INF, -INF])
def test_effective_threshold_bad_base_is_strictest(store, base):
    s = Settings.model_construct(review_enabled=True, auto_approve_threshold=base)  # bypasses validation
    t = effective_threshold(store, s)
    assert t == 1.0


@pytest.mark.parametrize("base", [NAN, -1.0, 2.0, INF, -INF])
@pytest.mark.parametrize("override", [None, "nan", "-1", "2", "inf"])
def test_apply_auto_approval_never_approves_with_bad_threshold(store, base, override):
    n = node(store)
    if override is not None:
        store.set_override("auto_approve_threshold", override)
    s = Settings.model_construct(review_enabled=True, auto_approve_threshold=base)
    for score in (0.0, 0.5, 0.9, 1.0):
        assert apply_auto_approval(store, s, n, score) is False
    assert store.get_node(n).status == "unverified"


@pytest.mark.parametrize("override", ["nan", "-1", "-inf"])
def test_bad_override_does_not_lower_valid_threshold(store, override):
    n = node(store)
    store.set_override("auto_approve_threshold", override)
    assert apply_auto_approval(store, on(), n, 0.5) is False
    assert store.get_node(n).status == "unverified"


@pytest.mark.parametrize("score", [NAN, INF, -INF])
def test_apply_auto_approval_rejects_nonfinite_score(store, score):
    n = node(store)
    assert apply_auto_approval(store, on(), n, score) is False


# ---- reviewer outage is not a verdict (final review, item 3) -----------------

from acki_kg.llm import LlmError  # noqa: E402


class Seq:
    """Returns/raises scripted responses in order; repeats the last one when exhausted."""

    def __init__(self, *responses):
        self.responses, self.calls = list(responses), 0

    def complete(self, prompt, *, system, model):
        self.calls += 1
        r = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(r, Exception):
            raise r
        return r


def test_llm_error_stores_no_score_and_no_fingerprint_then_rereviews(store):
    n = _ready(store)
    down = Seq(LlmError("claude -p exited 1"))
    assert run_review_pass(store, down, on(), "p1") == 0
    assert down.calls == 2  # one retry, then give up on this node for this pass
    row = store.get_node(n)
    assert row.confidence is None and row.status == "unverified"
    assert store.get_review_fingerprint(n) is None
    up = Seq(YES)
    assert run_review_pass(store, up, on(), "p1") == 1  # re-reviewed on the next pass
    assert up.calls == 1 and store.get_node(n).status == "supported"


def test_invalid_output_after_retry_is_recorded_as_disagree(store):
    n = node(store)
    fake = Seq("garbage")
    run_review_pass(store, fake, on(), "p1")
    assert fake.calls == 2
    assert store.get_review_fingerprint(n) is not None
    assert store.get_node(n).confidence == pytest.approx(0.025)  # precision term only
    run_review_pass(store, fake, on(), "p1")
    assert fake.calls == 2  # a genuine "no" is not re-asked


def test_pass_stops_after_three_consecutive_llm_errors(store):
    ids = [node(store, title=f"T{i}") for i in range(6)]
    down = Seq(LlmError("offline"))
    assert run_review_pass(store, down, on(), "p1") == 0
    assert down.calls == 3 * 2
    assert all(store.get_review_fingerprint(i) is None for i in ids)
    assert all(store.get_node(i).confidence is None for i in ids)


def test_llm_error_counter_resets_after_a_good_review(store):
    ids = [node(store, title=f"T{i}") for i in range(5)]
    err = LlmError("blip")
    # node0: error x2; node1: error x2; node2: ok; node3: error x2; node4: error x2 -> no early stop
    fake = Seq(err, err, err, err, YES, err, err, err, err, YES)
    run_review_pass(store, fake, on(), "p1")
    assert fake.calls == 9
    assert [store.get_review_fingerprint(i) is not None for i in ids] == [False, False, True, False, False]
