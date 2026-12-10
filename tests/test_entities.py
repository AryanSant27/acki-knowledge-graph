import sqlite3

import pytest

from acki_kg.store import Store
from acki_kg.types import Provenance


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "kg.db") as s:
        yield s


def P(quote="we use the auth service here", session="s1"):
    return [Provenance(session, "t1", quote)]


def entity(store, title, pid="p", **kw):
    return store.add_node(pid, "Entity", title, f"{title} body", provenance=P(f"quote about {title}"), **kw)


def decision(store, title, about):
    d = store.add_node("p", "Decision", title, "b", provenance=P(title))
    store.add_edge("p", d, "AFFECTS", about, provenance=P(title))
    return d


def sources(store, node_id):
    return {e.src_id for e in store.get_edges(node_id, direction="in")}


def test_merge_makes_edges_point_at_the_older_entity_and_unmerge_restores(store):
    old, new = entity(store, "Auth Service"), entity(store, "authentication service")
    d1, d2 = decision(store, "use cookies", old), decision(store, "add rate limit", new)
    before = (sources(store, old), sources(store, new))

    assert store.merge_entities("p", new, old, actor="human:cli") == (old, new)
    assert store.canonical_id(new) == old and store.group_ids(old) == [old, new]
    assert store.aliases(old) == ["authentication service"]
    assert sources(store, old) == {d1, d2}
    assert {e.dst_id for e in store.get_edges(d2, direction="out")} == {old}
    assert new not in {n.id for n in store.list_nodes("p")}
    assert new not in {n.id for n in store.review_queue("p")}
    assert d1 in {n.id for n in store.decisions_sharing_entity("p", d2)}

    assert store.unmerge_entity("p", new, actor="human:cli") == old
    assert (sources(store, old), sources(store, new)) == before and store.aliases(old) == []


def test_chain_resolves_to_the_end_and_unmerging_the_middle_keeps_its_own_members(store):
    c, b, a = entity(store, "C"), entity(store, "B"), entity(store, "A")  # c is oldest
    store.merge_entities("p", a, b, actor="human:cli")
    store.merge_entities("p", b, c, actor="human:cli")
    assert store.canonical_id(a) == c
    store.unmerge_entity("p", b, actor="human:cli")
    assert store.canonical_id(a) == b and store.canonical_id(b) == b and store.group_ids(c) == [c]


def test_relationship_between_two_merged_entities_is_hidden_not_deleted(store):
    a, b = entity(store, "A"), entity(store, "B")
    edge = store.add_edge("p", a, "REFERENCES", b, provenance=P())
    store.merge_entities("p", a, b, actor="human:cli")
    assert store.get_edges(a) == [] and store.pending_edges("p") == []
    store.unmerge_entity("p", b, actor="human:cli")
    assert [e.id for e in store.get_edges(a)] == [edge]


@pytest.mark.parametrize("actor", ["system", "auto:reviewer", "cli"])
def test_only_a_human_may_merge_or_unmerge(store, actor):
    a, b = entity(store, "A"), entity(store, "B")
    with pytest.raises(PermissionError):
        store.merge_entities("p", a, b, actor=actor)
    store.merge_entities("p", a, b, actor="human:cli")
    with pytest.raises(PermissionError):
        store.unmerge_entity("p", b, actor=actor)


def test_merge_refusals(store):
    a, b, other = entity(store, "A"), entity(store, "B"), entity(store, "A", pid="q")
    d = decision(store, "x", a)
    for pair in [(a, a), (a, d), (a, other), (a, "n_missing")]:
        with pytest.raises(ValueError):
            store.merge_entities("p", *pair, actor="human:cli")
    store.merge_entities("p", a, b, actor="human:cli")
    with pytest.raises(ValueError, match="already"):
        store.merge_entities("p", b, a, actor="human:cli")
    store.set_status(b, "rejected", actor="human:cli", reason="t")
    with pytest.raises(ValueError):
        store.unmerge_entity("p", a, actor="human:cli")  # a is the survivor, not merged


def test_version_6_database_upgrades(tmp_path):
    path = tmp_path / "old.db"
    with Store(path) as s:
        nid = entity(s, "Auth Service")
    raw = sqlite3.connect(path)
    raw.executescript("DROP VIEW graph_edges; DROP VIEW canonical_nodes; DROP TABLE entity_matches;"
                      "ALTER TABLE nodes DROP COLUMN merged_into; UPDATE schema_version SET version = 6;")
    raw.close()
    for _ in range(2):
        with Store(path) as s:
            assert s.canonical_id(nid) == nid
            assert s._conn.execute("SELECT version FROM schema_version").fetchall() == [(7,)]


from acki_kg.retrieval import Retrieval


@pytest.fixture
def merged(store):
    old, new = entity(store, "Auth Service"), entity(store, "authentication service")
    d1, d2 = decision(store, "use cookies", old), decision(store, "add rate limit", new)
    store.merge_entities("p", old, new, actor="human:cli")
    return store, old, new, d1, d2


def test_find_node_by_the_old_name_returns_the_survivor(merged):
    store, old, new, *_ = merged
    assert store.find_node("p", "Entity", "Authentication  SERVICE").id == old


@pytest.mark.parametrize("query", ["authentication", "Auth", "service"])
def test_search_returns_the_survivor_once(merged, query):
    store, old, new, *_ = merged
    ids = [v.id for v in Retrieval(store).search_knowledge("p", query)]
    assert ids.count(old) == 1 and new not in ids


def test_retrieval_treats_them_as_one(merged):
    store, old, new, d1, d2 = merged
    r = Retrieval(store)
    view = r.get_record("p", new)
    assert view.id == old and view.aliases == ["authentication service"]
    assert {p.quote for p in view.provenance} == {"quote about Auth Service", "quote about authentication service"}
    assert {v.id for v in r.get_related("p", old)} == {d1, d2}
    context = r.assemble_task_context("p", "authentication", token_budget=2000)
    assert {old, d1, d2} <= {i.record.id for i in context.items}


def test_unmerge_restores_retrieval_exactly(store):
    old, new = entity(store, "Auth Service"), entity(store, "authentication service")
    decision(store, "use cookies", old)
    decision(store, "add rate limit", new)
    r = Retrieval(store)
    snapshot = lambda: [(r.get_record("p", i), r.get_related("p", i)) for i in (old, new)] + [
        r.search_knowledge("p", "service")]
    before = snapshot()
    store.merge_entities("p", old, new, actor="human:cli")
    store.unmerge_entity("p", new, actor="human:cli")
    assert snapshot() == before


import json

from acki_kg.config import Settings
from acki_kg.entities import load_known, select_known
from acki_kg.pipeline import ingest_session
from acki_kg.project import Project


class Llm:
    """Emits one Entity named `title`; same_as is added when given."""

    def __init__(self, title, text, turn, **extra):
        self.record = {"local_id": "e", "type": "Entity", "title": title, "body": "b", "quote": text,
                       "turn_uuid": turn, "confidence": 0.9, **extra}
        self.prompts = []

    def complete(self, prompt, *, system, model):
        self.prompts.append(prompt)
        return json.dumps({"records": [self.record], "edges": []})


def talk(store, tmp_path, sid, title, **extra):
    text = f"The {title} needs a rate limit before release."
    path = tmp_path / f"{sid}.jsonl"
    path.write_text(json.dumps({
        "type": "assistant", "uuid": f"{sid}-a", "sessionId": sid, "cwd": str(tmp_path),
        "timestamp": "2026-11-10T10:00:00Z",
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}) + "\n", encoding="utf-8")
    llm = Llm(title, text, f"{sid}-a", **extra)
    ingest_session(store, llm, Settings(db_path=tmp_path / "kg.db"), transcript_path=path,
                   project=Project("p", tmp_path, "t"))
    return llm


def entities_of(store):
    return {n.title: n.id for n in store.list_nodes("p") if n.type == "Entity"}


def test_same_as_creates_a_second_entity_and_one_proposal(tmp_path, store):
    old = entity(store, "Auth Service")
    llm = talk(store, tmp_path, "s2", "authentication service", same_as="k1")
    assert '"k1"' in llm.prompts[0] and "Auth Service" in llm.prompts[0]
    ids = entities_of(store)
    [match] = store.pending_matches("p")
    assert (match.node_id, match.target_id) == (ids["authentication service"], old)


def test_confirmed_name_attaches_without_a_proposal(tmp_path, store):
    old = entity(store, "Auth Service")
    talk(store, tmp_path, "s2", "authentication service", same_as="k1")
    new = entities_of(store)["authentication service"]
    store.merge_entities("p", old, new, actor="human:cli")
    talk(store, tmp_path, "s3", "authentication service", same_as="k1")
    assert entities_of(store) == {"Auth Service": old} and store.pending_matches("p") == []


@pytest.mark.parametrize("same_as", ["k9", "", 5, None])
def test_bad_same_as_is_ignored(tmp_path, store, same_as):
    entity(store, "Auth Service")
    talk(store, tmp_path, "s2", "billing worker", same_as=same_as)
    assert "billing worker" in entities_of(store) and store.pending_matches("p") == []


def test_flagged_and_other_project_entities_are_never_offered(tmp_path, store):
    entity(store, "Secret Vault", needs_human=True)
    entity(store, "Other Project Thing", pid="q")
    llm = talk(store, tmp_path, "s2", "billing worker")
    assert "Secret Vault" not in llm.prompts[0] and "Other Project Thing" not in llm.prompts[0]


def test_select_prefers_shared_words_and_caps(store):
    wanted = entity(store, "Auth Service")
    for i in range(60):
        entity(store, f"widget{i}")
    chosen = select_known(load_known(store, "p"), "the auth flow is broken")
    assert len(chosen) == 50 and chosen[0].node_id == wanted


from acki_kg import cli, review_actions
from acki_kg.reviewloop import review_loop
from test_cli import env, open_store  # noqa: F401 - env is a fixture


def propose(store, a, b, pid="p"):
    return store.propose_match(pid, a, b, session_id="s9", quote="the authentication service")


def test_confirm_merges_and_reject_is_remembered(store):
    old, new = entity(store, "Auth Service"), entity(store, "authentication service")
    assert review_actions.confirm_match(store, "p", propose(store, new, old), actor="human:cli").ok
    assert store.canonical_id(new) == old and store.pending_matches("p") == []

    a, b = entity(store, "Cache"), entity(store, "Cash register")
    assert review_actions.reject_match(store, "p", propose(store, b, a), actor="human:cli").ok
    assert store.pending_matches("p") == [] and propose(store, b, a) is None and propose(store, a, b) is None
    assert store.canonical_id(b) == b


def test_second_proposal_follows_the_first_merge(store):
    base, x, y = entity(store, "Auth Service"), entity(store, "authn"), entity(store, "login service")
    m1, m2 = propose(store, x, base), propose(store, y, x)
    review_actions.confirm_match(store, "p", m1, actor="human:cli")
    [match] = store.pending_matches("p")
    assert (match.id, match.target_id) == (m2, base)


def test_non_human_cannot_decide(store):
    a, b = entity(store, "A"), entity(store, "B")
    res = review_actions.confirm_match(store, "p", propose(store, b, a), actor="auto:reviewer")
    assert not res.ok and res.code == "refused" and store.canonical_id(b) == b


def test_review_loop_third_phase(store):
    old, new = entity(store, "Auth Service"), entity(store, "authentication service")
    for n in (old, new):
        store.set_status(n, "supported", actor="human:cli", reason="t")
    propose(store, new, old)
    shown: list[str] = []
    review_loop(store, "p", ask=lambda _: "a", show=shown.append)
    assert store.canonical_id(new) == old
    text = "\n".join(shown)
    assert "Auth Service" in text and "authentication service" in text


def test_cli_entities_and_status(env, capsys):
    with open_store(env) as s:
        old, new = entity(s, "Auth Service", pid=env.pid), entity(s, "authentication service", pid=env.pid)
        propose(s, new, old, pid=env.pid)
    assert cli.main(["status"]) == 0
    assert "proposed matches: 1" in capsys.readouterr().out
    assert cli.main(["entities", "merge", new, old]) == 0
    assert cli.main(["entities", "list"]) == 0
    assert "also known as: authentication service" in capsys.readouterr().out
    assert cli.main(["entities", "unmerge", new]) == 0
    assert cli.main(["entities", "merge", old, old]) == 1


from starlette.testclient import TestClient

from acki_kg.viewer.security import IdleMonitor, csrf_token
from acki_kg.viewer.server import create_app


def test_viewer_shows_a_match_and_confirms_it(tmp_path):
    db = tmp_path / "web.db"
    with Store(db) as s:
        old, new = entity(s, "Auth Service"), entity(s, "authentication service")
        mid = propose(s, new, old)
    token = "t" * 43
    client = TestClient(create_app(db, token=token, port=8765, monitor=IdleMonitor(0), initial_project_id="p"),
                        base_url="http://127.0.0.1:8765")
    client.cookies.set("acki_token_8765", token)
    headers = {"X-Acki-CSRF": csrf_token(token), "Origin": "http://127.0.0.1:8765"}
    got = client.get(f"/api/record/{old}?project=p").json()
    assert got["matches"] == [{"match_id": mid, "other_id": new, "other_title": "authentication service",
                               "quote": "the authentication service"}]
    assert client.post(f"/api/match/{mid}/confirm", json={"project": "p"}, headers=headers).status_code == 200
    got = client.get(f"/api/record/{old}?project=p").json()
    assert got["aliases"] == ["authentication service"] and got["matches"] == []
    assert got["merged"] == [{"id": new, "title": "authentication service"}]
    assert [n["id"] for n in client.get("/api/graph?project=p&filter=all").json()["nodes"]] == [old]
    assert client.post(f"/api/record/{new}/unmerge", json={"project": "p"}, headers=headers).status_code == 200


# ---- found in the final review ----------------------------------------------

def test_reingesting_a_relationship_after_a_merge_does_not_duplicate_it(store):
    from acki_kg.pipeline import _upsert_edge

    old, new = entity(store, "Auth Service"), entity(store, "authentication service")
    d = decision(store, "add rate limit", new)
    [edge] = [e for e in store.get_edges(d) if e.type == "AFFECTS"]
    store.set_status(edge.id, "rejected", actor="human:cli", reason="t")
    store.merge_entities("p", old, new, actor="human:cli")
    assert _upsert_edge(store, "p", d, "AFFECTS", old, P("said again", "s2")[0]) == 0
    assert [e.id for e in store.get_edges(d)] == [edge.id] and store.pending_edges("p") == []


def test_merging_an_unreviewed_flagged_entity_keeps_it_in_front_of_a_human(store):
    old = entity(store, "Auth Service")
    store.set_status(old, "supported", actor="human:cli", reason="t")
    flagged = entity(store, "authentication service", needs_human=True)
    store.merge_entities("p", old, flagged, actor="human:cli")
    assert [n.id for n in store.review_queue("p")] == [old]
    assert store.get_node(old).needs_human
