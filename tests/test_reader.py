import json
from pathlib import Path

import pytest

from acki_kg.reader import read_session_meta, read_transcript


def rec(type_, role=None, content=None, uuid="u", **kw):
    d = {"type": type_, "uuid": uuid, "sessionId": "s1", "cwd": "/proj",
         "gitBranch": "main", "timestamp": "2026-01-01T00:00:00Z",
         "isMeta": False, "isSidechain": False}
    if role:
        d["message"] = {"role": role, "content": content}
    d.update(kw)
    return json.dumps(d)


def write(tmp_path, lines, trailing_newline=True, eol="\n"):
    p = tmp_path / "t.jsonl"
    data = eol.join(lines) + (eol if trailing_newline else "")
    p.write_bytes(data.encode("utf-8"))
    return p


def test_keeps_user_and_assistant_text_only(tmp_path):
    p = write(tmp_path, [
        json.dumps({"type": "mode", "mode": "x"}),
        rec("user", "user", "hello", uuid="a"),
        rec("assistant", "assistant", [
            {"type": "thinking", "thinking": "hmm"},
            {"type": "text", "text": "answer"},
            {"type": "tool_use", "id": "t", "name": "Bash", "input": {}},
        ], uuid="b"),
        json.dumps({"type": "ai-title", "title": "x"}),
    ])
    r = read_transcript(p)
    assert [(t.uuid, t.role, t.text, t.line_no) for t in r.turns] == [
        ("a", "user", "hello", 1), ("b", "assistant", "answer", 2)]
    assert r.turns[0].session_id == "s1" and r.turns[0].cwd == "/proj"
    assert r.next_line == 4 and r.skipped_lines == 0


def test_user_turn_with_only_tool_result_dropped(tmp_path):
    p = write(tmp_path, [rec("user", "user", [
        {"type": "tool_result", "tool_use_id": "t", "content": "out"}])])
    assert read_transcript(p).turns == []


def test_meta_and_sidechain_dropped(tmp_path):
    p = write(tmp_path, [
        rec("user", "user", "<local-command-caveat>x</local-command-caveat>", isMeta=True),
        rec("user", "user", "side", isSidechain=True),
        rec("user", "user", "real", uuid="r"),
    ])
    assert [t.uuid for t in read_transcript(p).turns] == ["r"]


def test_system_reminder_blocks_stripped_from_user_text(tmp_path):
    p = write(tmp_path, [
        rec("user", "user", "<system-reminder>\nsecret\n</system-reminder>\nWhat now?", uuid="a"),
        rec("user", "user", "<system-reminder>only</system-reminder>", uuid="b"),
    ])
    r = read_transcript(p)
    assert [(t.uuid, t.text) for t in r.turns] == [("a", "What now?")]


def test_start_line_resumes(tmp_path):
    p = write(tmp_path, [rec("user", "user", "one", uuid="a")])
    r1 = read_transcript(p)
    with p.open("ab") as f:
        f.write((rec("assistant", "assistant", "two", uuid="b") + "\n").encode())
    r2 = read_transcript(p, start_line=r1.next_line)
    assert [t.uuid for t in r2.turns] == ["b"]
    assert r2.turns[0].line_no == 1 and r2.next_line == 2


def test_truncated_last_line_not_consumed(tmp_path):
    p = write(tmp_path, [rec("user", "user", "one", uuid="a"),
                         '{"type": "user", "uuid": "b", "mess'], trailing_newline=False)
    r = read_transcript(p)
    assert [t.uuid for t in r.turns] == ["a"]
    assert r.next_line == 1 and r.skipped_lines == 0
    with p.open("wb") as f:
        f.write(("\n".join([rec("user", "user", "one", uuid="a"),
                            rec("user", "user", "two", uuid="b")]) + "\n").encode())
    r2 = read_transcript(p, start_line=r.next_line)
    assert [t.uuid for t in r2.turns] == ["b"] and r2.next_line == 2


def test_corrupt_middle_line_skipped_and_counted(tmp_path):
    p = write(tmp_path, [rec("user", "user", "one", uuid="a"), "{not json",
                         rec("user", "user", "two", uuid="b")])
    r = read_transcript(p)
    assert [t.uuid for t in r.turns] == ["a", "b"]
    assert r.skipped_lines == 1 and r.next_line == 3


def test_empty_file_and_unicode_content(tmp_path):
    p = tmp_path / "e.jsonl"
    p.write_bytes(b"")
    r = read_transcript(p)
    assert r.turns == [] and r.next_line == 0 and r.skipped_lines == 0
    p2 = write(tmp_path, [rec("user", "user", "héllo 日本語 🎉", uuid="a")], eol="\r\n")
    r2 = read_transcript(p2)
    assert r2.turns[0].text == "héllo 日本語 🎉" and r2.next_line == 1


def test_session_meta(tmp_path):
    p = write(tmp_path, [
        json.dumps({"type": "mode"}),
        rec("user", "user", "a", timestamp="2026-01-01T00:00:00Z"),
        rec("assistant", "assistant", "b", timestamp="2026-01-01T00:05:00Z"),
    ])
    m = read_session_meta(p)
    assert (m.session_id, m.cwd, m.git_branch) == ("s1", "/proj", "main")
    assert m.first_ts == "2026-01-01T00:00:00Z" and m.last_ts == "2026-01-01T00:05:00Z"


def test_real_transcript_if_present():
    root = Path.home() / ".claude" / "projects"
    files = sorted(root.glob("*/*.jsonl"), key=lambda f: f.stat().st_size) if root.exists() else []
    files = [f for f in files if 0 < f.stat().st_size < 20_000_000]
    if not files:
        pytest.skip("no real transcript available")
    r = read_transcript(files[-1])
    assert len(r.turns) > 0
