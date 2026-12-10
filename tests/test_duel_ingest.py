import pytest

from acki_kg.confidence import apply_auto_approval
from acki_kg.config import Settings
from acki_kg.duel import DuelError, ingest_duel, read_duel
from acki_kg.extractor import ExtractionError
from acki_kg.project import Project
from acki_kg.retrieval import Retrieval
from acki_kg.store import Store
from duel_helpers import OBJECTION, PROPOSAL, write_duel
from test_pipeline import E, R, FakeLlm, dump, nodes, result

KEY = "sk-ant-api03-" + "A" * 40  # obviously fake planted secret
P_QUOTE = "I propose a local in-memory cache in each process"
O_QUOTE = "A local cache breaks with three replicas"
GOOD = result(
    [R("alt", "Alternative", "Local in-memory cache", P_QUOTE, "room1-m1"),
     R("obs", "Observation", "Replicas do not share memory", O_QUOTE, "room1-m2"),
     R("rogue", "Decision", "Use a local cache", P_QUOTE, "room1-m1")],
    [E("conclusion", "CONSIDERED", "alt", P_QUOTE, "room1-m1")],
)


@pytest.fixture
def settings(tmp_path):
    return Settings(db_path=tmp_path / "kg.db")


@pytest.fixture
def store(settings):
    s = Store(settings.db_path)
    yield s
    s.close()


@pytest.fixture
def project(tmp_path):
    return Project("p_test", tmp_path, "test")


def run(tmp_path, store, settings, project, llm, **kw):
    duel = read_duel(write_duel(tmp_path / "d", **kw))
    return ingest_duel(store, llm, settings, duel=duel, project=project)


def test_agreed_duel_builds_decision_with_alternative(tmp_path, store, settings, project):
    run(tmp_path, store, settings, project, FakeLlm([GOOD]))
    decisions = nodes(store, "Decision")
    assert len(decisions) == 1 and decisions[0][2].startswith("Use Redis") and decisions[0][4] == "unverified"
    assert [n[2] for n in nodes(store, "Session")] == ["duel:room1"]
    r = Retrieval(store)
    found = [v for v in r.search_knowledge("p_test", "Redis") if v.type == "Decision"]
    assert found
    assert "Local in-memory cache" in [v.title for v in r.get_related("p_test", found[0].id)]


def test_unagreed_duel_has_no_decision_even_if_llm_returns_one(tmp_path, store, settings, project):
    run(tmp_path, store, settings, project, FakeLlm([GOOD]), outcome="disagreed")
    assert nodes(store, "Decision") == []
    assert [n[2] for n in nodes(store, "Task")] == ["Open question: cache design"]


def test_secret_never_reaches_database_or_llm(tmp_path, store, settings, project):
    llm = FakeLlm(forbid=[KEY])
    run(tmp_path, store, settings, project, llm, topic=f"deploy {KEY}",
        resolution_text=f"Use the key {KEY} from the environment",
        messages=[("alice", "proposal", f"{PROPOSAL} Key: {KEY}"), ("bob", "agree", OBJECTION)])
    assert llm.calls >= 1 and KEY not in dump(settings.db_path)
    assert all(n[5] for n in nodes(store, "Decision"))  # needs_human


def test_second_run_does_nothing(tmp_path, store, settings, project):
    run(tmp_path, store, settings, project, FakeLlm([GOOD]))
    before, llm = len(nodes(store)), FakeLlm()
    rep = run(tmp_path, store, settings, project, llm)
    assert rep.skipped_unchanged and llm.calls == 0 and len(nodes(store)) == before


def test_failed_extraction_writes_nothing_and_can_be_retried(tmp_path, store, settings, project):
    with pytest.raises(ExtractionError):
        run(tmp_path, store, settings, project, FakeLlm(["junk", "junk"]))
    assert nodes(store) == [] and store.get_cursor("duel:room1") == 0
    run(tmp_path, store, settings, project, FakeLlm([GOOD]))
    assert nodes(store, "Decision")


def test_unfinished_duel_needs_explicit_permission(tmp_path, store, settings, project):
    duel = read_duel(write_duel(tmp_path / "d", closed=False))
    with pytest.raises(DuelError):
        ingest_duel(store, FakeLlm(), settings, duel=duel, project=project)
    ingest_duel(store, FakeLlm(), settings, duel=duel, project=project, allow_unfinished=True)
    assert nodes(store, "Decision") == [] and nodes(store, "Task")


def test_duel_records_are_never_auto_approved(tmp_path, store, settings, project):
    run(tmp_path, store, settings, project, FakeLlm([GOOD]))
    eager = Settings(db_path=settings.db_path, review_enabled=True, auto_approve_threshold=0.0)
    queue = store.review_queue("p_test")
    assert queue
    for node in queue:
        assert not apply_auto_approval(store, eager, node.id, 1.0)
    assert {n[4] for n in nodes(store)} == {"unverified"}
