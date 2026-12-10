import pytest

from acki_kg.config import Settings
from acki_kg.duel import DuelError, list_duel_dirs, read_duel
from duel_helpers import RESOLUTION, write_duel


def test_reads_a_closed_duel(tmp_path):
    d = read_duel(write_duel(tmp_path))
    assert d.room_id == "room1" and d.topic == "cache design" and d.workspace == "/proj"
    assert [m.kind for m in d.messages] == ["proposal", "challenge", "agree"]
    assert d.resolution["text"] == RESOLUTION and d.finished
    assert d.participants == ("alice", "bob") and d.line_count == 6


def test_unclosed_is_unfinished_and_lost_is_finished(tmp_path):
    assert not read_duel(write_duel(tmp_path, "a", closed=False)).finished
    assert read_duel(write_duel(tmp_path, "b", closed=False, lost=True)).finished


@pytest.mark.parametrize("content", [
    "not json\n",
    '{"schema": "other/v9"}\n',
    "[1, 2]\n",
    "",
])
def test_bad_files_raise_duel_error(tmp_path, content):
    d = tmp_path / "bad"
    d.mkdir()
    (d / "events.ndjson").write_text(content, encoding="utf-8")
    with pytest.raises(DuelError):
        read_duel(d)


def test_room_id_must_match_directory(tmp_path):
    d = write_duel(tmp_path, "real")
    d.rename(tmp_path / "renamed")
    with pytest.raises(DuelError):
        read_duel(tmp_path / "renamed")


def test_oversized_file_rejected(tmp_path):
    d = write_duel(tmp_path)
    with (d / "events.ndjson").open("ab") as f:
        f.write(b" " * (10 * 1024 * 1024))
    with pytest.raises(DuelError):
        read_duel(d)


def test_listing_skips_unsafe_names_and_missing_root(tmp_path):
    write_duel(tmp_path, "good")
    (tmp_path / "has space").mkdir()
    (tmp_path / "empty").mkdir()
    assert [p.name for p in list_duel_dirs(tmp_path)] == ["good"]
    assert list_duel_dirs(tmp_path / "nope") == []


def test_setting_reads_env(tmp_path, monkeypatch):
    monkeypatch.setenv("ACKI_DUEL_SESSIONS_DIR", str(tmp_path))
    assert Settings().duel_sessions_dir == tmp_path
