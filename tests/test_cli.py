import codecs
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from acki_kg import cli
from acki_kg.extractor import ExtractedRecord, ExtractionResult
from acki_kg.llm import LlmError
from acki_kg.project import resolve_project
from acki_kg.store import Store

EMPTY = ExtractionResult(records=[], edges=[]).model_dump_json()


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = tmp_path / "acki_home" / "acki.db"
    projects = tmp_path / "claude_projects"
    projects.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("ACKI_DB_PATH", str(db))
    monkeypatch.setenv("ACKI_CLAUDE_PROJECTS_DIR", str(projects))
    for var in ("ACKI_INTERNAL", "ACKI_REVIEW_ENABLED"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(work)
    pid = resolve_project(work).project_id
    return SimpleNamespace(db=db, projects=projects, work=work, pid=pid, tmp=tmp_path)


def open_store(env):
    env.db.parent.mkdir(parents=True, exist_ok=True)
    return Store(env.db)


def set_stdin(monkeypatch, text):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(text.encode("utf-8")), encoding="utf-8"))


def _line(uuid, role, text, sid, cwd):
    content = text if role == "user" else [{"type": "text", "text": text}]
    return json.dumps({
        "type": role, "uuid": uuid, "sessionId": sid, "cwd": str(cwd), "gitBranch": "main",
        "timestamp": "2026-11-10T10:00:00Z", "message": {"role": role, "content": content},
    })


def decision_text(sid):
    return f"We decided to use SQLite for the {sid} local store."


def write_session(directory: Path, sid: str, cwd: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{sid}.jsonl"
    lines = [_line(f"{sid}-u1", "user", f"Which store should {sid} use?", sid, cwd),
             _line(f"{sid}-a1", "assistant", decision_text(sid), sid, cwd)]
    path.write_text("".join(l + "\n" for l in lines), encoding="utf-8")
    return path


class FakeLlm:
    """Answers each extraction prompt with one Decision quoting that session's assistant turn.

    `fail` maps a session id to an exception raised when its turn appears in the prompt."""

    def __init__(self, fail=None):
        self.fail = fail or {}
        self.calls = 0

    def complete(self, prompt, *, system, model):
        self.calls += 1
        for sid, exc in self.fail.items():
            if f"{sid}-a1" in prompt:
                raise exc
        import re
        m = re.search(r'<turn uuid="([^"]+)-a1"', prompt)
        if not m:
            return EMPTY
        sid = m.group(1)
        rec = ExtractedRecord(local_id="d1", type="Decision", title=f"Use SQLite for {sid}",
                              body="Ships with Python.", quote=decision_text(sid)[:-1],
                              turn_uuid=f"{sid}-a1", confidence=0.9)
        return ExtractionResult(records=[rec], edges=[]).model_dump_json()


def inject(monkeypatch, fake):
    seen = []

    def factory(settings):
        seen.append(settings)
        return fake

    monkeypatch.setattr(cli, "make_client", factory)
    return seen


def forbid_llm(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("an LLM client must not be constructed or called here")

    monkeypatch.setattr(cli, "make_client", boom)
    monkeypatch.setattr("acki_kg.llm.ClaudeCliClient.complete", boom)
    monkeypatch.setattr("acki_kg.llm.ClaudeCliClient.__init__", boom)


def decisions(env):
    with open_store(env) as s:
        return [r[0] for r in s._conn.execute(
            "SELECT title FROM nodes WHERE type = 'Decision' ORDER BY seq").fetchall()]


def pending(env):
    with open_store(env) as s:
        return [q.session_id for q in s.pending_sessions()]


# ---- enqueue -------------------------------------------------------------------

def test_enqueue_stores_session_and_never_touches_llm(env, monkeypatch, capsys):
    forbid_llm(monkeypatch)
    hook = {"session_id": "sess-a", "transcript_path": str(env.tmp / "sess-a.jsonl"),
            "cwd": str(env.work), "hook_event_name": "SessionEnd"}
    set_stdin(monkeypatch, json.dumps(hook))
    assert cli.main(["enqueue"]) == 0
    with open_store(env) as s:
        (q,) = s.pending_sessions()
    assert (q.session_id, q.project_id, q.transcript_path) == ("sess-a", env.pid, hook["transcript_path"])
    out = capsys.readouterr()
    assert out.out == ""


def test_enqueue_skips_when_internal_env_set(env, monkeypatch, capsys):
    forbid_llm(monkeypatch)
    monkeypatch.setenv("ACKI_INTERNAL", "1")
    set_stdin(monkeypatch, json.dumps({"session_id": "sess-b", "transcript_path": "x.jsonl", "cwd": str(env.work)}))
    assert cli.main(["enqueue"]) == 0
    assert not env.db.exists()  # the DB is never touched
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("raw", ["", "not json", "[]", '{"session_id": 5}', '{"session_id": "s"}',
                                 '{"session_id": "s", "transcript_path": "", "cwd": "/x"}'])
def test_enqueue_malformed_stdin_exits_zero(env, monkeypatch, capsys, raw):
    forbid_llm(monkeypatch)
    set_stdin(monkeypatch, raw)
    assert cli.main(["enqueue"]) == 0
    assert capsys.readouterr().out == ""
    if env.db.exists():
        assert pending(env) == []


class _BytesStdin:
    def __init__(self, data: bytes):
        self.buffer = io.BytesIO(data)

    def read(self):  # what a cp1252-decoding text stdin would yield on Windows
        return self.buffer.getvalue().decode("cp1252", errors="replace")


def test_enqueue_decodes_utf8_stdin(env, monkeypatch):
    forbid_llm(monkeypatch)
    cwd = env.tmp / "José_ü_日本"
    cwd.mkdir()
    tpath = str(env.tmp / "José" / ".claude" / "projects" / "x" / "sess-u.jsonl")
    payload = json.dumps({"session_id": "sess-u", "transcript_path": tpath, "cwd": str(cwd)},
                         ensure_ascii=False).encode("utf-8")
    for data in (payload, codecs.BOM_UTF8 + payload):  # with and without a BOM
        monkeypatch.setattr(sys, "stdin", _BytesStdin(data))
        assert cli.main(["enqueue"]) == 0
        with open_store(env) as s:
            q = s.queued_session("sess-u")
        assert q.transcript_path == tpath
        assert q.project_id == resolve_project(cwd).project_id


def test_enqueue_invalid_utf8_bytes_exit_zero(env, monkeypatch, capsys):
    forbid_llm(monkeypatch)
    monkeypatch.setattr(sys, "stdin", _BytesStdin(bytes([0xFF, 0xFE]) + b"{not utf8"))
    assert cli.main(["enqueue"]) == 0
    assert capsys.readouterr().out == ""


def test_enqueue_never_imports_llm_modules(env):
    code = (
        "import io, json, sys\n"
        "from acki_kg import cli\n"
        f"sys.stdin = io.TextIOWrapper(io.BytesIO(json.dumps({{'session_id': 's1', 'transcript_path': 't.jsonl', "
        f"'cwd': {str(env.work)!r}}}).encode('utf-8')), encoding='utf-8')\n"
        "rc = cli.main(['enqueue'])\n"
        "bad = [m for m in ('acki_kg.llm', 'acki_kg.pipeline', 'acki_kg.extractor', 'acki_kg.confidence',"
        " 'acki_kg.review', 'acki_kg.supersession') if m in sys.modules]\n"
        "print(rc, bad)\n"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                       env={**os.environ}, cwd=str(env.work), timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "0 []"
    assert pending(env) == ["s1"]


# ---- ingest --------------------------------------------------------------------

def enqueue_sessions(env, *sids):
    paths = {}
    with open_store(env) as s:
        for sid in sids:
            paths[sid] = write_session(env.tmp / "transcripts", sid, env.work)
            s.enqueue_session(env.pid, sid, str(paths[sid]))
    return paths


def test_ingest_no_args_drains_queue_and_marks_done(env, monkeypatch, capsys):
    enqueue_sessions(env, "sess-1", "sess-2")
    fake = FakeLlm()
    seen = inject(monkeypatch, fake)
    assert cli.main(["ingest"]) == 0
    assert pending(env) == []
    assert decisions(env) == ["Use SQLite for sess-1", "Use SQLite for sess-2"]
    assert len(seen) == 1 and fake.calls == 2
    out = capsys.readouterr().out
    assert "sess-1" in out and "sess-2" in out
    assert "2 ok, 0 failed" in out


def test_ingest_empty_queue_never_builds_client(env, monkeypatch, capsys):
    forbid_llm(monkeypatch)
    assert cli.main(["ingest"]) == 0
    assert "nothing to ingest" in capsys.readouterr().out.lower()


def test_ingest_one_session_id(env, monkeypatch):
    enqueue_sessions(env, "sess-1", "sess-2")
    inject(monkeypatch, FakeLlm())
    assert cli.main(["ingest", "sess-2"]) == 0
    assert pending(env) == ["sess-1"]
    assert decisions(env) == ["Use SQLite for sess-2"]


def test_ingest_session_id_found_under_claude_projects(env, monkeypatch):
    write_session(env.projects / "E--work", "sess-x", env.work)
    inject(monkeypatch, FakeLlm())
    assert cli.main(["ingest", "sess-x"]) == 0
    assert decisions(env) == ["Use SQLite for sess-x"]
    with open_store(env) as s:
        q = s.queued_session("sess-x")
        assert q.state == "done" and q.project_id == env.pid
        (n,) = [s.get_node(r[0]) for r in s._conn.execute("SELECT id FROM nodes WHERE type='Decision'")]
        assert n.project_id == env.pid


def test_ingest_unknown_session_id_fails(env, monkeypatch, capsys):
    forbid_llm(monkeypatch)
    assert cli.main(["ingest", "sess-nowhere"]) == 1
    assert "sess-nowhere" in capsys.readouterr().out


def test_ingest_one_failing_session_does_not_stop_run(env, monkeypatch, capsys):
    enqueue_sessions(env, "sess-1", "sess-2", "sess-3")
    inject(monkeypatch, FakeLlm(fail={"sess-2": LlmError("claude -p exited 1")}))
    assert cli.main(["ingest"]) == 1
    assert pending(env) == ["sess-2"]  # failed one stays queued
    assert decisions(env) == ["Use SQLite for sess-1", "Use SQLite for sess-3"]
    out = capsys.readouterr().out
    assert "FAILED" in out and "sess-2" in out and "LlmError" in out
    assert "2 ok, 1 failed" in out


def test_ingest_unexpected_exception_and_missing_transcript_also_isolated(env, monkeypatch, capsys):
    paths = enqueue_sessions(env, "sess-1", "sess-2", "sess-3")
    paths["sess-3"].unlink()
    inject(monkeypatch, FakeLlm(fail={"sess-1": RuntimeError("boom")}))
    assert cli.main(["ingest"]) == 1  # sess-1 genuinely failed
    assert pending(env) == ["sess-1"]  # sess-3 (transcript gone) is dropped, not left queued
    assert decisions(env) == ["Use SQLite for sess-2"]
    out = capsys.readouterr().out
    assert "1 ok, 1 failed, 1 dropped (transcript gone)" in out


def session_events(env, sid):
    with open_store(env) as s:
        return [(k, a, json.loads(d)) for k, a, d in s._conn.execute(
            "SELECT kind, actor, detail FROM events WHERE record_id = ? ORDER BY id", (sid,)).fetchall()]


def test_ingest_drops_session_whose_transcript_is_gone(env, monkeypatch, capsys):
    paths = enqueue_sessions(env, "sess-1", "sess-gone", "sess-3")
    paths["sess-gone"].unlink()
    seen = inject(monkeypatch, FakeLlm())
    assert cli.main(["ingest"]) == 0  # a dropped session is not a failure
    assert pending(env) == []
    with open_store(env) as s:
        assert s.queued_session("sess-gone").state == "done"
    assert ("session_dropped", "cli", {"reason": "transcript_missing"}) in session_events(env, "sess-gone")
    assert decisions(env) == ["Use SQLite for sess-1", "Use SQLite for sess-3"]
    out = capsys.readouterr().out
    assert "sess-gone: dropped (transcript gone)" in out
    assert "2 ok, 0 failed, 1 dropped (transcript gone)" in out
    assert len(seen) == 1


def test_ingest_drop_only_never_builds_client(env, monkeypatch, capsys):
    paths = enqueue_sessions(env, "sess-gone")
    paths["sess-gone"].unlink()
    forbid_llm(monkeypatch)
    assert cli.main(["ingest"]) == 0
    assert pending(env) == []


def test_ingest_moved_transcript_found_under_claude_projects(env, monkeypatch):
    paths = enqueue_sessions(env, "sess-moved")
    paths["sess-moved"].unlink()
    moved = write_session(env.projects / "E--work", "sess-moved", env.work)
    inject(monkeypatch, FakeLlm())
    assert cli.main(["ingest"]) == 0
    assert decisions(env) == ["Use SQLite for sess-moved"]
    assert not [e for e in session_events(env, "sess-moved") if e[0] == "session_dropped"]
    with open_store(env) as s:
        q = s.queued_session("sess-moved")
        assert q.state == "done" and q.transcript_path == str(moved)


def test_ingest_builds_client_once_even_when_factory_fails(env, monkeypatch, capsys):
    enqueue_sessions(env, "sess-1", "sess-2", "sess-3")
    attempts = []

    def factory(settings):
        attempts.append(settings)
        raise LlmError("claude not found")

    monkeypatch.setattr(cli, "make_client", factory)
    assert cli.main(["ingest"]) == 1
    assert len(attempts) == 1
    assert pending(env) == ["sess-1", "sess-2", "sess-3"]
    assert "0 ok, 3 failed" in capsys.readouterr().out


def test_ingest_all_backfills_sessions_never_seen(env, monkeypatch, capsys):
    other = env.tmp / "other_repo"
    other.mkdir()
    write_session(env.projects / "E--work", "sess-new", env.work)
    write_session(env.projects / "E--other", "sess-other", other)
    done = write_session(env.projects / "E--work", "sess-done", env.work)
    with open_store(env) as s:
        s.enqueue_session(env.pid, "sess-done", str(done))
        s.mark_session_done("sess-done")
    enqueue_sessions(env, "sess-queued")
    inject(monkeypatch, FakeLlm())
    assert cli.main(["ingest", "--all"]) == 0
    assert sorted(decisions(env)) == ["Use SQLite for sess-new", "Use SQLite for sess-other",
                                      "Use SQLite for sess-queued"]
    assert pending(env) == []
    with open_store(env) as s:
        assert s.queued_session("sess-other").project_id == resolve_project(other).project_id


def test_ingest_without_all_does_not_backfill(env, monkeypatch):
    write_session(env.projects / "E--work", "sess-new", env.work)
    forbid_llm(monkeypatch)
    assert cli.main(["ingest"]) == 0
    assert decisions(env) == []


def test_ingest_runs_review_pass_per_session_when_enabled(env, monkeypatch):
    monkeypatch.setenv("ACKI_REVIEW_ENABLED", "true")
    enqueue_sessions(env, "sess-1", "sess-2")
    inject(monkeypatch, FakeLlm())
    calls = []
    import acki_kg.confidence as confidence
    monkeypatch.setattr(confidence, "run_review_pass",
                        lambda store, client, settings, pid: calls.append(pid) or 0)
    assert cli.main(["ingest"]) == 0
    assert calls == [env.pid, env.pid]


def test_ingest_review_pass_not_run_when_disabled(env, monkeypatch):
    enqueue_sessions(env, "sess-1")
    inject(monkeypatch, FakeLlm())
    import acki_kg.confidence as confidence
    monkeypatch.setattr(confidence, "run_review_pass",
                        lambda *a: (_ for _ in ()).throw(AssertionError("review disabled")))
    assert cli.main(["ingest"]) == 0


# ---- status --------------------------------------------------------------------

def test_status_output_contains_counts(env, monkeypatch, capsys):
    enqueue_sessions(env, "sess-1", "sess-2")
    inject(monkeypatch, FakeLlm())
    assert cli.main(["ingest", "sess-1"]) == 0
    with open_store(env) as s:
        (did,) = [r[0] for r in s._conn.execute("SELECT id FROM nodes WHERE type='Decision'")]
        s.set_status(did, "supported", actor="human:me", reason="ok")
    capsys.readouterr()
    forbid_llm(monkeypatch)
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "queue: 1 pending" in out
    assert "last ingest:" in out and "never" not in out
    assert "supported: 1" in out and "unverified: 1" in out  # Decision supported; Session node unverified
    # The only unverified record is the Session stub, which is not a review item (final review item 2).
    assert "review backlog: 0" in out
    assert "spot-check" not in out


def test_status_on_empty_db(env, monkeypatch, capsys):
    forbid_llm(monkeypatch)
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "queue: 0 pending" in out and "last ingest: never" in out and "review backlog: 0" in out


# ---- review --------------------------------------------------------------------

def test_review_command_runs_loop_for_current_project(env, monkeypatch, capsys):
    forbid_llm(monkeypatch)
    from acki_kg.types import Provenance
    with open_store(env) as s:
        nid = s.add_node(env.pid, "Decision", "Use SQLite", "body",
                         provenance=[Provenance("s", "t", "We decided to use SQLite here")])
        s.add_node("p_other", "Decision", "Foreign", "body", provenance=[Provenance("s", "t", "q quote text")])
    set_stdin(monkeypatch, "a\n")
    assert cli.main(["review"]) == 0
    with open_store(env) as s:
        assert s.get_node(nid).status == "supported"
    assert "Foreign" not in capsys.readouterr().out


def test_status_prints_pending_relationships(env, monkeypatch, capsys):
    forbid_llm(monkeypatch)
    from acki_kg.types import Provenance
    pv = [Provenance("s", "t", "We decided to use SQLite here")]
    with open_store(env) as s:
        a = s.add_node(env.pid, "Decision", "A", "body", provenance=pv)
        b = s.add_node(env.pid, "Evidence", "B", "body", provenance=pv)
        s.add_edge(env.pid, a, "SUPPORTED_BY", b, provenance=pv)
        s.add_edge(env.pid, a, "MADE_IN", b, provenance=pv)  # structural: not counted
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "pending relationships: 1" in out and "review backlog: 2" in out


# ---- project names -------------------------------------------------------------------

def test_ingest_records_project_name_and_root(env, monkeypatch):
    enqueue_sessions(env, "sess-1")
    inject(monkeypatch, FakeLlm())
    assert cli.main(["ingest"]) == 0
    with open_store(env) as s:
        (row,) = [p for p in s.list_projects() if p.project_id == env.pid]
    assert row.name == env.work.name
    assert Path(row.root) == env.work


def test_queued_session_project_resolved_from_transcript_cwd(env, monkeypatch):
    # The queue row carries only a project id; the real name must come from the transcript's cwd.
    other = env.tmp / "other-repo"
    other.mkdir()
    other_pid = resolve_project(other).project_id
    path = write_session(env.tmp / "transcripts", "sess-9", other)
    with open_store(env) as s:
        s.enqueue_session(other_pid, "sess-9", str(path))
    inject(monkeypatch, FakeLlm())
    assert cli.main(["ingest"]) == 0
    with open_store(env) as s:
        names = {p.project_id: p.name for p in s.list_projects()}
        assert names[other_pid] == "other-repo"
        assert s.get_cursor("sess-9") != 0  # ingested under the queued project id, unchanged


def test_ingest_missing_cwd_falls_back_without_error(env, monkeypatch):
    gone = env.tmp / "deleted-folder"  # never created
    path = write_session(env.tmp / "transcripts", "sess-8", gone)
    gone_pid = resolve_project(gone).project_id
    with open_store(env) as s:
        s.enqueue_session(gone_pid, "sess-8", str(path))
    inject(monkeypatch, FakeLlm())
    assert cli.main(["ingest"]) == 0
    with open_store(env) as s:
        assert s.get_cursor("sess-8") != 0
        assert {p.project_id for p in s.list_projects()} == {gone_pid}


def test_status_upserts_current_project(env, capsys):
    assert cli.main(["status"]) == 0
    with open_store(env) as s:
        (row,) = s.list_projects()
    assert row.project_id == env.pid and row.name == env.work.name


def test_enqueue_does_not_write_projects(env, monkeypatch):
    forbid_llm(monkeypatch)
    payload = json.dumps({"session_id": "s1", "transcript_path": str(env.tmp / "t.jsonl"), "cwd": str(env.work)})
    set_stdin(monkeypatch, payload)
    assert cli.main(["enqueue"]) == 0
    with open_store(env) as s:
        assert s.list_projects() == []
        assert len(s.pending_sessions()) == 1
