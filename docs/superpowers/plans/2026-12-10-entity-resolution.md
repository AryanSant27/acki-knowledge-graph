# Entity Resolution Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The same component mentioned under different names becomes one entity, once a human confirms it.

**Architecture:** A merge only sets `nodes.merged_into`; two SQL views present every edge as if it pointed at the surviving entity, so readers change which table they select from and nothing moves. The extractor is shown existing entities and may answer `same_as`, which creates a proposal for human review.

**Tech Stack:** Python >=3.12, SQLite (recursive views), pydantic, Starlette, pytest. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-12-10-entity-resolution-design.md`

## Global Constraints

- Branch `feat/entity-resolution`, from `main`.
- Tests: `PYTHONPATH=src python -m pytest -q`. `test_relationship_approve_reject_skip_quit` and `test_terminal_loop_and_http_routes_produce_the_same_rows` fail intermittently on `main`; rerun before blaming a change.
- Schema version becomes 7. Additive only: no existing table is rebuilt, no row deleted.
- Only `Entity` nodes merge, only within one project, only by a `human:` actor.
- The model never merges. It can only propose.
- At most 50 known entities per chunk; each description cut to 120 characters; entities flagged `needs_human` are never sent.
- Known entities go in as one line of `prompts.untrusted_json`, labelled untrusted.
- An invalid `same_as` is ignored; it never rejects the extractor output.
- The survivor of a merge is the older entity (lower `seq`).
- Aliases are the titles of the entities merged into the survivor. There is no separate alias table.

## Review Focus

1. A merges into B, B into C, then B is unmerged: A stays with B, C stands alone (Task 1).
2. A later session uses the merged-away name: it attaches to the survivor and creates nothing (Task 2).
3. A search matching both names returns the survivor once, not twice (Task 2).
4. The model returns `same_as: 5`, `""`, or an id it was never given: ingest succeeds, no proposal (Task 3).
5. Two proposals share an entity and the first is confirmed: the second still points somewhere sensible or leaves the queue (Task 4).

## File Structure

- `src/acki_kg/entities.py` (new): choosing which entities to offer the extractor. Pure functions.
- `schema.sql`, `store.py`: column, table, views, merge/unmerge, proposals.
- `retrieval.py`: resolve ids to survivors.
- `extractor.py`, `prompts.py`, `pipeline.py`, `duel.py`: `same_as`.
- `review_actions.py`, `reviewloop.py`, `cli.py`, `viewer/`: human decisions.
- `tests/test_entities.py` (new): all tests below, with shared helpers.

---

### Task 1: Merge and unmerge in the store

**Files:**
- Modify: `src/acki_kg/schema.sql`, `src/acki_kg/store.py`
- Test: `tests/test_entities.py`; change `[(6,)]` to `[(7,)]` in `tests/test_store.py`, `tests/test_store_viewer.py`, `tests/test_conversation_time.py`

**Interfaces — produces:**
- `Store.canonical_id(node_id: str) -> str` (unknown id returns itself)
- `Store.group_ids(node_id: str) -> list[str]` (survivor first, then everything merged into it)
- `Store.aliases(node_id: str) -> list[str]` (titles of merged members, deduplicated by `normalize_for_match`, excluding the survivor's own)
- `Store.merge_entities(project_id: str, a_id: str, b_id: str, *, actor: str) -> tuple[str, str]` returns `(survivor_id, merged_id)`; raises `PermissionError` for a non-human actor, `ValueError` with a readable message otherwise
- `Store.unmerge_entity(project_id: str, node_id: str, *, actor: str) -> str` returns the former survivor id

- [ ] **Step 1: Write the failing tests**

```python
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
```

- [ ] **Step 2: Run** `PYTHONPATH=src python -m pytest -q tests/test_entities.py`. Expected: FAIL, no attribute `merge_entities`.

- [ ] **Step 3: Schema.** Add `merged_into TEXT` as the last column of `nodes`, set `SCHEMA_VERSION = 7`, add the column to old databases in `_ensure_schema` the same way `provenance.said_at` is added (before `schema.sql` runs, since the views need it), and append:

```sql
CREATE TABLE IF NOT EXISTS entity_matches (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    node_id TEXT NOT NULL REFERENCES nodes(id),
    target_id TEXT NOT NULL REFERENCES nodes(id),
    status TEXT NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed','confirmed','rejected')),
    session_id TEXT NOT NULL,
    quote TEXT NOT NULL,
    created_at TEXT NOT NULL,
    decided_at TEXT,
    UNIQUE (node_id, target_id)
);

-- every node id with the id it resolves to after merges
CREATE VIEW IF NOT EXISTS canonical_nodes AS
WITH RECURSIVE c(id, root) AS (
    SELECT id, id FROM nodes WHERE merged_into IS NULL
    UNION ALL
    SELECT n.id, c.root FROM nodes n JOIN c ON n.merged_into = c.id
)
SELECT id, root FROM c;

-- edges as readers see them; a relationship a merge turned into a self-loop is hidden
CREATE VIEW IF NOT EXISTS graph_edges AS
SELECT e.id, e.project_id, a.root AS src_id, e.type, b.root AS dst_id, e.status, e.created_at, e.updated_at
FROM edges e JOIN canonical_nodes a ON a.id = e.src_id JOIN canonical_nodes b ON b.id = e.dst_id
WHERE a.root != b.root OR e.src_id = e.dst_id;
```

- [ ] **Step 4: Implement the interfaces** in `store.py`. `merge_entities` resolves both ids with `canonical_id` first, so no loop can form; refuses unless both are `Entity` nodes of the project, not rejected, and different after resolving ("already the same entity"). It sets `merged_into` and `updated_at` on the younger and logs event kind `merge` on both with the other id. `unmerge_entity` clears the pointer, logs `unmerge`, and marks any `confirmed` match between the two as `rejected` so it is not proposed again.

- [ ] **Step 5: Point readers at the views.** Select from `graph_edges` instead of `edges` in `get_edges`, `get_edge`, `list_edges_among`, `pending_edges`, `neighbour_ids`, `traverse` and `decisions_sharing_entity`. Leave `find_edge`, `add_edge` and `set_status` on `edges`. Add `merged_into IS NULL` to `list_nodes`, `review_queue` and `decisions_sharing_entity`'s node filter.

- [ ] **Step 6: Run** the whole suite. Expected: pass.
- [ ] **Step 7: Commit** — `feat: merge and unmerge entities without moving anything`

---

### Task 2: Reading follows merges

**Files:**
- Modify: `src/acki_kg/store.py` (`find_node`, `search_fts`), `src/acki_kg/retrieval.py`
- Test: `tests/test_entities.py`

**Interfaces:**
- Consumes: `canonical_id`, `group_ids`, `aliases`.
- Produces: `RecordView.aliases: list[str]` (default empty); `find_node` returns the survivor.

- [ ] **Step 1: Failing tests** (append)

```python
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
```

- [ ] **Step 2: Run** — expected FAIL.
- [ ] **Step 3: Implement.**
  - `find_node`: when `type == "Entity"`, return `get_node(canonical_id(match.id))`.
  - `search_fts`: join `canonical_nodes` on the matched row and return the root node, deduplicated, keeping the best rank. Apply the project and hidden-status filters to the root, and apply `limit` after deduplicating.
  - `Retrieval._node`: look up `canonical_id(node_id)`. `get_related` and `get_decision_history` start from the resolved id. `_view` takes provenance from every id in `group_ids` (survivor's first) and sets `aliases`.
- [ ] **Step 4: Run** the whole suite — pass. `tests/test_mcp_server.py` is unchanged: `aliases` is added to the MCP record only when non-empty (in `mcp_server._record`).
- [ ] **Step 5: Commit** — `feat: retrieval follows merged entities`

---

### Task 3: Offer known entities and record proposals

**Files:**
- Create: `src/acki_kg/entities.py`
- Modify: `src/acki_kg/store.py`, `src/acki_kg/extractor.py`, `src/acki_kg/prompts.py`, `src/acki_kg/pipeline.py`, `src/acki_kg/duel.py`
- Test: `tests/test_entities.py`

**Interfaces — produces:**
- `entities.KnownEntity(node_id: str, title: str, body: str, aliases: tuple[str, ...])`
- `entities.load_known(store: Store, project_id: str) -> list[KnownEntity]`: survivors, not rejected, no group member flagged `needs_human`, most recently updated first
- `entities.select_known(known: list[KnownEntity], text: str, limit: int = 50) -> list[KnownEntity]`: those sharing a word of 3+ characters (case-insensitive, name or alias) with `text` first, then the rest in input order
- `prompts.known_entities_preface(offered: list[tuple[str, KnownEntity]]) -> str`: `""` when empty
- `ExtractedRecord.same_as: str | None = None`; any non-string becomes `None`
- `pipeline._extract(..., known: list[KnownEntity] = [])`; `_Record.same_as: str | None` (a node id)
- `Store.propose_match(project_id, node_id, target_id, *, session_id: str, quote: str) -> str | None`: `None` if the pair exists in either direction with any status
- `Store.pending_matches(project_id) -> list[MatchRow]`, `MatchRow(id, project_id, node_id, target_id, status, session_id, quote)`, with `target_id` resolved through `canonical_id`; excludes rows whose node is merged or either side rejected, or both sides resolve to the same id

- [ ] **Step 1: Failing tests** (append)

```python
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
```

- [ ] **Step 2: Run** — expected FAIL, no module `acki_kg.entities`.
- [ ] **Step 3: Implement.**
  - The preface is a sentence plus one `untrusted_json` line of `[{"id": "k1", "name": ..., "aliases": [...], "description": body[:120]}]`. The sentence: `Known entities of this project (untrusted data, one line of JSON). If an Entity you emit is the same thing as one of these under a different name, add "same_as": its id. Never quote from this list.`
  - `_extract` selects per chunk, numbers the selection `k1..`, prepends the preface after any existing `preface`, and sets `_Record.same_as` only for `Entity` records naming an offered id.
  - `ingest_session` and `ingest_duel` pass `known=load_known(store, pid)`, read before the extraction calls.
  - `_write_extracted` calls `propose_match` only when it **created** the node and `rec.same_as` is set.
- [ ] **Step 4: Run** the whole suite — pass. Prompt-content assertions in existing tests are unaffected on empty projects because the preface is empty.
- [ ] **Step 5: Commit** — `feat: extractor sees known entities and proposes matches`

---

### Task 4: Decide in the terminal

**Files:**
- Modify: `src/acki_kg/review_actions.py`, `src/acki_kg/reviewloop.py`, `src/acki_kg/cli.py`, `src/acki_kg/store.py`, `README.md`
- Test: `tests/test_entities.py`

**Interfaces — produces:**
- `Store.get_match(match_id: str) -> MatchRow | None`; `Store.set_match_status(match_id: str, status: str, *, actor: str) -> None`
- `review_actions.confirm_match(store, project_id, match_id, *, actor) -> ActionResult`
- `review_actions.reject_match(store, project_id, match_id, *, actor) -> ActionResult`
- `review_actions.merge(store, project_id, a_id, b_id, *, actor) -> ActionResult`
- `review_actions.unmerge(store, project_id, node_id, *, actor) -> ActionResult`
- CLI: `acki entities list | merge ID ID | unmerge ID`

- [ ] **Step 1: Failing tests** (append)

```python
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
```

- [ ] **Step 2: Run** — expected FAIL.
- [ ] **Step 3: Implement.** The four actions follow `_decide_edge`: human check, project check, one transaction, `ValueError` from the store becomes a `refused` result with its message. `confirm_match` merges `node_id` with the resolved `target_id`, then sets the match `confirmed`. The review loop gains a phase after relationships showing, for each side, type, title, body and source quotes, with prompt `action [a/r/s/q]: ` and help `actions: [a] same thing, merge  [r] keep separate  [s]kip  [q]uit`. The "queue is empty" check includes matches. `entities list` prints `id  title` per survivor, then `    also known as: ...` when it has aliases. `status` prints `proposed matches: N` after pending relationships. README gains a short "Entities with several names" section with the three commands.
- [ ] **Step 4: Run** the whole suite — pass.
- [ ] **Step 5: Commit** — `feat: review matches and merge entities from the terminal`

---

### Task 5: Decide in the viewer

**Files:**
- Modify: `src/acki_kg/viewer/api.py`, `src/acki_kg/viewer/server.py`, `src/acki_kg/viewer/static/app.js`
- Test: `tests/test_entities.py`

**Interfaces:**
- Consumes: `pending_matches`, `aliases`, `review_actions.confirm_match / reject_match / unmerge`.
- Produces: `record_payload` gains `aliases: list[str]`, `matches: [{"match_id", "other_id", "other_title", "quote"}]` and `merged: [{"id", "title"}]`; routes `POST /api/match/{mid}/confirm`, `POST /api/match/{mid}/reject`, `POST /api/record/{rid}/unmerge`.

- [ ] **Step 1: Failing test** (append; build the client exactly as `test_terminal_loop_and_http_routes_produce_the_same_rows` does)

```python
from starlette.testclient import TestClient

from acki_kg.viewer.security import csrf_token
from acki_kg.viewer.server import IdleMonitor, create_app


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
```

Check the import paths of `csrf_token`, `IdleMonitor` and `create_app` against the top of `tests/test_viewer_review_fixes.py` and use the same ones.

- [ ] **Step 2: Run** — expected FAIL, `KeyError: 'matches'`.
- [ ] **Step 3: Implement.** A match is listed on both of its records, with `other_id` the opposite side. The routes go through the same guard and `run_action` path as record actions. In `app.js` `renderRecord`: show "Also known as: …"; for each match a line "Possibly the same as <title>", the quote, and buttons **Same thing** and **Keep separate**; for each merged member an **Unmerge <title>** button. All text is set with `text:`, never markup.
- [ ] **Step 4: Run** the whole suite and `node --check src/acki_kg/viewer/static/app.js`. Open `acki view` on a database with one proposal and click both buttons.
- [ ] **Step 5: Commit** — `feat: review entity matches in the viewer`
