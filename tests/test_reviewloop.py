import json

import pytest

from acki_kg.reviewloop import review_loop
from acki_kg.store import Store
from acki_kg.types import Provenance

KEY = "sk-ant-api03-" + "Q" * 40  # obviously fake planted secret
ORIGINAL = "Here is my key " + KEY + " for the deploy step, please wire it in."
MASKED_QUOTE = "Here is my key [REDACTED:api_key] for the deploy step"


@pytest.fixture
def projects_dir(tmp_path, monkeypatch):
    d = tmp_path / "claude_projects"
    d.mkdir()
    monkeypatch.setenv("ACKI_CLAUDE_PROJECTS_DIR", str(d))
    return d


@pytest.fixture
def store(tmp_path, projects_dir):
    s = Store(tmp_path / "kg.db")
    yield s
    s.close()


class Script:
    """Feeds scripted answers to `ask` and records everything shown."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.prompts: list[str] = []
        self.shown: list[str] = []

    def ask(self, prompt):
        self.prompts.append(prompt)
        if not self.answers:
            raise EOFError
        return self.answers.pop(0)

    def show(self, text):
        self.shown.append(text)

    @property
    def out(self):
        return "\n".join(self.shown)


def run(store, answers, project="p1"):
    sc = Script(answers)
    review_loop(store, project, ask=sc.ask, show=sc.show)
    return sc


def node(store, title="Use SQLite", body="We decided to use SQLite.", *, project="p1",
         quote="We decided to use SQLite for the local store", session="sess-1", turn="a1", **kw):
    return store.add_node(project, "Decision", title, body,
                          provenance=[Provenance(session, turn, quote, "run-1")], actor="extractor", **kw)


def flagged_node(store, **kw):
    return node(store, title="Wire deploy key", body="Configure deploy with [REDACTED:api_key].",
                quote=MASKED_QUOTE, turn="u2", needs_human=True, **kw)


def history(store, nid):
    return [(h.to_status, h.actor, h.reason) for h in store.status_history_for(nid)]


def events(store, nid):
    return store._conn.execute(
        "SELECT kind, actor, detail FROM events WHERE record_id = ? ORDER BY id", (nid,)).fetchall()


def test_approve_sets_supported_with_human_actor(store):
    nid = node(store)
    sc = run(store, ["a"])
    assert store.get_node(nid).status == "supported"
    assert history(store, nid)[-1] == ("supported", "human:cli", "human_approved")
    assert store.review_queue("p1") == []
    assert "Use SQLite" in sc.out and "We decided to use SQLite for the local store" in sc.out


def test_mark_validated_allowed_for_human(store):
    nid = flagged_node(store)
    run(store, ["v"])
    assert store.get_node(nid).status == "validated"
    assert history(store, nid)[-1][:2] == ("validated", "human:cli")
    assert store.get_node(nid).needs_human is True  # the flag is never cleared
    assert store.review_queue("p1") == []


def test_reject_hides_from_default_search(store):
    nid = node(store)
    assert [n.id for n in store.search_fts("p1", "SQLite")] == [nid]
    run(store, ["r"])
    assert store.get_node(nid).status == "rejected"
    assert history(store, nid)[-1][:2] == ("rejected", "human:cli")
    assert store.search_fts("p1", "SQLite") == []
    assert [n.id for n in store.search_fts("p1", "SQLite", include_history=True)] == [nid]


def test_edit_refuses_text_containing_secret(store, tmp_path):
    nid = flagged_node(store)
    sc = run(store, ["e", "Wire deploy key", "Use the key " + KEY + " in deploy", "q"])
    row = store.get_node(nid)
    assert row.body == "Configure deploy with [REDACTED:api_key]."
    assert "refused" in sc.out.lower()
    assert KEY not in sc.out  # the refusal never echoes the secret
    assert not [e for e in events(store, nid) if e[0] == "edit_text"]
    store.close()
    import sqlite3
    conn = sqlite3.connect(str(tmp_path / "kg.db"))
    try:
        assert KEY not in "\n".join(conn.iterdump())
    finally:
        conn.close()


def test_edit_accepts_clean_text_logs_and_stays_on_record(store):
    nid = flagged_node(store)
    other = node(store, title="Other decision")
    sc = run(store, ["e", "", "Configure deploy with a key read from the environment.", "a", "q"])
    row = store.get_node(nid)
    assert row.title == "Wire deploy key"
    assert row.body == "Configure deploy with a key read from the environment."
    assert row.status == "supported" and row.needs_human is True
    assert [e[1] for e in events(store, nid) if e[0] == "edit_text"] == ["human:cli"]
    assert [n.id for n in store.search_fts("p1", "environment")] == [nid]
    assert [n.id for n in store.review_queue("p1")] == [other]
    assert sc.out.count("Wire deploy key") >= 2  # shown again after the edit


def test_original_span_gone_message(store):
    nid = flagged_node(store, session="sess-gone")
    sc = run(store, ["o", "s"])
    assert "original transcript no longer available; deciding on masked text only" in sc.out
    assert store.get_node(nid).status == "unverified"
    assert any(e[0] == "review_action" and json.loads(e[2])["action"] == "view_original"
               for e in events(store, nid))


def test_original_span_shown_when_transcript_exists_and_never_written(store, projects_dir, tmp_path):
    proj = projects_dir / "E--work"
    proj.mkdir()
    rec = {"type": "user", "uuid": "u2", "sessionId": "sess-live", "cwd": "/w", "timestamp": "t",
           "message": {"role": "user", "content": ORIGINAL}}
    (proj / "sess-live.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")
    nid = flagged_node(store, session="sess-live")
    sc = run(store, ["o", "q"])
    assert ORIGINAL in sc.out  # human-initiated: the original is shown
    store.close()
    import sqlite3
    conn = sqlite3.connect(str(tmp_path / "kg.db"))
    try:
        assert KEY not in "\n".join(conn.iterdump())  # ...and never written anywhere
    finally:
        conn.close()
    assert nid


def test_original_span_found_through_session_queue(store, tmp_path):
    path = tmp_path / "elsewhere" / "sess-q.jsonl"
    path.parent.mkdir()
    rec = {"type": "user", "uuid": "u2", "sessionId": "sess-q", "cwd": "/w", "timestamp": "t",
           "message": {"role": "user", "content": ORIGINAL}}
    path.write_text(json.dumps(rec) + "\n", encoding="utf-8")
    store.enqueue_session("p1", "sess-q", str(path))
    flagged_node(store, session="sess-q")
    sc = run(store, ["o", "q"])
    assert ORIGINAL in sc.out


def test_quit_stops_loop(store):
    a = node(store, title="First")
    b = node(store, title="Second")
    sc = run(store, ["q"])
    assert len(sc.prompts) == 1
    assert "Second" not in sc.out
    assert store.get_node(a).status == "unverified" and store.get_node(b).status == "unverified"
    assert {n.id for n in store.review_queue("p1")} == {a, b}


def test_skip_moves_on_and_keeps_queue(store):
    a = node(store, title="First")
    b = node(store, title="Second")
    sc = run(store, ["s", "a"])
    assert store.get_node(a).status == "unverified"
    assert store.get_node(b).status == "supported"
    assert [n.id for n in store.review_queue("p1")] == [a]
    assert "Second" in sc.out


def test_show_includes_masked_quote_status_and_flags(store):
    flagged_node(store)
    sc = run(store, ["q"])
    assert MASKED_QUOTE in sc.out
    assert "unverified" in sc.out
    assert "needs_human" in sc.out
    assert KEY not in sc.out


def test_unknown_action_reprompts_and_eof_stops(store):
    nid = node(store)
    sc = run(store, ["x"])  # then EOF
    assert len(sc.prompts) == 2
    assert store.get_node(nid).status == "unverified"


def test_empty_queue_message(store):
    sc = run(store, [])
    assert "nothing to review" in sc.out.lower()
    assert sc.prompts == []


def test_review_loop_is_project_scoped(store):
    node(store, title="Mine")
    node(store, title="Theirs", project="p2")
    sc = run(store, ["a"])
    assert "Theirs" not in sc.out


# ---- final review items 4 and 9 ------------------------------------------------

def test_edit_then_skip_keeps_node_queued(store):
    nid = flagged_node(store)
    run(store, ["e", "", "Configure deploy with a key read from the environment.", "s"])
    assert store.get_node(nid).status == "unverified"
    assert [n.id for n in store.review_queue("p1")] == [nid]


def test_edit_then_quit_keeps_node_queued(store):
    nid = node(store)
    run(store, ["e", "Use SQLite locally", "", "q"])
    assert store.get_node(nid).title == "Use SQLite locally"
    assert [n.id for n in store.review_queue("p1")] == [nid]


def test_approve_key_never_downgrades_validated_node(store):
    nid = flagged_node(store)
    store.set_status(nid, "validated", actor="human:other", reason="human_validated")
    store.mark_needs_human(nid, reason="new flagged evidence")  # back in the queue
    assert [n.id for n in store.review_queue("p1")] == [nid]
    sc = run(store, ["a", "s"])
    assert store.get_node(nid).status == "validated"
    assert "already validated; press r to reject or s to skip" in sc.out
    assert history(store, nid)[-1][0] == "validated"
    sc = run(store, ["a", "r"])
    assert store.get_node(nid).status == "rejected"


# ---- relationship phase -----------------------------------------------------------------

def _edge(store, src, dst, type="SUPPORTED_BY", quote="We decided to use SQLite for the local store"):
    return store.add_edge("p1", src, type, dst, provenance=[Provenance("sess-1", "a1", quote, "run-1")],
                          actor="extractor")


def test_relationship_phase_runs_after_records(store):
    a, b = node(store, "Use SQLite"), node(store, "Evidence one", quote="Benchmarks showed SQLite is fast enough")
    e = _edge(store, a, b)
    sc = run(store, ["a", "a", "a"])  # approve both records, then the relationship
    assert store.get_node(a).status == "supported" and store.get_edge(e).status == "supported"
    out = sc.out
    assert out.index("end of review queue") < out.index("relationship")
    assert "SUPPORTED_BY" in out and "Use SQLite" in out and "Evidence one" in out


def test_relationship_approve_reject_skip_quit(store):
    a, b, c, d = (node(store, f"n{i}") for i in range(4))
    e1, e2, e3, e4 = _edge(store, a, b), _edge(store, a, c, "AFFECTS"), _edge(store, a, d, "REFERENCES"), _edge(store, b, c)
    for nid in (a, b, c, d):
        store.set_status(nid, "supported", actor="human:other", reason="r")  # records phase empty
    sc = run(store, ["a", "r", "s", "q"])
    assert store.get_edge(e1).status == "supported" and store.get_edge(e2).status == "rejected"
    assert store.get_edge(e3).status == "unverified" and store.get_edge(e4).status == "unverified"
    kinds = [r[0] for r in store._conn.execute("SELECT kind FROM events WHERE record_id IN (?, ?)", (e3, e4))]
    assert "review_action" in kinds
    assert "review stopped" in sc.out
    hist = store._conn.execute("SELECT actor FROM status_history WHERE record_id = ? ORDER BY rowid", (e1,)).fetchall()
    assert hist[-1][0] == "human:cli"


def test_supersession_confirm_prompt_names_older_decision(store):
    new, old = node(store, "Use Valkey"), node(store, "Use Redis")
    for nid in (new, old):
        store.set_status(nid, "supported", actor="human:other", reason="r")
    e = _edge(store, new, old, "SUPERSEDES")
    sc = run(store, ["a"])
    assert "marks 'Use Redis' as superseded" in sc.out
    assert store.get_edge(e).status == "supported" and store.get_node(old).status == "superseded"
    assert store.get_node(new).status == "supported"


def test_relationship_phase_skipped_when_none_pending(store):
    node(store)
    sc = run(store, ["a"])
    assert "relationship" not in sc.out.lower().replace("relationships", "")


def test_relationship_phase_does_not_print_unmasked_text(store):
    a = node(store, "Use SQLite")
    b = node(store, "Config", body="key [REDACTED:api_key] stored", quote="we set [REDACTED:api_key] in config")
    store.set_status(a, "supported", actor="human:other", reason="r")
    store.set_status(b, "supported", actor="human:other", reason="r")
    _edge(store, a, b, quote="we set [REDACTED:api_key] in config")
    sc = run(store, ["s"])
    assert KEY not in sc.out and "[REDACTED:api_key]" in sc.out
