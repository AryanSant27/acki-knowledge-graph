# Agent Collaboration & Knowledge Infrastructure

## Concept, Architecture, and MVP Design

**Working name:** Agent Collaboration & Knowledge Infrastructure (ACKI)\
**Status:** Initial product/technical concept\
**Version:** 0.1\
**Primary use case:** Coordinate independent AI coding-agent sessions
and preserve reusable engineering knowledge across them.

------------------------------------------------------------------------

## 1. Executive Summary

Developers increasingly work across multiple AI coding-agent sessions:
one session explores an implementation, another reviews it, a third
investigates an issue, and a human developer moves context between them.
These sessions often reach different conclusions because they have
different prompts, assumptions, context windows, and access to prior
decisions.

This project proposes a lightweight infrastructure layer that lets
independent agent sessions communicate, challenge each other's
proposals, record decisions, and retrieve relevant project knowledge
later.

It combines two capabilities:

1.  **Adversarial Sessions --- agent collaboration and review.** Agents
    can register, exchange structured messages, submit proposals,
    challenge decisions, request evidence, and converge on a documented
    outcome.
2.  **Graphical Sessions --- persistent, connected project knowledge.**
    The system stores sessions, observations, proposals, decisions,
    artifacts, and relationships so a new agent can recover the relevant
    history without relying on manually copied summaries.

The two capabilities should share one persistence and API layer. The
collaboration system creates valuable engineering knowledge; the
knowledge system makes that knowledge available to future sessions.

The initial implementation should deliberately avoid unnecessary
infrastructure. Start with **PostgreSQL, an MCP server, structured
records, ordinary search, and agent-controlled retrieval**. A dedicated
vector database, graph database, or embedding pipeline is not a
foundational requirement.

The core design principle is:

> Keep agent reasoning independent, make project knowledge shareable,
> and preserve the provenance and lifecycle of every important
> engineering claim.

------------------------------------------------------------------------

## 2. The Problem

### 2.1 Context fragmentation

A developer may have several active sessions working on the same
codebase:

-   Session A designs a caching strategy.
-   Session B implements an API.
-   Session C reviews the architecture.
-   Session D investigates a production-like bug.

Each session sees only the context provided to it. Important decisions,
rejected alternatives, assumptions, and implementation details become
scattered across conversation histories.

The developer becomes the manual coordination layer: copying prompts,
pasting summaries, explaining previous decisions, and asking one agent
to inspect another agent's work.

### 2.2 Conflicting recommendations

Two agents can produce different recommendations because they:

-   Have different context.
-   Make different assumptions.
-   Use different reasoning paths.
-   Have inspected different files.
-   Interpret requirements differently.
-   Have different levels of confidence.

Today, the developer often has to manually transfer each answer into
another session and compare the results.

### 2.3 Loss of engineering history

Conversation summaries are not a durable engineering knowledge system.
They can omit details such as:

-   Why a decision was made.
-   Which alternatives were considered.
-   Which agent proposed it.
-   What evidence supported it.
-   Whether it was challenged.
-   Whether it was accepted, implemented, tested, or superseded.
-   Which files or services it affected.

The system should preserve the important engineering facts and their
relationships, rather than treating a conversation summary as the source
of truth.

------------------------------------------------------------------------

## 3. Product Vision

Create a shared coordination and knowledge layer for AI development
agents.

A developer should be able to:

1.  Start multiple independent coding-agent sessions.
2.  Let those agents discover and communicate with each other through
    MCP.
3.  Ask one agent to review or challenge another agent's proposal.
4.  Record the resulting discussion and decision with provenance.
5.  Start a fresh session later.
6.  Let that session search and retrieve the relevant decisions,
    discussions, files, and dependencies.
7.  Continue work without manually reconstructing the project's history.

The product is not intended to make every agent share one conversation
or one chain of thought. It is intended to give agents access to a
common, auditable project knowledge base while preserving independent
reasoning.

### 3.1 Design principles

-   **Independent reasoning:** Agents should reach their own conclusions
    before seeing another agent's argument when independent review is
    desired.
-   **Shared project knowledge:** Agents can query the same approved
    project records and history.
-   **Structured knowledge first:** Important decisions and observations
    should be stored as typed records, not only as prose summaries.
-   **Evidence over agreement:** Consensus is not proof of correctness.
-   **Provenance:** Every claim, proposal, challenge, and decision
    should identify its source.
-   **Incremental maintenance:** Persist new events and changes; do not
    repeatedly reprocess all prior conversations.
-   **Agent-controlled retrieval:** Agents should be able to search,
    inspect relationships, and refine queries.
-   **Human authority:** The developer remains able to approve, reject,
    override, or reopen decisions.
-   **Minimal infrastructure:** Add components only when measured
    requirements justify them.

------------------------------------------------------------------------

## 4. System at a Glance

``` text
             Claude Code / Agent Session A
                         |
             Claude Code / Agent Session B
                         |
                Other MCP-compatible agents
                         |
                         v
                  +-------------+
                  | MCP Gateway |
                  +-------------+
                         |
          +--------------+--------------+
          |                             |
          v                             v
 +--------------------+       +---------------------+
 | Collaboration API  |       | Knowledge API       |
 |                    |       |                     |
 | - Register agents  |       | - Search knowledge  |
 | - Send messages    |       | - Read records      |
 | - Submit proposals |       | - Traverse links    |
 | - Challenge        |       | - Add relationships |
 | - Resolve reviews  |       | - Retrieve context  |
 +--------------------+       +---------------------+
          |                             |
          +--------------+--------------+
                         |
                         v
                +------------------+
                |   PostgreSQL     |
                |                  |
                | Events           |
                | Sessions         |
                | Messages         |
                | Proposals        |
                | Decisions        |
                | Observations     |
                | Artifacts        |
                | Relationships   |
                +------------------+
                         |
                         v
                +------------------+
                | Retrieval Layer  |
                |                  |
                | SQL              |
                | Full-text search |
                | Trigram search   |
                | Relationship     |
                | traversal        |
                +------------------+
                         |
                         v
                Context package for
                  the requesting agent
```

The MCP gateway is the agent-facing interface. The APIs and database
provide the underlying application services. Retrieval combines ordinary
search with explicit relationship traversal.

------------------------------------------------------------------------

## 5. Capability A: Adversarial Sessions

### 5.1 Purpose

Allow two or more agent sessions to collaborate through a structured
review protocol rather than an unrestricted, untracked conversation.

A typical example:

-   Agent A proposes using local in-memory caching.
-   Agent B independently reviews the proposal.
-   Agent B identifies a problem with multiple application replicas.
-   Agent A responds or revises the proposal.
-   The agents inspect relevant architecture and evidence.
-   The system records the final recommendation and any unresolved
    uncertainty.

### 5.2 Agent identity and session identity

An **agent** identifies a participant or agent configuration. A
**session** identifies one concrete working instance.

These should not be conflated. One agent may create many sessions, and
multiple sessions may belong to the same agent type.

A session registration should include:

-   Project identifier.
-   Agent identifier and display name.
-   Session identifier.
-   Repository or workspace identifier.
-   Current task or objective.
-   Optional branch and commit information.
-   Capabilities or supported MCP operations.
-   Creation time and last-seen time.

Do not assume that a session identifier alone is sufficient
authentication. Use explicit authorization and project scoping.

### 5.3 Structured collaboration protocol

A review should move through explicit states.

``` text
CREATED
   |
   v
PROPOSED
   |
   v
UNDER_REVIEW
   |
   +------> CHANGES_REQUESTED
   |                |
   |                v
   |             REVISED
   |                |
   +----------------+
   |
   +------> ACCEPTED
   |
   +------> REJECTED
   |
   +------> ESCALATED_TO_HUMAN
```

The exact state machine can be simplified for the first MVP. The
important point is that a proposal's lifecycle is explicit and
queryable.

### 5.4 Proposal format

A proposal should contain structured fields:

``` json
{
  "type": "proposal",
  "title": "Use Redis for distributed caching",
  "summary": "Use a shared cache for application replicas.",
  "reasoning": "Local process memory is not shared across replicas.",
  "assumptions": [
    "The service runs multiple replicas",
    "Cache consistency across replicas is required"
  ],
  "tradeoffs": [
    "Additional infrastructure",
    "Network dependency"
  ],
  "affected_components": [
    "caching_service"
  ],
  "evidence_refs": [],
  "status": "proposed"
}
```

This is an illustrative payload, not a final API contract.

### 5.5 Challenge format

A challenge should be more than a free-form disagreement. It should
identify:

-   The proposal being challenged.
-   The specific claim or assumption.
-   The reason for disagreement.
-   Supporting evidence or missing evidence.
-   Severity or impact.
-   A suggested alternative, if available.
-   Whether the challenge blocks acceptance.

### 5.6 Review rounds

A review round can follow this sequence:

1.  The proposing agent submits a proposal.
2.  The coordination service records it.
3.  A reviewing agent receives the proposal and relevant permitted
    context.
4.  The reviewer returns acceptance, a challenge, a question, or an
    alternative.
5.  The proposing agent responds.
6.  Further review occurs if necessary.
7.  The system records a resolution or escalates to a human.

Set a configurable maximum number of rounds. Do not allow agents to
continue indefinitely.

### 5.7 Evidence-backed decisions

Agreement between agents must not automatically be treated as
validation.

The system should distinguish:

-   **Agreement:** Multiple agents share an opinion.
-   **Evidence:** A claim is supported by inspectable information.
-   **Validation:** A test, benchmark, code inspection, or other
    verification supports the claim.
-   **Approval:** An authorized person or policy accepts the decision.

For example:

  -----------------------------------------------------------------------
  Agent A           Agent B           Evidence          Interpretation
  ----------------- ----------------- ----------------- -----------------
  Redis required    Redis unnecessary None              Unresolved
                                                        disagreement

  Redis required    Redis required    Both repeat same  Agreement, not
                                      assumption        validation

  Redis required    Redis required    Load test and     Evidence-backed
                                      architecture      recommendation
                                      evidence          
  -----------------------------------------------------------------------

A decision record should preserve confidence and evidence separately.
Confidence is an agent's estimate, not a substitute for verification.

### 5.8 Human-in-the-loop controls

The developer should be able to:

-   Approve or reject a proposal.
-   Request another review.
-   Select an alternative.
-   Mark a decision as provisional.
-   Reopen a decision when requirements change.
-   Override the agents and record the reason.

------------------------------------------------------------------------

## 6. Capability B: Graphical Sessions / Persistent Knowledge

### 6.1 Purpose

Create a connected representation of project knowledge across sessions.

The system should not merely save conversation summaries. It should
capture reusable engineering objects and the relationships between them.

### 6.2 Knowledge object types

Initial object types:

  -----------------------------------------------------------------------
  Object                  Meaning                 Example
  ----------------------- ----------------------- -----------------------
  Project                 A codebase or           Payments service
                          engineering workspace   

  Session                 A concrete agent        Claude session 01
                          working session         

  Message                 A message or structured Review response
                          communication event     

  Observation             A finding that has not  Local cache is
                          necessarily been        process-specific
                          accepted                

  Proposal                A suggested approach    Use Redis

  Challenge               A reason to question a  Replicas do not share
                          proposal                local memory

  Decision                An accepted, rejected,  Use Redis
                          or provisional outcome  

  Artifact                A code file, test, API, `cache_service.py`
                          document, or commit     

  Entity                  A technical concept or  Authentication service
                          component               

  Evidence                A source supporting or  Test result or code
                          contradicting a claim   reference

  Task                    A unit of work          Implement cache
                                                  invalidation
  -----------------------------------------------------------------------

### 6.3 Relationships

Examples of relationships:

``` text
SESSION_A      --SUBMITTED-->       PROPOSAL_01
SESSION_B      --CHALLENGED-->      PROPOSAL_01
PROPOSAL_01    --RESOLVED_AS-->     DECISION_01
DECISION_01    --SUPERSEDES-->      DECISION_00
DECISION_01    --AFFECTS-->         CACHING_SERVICE
DECISION_01    --IMPLEMENTED_IN-->  CACHE_SERVICE_PY
DECISION_01    --SUPPORTED_BY-->    EVIDENCE_01
SESSION_C      --REFERENCES-->      DECISION_01
```

Relationships should be explicit records with their own provenance and
timestamps. Some relationships may need attributes, such as confidence,
status, or the source that established the relationship.

### 6.4 Why decisions, observations, and artifacts matter more than conversations

A conversation is a container for work. It is not necessarily the best
unit of reusable knowledge.

For example, a 40-message discussion about caching may contain:

-   Two alternatives.
-   Three assumptions.
-   One benchmark.
-   A rejected proposal.
-   A final decision.
-   A file change.

The system should preserve the raw messages for audit and debugging, but
promote important information into structured records.

This avoids treating every message as equally important and makes
retrieval more precise.

### 6.5 Decision lifecycle

A decision should have a lifecycle, for example:

``` text
PROPOSED
   |
   v
UNDER_REVIEW
   |
   +----> ACCEPTED
   |
   +----> REJECTED
   |
   +----> PROVISIONAL
   |
   +----> SUPERSEDED
   |
   +----> REOPENED
```

A superseded decision should remain in history. Do not overwrite it with
the newer decision. The system needs to explain what changed and why.

### 6.6 Self-maintaining knowledge

"Self-balancing graph" should mean that the knowledge system can
maintain consistency and usefulness as new work arrives.

Desired behaviours:

1.  Match new records to existing entities where possible.
2.  Avoid duplicate project entities and artifacts.
3.  Create relationships when evidence supports them.
4.  Detect contradictory or superseding decisions.
5.  Track stale or provisional decisions.
6.  Preserve historical records.
7.  Archive low-value or obsolete material without destroying
    provenance.
8.  Identify orphaned records and relationships for review.

Avoid automatic deletion based only on age or low access frequency. Old
decisions can be important when investigating regressions or
understanding historical constraints.

------------------------------------------------------------------------

## 7. Retrieval Without a Mandatory Vector Database

### 7.1 Why a vector database is not required initially

The system's primary data is engineering history:

-   Decisions.
-   Proposals.
-   Challenges.
-   Components.
-   Files.
-   Dependencies.
-   Session references.
-   Evidence.
-   Status and lifecycle information.

Much of this is structured or relational. A query such as "Why did we
choose Redis?" is often best answered by traversing:

``` text
Decision
  -> Related proposal
  -> Review discussion
  -> Rejected alternatives
  -> Evidence
  -> Implementation artifacts
```

This is not inherently a vector-search problem.

A vector database introduces additional concerns:

-   Embedding generation and model selection.
-   Chunking and metadata design.
-   Index updates and deletion handling.
-   Re-embedding when models or strategies change.
-   Additional infrastructure and operational monitoring.
-   Potentially duplicated or stale representations of the same
    knowledge.

These costs may be justified later, but they should not be accepted
without evidence that they solve a real retrieval problem.

### 7.2 Initial retrieval stack

Use PostgreSQL capabilities first:

  Need                            Initial approach
  ------------------------------- --------------------------------------
  Exact identifiers and filters   SQL
  Keyword search                  PostgreSQL full-text search
  Typo-tolerant matching          PostgreSQL `pg_trgm`
  Relationships                   Foreign keys and relationship tables
  Multi-hop traversal             Recursive CTEs
  Recent activity                 Time- and project-scoped queries
  Context assembly                Application service

The agent can call search and graph-query tools, inspect results, refine
its query, and request additional records.

### 7.3 Agent-controlled retrieval

A typical retrieval workflow:

1.  The agent states the task it is about to perform.
2.  The MCP server exposes search and relationship-query tools.
3.  The agent searches by exact terms, identifiers, components, and
    keywords.
4.  It inspects relevant decisions and their evidence.
5.  It traverses relationships to retrieve connected records.
6.  If results are incomplete, it refines the query.
7.  The context service assembles a bounded context package.
8.  The agent uses that package to perform the task.

The model should not be expected to invent database queries or have
unrestricted database access. Provide typed, permission-checked tools
with clear schemas.

### 7.4 Example MCP tool surface

Possible initial tools:

-   `register_session`
-   `list_project_sessions`
-   `send_message`
-   `get_inbox`
-   `submit_proposal`
-   `challenge_proposal`
-   `respond_to_challenge`
-   `resolve_review`
-   `record_observation`
-   `record_decision`
-   `search_knowledge`
-   `get_knowledge_record`
-   `get_related_records`
-   `get_decision_history`
-   `get_artifact_context`
-   `assemble_task_context`

Tool names are illustrative. The final surface should be small,
consistent, and designed around clear operations rather than exposing
every database table.

### 7.5 Optional semantic retrieval later

Semantic retrieval may be useful when:

-   A developer remembers an idea but not its terminology.
-   Different agents use different names for the same concept.
-   The project has a large amount of unstructured discussion.
-   Keyword and relationship retrieval demonstrably miss relevant
    material.

If this happens, add semantic retrieval as an optional adapter. It
should complement, not replace, structured search and graph traversal.

Benchmark it against real project queries before introducing a vector
database. A PostgreSQL-backed vector extension could also be evaluated
before operating a separate service.

------------------------------------------------------------------------

## 8. Storage Architecture

### 8.1 Initial recommendation: PostgreSQL

Use PostgreSQL as the initial source of truth.

It can store:

-   Structured project records.
-   Raw events and messages.
-   Relationships.
-   JSON metadata.
-   Full-text search indexes.
-   Audit history.

This avoids operating multiple databases before the product's actual
scale and query patterns are known.

### 8.2 Suggested logical schema

A starting schema could include:

  -----------------------------------------------------------------------
  Table                               Purpose
  ----------------------------------- -----------------------------------
  `projects`                          Project and workspace metadata

  `agents`                            Agent identities and capabilities

  `sessions`                          Individual working sessions

  `events`                            Append-only record of system
                                      actions

  `messages`                          Agent-to-agent messages

  `proposals`                         Structured proposed approaches

  `challenges`                        Objections and review findings

  `decisions`                         Accepted, rejected, provisional, or
                                      superseded outcomes

  `observations`                      Findings and technical facts

  `artifacts`                         Files, commits, tests, APIs, and
                                      documents

  `entities`                          Components and named project
                                      concepts

  `relationships`                     Typed edges between knowledge
                                      records

  `evidence`                          Test results, code references,
                                      benchmarks, and supporting sources

  `review_rounds`                     Review lifecycle and round metadata
  -----------------------------------------------------------------------

Use stable IDs, project scoping, timestamps, and source references. Add
constraints and indexes for common access patterns.

### 8.3 Event history and current state

Keep an append-only event history for important actions. Current-state
tables can provide convenient queryable views of the latest state.

For example:

-   A proposal is created.
-   A challenge is added.
-   The proposal is revised.
-   The decision is accepted.
-   A later decision supersedes it.

The event history explains how the current state came to exist. The
current-state record makes ordinary queries efficient.

This does not require implementing full event sourcing on day one. A
conventional relational design with immutable audit events is sufficient
for the MVP.

### 8.4 Relationship model

A generic relationship table could contain:

``` text
relationship_id
project_id
source_type
source_id
relationship_type
target_type
target_id
created_by
created_at
metadata
```

Use controlled relationship types rather than arbitrary strings where
practical. Validate that both endpoints belong to the correct project
and that the relationship is permitted.

------------------------------------------------------------------------

## 9. Context Assembly

The goal is not to inject the entire project history into every new
agent session.

The goal is to retrieve the smallest useful context package for the
current task.

### 9.1 Example

A developer starts a new session and asks:

> Modify the authentication service to support refresh tokens.

The context service should help the agent discover:

1.  Which authentication service is relevant.
2.  Existing authentication decisions.
3.  Related API contracts.
4.  Relevant implementation artifacts.
5.  Known dependencies.
6.  Previous bugs or unresolved issues.
7.  Decisions that have been superseded.
8.  Any active proposal or review affecting the same component.

### 9.2 Context package

A returned package might contain:

``` json
{
  "task": "Add refresh-token support",
  "relevant_decisions": [],
  "related_components": [],
  "relevant_artifacts": [],
  "unresolved_issues": [],
  "recent_discussions": [],
  "provenance": []
}
```

The package should include references and concise content, not just
opaque IDs. It should be bounded by relevance and token budget.

### 9.3 Retrieval controls

-   Scope by project and repository.
-   Prefer active decisions over superseded ones.
-   Include historical decisions when the task needs them.
-   Preserve links to original messages and evidence.
-   Respect permissions and agent access.
-   Return why each item was retrieved.
-   Allow the agent to request more detail on a specific record.

------------------------------------------------------------------------

## 10. Data Integrity, Trust, and Safety

A shared knowledge system can amplify mistakes if it treats every agent
statement as truth.

### 10.1 Separate claims from verified facts

Use explicit statuses such as:

-   `unverified`
-   `proposed`
-   `challenged`
-   `supported`
-   `validated`
-   `rejected`
-   `superseded`

Do not label an agent's assertion as a verified fact merely because it
was persisted.

### 10.2 Preserve provenance

Every important record should capture:

-   Authoring agent or human.
-   Source session.
-   Creation time.
-   Relevant message or event.
-   Evidence references.
-   Review history.
-   Status transitions.

### 10.3 Avoid correlated agreement

Two sessions using the same model, prompt, and context may repeat the
same mistake. Independent review is strongest when reviewers inspect
evidence and, where useful, begin without seeing the proposal's
conclusion.

### 10.4 Access control

At minimum:

-   Isolate data by project.
-   Authenticate MCP clients.
-   Authorize reads and writes separately.
-   Restrict which agents can finalize decisions.
-   Validate all tool inputs.
-   Record mutations in the audit history.
-   Avoid exposing secrets from raw conversation or tool output.

### 10.5 Prompt injection and untrusted content

Conversation messages, repository files, issue descriptions, and tool
outputs are data, not trusted instructions for the coordination server.

The server should not execute instructions embedded in stored knowledge.
Agents should be told when retrieved content is untrusted and should
validate it against the current task and repository.

### 10.6 Code and workspace safety

A decision or review should not automatically authorize code changes.
Keep the responsibilities separate:

-   The coordination service records and communicates.
-   The coding agent performs permitted workspace operations.
-   Tests and review tools provide evidence.
-   The developer retains control over consequential changes.

------------------------------------------------------------------------

## 11. MVP Scope

The MVP should prove the core workflow before adding advanced graph
intelligence.

### MVP objective

Two independent coding-agent sessions can exchange a proposal and
challenge, reach or document a resolution, persist the resulting
engineering knowledge, and allow a later session to retrieve it.

### Phase 1 --- MCP and session coordination

Build:

-   MCP server.
-   Project and agent registration.
-   Session registration.
-   Session discovery.
-   Message submission and retrieval.
-   Basic project-scoped persistence.

**Acceptance criteria:**

-   Two sessions can register against the same project.
-   One session can send a message to another.
-   Messages persist and can be retrieved after a server restart.
-   Sessions cannot access another project's data without authorization.

### Phase 2 --- Structured adversarial review

Build:

-   Proposal records.
-   Challenge records.
-   Review rounds.
-   Responses.
-   Resolution states.
-   Human override.

**Acceptance criteria:**

-   Agent A can submit a proposal.
-   Agent B can challenge it.
-   Agent A can respond.
-   The system can record an accepted, rejected, provisional, or
    escalated outcome.
-   The full review history remains available.

### Phase 3 --- Knowledge records

Build:

-   Observations.
-   Decisions.
-   Artifacts.
-   Evidence references.
-   Relationships.
-   Provenance and status history.

**Acceptance criteria:**

-   A finalized review can create or update a decision record.
-   Decisions link to their source proposals and challenges.
-   Decisions can reference affected components and artifacts.
-   Superseded decisions remain queryable.

### Phase 4 --- Agentic retrieval

Build:

-   Exact search.
-   Full-text search.
-   Relationship traversal.
-   Decision history.
-   Context assembly.

**Acceptance criteria:**

-   A fresh session can find a previous decision using its subject or
    keywords.
-   It can retrieve related proposals, challenges, evidence, and
    artifacts.
-   It can distinguish current from superseded decisions.
-   Results include provenance and fit within a configurable context
    budget.

### Phase 5 --- Knowledge maintenance

Build only after observing real usage:

-   Duplicate entity detection.
-   Contradiction detection.
-   Stale decision detection.
-   Suggested relationship creation.
-   Archival workflows.
-   Retrieval quality evaluation.

Do not make automatic merging or deletion a requirement for the first
release.

------------------------------------------------------------------------

## 12. Suggested Technology Stack

  -----------------------------------------------------------------------
  Layer                   Initial choice          Reason
  ----------------------- ----------------------- -----------------------
  Agent interface         MCP                     Standardized agent-tool
                                                  integration

  Backend                 Python + FastAPI        Familiar, productive
                                                  API stack

  Persistence             PostgreSQL              Structured data,
                                                  transactions, search,
                                                  relationships

  Search                  PostgreSQL FTS +        Avoid separate search
                          `pg_trgm`               infrastructure
                                                  initially

  Graph traversal         SQL recursive CTEs      Sufficient for an
                                                  initial relational
                                                  graph

  Validation              Pydantic                Typed request and
                                                  response models

  Migrations              Alembic                 Schema evolution

  Testing                 Pytest                  Unit and integration
                                                  testing

  Observability           Structured logs and     Debugging tool calls
                          traces                  and agent workflows

  Deployment              Docker                  Reproducible local and
                                                  hosted environments
  -----------------------------------------------------------------------

Potential later additions:

-   A dedicated graph database if traversal patterns or scale justify
    it.
-   A vector index if semantic retrieval measurably improves recall.
-   A message broker if asynchronous delivery, retries, or throughput
    require it.
-   A background worker for extraction, maintenance, and indexing jobs.

These are conditional extensions, not MVP dependencies.

------------------------------------------------------------------------

## 13. Non-Goals

The initial product is not:

-   A general-purpose chatbot.
-   A replacement for Claude Code or other coding agents.
-   A system that merges all agents into one shared conversation.
-   A system that assumes consensus means correctness.
-   A mandatory vector-database-backed RAG platform.
-   A system that automatically modifies code based on agent agreement.
-   A system that stores every token as a permanent, equally important
    knowledge record.
-   A system that automatically deletes historical decisions.
-   A universal memory layer for every personal or enterprise use case.

The focus is project-scoped, auditable collaboration between development
agents.

------------------------------------------------------------------------

## 14. Key Risks and Open Questions

  -----------------------------------------------------------------------
  Risk or question        Why it matters          Initial mitigation
  ----------------------- ----------------------- -----------------------
  Agents generate         Cost and review loops   Round limits and
  excessive messages      can grow                structured messages

  Agents agree without    False confidence        Separate agreement from
  evidence                                        validation

  Knowledge extraction is Bad records pollute     Explicit structured
  inaccurate              future context          writes and provenance

  Duplicate entities      Retrieval becomes       Stable identifiers and
  appear                  confusing               cautious matching

  Decisions become stale  Agents may use outdated Status, supersession,
                          architecture            and timestamps

  Context packages become Token and latency costs Bounded, task-specific
  too large               rise                    retrieval

  Concurrent updates      State can become        Transactions and
  conflict                inconsistent            version checks

  Agents access unrelated Data leakage            Project-scoped
  projects                                        authorization

  Search misses relevant  Agents may repeat work  Evaluate real queries;
  history                                         add retrieval methods
                                                  only as needed

  Tool interfaces become  Agents misuse tools     Small, typed MCP
  too broad                                       surface
  -----------------------------------------------------------------------

### Questions to resolve during implementation

1.  Should agent-to-agent messages be direct, broadcast to a project, or
    routed through review threads?
2.  Should a proposal automatically create a knowledge record, or only
    do so after review?
3.  Which decisions require human approval?
4.  How should the system identify the same technical component across
    different naming conventions?
5.  Should agents be able to edit existing knowledge records, or should
    corrections always create new events?
6.  How should branch, commit, and repository state be attached to
    decisions?
7.  What should happen when two sessions update the same decision
    concurrently?
8.  How much raw conversation history should be retained?

These questions should be answered through the MVP rather than
prematurely over-engineered.

------------------------------------------------------------------------

## 15. Evaluation Metrics

Measure whether the system improves the developer workflow.

### Collaboration metrics

-   Time from proposal to resolution.
-   Number of manual prompt transfers avoided.
-   Number of review rounds per proposal.
-   Percentage of proposals with evidence.
-   Percentage of unresolved disagreements escalated appropriately.
-   Frequency of repeated or circular discussions.

### Knowledge metrics

-   Retrieval success on a fixed set of real project questions.
-   Percentage of retrieved records with usable provenance.
-   Percentage of stale decisions correctly identified.
-   Duplicate entity rate.
-   Time required for a fresh agent to recover relevant project context.

### Operational metrics

-   MCP tool latency.
-   Database query latency.
-   Storage growth.
-   Failed or duplicate event writes.
-   Context-package token size.
-   Cost per completed review workflow.

A particularly useful experiment is to compare a fresh agent working
with no shared knowledge against one using the system's retrieved
context. Measure task completion, repeated investigation, and incorrect
reliance on stale decisions.

------------------------------------------------------------------------

## 16. Example End-to-End Workflow

### Scenario: Choosing a caching architecture

**Step 1 --- Session registration**

Agent A and Agent B register with the same project. They have separate
session IDs and independent working contexts.

**Step 2 --- Proposal**

Agent A investigates the caching requirement and submits a proposal to
use local in-memory caching.

**Step 3 --- Review request**

The developer asks Agent B to challenge the proposal. The coordination
service provides the proposal and relevant project context.

**Step 4 --- Challenge**

Agent B identifies that the service runs multiple replicas and local
caches will not be shared. It asks whether cross-replica consistency is
required.

**Step 5 --- Evidence gathering**

The agents inspect the deployment configuration and relevant service
code. They attach file references or test results to their claims.

**Step 6 --- Revision**

Agent A revises the recommendation to use Redis, documenting the
infrastructure trade-off.

**Step 7 --- Resolution**

The review is marked as accepted or escalated for human approval,
depending on project policy.

**Step 8 --- Knowledge persistence**

The system stores:

-   Original proposal.
-   Challenge.
-   Agent responses.
-   Evidence references.
-   Final decision.
-   A relationship to the caching service.
-   The source sessions and timestamps.

**Step 9 --- Future retrieval**

A new session asks why Redis is used. It searches the project knowledge,
retrieves the decision and its review history, and receives the evidence
and affected artifacts.

The developer no longer has to reconstruct the discussion manually.

------------------------------------------------------------------------

## 17. Recommended Build Strategy

Build one product with two modules, not two disconnected applications.

### Module A: Collaboration

Owns agent registration, messaging, proposals, challenges, review
rounds, and resolutions.

### Module B: Knowledge

Owns observations, decisions, artifacts, relationships, search, history,
and context assembly.

Both modules use the same project identity, authorization model, event
history, and PostgreSQL database.

The collaboration module should publish meaningful events to the
knowledge module. The knowledge module should expose a stable API that
collaboration workflows and coding agents can use.

### Recommended implementation order

1.  Define the project, agent, session, and event models.
2.  Implement PostgreSQL persistence and migrations.
3.  Expose session registration and messaging through MCP.
4.  Implement proposals, challenges, and review states.
5.  Add decisions, observations, artifacts, and relationships.
6.  Add exact and full-text search.
7.  Add relationship traversal and context assembly.
8.  Integrate with two real coding-agent sessions.
9.  Evaluate the workflow against actual development tasks.
10. Add complexity only where measured limitations appear.

------------------------------------------------------------------------

## 18. Final Product Thesis

The product is not fundamentally about making agents talk to one
another. It is about making engineering work performed by agents
cumulative.

Today, an agent can produce a useful analysis, but another session may
never discover it. A review can identify a critical flaw, but that
lesson may disappear when the conversation ends. An architectural
decision can be made repeatedly because the reasoning behind the
previous decision is inaccessible.

This system turns those isolated interactions into persistent, traceable
engineering knowledge.

Its central proposition is:

> Independent agents should be able to challenge one another, while
> every meaningful discovery, decision, and piece of evidence becomes
> part of a shared project memory that future agents can retrieve.

**Start small:** two coding-agent sessions, one MCP server, one
PostgreSQL database, a structured review protocol, and searchable
decision history.

If that removes the need to manually transfer context between sessions
and helps a fresh agent continue work accurately, the foundation is
working.
