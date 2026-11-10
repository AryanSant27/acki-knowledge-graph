"""End to end: a realistic transcript -> ingest_session (fake LLM) -> MCP tools via build_server.

No real LLM, no real ~/.acki or ~/.claude: temp DB and transcript only.
"""
import asyncio
import json
import sqlite3

import pytest

from acki_kg.config import Settings
from acki_kg.mcp_server import NOTICE, build_server
from acki_kg.pipeline import ingest_session
from acki_kg.project import Project
from acki_kg.prompts import EXTRACT_SYSTEM
from acki_kg.retrieval import Retrieval
from acki_kg.store import Store
from acki_kg.supersession import SUPERSESSION_SYSTEM

KEY = "sk-ant-api03-" + "Z" * 40  # obviously fake planted secret

U1 = "Our cache layer keeps timing out under load. Which cache backend should we use?"
A1 = ("We decided to use Redis as the cache backend because it supports TTL eviction natively.\n\n"
      "Memcached was considered but it has no persistence, so a restart would cold-start the cache.")
U2 = "Sounds good. For the deploy, here is my key " + KEY + " so you can wire it in."
A2 = ("Load test result: with Redis the p99 latency dropped from 900ms to 40ms on the staging box. "
      "I will read the key from an environment variable instead of hard-coding it.")

DECISION_Q = "We decided to use Redis as the cache backend because it supports TTL eviction natively."
ALT_Q = "Memcached was considered but it has no persistence"
EVIDENCE_Q = "with Redis the p99 latency dropped from 900ms to 40ms on the staging box"
TASK_Q = "here is my key [REDACTED:api_key] so you can wire it in"


def _line(uuid, role, text, sid):
    content = text if role == "user" else [{"type": "text", "text": text}]
    return json.dumps({
        "type": role, "uuid": uuid, "sessionId": sid, "cwd": "/proj", "gitBranch": "main",
        "timestamp": "2026-11-10T10:00:00Z", "isMeta": False, "isSidechain": False,
        "message": {"role": role, "content": content},
    })


def write_session(path, sid, turns):
    path.write_text("".join(_line(u, r, t, sid) + "\n" for u, r, t in turns), encoding="utf-8")
    return path


def rec(local_id, type_, title, quote, turn, body):
    return {"local_id": local_id, "type": type_, "title": title, "body": body, "quote": quote,
            "turn_uuid": turn, "confidence": 0.9}


EXTRACTION_1 = {
    "records": [
        rec("d1", "Decision", "Use Redis as the cache backend",
            DECISION_Q, "a1", "Redis chosen for native TTL eviction."),
        rec("x1", "Alternative", "Memcached as the cache backend",
            ALT_Q, "a1", "Rejected: no persistence, cold start after restart."),
        rec("e1", "Evidence", "Redis load test p99 latency",
            EVIDENCE_Q, "a2", "p99 dropped from 900ms to 40ms on staging."),
        rec("t1", "Task", "Read the deploy key from the environment",
            TASK_Q, "u2", "Wire the deploy key via an environment variable."),
        rec("c1", "Entity", "cache layer", DECISION_Q, "a1", "The service cache."),
    ],
    "edges": [
        {"src_local_id": "d1", "type": "CONSIDERED", "dst_local_id": "x1", "quote": ALT_Q, "turn_uuid": "a1"},
        {"src_local_id": "d1", "type": "SUPPORTED_BY", "dst_local_id": "e1", "quote": EVIDENCE_Q,
         "turn_uuid": "a2"},
        {"src_local_id": "d1", "type": "AFFECTS", "dst_local_id": "c1", "quote": DECISION_Q, "turn_uuid": "a1"},
    ],
}


class FakeLlm:
    """Canned extraction JSON for extractor calls; a canned verdict for supersession calls."""

    def __init__(self, extraction, supersedes=False):
        self.extraction, self.supersedes = extraction, supersedes
        self.calls: list[tuple[str, str]] = []

    def complete(self, prompt, *, system, model):
        self.calls.append((system, prompt))
        if system == EXTRACT_SYSTEM:
            return "```json\n" + json.dumps(self.extraction) + "\n```"
        assert system == SUPERSESSION_SYSTEM
        return json.dumps({"supersedes": self.supersedes, "reason": "replaces the earlier choice"})


@pytest.fixture
def env(tmp_path):
    db = tmp_path / "kg.db"
    store = Store(db)
    project = Project("p_e2e", tmp_path / "proj", "proj")
    settings = Settings(db_path=db, review_enabled=False)
    server = build_server(Retrieval(store), project_resolver=lambda: project)
    transcript = write_session(tmp_path / "sess-e2e-1.jsonl", "sess-e2e-1", [
        ("u1", "user", U1), ("a1", "assistant", A1), ("u2", "user", U2), ("a2", "assistant", A2),
    ])

    class Env:
        pass

    e = Env()
    e.db, e.store, e.project, e.settings, e.server, e.transcript, e.tmp = (
        db, store, project, settings, server, transcript, tmp_path)
    yield e
    store.close()


def call(server, name, **args):
    res = asyncio.run(server.call_tool(name, args))
    if isinstance(res, tuple):
        res = res[1]
    return res


def ingest(env, fake, transcript=None):
    return ingest_session(env.store, fake, env.settings, transcript_path=transcript or env.transcript,
                          project=env.project)


def dump(db):
    conn = sqlite3.connect(str(db))
    try:
        return "\n".join(conn.iterdump())
    finally:
        conn.close()


def test_ingest_then_search_fetch_related_through_mcp(env):
    fake = FakeLlm(EXTRACTION_1)
    report = ingest(env, fake)
    assert report.llm_calls == 1 and report.rejected_no_quote == 0
    for _, prompt in fake.calls:  # the model only ever saw masked text
        assert KEY not in prompt

    outputs = []
    found = call(env.server, "search_knowledge", query="Redis cache backend")
    outputs.append(found)
    assert found["notice"] == NOTICE
    decision = next(r for r in found["records"] if r["type"] == "Decision")
    assert decision["title"] == "Use Redis as the cache backend"
    assert decision["untrusted"] is True and decision["status"] == "unverified"
    assert "unverified" in decision["labels"]

    fetched = call(env.server, "get_knowledge_record", record_id=decision["id"])
    outputs.append(fetched)
    assert fetched["record"]["id"] == decision["id"] and fetched["record"]["untrusted"] is True
    assert [p["quote"] for p in fetched["record"]["provenance"]] == [DECISION_Q]

    related = call(env.server, "get_related_records", record_id=decision["id"])
    outputs.append(related)
    by_type = {r["type"]: r for r in related["records"]}
    assert by_type["Alternative"]["title"] == "Memcached as the cache backend"
    assert [p["quote"] for p in by_type["Alternative"]["provenance"]] == [ALT_Q]
    assert by_type["Evidence"]["title"] == "Redis load test p99 latency"
    assert [p["quote"] for p in by_type["Evidence"]["provenance"]] == [EVIDENCE_Q]
    assert all(r["untrusted"] is True and "unverified" in r["labels"] for r in related["records"])

    task = call(env.server, "search_knowledge", query="deploy key environment")
    outputs.append(task)
    t = next(r for r in task["records"] if r["type"] == "Task")
    assert "needs_review" in t["labels"]  # from the turn with the planted key
    assert t["provenance"][0]["quote"] == TASK_Q
    outputs.append(call(env.server, "assemble_task_context", task="cache backend deploy key"))
    outputs.append(call(env.server, "get_decision_history", record_id=decision["id"]))

    blob = json.dumps(outputs, ensure_ascii=False)
    assert KEY not in blob and "[REDACTED:api_key]" in blob
    env.store.close()
    assert KEY not in dump(env.db)
    env.store = Store(env.db)  # reopened so the fixture can close it


def test_second_ingest_of_same_session_makes_no_llm_calls(env):
    ingest(env, FakeLlm(EXTRACTION_1))
    again = FakeLlm(EXTRACTION_1)
    report = ingest(env, again)
    assert again.calls == [] and report.llm_calls == 0 and report.skipped_unchanged


def test_superseded_decision_hidden_by_default_and_labeled_with_history(env):
    ingest(env, FakeLlm(EXTRACTION_1))
    q2 = "We decided to replace Redis with Valkey as the cache backend after the license change."
    second = write_session(env.tmp / "sess-e2e-2.jsonl", "sess-e2e-2", [
        ("v1", "user", "Redis changed its license. What should the cache layer use now?"),
        ("v2", "assistant", q2),
    ])
    extraction_2 = {
        "records": [
            rec("d2", "Decision", "Use Valkey as the cache backend", q2, "v2", "Valkey replaces Redis."),
            rec("c1", "Entity", "cache layer", q2, "v2", "The service cache."),
        ],
        "edges": [{"src_local_id": "d2", "type": "AFFECTS", "dst_local_id": "c1", "quote": q2, "turn_uuid": "v2"}],
    }
    fake = FakeLlm(extraction_2, supersedes=True)
    ingest(env, fake, second)
    assert [s for s, _ in fake.calls] == [EXTRACT_SYSTEM, SUPERSESSION_SYSTEM]

    old = env.store.find_node(env.project.project_id, "Decision", "Use Redis as the cache backend")
    new = env.store.find_node(env.project.project_id, "Decision", "Use Valkey as the cache backend")
    edge = env.store.find_edge(env.project.project_id, new.id, "SUPERSEDES", old.id)
    assert edge is not None and edge.status == "unverified"  # proposal only; no status changed
    assert env.store.get_node(old.id).status == "unverified"
    # A human confirms the proposal.
    env.store.set_status(edge.id, "supported", actor="human:cli", reason="human_approved")
    env.store.set_status(old.id, "superseded", actor="human:cli", reason="replaced by Valkey")

    default = call(env.server, "search_knowledge", query="cache backend")
    assert old.id not in {r["id"] for r in default["records"]}
    assert new.id in {r["id"] for r in default["records"]}
    history = call(env.server, "search_knowledge", query="cache backend", include_history=True)
    shown = {r["id"]: r for r in history["records"]}
    assert old.id in shown and "superseded" in shown[old.id]["labels"]
    assert shown[old.id]["status"] == "superseded" and shown[old.id]["untrusted"] is True
    chain = call(env.server, "get_decision_history", record_id=new.id)
    assert [r["id"] for r in chain["records"]] == [old.id, new.id]
