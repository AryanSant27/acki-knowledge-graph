from pathlib import Path

from acki_kg.config import Settings
from acki_kg.duel import ingest_duel, read_duel
from acki_kg.project import Project
from acki_kg.store import Store
from test_pipeline import FakeLlm, nodes

FIXTURES = Path(__file__).parent / "fixtures" / "duel"


def test_record_written_by_the_real_gateway_ingests(tmp_path):
    (room,) = [d for d in FIXTURES.iterdir() if d.is_dir()]
    with Store(tmp_path / "kg.db") as store:
        ingest_duel(store, FakeLlm(), Settings(db_path=tmp_path / "kg.db"), duel=read_duel(room),
                    project=Project("p_test", tmp_path, "test"))
        assert [n[2] for n in nodes(store, "Decision")] == ["go with it"]
