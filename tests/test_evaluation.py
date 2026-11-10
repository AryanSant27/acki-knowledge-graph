import random
from types import SimpleNamespace

import pytest

from acki_kg import cli
from acki_kg.config import Settings
from acki_kg.evaluation import (
    audit_sample,
    evaluation_report,
    sample_for_labeling,
    tighten_threshold,
)
from acki_kg.project import resolve_project
from acki_kg.store import Store
from acki_kg.types import Provenance

REASON = "auto_approved: score 0.9"


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "kg.db")
    yield s
    s.close()


_counter = [0]


def mk(store, conf, *, project="p1", label=None, auto=False, title=None, body="body text", source="sample"):
    _counter[0] += 1
    nid = store.add_node(
        project, "Decision", title or f"Decision {_counter[0]}", body,
        provenance=[Provenance("s1", f"t{_counter[0]}", "we decided this", "run-1")], actor="extractor",
    )
    if conf is not None:
        store.set_confidence(nid, conf)
    if auto:
        store.set_status(nid, "supported", actor="auto:reviewer", reason=REASON)
    if label:
        store.record_label(nid, label, actor="human:cli", source=source)
    return nid


# ---- sampling ---------------------------------------------------------------

def test_sample_excludes_labeled_and_is_stratified(store):
    near_ids = {mk(store, 0.80 + i * 0.01) for i in range(0, 20)}  # 0.80 .. 0.99
    far_ids = {mk(store, 0.05 + i * 0.03) for i in range(0, 25)}  # 0.05 .. 0.77
    labeled = mk(store, 0.85, label="correct")
    null_conf = mk(store, None)
    other = mk(store, 0.85, project="p2")
    got = sample_for_labeling(store, "p1", n=10, threshold=0.85)
    ids = [n.id for n in got]
    assert len(got) == 10 and len(set(ids)) == 10
    assert labeled not in ids and null_conf not in ids and other not in ids
    near = [n for n in got if abs(n.confidence - 0.85) <= 0.1 + 1e-9]
    assert len(near) >= 5
    assert any(n.confidence < 0.7 for n in got)  # the rest spread over the range
    assert {n.id for n in got} <= near_ids | far_ids
    # deterministic
    assert [n.id for n in sample_for_labeling(store, "p1", n=10, threshold=0.85)] == ids


def test_sample_returns_all_when_few_and_never_more_than_n(store):
    a = mk(store, 0.9)
    b = mk(store, 0.2)
    assert {n.id for n in sample_for_labeling(store, "p1", n=25, threshold=0.85)} == {a, b}
    assert len(sample_for_labeling(store, "p1", n=1, threshold=0.85)) == 1


# ---- report -----------------------------------------------------------------

def test_report_precision_numbers(store):
    mk(store, 0.9, label="correct", auto=True, source="audit")
    mk(store, 0.9, label="correct", auto=True, source="audit")
    mk(store, 0.9, label="wrong", auto=True, source="audit")
    mk(store, 0.88, label="wrong", auto=True)  # sample-origin: biased, pooled only
    mk(store, 0.5, label="noise")
    mk(store, 0.4, label="correct")
    mk(store, 0.95)  # unlabeled: ignored
    mk(store, 0.9, label="wrong", project="p2")  # other project: ignored
    r = evaluation_report(store, "p1")
    assert r.labeled == 6
    assert r.precision_all == pytest.approx(3 / 6)
    assert r.n_audit_labeled == 3
    assert r.precision_auto_approved == pytest.approx(2 / 3)  # audit-origin only
    assert r.wrong_rate_auto_approved == pytest.approx(1 / 3)
    assert r.precision_auto_approved_pooled == pytest.approx(2 / 4)
    assert r.wrong_rate_auto_approved_pooled == pytest.approx(2 / 4)


def test_report_empty(store):
    r = evaluation_report(store, "p1")
    assert (r.labeled, r.precision_all, r.precision_auto_approved, r.wrong_rate_auto_approved,
            r.suggested_threshold, r.n_audit_labeled, r.precision_auto_approved_pooled,
            r.wrong_rate_auto_approved_pooled) == (0, None, None, None, None, 0, None, None)


def test_auto_approved_survives_later_human_status_change(store):
    nid = mk(store, 0.9, label="correct", auto=True, source="audit")
    store.set_status(nid, "rejected", actor="human:cli", reason="human_rejected")
    assert evaluation_report(store, "p1").precision_auto_approved == 1.0
    assert store.auto_approved_node_ids("p1") == {nid}
    assert store.auto_approved_node_ids("p2") == set()


def test_suggested_threshold_meets_bar(store):
    for _ in range(6):
        mk(store, 0.95, label="correct")
    for c in (0.8, 0.7, 0.6):
        mk(store, c, label="wrong")
    mk(store, 0.9, label="correct")
    r = evaluation_report(store, "p1")
    # >=0.9: 7 labeled, all correct. Lowering below 0.9 admits a wrong one (1/8 wrong).
    assert r.suggested_threshold == pytest.approx(0.9)


def test_suggested_threshold_none_when_unmeetable(store):
    for _ in range(4):
        mk(store, 0.95, label="correct")  # only 4 at the top: below the minimum of 5
    for c in (0.6, 0.5, 0.4, 0.3):
        mk(store, c, label="wrong")
    assert evaluation_report(store, "p1").suggested_threshold is None


def test_suggested_threshold_non_monotone_returns_lowest_passing(store):
    # 0.3 fails (1 wrong in 7), 0.5 fails (wrong 1 in 6), 0.6 is the lowest passing t.
    mk(store, 0.5, label="wrong")
    for c in (0.6, 0.7, 0.8, 0.9, 0.95, 0.3):
        mk(store, c, label="correct")
    assert evaluation_report(store, "p1").suggested_threshold == pytest.approx(0.6)


# ---- audit ------------------------------------------------------------------

def test_audit_sample_only_auto_approved_unlabeled(store):
    want = {mk(store, 0.9, auto=True) for _ in range(4)}
    mk(store, 0.9, auto=True, label="correct")
    mk(store, 0.9)  # not auto-approved
    mk(store, 0.9, auto=True, project="p2")
    got = audit_sample(store, "p1", n=10, rng=random.Random(1))
    assert {n.id for n in got} == want
    assert len(audit_sample(store, "p1", n=2, rng=random.Random(1))) == 2
    assert [n.id for n in audit_sample(store, "p1", n=2, rng=random.Random(7))] == \
        [n.id for n in audit_sample(store, "p1", n=2, rng=random.Random(7))]


# ---- tighten ----------------------------------------------------------------

def _audit(store, n, label, conf=0.99, project="p1"):
    for _ in range(n):
        mk(store, conf, label=label, auto=True, source="audit", project=project)


def test_tighten_only_raises_threshold(store):
    s = Settings()
    assert s.auto_approve_threshold == 0.85
    _audit(store, 4, "wrong")
    assert tighten_threshold(store, s, "p1") is None  # too few audited
    assert store.get_override("auto_approve_threshold") is None
    _audit(store, 1, "correct")  # 5 audited, 80% wrong
    assert tighten_threshold(store, s, "p1") == 0.9
    assert store.get_override("auto_approve_threshold") == "0.9"
    # a good audit elsewhere never lowers it
    _audit(store, 6, "correct", project="p3")
    assert tighten_threshold(store, s, "p3") is None
    assert store.get_override("auto_approve_threshold") == "0.9"


def test_tighten_needs_fresh_evidence_each_time(store):
    s = Settings()
    _audit(store, 5, "wrong")
    assert tighten_threshold(store, s, "p1") == 0.9
    for _ in range(3):  # repeated runs with no new labels never ratchet further
        assert tighten_threshold(store, s, "p1") is None
    assert store.get_override("auto_approve_threshold") == "0.9"
    _audit(store, 4, "wrong")
    assert tighten_threshold(store, s, "p1") is None  # only 4 new
    _audit(store, 1, "wrong")
    assert tighten_threshold(store, s, "p1") == 0.95  # 5 new bad audit labels: may raise again
    assert tighten_threshold(store, s, "p1") is None


def test_tighten_ignores_labels_below_effective_threshold_and_sample_labels(store):
    s = Settings()
    _audit(store, 5, "wrong", conf=0.80)  # below 0.85: would not be auto-approved now
    assert tighten_threshold(store, s, "p1") is None
    for _ in range(8):  # sample-origin labels are biased and never trigger tightening
        mk(store, 0.95, label="wrong", auto=True, source="sample")
    assert tighten_threshold(store, s, "p1") is None
    assert store.get_override("auto_approve_threshold") is None
    _audit(store, 5, "wrong", conf=0.86)
    assert tighten_threshold(store, s, "p1") == 0.9
    # the 0.86 labels are now below 0.90 and stop counting; fresh high-score ones are needed
    _audit(store, 5, "wrong", conf=0.86)
    assert tighten_threshold(store, s, "p1") is None
    _audit(store, 5, "wrong", conf=0.97)
    assert tighten_threshold(store, s, "p1") == 0.95


def test_tighten_caps_at_one(store):
    s = Settings()
    store.set_override("auto_approve_threshold", "1.0")
    _audit(store, 5, "wrong")
    assert tighten_threshold(store, s, "p1") is None
    assert store.get_override("auto_approve_threshold") == "1.0"


# ---- CLI --------------------------------------------------------------------

@pytest.fixture
def env(tmp_path, monkeypatch):
    db = tmp_path / "acki_home" / "acki.db"
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("ACKI_DB_PATH", str(db))
    monkeypatch.setenv("ACKI_CLAUDE_PROJECTS_DIR", str(tmp_path / "cp"))
    monkeypatch.delenv("ACKI_REVIEW_ENABLED", raising=False)
    monkeypatch.chdir(work)
    db.parent.mkdir(parents=True)
    return SimpleNamespace(db=db, pid=resolve_project(work).project_id)


def _forbid_llm(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("eval must not build an LLM client")
    monkeypatch.setattr(cli, "make_client", boom)


def test_cli_eval_sample_prints_masked_and_labels_nothing(env, monkeypatch, capsys):
    _forbid_llm(monkeypatch)
    with Store(env.db) as st:
        nid = mk(st, 0.88, project=env.pid, title="Use [REDACTED:api_key] store", body="masked body")
    assert cli.main(["eval", "sample", "--n", "5"]) == 0
    out = capsys.readouterr().out
    assert nid in out and "Decision" in out and "0.88" in out
    assert "Use [REDACTED:api_key] store" in out and "masked body" in out
    with Store(env.db) as st:
        assert st.labeled_nodes(env.pid) == []


def test_cli_eval_label_records_human_labels(env, monkeypatch, capsys):
    _forbid_llm(monkeypatch)
    with Store(env.db) as st:
        a = mk(st, 0.95, project=env.pid)
        b = mk(st, 0.90, project=env.pid)
        c = mk(st, 0.80, project=env.pid)
        d = mk(st, 0.70, project=env.pid)
    answers = iter(["c", "w", "n", "q"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    assert cli.main(["eval", "label"]) == 0
    with Store(env.db) as st:
        got = {n.id: lab for n, lab in st.labeled_nodes(env.pid)}
        assert got == {a: "correct", b: "wrong", c: "noise"} and d not in got
        events = st._conn.execute("SELECT actor FROM events WHERE kind = 'label'").fetchall()
        assert {e[0] for e in events} == {"human:cli"} and len(events) == 3


def test_cli_eval_label_skip_labels_nothing(env, monkeypatch):
    with Store(env.db) as st:
        mk(st, 0.9, project=env.pid)
    answers = iter(["s"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    assert cli.main(["eval", "label"]) == 0
    with Store(env.db) as st:
        assert st.labeled_nodes(env.pid) == []


def test_cli_eval_report_prints_and_tightens(env, monkeypatch, capsys):
    _forbid_llm(monkeypatch)
    with Store(env.db) as st:
        for _ in range(5):
            mk(st, 0.9, project=env.pid, label="wrong", auto=True, source="audit")
    assert cli.main(["eval", "report"]) == 0
    out = capsys.readouterr().out
    assert "labeled: 5" in out and "wrong rate (auto-approved, audit)" in out
    assert "raised auto-approve threshold to 0.9" in out
    with Store(env.db) as st:
        assert st.get_override("auto_approve_threshold") == "0.9"
    assert cli.main(["eval", "report"]) == 0  # no new evidence: no second raise
    assert "raised" not in capsys.readouterr().out
    with Store(env.db) as st:
        assert st.get_override("auto_approve_threshold") == "0.9"


def test_cli_eval_report_says_when_threshold_already_maximal(env, monkeypatch, capsys):
    with Store(env.db) as st:
        st.set_override("auto_approve_threshold", "1.0")
        for _ in range(5):
            mk(st, 1.0, project=env.pid, label="wrong", auto=True, source="audit")
    assert cli.main(["eval", "report"]) == 0
    assert "audit looks bad but the threshold is already at the maximum (1.0)" in capsys.readouterr().out


def test_cli_eval_label_tags_sources(env, monkeypatch):
    with Store(env.db) as st:
        s1 = mk(st, 0.9, project=env.pid)
        a1 = mk(st, 0.1, project=env.pid, auto=True)
    monkeypatch.setattr("acki_kg.evaluation.audit_sample", lambda store, pid, n=5, rng=None: [store.get_node(a1)])
    monkeypatch.setattr("acki_kg.evaluation.sample_for_labeling",
                        lambda store, pid, n=25, threshold=0: [store.get_node(s1)])
    answers = iter(["c", "w"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    assert cli.main(["eval", "label"]) == 0
    with Store(env.db) as st:
        src = dict(st._conn.execute("SELECT record_id, source FROM labels").fetchall())
    assert src == {s1: "sample", a1: "audit"}


def test_cli_eval_report_no_tighten_when_audit_is_good(env, monkeypatch, capsys):
    with Store(env.db) as st:
        for _ in range(5):
            mk(st, 0.9, project=env.pid, label="correct", auto=True, source="audit")
    assert cli.main(["eval", "report"]) == 0
    out = capsys.readouterr().out
    assert "raised" not in out
    with Store(env.db) as st:
        assert st.get_override("auto_approve_threshold") is None


def test_status_spot_check_line(env, capsys):
    with Store(env.db) as st:
        mk(st, 0.9, project=env.pid)
    assert cli.main(["status"]) == 0
    assert "spot-check" not in capsys.readouterr().out
    with Store(env.db) as st:
        mk(st, 0.9, project=env.pid, auto=True)
        mk(st, 0.9, project=env.pid, auto=True)
    assert cli.main(["status"]) == 0
    assert "2 auto-approved records due for spot-check" in capsys.readouterr().out
