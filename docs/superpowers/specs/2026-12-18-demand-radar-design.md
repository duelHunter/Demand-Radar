# Demand Radar: Design Spec

Date: 2026-12-18
Status: Draft for review
Working name: `demand-radar` (alternative: `reddit-extension-scout`)

## 1. Purpose

Upgrade the manual Reddit research process (see `reddit-chrome-extension-opportunities.md`) into a repeatable, evidence-first research application. It finds product opportunities from public discussions, validates them, reviews them adversarially, and renders reports. Chrome extensions are the first product lens. More sources and lenses must be addable without changing the core.

### Goals
- Standalone Python app. The LLM is the local `claude -p` (headless Claude Code), so no API key is needed; a direct Claude API backend can be added behind the same interface.
- Every source is an MCP server accessed through one `Source` interface. Reddit (the user's own MCP) is first.
- A cache layer under the source interface so repeated calls are free and runs can resume.
- A SQLite evidence database that is the single store between stages.
- A validation stage with a plugin interface; version 1 ships willingness-to-pay (WTP) mining.
- A multi-agent review panel (advocate, skeptic, scorer) with code-enforced evidence rules.
- Better outputs: report (Markdown/PDF, light and dark), interactive HTML dashboard, per-idea briefs, MVP spec generator.
- A pluggable "lens" so the product type can change later.

### Non-goals (version 1)
- Retry and backoff logic (the user's own Reddit MCP handles reliability).
- Validators other than WTP (competitor teardown, independence gate, trend check come later as plugins).
- Queue or distributed workers.
- A hosted service or multi-user features.
- Posting anywhere on Reddit or any source. Read-only.

## 2. Decisions

| Decision | Choice |
|---|---|
| Runtime | Standalone app calling Claude through headless Claude Code |
| Language | Python |
| Source access | MCP client for every source |
| Domain scope | Pluggable lens; Chrome extension lens first |
| First validator | Willingness-to-pay mining |
| Architecture | Staged pipeline around an evidence database, with one bounded agent loop in the collect stage |

Rejected: a single orchestrator agent driving the whole run (hard to reproduce and test, costly), and an event-driven queue (too heavy for a single-user tool; stage boundaries leave room to adopt one later).

## 3. Architecture

Stages: 1 Collect, 2 Extract, 3 Cluster, 4 Validate, 5 Review, 6 Score, 7 Render. Each stage reads from and writes to the SQLite evidence database only. Nothing is passed between stages in memory, so any stage can be re-run, resumed or inspected alone.

```
Sources (MCP servers) -> Source interface -> Cache -> 1 Collect (agent loop)
   -> SQLite evidence DB <-> 2 Extract -> 3 Cluster -> 4 Validate -> 5 Review -> 6 Score
   -> 7 Render (report, dashboard, briefs, spec)
Lens config (rubric, filters, prompts) plugs into stages 2 to 6.
```

Determinism boundary: LLM calls occur only in collect, extract, cluster, validate (WTP) and review. Score maths, caps and rendering are plain code over stored data, so re-ranking costs nothing.

Plugin points: sources, validators, renderers, lenses. Each is registered by name.

## 4. Data model (SQLite)

| Table | Purpose | Key columns |
|---|---|---|
| `runs` | one pipeline execution | id, lens, started_at, config_hash |
| `items` | a source document (thread, post, issue, review) | id, source, external_id, url, title, author_hash, created_at, engagement, body, fetched_at |
| `comments` | children of an item | id, item_id, parent_id, body, score |
| `claims` | an atomic statement extracted by the LLM | id, item_id, comment_id, quote, kind, role, extractor_version |
| `ideas` | a clustered opportunity | id, run_id, title, problem, lens_data (JSON), manual_override |
| `idea_claims` | idea to claim links | idea_id, claim_id, stance (supports or contradicts) |
| `validations` | validator results | idea_id, validator, result (JSON), model, created_at |
| `reviews` | review panel output | idea_id, agent, argument, cited_claim_ids, verdict |
| `scores` | per-criterion scores | idea_id, criterion, value, rationale, scorer_version, run_seed |
| `llm_calls` | audit and cost log | stage, model, prompt_hash, tokens, cost |
| `cache` | cached source responses | key, source, request_json, response_json, fetched_at, ttl |

`claims.kind` is one of: explicit_demand, implicit_demand, wtp_direct, wtp_spend, wtp_market, wtp_cost, competitor_mention, counter_evidence. Claims also carry an optional `buyer_type` (individual, professional, business). `ideas` gains `payment_status` (proven, likely, unproven) and `buyer_type`, both computed in code from claims.

Schema changes are numbered SQL migration files applied at startup.

### Enforced invariants
1. **Quote check.** A claim is stored only if its `quote` occurs verbatim in the stored title or body of the item, or in the comment, it cites. A quote may not span title and body. Failing claims are dropped and logged.
2. **Citation check.** Review agents and score rationales may cite only claim IDs that exist and belong to that idea. A bad citation triggers one redo, then the output is rejected.
3. **Independence is computed, never typed.** The count of independent discussions is a query over distinct threads, distinct author hashes and distinct sources. Vendors, bots and competitor prices (`wtp_market`) never count.
4. **Privacy.** Authors are stored as salted hashes. Renderers show role labels or hashes, never raw usernames.

## 5. Cache

Located below the `Source` interface. Key is a hash of source, tool name and parameters.

- Hit and not expired: return the stored response with no MCP call.
- Miss or expired: call the MCP, store the response, return it.
- TTLs by request type: searches about 1 day; closed threads and their comments long-lived (weeks).
- `--refresh` bypasses the cache.
- No retry logic. A failed call raises, is recorded on the work item, and is picked up by `resume`.
- The cache doubles as a raw archive that the quote check can verify against.

## 6. Pipeline stages

### 6.1 Collect
A bounded agent (hard caps on MCP calls and tokens per run) takes the lens's seed communities and query styles ("is there any tool to...", "alternative to...", "wish there was..."), proposes queries, runs them through the `Source` layer and picks threads to read. It sees the yield of new items per query and stops when queries stop paying off. Items and comments go to the DB. All comments are wanted: a discussion is read with one normal call, and only if Reddit marks replies as hidden is the expanded read (about $0.02 per call) repeated until none are left. If that fails, what was read is kept, the discussion is marked, and the next run or Continue tries again, three times at most. A mark with no comments counted behind it is not retried, so one discussion cannot keep a run open. Comments missing without such a mark were removed or filtered and cannot be read. The interface and report show "read X of Y comments". Self-promotion and bot posts and comments are flagged at ingest by lens ignore rules and kept only as competitor evidence; the extractor's speaker role catches vendors the rules miss. Before extraction a model also judges, in batches, whether each post's author makes or sells a product; everything in such a discussion then counts only as competitor evidence. After extraction a second model pass checks every payment quote without seeing its first label, and corrects or removes it. Both checks are remembered per post and quote. The model only proposes: code runs the searches, checks every choice and enforces the limits.

### 6.2 Extract
Per item, an LLM call returns schema-validated claims (kind, speaker role, verbatim quote). A long discussion is split into parts of about 24,000 characters, in thread order, so every comment except those by bots is read and none are cut; each part may yield up to 40 claims. The quote check drops unsupported claims. Calls are batched and cached by (hash of each part, extractor version).

### 6.3 Cluster
The LLM assigns claims to ideas in batches (no embeddings are available). Demand claims go first and may create ideas; competitor, market-price and counter-evidence claims may only join one. An assigned claim is never re-clustered, so results and manual merges stay stable. Ideas are merged in the interface: the kept idea takes over the other's quotes and payment searches, and the latest merge can be undone. The merged idea can then be reviewed on its own, outside a run. Splitting an idea that was never merged is not built yet.

### 6.4 Validate
Plugin interface, registered by name: `gather(research, idea)` does targeted research and stores the discussions it reads; the pipeline then runs the normal extract and cluster stages on them, so new evidence passes the same quote check; `assess(db, idea)` records the result in plain code. The best-ranked ideas with at least 2 independent discussions are validated, up to a per-run maximum, and not again for 30 days.

Version 1 validator, **WTP mining**: gathers existing wtp claims and runs targeted searches for price and spend signals tied to the idea's competitors (price complaints, "I pay $X", switching because of cost, quote requests). Each signal is placed on an evidence ladder, strongest first:

1. **Direct**: "I'd pay", or a stated price.
2. **Spend proof**: someone already pays for a workaround (subscription, freelancer, paid tool).
3. **Market proof**: paid competitors with real users and published pricing (competitor pricing pages, Chrome Web Store listings; read through the `Source` interface like any other source). *Not built yet: it needs a source for those pages. For now market proof comes only from prices people quote in discussions.*
4. **Cost of the problem**: hours lost or revenue at stake.
5. **Frustration only**: counts for nothing.

**Payment status is a badge, not a gate.** Each idea gets one of: `proven` (tier 1 or 2, from at least two different known people), `likely` (any other payment evidence, including tier 1 or 2 from one person), `unproven` (nothing found). Tier 1 or 2 evidence that is only `likely` scores no higher than tier 3. `unproven` means "not checked or not found", never "people won't pay". Public forums rarely state prices, so most ideas will start `unproven`.

**Buyer type** (individual, professional, business) is extracted as a claim attribute and stored on the idea. It is a label for filtering and sorting only and never changes a score. Consumer ideas are first-class.

For every `unproven` idea with strong demand, the brief suggests the cheapest test to get real payment evidence (interview kit, or a landing page with a fake "buy" button).

**Researching one idea.** From an idea's details the user can ask for more evidence about it (`stages/focus.py`). A model proposes searches for other people with the same problem, code runs them and lists unread discussions up to 3 years old, the model chooses which to read, and the normal extract, cluster and review stages follow. The choice is saved before reading, so Continue reads the same discussions. Discussions that speak against the idea are looked for too.

### 6.5 Review panel
| Agent | Job |
|---|---|
| Advocate | Builds the strongest honest case from the evidence |
| Skeptic | Attacks it: overlapping evidence, vendor posts, missing payment proof, crowded market, things an extension cannot do |
| Scorer | Scores each rubric criterion with a one-line rationale after reading both arguments |

Rules: all arguments cite claim IDs (invariant 2). Scorer is blind to the idea's current rank and runs 3 times, with the order of the two arguments alternating; the median is used. If the spread on a criterion exceeds a configured threshold the idea is marked unsettled. Models per role are set in config. The panel runs only on ideas passing a cheap demand pre-filter: at least 2 independent discussions, or proven payment. They are chosen on evidence alone, best first, up to a limit per run. An answer with a bad or missing citation is redone once, then rejected. A review is repeated only when the idea's evidence or a prompt changes. Reviewed ideas rank before unreviewed ones, whose provisional scores cannot be compared.

### 6.6 Score
Plain code. The lens supplies weights (default: severity 20, repeated demand 20, WTP 20, extension suitability 15, market 10, competition 10, MVP feasibility 5). Re-weighting re-ranks without LLM calls.

Rules:
- **No WTP penalty.** If payment status is `unproven`, the WTP criterion is left out and the remaining weights are rescaled to sum to 100. A missing signal is neutral, never zero. WTP can only raise a score, by the ladder tier reached: the score is computed with and without it and the higher one is kept.
- **No WTP filter.** No cap, label or filter depends on WTP. Payment status shows as a badge and a filter option in outputs.
- **Demand evidence floor stays.** Fewer than 3 independent discussions forces the label Weak, because that is about demand, not payment.
- Buyer type never enters the score.
- **Computed and judged criteria.** Repeated demand and WTP are computed from evidence. The other criteria come from the review panel; until they are judged they are left out in the same way and the score is marked provisional.

### 6.7 Error handling and budgets
A failed LLM call or schema mismatch marks the work item `failed` with a reason and the run continues. `resume` re-runs only failed and missing work. The work in a run is set by two limits, discussions to read and ideas to check; search rounds follow from the first, and the interface shows the Reddit calls to expect. There is no separate call limit, because one could stop a run half way. Optional token and MCP-call caps remain in the config file, off by default; reaching one stops a run cleanly with a partial, usable database.

## 7. Interface and outputs

**Interface.** A local web page replaces all commands. Double-click `Demand Radar.bat` (or run `python -m demandradar`); it opens in the browser. It starts, stops and continues research with live progress, sets the limits and the Reddit key (kept in memory only), and shows the results: sortable and filterable ranking, weight sliders that re-rank live, per-idea evidence with links, and a report download. Built on the Python standard library: `service.py` runs one background job and answers questions, `server.py` serves it on 127.0.0.1 only and refuses requests from other websites, `web/` holds the page. This covers most of item 2 below; the advocate and skeptic arguments join it with the review panel.

All renderers read only from the database.

1. **Full report** (Markdown, and PDF made from the same text by headless Edge or Chrome; a dark PDF theme is not built): table of contents, executive summary, ranked ideas, final analysis, evidence index. LLM prose is limited to summaries and must cite claim IDs.
2. **Interactive HTML dashboard**: one self-contained file with embedded JSON. Sortable ranking, filters (source, validation strength, score), weight sliders that re-rank live, per-idea evidence drawer with original links and the advocate and skeptic arguments side by side.
3. **One-page brief per idea**: problem, who, evidence counts including independence, WTP findings, competitors, first version, biggest risk, and the cheapest test of whether people will pay. Written on request from an idea's details (`stages/brief.py`, 1 Claude call, 2 if the first answer breaks a rule). Statements about the evidence cite quotes, a tool is listed only if a cited quote names it, and all counts come from the database. It is marked out of date when the evidence or the review changes. PDF export prints it on one page.
4. **MVP spec** (`spec <idea-id>`): Manifest V3 permission plan, architecture sketch, features, monetization and an interview kit. Marked as draft because it goes beyond the evidence.
5. **Run diff** (later): changes between two runs.

Renderers print role or hashed author labels only, and flag vendor-authored and title-only evidence.

## 8. Project layout

```
demand-radar/
  pyproject.toml
  lenses/chrome_extension/   rubric.toml, ignore_rules.toml, seeds.toml, prompts/
  src/demandradar/
    core/        db.py, migrations/, models.py, config.py, budget.py
    sources/     base.py, mcp_client.py, cache.py, reddit.py
    stages/      collect.py, extract.py, cluster.py, validate.py, review.py, score.py
    validators/  wtp.py
    llm/         client.py, schemas.py, prompt loader
    render/      report.py, dashboard.py, brief.py, spec.py (not built), pdf.py
    pipeline.py, service.py, server.py, web/, __main__.py (opens the interface)
  tests/
  docs/superpowers/specs/
```

## 9. Testing

- Unit tests: quote check, citation check, score maths, caps, independence queries, cache hit, miss and expiry.
- Fakes: a recorded `FakeSource` and a `FakeLLM` returning fixed JSON, so the full pipeline runs offline in seconds.
- Golden test: replay saved discussions from a real run through extract to score; the ranking must be stable and every quote must verify. (The original report holds summaries and links, not full threads, so it cannot be replayed.)
- Contract tests: every `Source` and validator plugin passes the same interface test.
- Live smoke test against the user's Reddit MCP: optional, never run by default.

## 10. Build order

Each step is usable on its own.
1. Core: DB, migrations, models, config, budget.
2. Source layer: MCP client, cache, Reddit source.
3. Extract with quote check, then cluster.
4. Collect, ignore rules, scoring and the plain report renderer (first end-to-end run).
5. WTP validator, then the local interface.
6. Review panel.
7. Dashboard, briefs, PDF themes.
8. MVP spec generator, then monitors and run diffs.

## 11. Risks

- Extraction quality depends on prompts. Mitigation: golden test and a small hand-labelled set.
- Clustering may merge or split ideas wrongly. Mitigation: manual merge and split in the dashboard, stored as overrides.
- LLM cost on large runs. Mitigation: limits on discussions and ideas, pre-filter, input-hash caching.
- WTP evidence may stay sparse on public forums. Mitigation: ladder with market proof from outside Reddit, `unproven` is neutral and never filters or penalizes, and the brief suggests a cheap test.

## 12. Open items for the implementation plan

- Exact TTL values.
