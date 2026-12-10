import sqlite3

import pytest

from acki_kg.store import Store
from acki_kg.types import Provenance, to_utc


@pytest.mark.parametrize("raw, expected", [
    ("2026-11-03T10:00:00Z", "2026-11-03T10:00:00.000000+00:00"),
    ("2026-11-03T15:30:00+05:30", "2026-11-03T10:00:00.000000+00:00"),
    ("2026-11-03T10:00:00", "2026-11-03T10:00:00.000000+00:00"),
    ("yesterday", None), ("", None), (None, None),
])
def test_to_utc(raw, expected):
    assert to_utc(raw) == expected


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "kg.db") as s:
        yield s


def prov(said_at, turn="t1"):
    return Provenance("s1", turn, "we chose redis for caching", None, said_at)


def test_record_time_is_the_earliest_source(store):
    nid = store.add_node("p", "Decision", "Redis", "b", provenance=[prov("2026-11-10T00:00:00.000000+00:00")])
    store.add_provenance(nid, [prov("2026-11-03T00:00:00.000000+00:00", "t2")])
    assert store.record_time(nid) == ("2026-11-03T00:00:00.000000+00:00", True)
    assert store.provenance_for(nid)[0].said_at == "2026-11-10T00:00:00.000000+00:00"


def test_record_without_time_falls_back_to_created_at(store):
    nid = store.add_node("p", "Decision", "Redis", "b", provenance=[prov(None)])
    assert store.record_time(nid) == (store.get_node(nid).created_at, False)


def test_version_5_database_upgrades_and_keeps_rows(tmp_path):
    path = tmp_path / "old.db"
    with Store(path) as s:
        nid = s.add_node("p", "Decision", "Redis", "b", provenance=[prov(None)])
    raw = sqlite3.connect(path)
    raw.executescript("ALTER TABLE provenance DROP COLUMN said_at; UPDATE schema_version SET version = 5;")
    raw.close()
    for _ in range(2):
        with Store(path) as s:
            assert s.provenance_for(nid)[0].said_at is None
            assert s._conn.execute("SELECT version FROM schema_version").fetchall() == [(6,)]


from acki_kg.config import Settings
from acki_kg.duel import ingest_duel, read_duel
from acki_kg.pipeline import ingest_session
from acki_kg.project import Project
from duel_helpers import write_duel
from test_pipeline import GOOD, FakeLlm, base_lines, write_transcript


def all_times(store):
    return [r[0] for r in store._conn.execute("SELECT said_at FROM provenance")]


def test_session_ingest_records_turn_time(tmp_path, store):
    path = write_transcript(tmp_path / "sess-0001.jsonl", base_lines())
    ingest_session(store, FakeLlm([GOOD]), Settings(db_path=tmp_path / "kg.db"),
                   transcript_path=path, project=Project("p", tmp_path, "t"))
    assert all_times(store) and set(all_times(store)) == {"2026-11-10T10:00:00.000000+00:00"}


def test_duel_ingest_records_event_time(tmp_path, store):
    duel = read_duel(write_duel(tmp_path / "d"))
    ingest_duel(store, FakeLlm(), Settings(db_path=tmp_path / "kg.db"),
                duel=duel, project=Project("p", tmp_path, "t"))
    assert all_times(store) and set(all_times(store)) == {"2026-12-01T10:00:00.000000+00:00"}


import json

from acki_kg.retrieval import Retrieval

NOV_3, NOV_18 = "2026-11-03T10:00:00Z", "2026-11-18T10:00:00Z"


def decide(store, tmp_path, sid, when, title):
    text = f"We decided: {title} for the caching layer."
    path = tmp_path / f"{sid}.jsonl"
    path.write_text(json.dumps({
        "type": "assistant", "uuid": f"{sid}-a", "sessionId": sid, "cwd": str(tmp_path), "timestamp": when,
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}) + "\n", encoding="utf-8")

    class Llm:
        def complete(self, prompt, *, system, model):
            if "supersede" in system:
                return '{"supersedes": true, "reason": "same cache"}'
            base = {"quote": text, "turn_uuid": f"{sid}-a"}
            return json.dumps({"records": [
                {"local_id": "d", "type": "Decision", "title": title, "body": title, "confidence": 0.9, **base},
                {"local_id": "e", "type": "Entity", "title": "caching layer", "body": "c", "confidence": 0.9, **base},
            ], "edges": [{"src_local_id": "d", "type": "AFFECTS", "dst_local_id": "e", **base}]})

    ingest_session(store, Llm(), Settings(db_path=tmp_path / "kg.db"), transcript_path=path,
                   project=Project("p", tmp_path, "t"))


@pytest.mark.parametrize("order", [("old", "new"), ("new", "old")])
def test_supersession_points_from_later_to_earlier_in_any_ingest_order(tmp_path, store, order):
    talks = {"old": (NOV_3, "Use Redis"), "new": (NOV_18, "Switch to write-through caching")}
    for sid in order:
        decide(store, tmp_path, sid, *talks[sid])
    ids = {n.title: n.id for n in store.list_nodes("p") if n.type == "Decision"}
    newer, older = ids["Switch to write-through caching"], ids["Use Redis"]
    assert store.find_edge("p", newer, "SUPERSEDES", older)
    assert not store.find_edge("p", older, "SUPERSEDES", newer)
    history = [v.title for v in Retrieval(store).get_decision_history("p", newer)]
    assert history == ["Use Redis", "Switch to write-through caching"]


from acki_kg import cli
from test_cli import env, open_store, write_session  # noqa: F401 - env is a fixture


def test_ingest_fills_missing_times_without_an_llm(env, monkeypatch):
    write_session(env.projects / "x", "s1", env.work)
    with open_store(env) as s:
        s.add_node(env.pid, "Decision", "Redis", "b",
                   provenance=[Provenance("s1", "s1-a1", "we chose redis for caching")])
    monkeypatch.setattr(cli, "make_client", lambda s: pytest.fail("no LLM needed"))
    assert cli.main(["ingest"]) == 0
    with open_store(env) as s:
        assert s.turns_without_time() == []


def test_queued_sessions_run_oldest_first(env, monkeypatch, capsys):
    for sid, when in (("aaa", "2026-11-18T10:00:00Z"), ("bbb", "2026-11-03T10:00:00Z")):
        path = write_session(env.projects / "x", sid, env.work)
        text = path.read_text(encoding="utf-8")
        assert "2026-11-10T10:00:00Z" in text
        path.write_text(text.replace("2026-11-10T10:00:00Z", when), encoding="utf-8")

    class Empty:
        def complete(self, prompt, *, system, model):
            return '{"records": [], "edges": []}'

    monkeypatch.setattr(cli, "make_client", lambda s: Empty())
    assert cli.main(["ingest", "--all"]) == 0
    out = capsys.readouterr().out
    assert out.index("bbb: ok") < out.index("aaa: ok")


from acki_kg.reviewloop import _render
from acki_kg.viewer.api import _prov


def test_review_and_viewer_show_when_it_was_said(store):
    dated = store.add_node("p", "Decision", "Redis", "b", provenance=[prov("2026-11-03T10:00:00.000000+00:00")])
    undated = store.add_node("p", "Decision", "SQLite", "b", provenance=[prov(None)])
    assert "said 2026-11-03]" in _render(store, store.get_node(dated), 1, 1)
    assert "said date unknown]" in _render(store, store.get_node(undated), 1, 1)
    assert _prov(store, dated)[0]["said_at"] == "2026-11-03T10:00:00.000000+00:00"
