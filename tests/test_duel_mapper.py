import pytest

from acki_kg.duel import DuelError, map_conclusion, read_duel
from acki_kg.types import is_duel_session
from duel_helpers import RESOLUTION, write_duel


def conclude(tmp_path, **kw):
    return map_conclusion(read_duel(write_duel(tmp_path, **kw)))


def test_agreed_and_acknowledged_is_a_decision(tmp_path):
    c = conclude(tmp_path)
    assert c.type == "Decision" and c.title == RESOLUTION[:120] and c.quote == RESOLUTION
    assert c.event_id == "room1-closed" and "replica count" in c.body and "alice, bob" in c.body


@pytest.mark.parametrize("kw", [
    {"ack": False}, {"outcome": "concluded", "ack": False}, {"outcome": "disagreed"},
    {"outcome": "needs_human"}, {"outcome": "abandoned"}, {"dissent": ["I still disagree"]},
    {"ack": "true"}, {"closed": False, "lost": True},
])
def test_everything_else_is_an_open_question(tmp_path, kw):
    c = conclude(tmp_path, **kw)
    assert c.type == "Task" and c.title == "Open question: cache design"


def test_title_is_first_line_capped(tmp_path):
    assert conclude(tmp_path, resolution_text="x" * 300 + "\nmore").title == "x" * 120


def test_no_resolution_text_quotes_the_topic(tmp_path):
    c = conclude(tmp_path, closed=False, lost=True)
    assert c.quote == "cache design" and c.event_id == "room1-open"


def test_undecryptable_resolution_is_refused(tmp_path):
    d = read_duel(write_duel(tmp_path))
    d.resolution["error"] = "undecryptable"
    with pytest.raises(DuelError):
        map_conclusion(d)


def test_session_prefix():
    assert is_duel_session("duel:room1") and not is_duel_session("3f2a-session")
