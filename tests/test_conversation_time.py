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
