# ACKI Knowledge Graph: Viewer and Review UI Design

**Date:** 2026-11-10
**Status:** Draft for approval
**Parent design:** `docs/superpowers/specs/2026-11-10-knowledge-graph-design.md` (this is its sub-project 2). The parent's trust and HITL rules (§7) and schema (§6) are binding here.
**Scope:** `acki view`, a local web page for exploring the graph and deciding on pending records. Hand-made records, publishing, the Cypher engine and the team platform are out of scope.

Notation: **[Decided]** = the user decided it. **[Call]** = my call, open to correction.

---

## 1. Intent and why

Core ingests Claude Code sessions into a local SQLite graph and offers a terminal review loop. A user cannot *see* the graph: which records exist, how a decision connects to its alternatives and evidence, and which records still await a human decision. The terminal shows one record at a time with no context.

The viewer makes the graph human-readable. The user opens `acki view`, sees the whole project graph with pending records visibly marked, clicks a record to read its source quote, and decides in place (approve, reject, edit, validate). Success is: a user can look at the graph, understand why a decision exists, and clear a review backlog without leaving the page. [Decided: explore-first home screen so the user can "see what is there to review"; promote existing extracted records only]

## 2. Goals, non-goals, anti-goals

**Goals**
- G1. A graph canvas of the current project; pending records drawn dashed, decided ones solid; colour by status. [Decided]
- G2. A side panel per selected record: text, masked source quote(s), scanner flag, connections, status history. [Decided]
- G3. Decide in place on **records and on relationships**: records get Approve, Reject, Edit, Validate; relationships get Approve and Reject, and confirming a SUPERSEDES relationship also marks the older decision `superseded`. All use exactly the terminal review's rules (one shared implementation). [Decided: records and relationships]
- G4. Named one-click highlights: "why chain", "what superseded this", "everything affecting this component". [Decided]
- G5. Project switcher across the one database. [Call]
- G6. Safe by construction: a localhost-only server, per-launch token, origin checks, no third-party requests, untrusted text never interpreted as HTML. [Decided direction; details are my calls]

**Non-goals (v1)**
- Creating records or relationships by hand. [Decided: promote-only]
- Un-confirming a confirmed supersession (reopening a superseded decision) in v1. [Call]
- A publish/share button (team phase), free-form Cypher, multi-user access, authentication beyond the per-launch token.
- Showing the *original, unmasked* transcript text in the browser. [Call: stays a terminal action (`acki review`, key `o`)]
- Live push updates (the page refreshes on demand).

**Anti-goals (failure even if it "works")**
- A secret appearing in the page, the API responses, logs or the browser's URL history.
- Any web page or local process other than the user's own tab being able to approve, reject, edit or validate.
- A human decision being made on the page that the terminal rules would refuse (e.g. editing in a secret, approving a record that is already validated).
- Stored text (untrusted, from transcripts and model output) executing as script in the page.

## 3. Constraints

- Python server on Starlette + uvicorn, which are already installed as dependencies of `mcp` (no new Python dependencies). The builder verifies they are declared transitively in `pyproject` or adds explicit pins. [Decided approach: option 1, "Python server plus one static page, no build step"]
- Front end: plain HTML, CSS and JavaScript served from the package; the Cytoscape.js graph library vendored into the package (no CDN, no npm, no build step). Pin one released version, include its MIT licence text, record its SHA-256 in the repo, and test that the vendored file matches the recorded hash.
- Windows 11 first; works wherever Python 3.12 runs. Opening the browser uses `webbrowser.open`.
- All data access goes through `Store`/`Retrieval` methods (parameterized, project-scoped). No raw SQL outside `store.py`.
- Output is masked text only, exactly as stored.
- Core's hard rules stay in force: `validated` only by a `human:` actor; AI never clears `needs_human`; nothing is published.

## 4. Approaches considered

| Option | Verdict |
|---|---|
| 1. Starlette server + static page, vendored Cytoscape, no build step | **Chosen** [Decided] |
| 2. React/Vite SPA | Rejected: Node build step, ~100+ npm packages, extra supply-chain surface on a trust boundary |
| 3. Server-rendered Jinja2/HTMX panels | Rejected: splits logic across templates and JS for little gain; graph interactions are JS anyway |

Graph library: Cytoscape.js with its built-in force-directed (`cose`) layout. [Call]

## 5. Architecture

```
 browser tab (127.0.0.1:PORT)
   index.html + app.js + cytoscape.min.js   (static, served by the package)
        │  JSON over fetch, header X-Acki-Token + cookie
        ▼
 Starlette app  (acki_kg/viewer/server.py)
   security middleware: Host check, Origin check, token check, headers
   routes → api.py (read) / actions.py (write)
        │
        ▼  one Store connection per request (WAL, short transactions)
   Store / Retrieval / review_actions   (existing logic, shared with the terminal loop)
```

New modules (illustrative): `acki_kg/viewer/{server.py, api.py, security.py, static/{index.html, app.js, style.css, cytoscape.min.js, LICENSE}}`, `acki_kg/review_actions.py` (shared decision rules).

**Shared decision rules.** The terminal loop (`reviewloop.py`) holds the approve / reject / edit / validate logic today. Extract it into `review_actions.py` as functions that take `(store, project_id, node_id, actor, ...)` and return a result or a refusal reason; both the terminal loop and the web actions call them. The web layer must not reimplement any rule. Actor strings: `human:cli` (terminal) and `human:web` (browser).

## 6. Screens and behaviour

```
+-----------------------------------------+---------------------------+
| project: [deepseek-harness v]  filter:  | Decision                  |
| (pending+neighbours) (all) type: [..]   | Upgrade Node to 24 LTS    |
|  paths: [why chain] [superseded] [by    | status: unverified  ⚑?    |
|          component]   search: [______]  | quote (masked): "..."     |
|                                         | connections: ...          |
|  (dashed = pending, solid = decided)    | [Approve][Reject][Edit]   |
|                                         | [Validate]   history ▾    |
+-----------------------------------------+---------------------------+
```

- **Open:** `acki view` starts the server, prints `http://127.0.0.1:<port>/?t=<token>`, and opens it in the default browser (`--no-open` to skip; `--port` to choose; default is a free port). It opens the project of the current working directory; if the DB has no records for it, it opens the most recently active project; if the DB is empty it shows an empty-state message with `acki ingest` instructions.
- **Default filter:** "pending + their one-hop neighbours". "All" shows the whole project graph (see §8 for size limits). When nothing is pending, the page says so and offers "All".
- **Pending** = what the Core review queue considers pending (human has not acted on it; Session stubs excluded unless flagged).
- **Encoding:** pending = dashed outline; supported = solid; validated = solid with a thick border and tick; rejected/superseded = greyed (shown only with "include history"); `needs_human` (scanner-flagged) = red badge. Node shape or icon by type; legend always visible. Colour must not be the only signal (also dash style and badge).
- **Selecting a relationship** (click an edge) fills the panel with its type, both ends, its status (`unverified` = pending, drawn dashed), and its source quote(s). Approve → `supported`; Reject → `rejected` (hidden unless history is shown). A SUPERSEDES relationship shows **Confirm supersession** instead of plain Approve; it states exactly what will happen ("marks <older decision> as superseded") before it is pressed.
- **Selecting a record** fills the side panel (text, masked quote(s) with their session, scanner-flag note, labels such as `unverified`, `auto_approved`, `unconfirmed_supersession`, confidence score if any, connections with their relationship types, and status history).
- **Actions** (side panel): Approve → `supported`; Reject → `rejected`; Edit title/body (refuses text that still contains a scanner flag; an edit alone does not dequeue); Validate → `validated`. Approve on an already-`validated` record is refused with a message, as in the terminal. After a successful action the node's style updates in place and the pending count refreshes. Refusals are shown as messages and never fail silently.
- **Named paths** (highlight the path, dim the rest, with a "clear" control):
  - *why chain* (select a Decision): itself, its SUPPORTED_BY evidence, CONSIDERED alternatives, AFFECTS entities, MADE_IN session, and its supersession chain.
  - *superseded / history* (select a Decision): the SUPERSEDES chain in both directions, oldest to newest, with unconfirmed links marked as proposals.
  - *affecting component* (select an Entity): every Decision that AFFECTS it, with status.
- **Search box:** full-text search over titles/bodies via the existing sanitized search; matches are highlighted and centred.
- **Refresh:** a Refresh button re-reads the graph (no polling).

## 7. API (illustrative; builder finalizes)

All responses are JSON containing masked text only. `project` is a query/body parameter validated against the database; every record id is verified to belong to that project.

| Route | Purpose |
|---|---|
| `GET /api/projects` | `[{project_id, name, root?, pending, total}]` |
| `GET /api/graph?project=&filter=pending\|all&history=0\|1` | nodes `{id,type,title,status,labels,needs_human,pending,confidence}` and edges `{id,src,dst,type,status,pending}`; capped (see §8), with `truncated` and counts |
| `GET /api/record/{id}?project=` | full record view: body, provenance quotes, labels, edges, status history |
| `GET /api/path?project=&record=&kind=why\|history\|affecting` | node and edge ids to highlight |
| `GET /api/search?project=&q=` | matching ids (sanitized FTS, limit) |
| `POST /api/record/{id}/approve` `/reject` `/validate` | body `{project}`; calls `review_actions` with actor `human:web` |
| `POST /api/record/{id}/edit` | body `{project,title,body}` |
| `GET /api/edge/{id}?project=` | relationship view: type, both ends, status, quote(s), what confirming would do |
| `POST /api/edge/{id}/approve` `/reject` | body `{project}`; `review_actions.approve_edge` / `reject_edge` |
| `POST /api/edge/{id}/confirm-supersession` | body `{project}`; `review_actions.confirm_supersession` (one transaction; 409 with the reason if a rule refuses) |

Errors: JSON `{error, message}` with accurate status codes (400 bad input, 401/403 security, 404 unknown record, 409 refused by a rule such as secret-in-edit or approving an already-validated record). No stack traces or filesystem paths in responses.

## 8. Data additions

- **Project names.** The DB stores only the hashed `project_id`, so the switcher cannot show names today. Add a `projects(project_id PRIMARY KEY, name, root, last_seen)` table (schema v5, upgraded idempotently like v2-v4, with an upgrade test). Upsert from `acki view`, `acki ingest` (resolve the real project from the transcript's recorded cwd, not the placeholder `Project` the queue path currently builds), and `acki status`; **not** from `acki enqueue` (hook latency budget). Projects with no row display as their shortened id.
- **Bulk reads.** Add project-scoped, parameterized `Store` methods for what the page needs and Core lacks: all nodes and edges of a project (with status filters), the review-queue ids, one-hop neighbours of a set of ids, and a per-project pending/total count. Add `Store.pending_edges(project_id)` and a per-project pending-relationship count. Each with tests.
- **Graph size.** Cap the response at 500 nodes by default (`pending` and their neighbours first, then most recent); the response says when it truncated and by how much, and the page shows "showing 500 of N; narrow with filters or search". [Call: 500 is a starting number, tune on real data]

## 9. Security (hard requirements)

1. Bind to `127.0.0.1` only. Never `0.0.0.0`, never configurable to a non-loopback address.
2. A random token (≥128 bits, `secrets`) is generated at launch. The first request must carry it in the URL; the server sets an `HttpOnly`, `SameSite=Strict` cookie and redirects to a URL without the token, so it is not left in history or sent in a `Referer`. Every `/api/*` request requires the cookie; every `POST` additionally requires the header `X-Acki-Token` (so a cross-site form post cannot succeed). Compare with `hmac.compare_digest`.
3. Reject any request whose `Host` header is not `127.0.0.1:<port>` or `localhost:<port>` (DNS rebinding). Reject any `POST` whose `Origin` is present and does not equal the server origin. No CORS headers at all.
4. Headers on every response: `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store` on API responses. No inline scripts or styles.
5. **Untrusted text is never interpreted as markup.** Record titles, bodies and quotes come from transcripts and model output. The front end must render them with `textContent` (or equivalent), never `innerHTML`; Cytoscape labels are plain text. Test with hostile strings (`<img onerror>`, `</script>`, backticks).
6. The server logs requests without query strings that could contain tokens, and never logs record text.
7. Every state-changing route re-checks project ownership of the record and uses the shared rules; failures return refusal messages, never partial writes.
8. The server never reads transcripts and never exposes an unmasked-original action. (The terminal `o` action is unchanged.)
9. Shutdown: Ctrl+C stops the server cleanly; an optional `--idle-timeout` (default 60 minutes, `0` disables) stops it when no request has arrived. [Call]

## 9a. Relationship review rules [Decided: records and relationships; details are calls]

- **Which relationships are reviewable:** edges of type CONSIDERED, SUPPORTED_BY, AFFECTS, IMPLEMENTED_IN, SUPERSEDES, REFERENCES. `MADE_IN` (record → session) is structural, created by the pipeline, and is never pending or reviewable. A relationship is *pending* when its status is `unverified` and neither end is `rejected`. New `Store.pending_edges(project_id)` (project-scoped, parameterized) is the single definition, used by the page and the terminal.
- **Approve / Reject (any reviewable relationship):** human actor only for the decision; Approve → `supported`, Reject → `rejected`. Refused if the relationship is not pending (already decided), or either end is `rejected`.
- **Confirm supersession (SUPERSEDES edge, new → old):** allowed only when both ends are `Decision` records, they are different, neither is `rejected`, and the old decision is not already `superseded`. In **one transaction**: the edge becomes `supported`, and the old decision becomes `superseded` with reason `supersession_confirmed:<edge id>`, both recorded in `status_history` and `events` with the human actor. The newer decision's status is unchanged. A human may confirm a supersession of a `validated` decision (superseding is a legitimate human act); the history keeps the old status.
- **`superseded` is human-only.** Extend the Store's privilege guard so setting `superseded` (like `validated`) requires a `human:` actor (or `check:` for validated only); nothing in Core sets it programmatically today. Tests: an AI/system actor is refused.
- **Terminal parity.** `acki review` gains a second phase after the records: it steps through pending relationships (shows type, both end titles, the source quote(s), and for SUPERSEDES the confirmation wording; keys `a` approve/confirm, `r` reject, `s` skip, `q` quit). Both entry points call the same `review_actions` functions: `approve_edge`, `reject_edge`, `confirm_supersession`. A shared-rules test runs the same scenarios through both and compares the resulting `status_history`/`events` rows (apart from the actor).
- **Retrieval stays consistent.** Retrieval already words a `supported` SUPERSEDES edge as established and hides `superseded` decisions by default; confirm with a test that confirming a supersession removes the old decision from default search results and shows it under history.
- **Queue and counts.** `acki status` and the page report two counts: pending records and pending relationships.

---

## 9b. Behaviour calls settled during design review [Call]

- **Rules are copied from the terminal exactly.** The page offers no rule the terminal does not. A human may *reject* a `validated` record (reopening a decision is a legitimate human act, spec §5.8); *approving* an already-`validated` record is refused. `review_actions` moves today's terminal behaviour into shared functions without changing it; the existing review tests must pass unchanged.
- **"Pending" has one definition:** the ids returned by `Store.review_queue(project_id)`. `/api/graph` uses that query directly (no second definition); a test asserts the page's pending set equals the queue. A record a human has already decided but that still carries the scanner flag is drawn solid with the red "flagged" badge, which is intended (the flag is preserved by design).
- **Project ownership** is checked in `review_actions` (fetch the node, compare `project_id`, refuse on mismatch) without changing `Store.set_status`'s signature. The web logs decisions only (approve, reject, validate, edit); viewing and skipping are not logged. The same decision scenarios must produce the same `status_history`/`events` rows through both entry points, apart from the actor.
- **Existing databases keep their project ids.** The v5 migration only adds the `projects` table. Names appear for a project once `acki view`, `acki ingest` or `acki status` has seen it; until then the switcher shows the shortened id. The project for a session is resolved from the transcript's recorded `cwd` (as `read_session_meta` returns it) with `resolve_project`; no re-keying of old rows.
- **Graph cap:** the unit is nodes (500 by default). Order: pending records (queue order) first, then their one-hop neighbours (most recently updated first), then the rest (most recent first). Only edges whose two ends are both returned are included. "Include history" (rejected/superseded) counts toward the cap.
- **Vocabulary authority:** where this document and `schema.sql`/the code differ on a type or status name, the code is authoritative. The named paths use the existing edge types (SUPPORTED_BY, CONSIDERED, AFFECTS Decision→Entity, MADE_IN, SUPERSEDES).
- **Shutdown:** an in-flight request completes before an idle-timeout or Ctrl+C stop takes effect.
- **No new test dependencies.** There is no automated browser test in v1. The deliverable for the front end is a short manual checklist (`docs/viewer-smoke-checklist.md`: page loads with token, pending dashed, actions, XSS strings shown literally, path highlights, no external requests in the browser's network tab) that the user signs off. Server behaviour and security are covered by automated API tests (Starlette `TestClient`).

---

## 10. Edge cases

- Empty DB / project with no records / nothing pending: friendly empty states.
- A second ingest running while the viewer is open: reads are short and WAL-safe; the user presses Refresh. A decision on a record that changed meanwhile uses the current DB state (the shared rules re-read the node under a transaction).
- A record decided in the terminal while the page is open: the action returns a conflict message and the page refreshes the node.
- Port already in use with `--port`: clear error; default picks a free port.
- Very long titles/bodies: truncated in node labels, full text in the panel with scrolling.
- Two tabs open: both work; the token is per launch, not per tab.
- Large graph: the cap above; layout runs once on load and on explicit "re-layout".

## 11. Acceptance criteria

- `acki view` serves a page that loads with the token; without the token, with a wrong Host, or with a foreign Origin on a POST, requests are refused (tested).
- The graph for a project with known data renders every node and edge, with pending records drawn dashed (verified by a test of the graph API output and a manual check by the user).
- Approve, Reject, Validate and Edit change the DB exactly as the terminal loop does (same `status_history`/`events` rows apart from the actor), including refusals: editing in a secret is refused; approving a validated record is refused; an edit alone leaves the record pending. A shared-rules test runs the same scenarios through both entry points.
- Hostile record text (HTML/JS) in the DB is shown as literal text (tested at the API level and by a front-end test or manual check).
- No response or log contains a planted fake secret, an absolute path or a stack trace.
- Relationships: pending relationships are drawn dashed; Approve/Reject work; Confirm supersession changes the edge and the older decision in one transaction (all-or-nothing, tested by forcing a failure mid-way), is refused for non-Decision ends, rejected ends, identical ends and already-superseded old decisions, and afterwards the old decision is absent from default search and present under history. `superseded` cannot be set by a non-human actor (tested).
- The terminal `acki review` relationship phase and the web endpoints produce the same `status_history`/`events` rows for the same scenarios (shared-rules test).
- The three named paths highlight the expected nodes on a fixture graph (path API tested).
- The project switcher lists projects with names after ingest/view has recorded them, and falls back to ids.
- The vendored Cytoscape file matches its recorded SHA-256 and licence text is present.
- Works on Windows 11; the page makes zero requests to any other host (CSP plus a check that no external URL appears in the static files).
- Existing suite stays green; the terminal review behaves exactly as before after the `review_actions` extraction.

## 12. Risks

- **Stored XSS / action forgery:** biggest risk; covered by §9 items 2-5, and tested.
- **Refactor drift:** extracting `review_actions` could change terminal behaviour; mitigated by keeping all existing review tests passing unchanged.
- **Front end without automated browser tests:** logic in `app.js` may rot. Keep it thin, keep decision logic server-side, unit-test API output, and add a small manual smoke checklist; add an automated browser test only if cheap.
- **Graph readability on large graphs:** mitigated by default filtering and the cap; revisit after real data.
- **Vendored library staleness:** pinned version with hash; upgrade is a deliberate change.

## 13. Left to the builder

- Exact route shapes, response schemas, module split, and the visual styling (colours, icons, layout parameters, legend).
- The Cytoscape version to pin (current stable at build time) and how it is fetched once at development time.
- Whether to add an automated browser smoke test.
- `--idle-timeout` implementation details; port selection strategy.
- Exact `Store` bulk-read method names and the schema-v5 migration code.
