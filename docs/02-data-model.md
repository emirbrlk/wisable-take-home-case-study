# Part 1.2 — Data Modeling

The brief calls out four hard requirements. This schema is organized around them:

1. **Deals progress through stages**, each needing distinct tracking.
2. **Company metadata changes over time** (e.g. quarterly revenue).
3. **Documents contain extractable structured data** (revenue in a deck,
   valuation in a term sheet).
4. **Some metrics are computed** (growth, multiples), others stated; and
   **sources conflict** on the same metric.

The central design decision that makes all four tractable: **facts are not columns
on a row — they are append-only, time-stamped, sourced observations**, and the
"current value" the team sees is *derived* from those observations by an explicit
resolution policy. This is what lets the same schema carry history, provenance,
computed-vs-stated, and conflicts at once.

## Entity overview

```mermaid
erDiagram
    COMPANY ||--o{ DEAL : "evaluated in"
    COMPANY ||--o{ METRIC_OBSERVATION : "described by"
    DEAL ||--o{ STAGE_HISTORY : "moves through"
    DEAL ||--o{ DOCUMENT : "has"
    DEAL ||--o{ METRIC_OBSERVATION : "context for"
    DOCUMENT ||--o{ EXTRACTION : "produces"
    EXTRACTION ||--o{ METRIC_OBSERVATION : "yields candidates"
    METRIC_DEFINITION ||--o{ METRIC_OBSERVATION : "typed by"
    METRIC_OBSERVATION ||--o{ DERIVATION_INPUT : "computed from"
    METRIC_OBSERVATION ||--o{ CONFLICT_MEMBER : "competes in"
    CONFLICT ||--o{ CONFLICT_MEMBER : "groups"
    REVIEW_ITEM }o--|| METRIC_OBSERVATION : "about"

    COMPANY {
        uuid id PK
        string name
        string domain
        jsonb static_profile
    }
    DEAL {
        uuid id PK
        uuid company_id FK
        string current_stage
        uuid owner_id
        string status
        timestamptz created_at
    }
    STAGE_HISTORY {
        uuid id PK
        uuid deal_id FK
        string stage
        timestamptz entered_at
        timestamptz exited_at
        jsonb stage_data
    }
    DOCUMENT {
        uuid id PK
        uuid deal_id FK
        string doc_type
        string storage_uri
        string content_hash
        string status
        timestamptz uploaded_at
    }
    EXTRACTION {
        uuid id PK
        uuid document_id FK
        string model
        string prompt_version
        jsonb raw_output
        timestamptz created_at
    }
    METRIC_DEFINITION {
        string key PK
        string label
        string unit
        string value_kind
        string default_method
        string compute_formula
    }
    METRIC_OBSERVATION {
        uuid id PK
        uuid company_id FK
        uuid deal_id FK
        string metric_key FK
        daterange period
        numeric value_numeric
        string value_text
        string unit
        string currency
        string source_type
        jsonb source_ref
        string method
        float confidence
        string status
        timestamptz recorded_at
        uuid reviewed_by
    }
    DERIVATION_INPUT {
        uuid derived_observation_id FK
        uuid input_observation_id FK
        string role
    }
    CONFLICT {
        uuid id PK
        uuid company_id FK
        string metric_key
        daterange period
        string status
        uuid winning_observation_id
        string resolution_reason
        uuid resolved_by
    }
    CONFLICT_MEMBER {
        uuid conflict_id FK
        uuid observation_id FK
    }
    REVIEW_ITEM {
        uuid id PK
        uuid observation_id FK
        string reason
        string status
        uuid assignee
        timestamptz created_at
    }
```

## Core entities

### Company vs Deal (separate on purpose)
A **Company** is a durable real-world entity; a **Deal** is one evaluation of that
company at a point in time. Splitting them means a company re-entering the pipeline
later reuses its history (and its enriched metrics), and the same company can be
referenced by more than one deal without duplicating its profile. `static_profile`
JSONB holds genuinely-static descriptive data (sector, HQ, founding year); the
*time-varying* stuff lives in observations, not here.

### Deal stages — `STAGE_HISTORY`
The brief says stages "each require distinct tracking." Two needs:
- **History.** `STAGE_HISTORY` is one row per stage entry/exit, so we can answer
  "how long did this sit in diligence?" and reconstruct the funnel — not just the
  current stage. `DEAL.current_stage` is a denormalized convenience for fast lists.
- **Stage-specific fields.** Different stages track different things (sourcing:
  who referred it; diligence: DD checklist status; term sheet: proposed terms).
  Rather than a wide sparse table, `stage_data` JSONB carries the fields that are
  meaningful *for that stage*, validated against a per-stage schema in the app.
  This keeps stage tracking distinct without a table-per-stage explosion.

## The heart of the model: `METRIC_OBSERVATION`

Every quantitative fact about a company — stated or computed, from a document, the
web, or a human — is **one observation row.** This single table is what carries the
hard requirements.

| Concern | How the observation models it |
|---|---|
| **Evolving data** (quarterly revenue) | `period` (a date range) is the *valid time* the metric describes. Q1, Q2, Q3 revenue are three rows, same `company_id` + `metric_key`, different `period`. The series **is** the history. |
| **Provenance** | `source_type` (`document_extraction` / `enrichment` / `manual` / `computed`) + `source_ref` JSONB (e.g. `{document_id, page, bbox}` or `{url, retrieved_at}` or `{user_id}`). Every value answers "where from?" |
| **Stated vs computed** | `method` (`stated` / `computed`). Stated values come straight from a source; computed values link to their inputs via `DERIVATION_INPUT`. |
| **Confidence** | `confidence` (0–1) on every row, set at creation (see below). Drives auto-promote vs review. |
| **Two clocks** | `period` = *valid time* (what reality the number is about); `recorded_at` = *transaction time* (when **we** learned it). Both matter — see next section. |
| **Lifecycle** | `status` (`candidate` → `accepted` / `rejected` / `superseded`). Observations are **append-only**; we never UPDATE a value, we add a new observation and supersede the old one. That gives a complete audit trail for free. |

### Why two time dimensions (bitemporality)
Two *different* things change over time, and conflating them loses information:
- **Reality changes** → captured by `period` (valid time). Revenue genuinely grows
  quarter to quarter.
- **Our knowledge changes** → captured by `recorded_at` (transaction time). On
  Jan 10 a pitch deck told us Q3 revenue was \$5.0M; on Feb 2 the audited
  financials told us Q3 revenue was actually \$4.7M. Same `period` (Q3), two
  `recorded_at` timestamps, two sources, two values.

Keeping both lets us answer "what is Q3 revenue?" **and** "what did we *believe* Q3
revenue was when we wrote the IC memo?" — the second is essential for trust and
for explaining a decision after the fact.

### The "current value" is derived, not stored
The team should see one number per metric, but we never destroy the alternatives.
A **canonical current-value view** selects the winning observation per
`(company_id, metric_key, period)` using the resolution policy below. Implemented
as a materialized view (or a `is_canonical` pointer maintained by the resolution
service). Reads are simple; the full sourced history is always one join away.

## Computed metrics — `DERIVATION_INPUT`
Growth rates and valuation multiples are observations with `method = 'computed'`,
linked to the observations they were derived from:

```
ev_revenue_multiple (computed) ── DERIVATION_INPUT(role='numerator')  ─→ valuation (stated, term sheet)
                                └─ DERIVATION_INPUT(role='denominator') ─→ revenue_ltm (stated, financials)

revenue_growth_yoy (computed) ─── DERIVATION_INPUT(role='current')     ─→ revenue Q3'25
                                └─ DERIVATION_INPUT(role='prior')       ─→ revenue Q3'24
```

Benefits:
- **Provenance is transitive.** A computed multiple traces all the way back to the
  term sheet and the financials it rests on.
- **Confidence propagates.** A multiple is no more trustworthy than its weakest
  input; the resolution service derives the computed value's confidence from its
  inputs (e.g. `min`, with a penalty for stale inputs).
- **Auto-recompute on change.** When a new revenue figure is accepted, any
  computed metric depending on it is flagged stale and recomputed — with a fresh
  observation, preserving the old one.
- `METRIC_DEFINITION.compute_formula` names the formula/version so recomputation is
  reproducible and auditable.

## Conflict handling — `CONFLICT` + `CONFLICT_MEMBER`
The brief's explicit hard case: multiple sources give different values for the same
metric. The model treats this as a first-class state, not an error.

**Detection.** When a new observation lands for an existing
`(company_id, metric_key, period)` and its value differs from the current canonical
one beyond a per-metric tolerance (exact for valuation, a few % for soft metrics),
the resolution service opens a `CONFLICT` grouping the competing observations.
Both observations are kept.

**Resolution policy** (applied automatically *only* when confidence is high and the
choice is unambiguous; otherwise → human):
1. **Source authority.** A configurable priority: e.g. signed term sheet / audited
   financials > management financials > pitch deck > web/news > inferred.
2. **Recency.** Newer `recorded_at` wins when authority ties.
3. **Confidence.** Extraction confidence breaks remaining ties.
4. **Human override always wins** and is recorded with a `resolution_reason`.

**Surfacing.** Unresolved conflicts appear in the review queue and as a "⚠ sources
disagree" badge on the deal — the team *sees* the disagreement and the candidates
rather than getting a silently-chosen number. This is the difference between a tool
they trust and one they don't.

## Where confidence comes from
`confidence` is not just the model's say-so. At creation the resolution service
combines:
- **Model-reported confidence** from the structured extraction (calibrated, not
  trusted raw).
- **Structural signal** — a value pulled from a labeled table or a term-sheet line
  item scores higher than one inferred from prose.
- **Cross-source agreement** — if a second independent source already states the
  same value, both observations' confidence rises (and any conflict closes).
- **Recency / staleness** — old web data is discounted.

Low confidence → review queue; high confidence + no conflict → auto-promote. The
threshold is a tunable product lever, and human accept/reject decisions are the
labeled data to calibrate it over time.

## Extraction lineage — `EXTRACTION`
Each extraction *run* is recorded (which document, which model, which prompt
version, raw output, timestamp) and the observations it produced point back to it.
So any AI-derived figure traces to: **observation → extraction run → document →
exact bytes (content hash) → page/bbox.** That unbroken chain is the backbone of
"show me why the system believes this."

## Worked example (ties it together)

> A pitch deck (uploaded Jan 10) claims **2024 revenue \$5.0M, valuation \$50M**.
> A term sheet (uploaded Feb 2) states **valuation \$45M**. Audited financials
> (Feb 5) state **2024 revenue \$4.7M**.

The resulting observations and derived facts:

| metric | period | value | source | method | conf | status |
|---|---|---|---|---|---|---|
| revenue | 2024 | \$5.0M | pitch deck p.7 | stated | 0.7 | superseded |
| revenue | 2024 | \$4.7M | audited fin. | stated | 0.95 | **accepted** |
| valuation | (deal) | \$50M | pitch deck p.3 | stated | 0.6 | superseded |
| valuation | (deal) | \$45M | term sheet §2 | stated | 0.97 | **accepted** |
| ev_revenue_multiple | 2024 | **9.6×** | computed | computed | 0.95 | accepted |

- The two revenue figures **conflict** → audited financials win on source
  authority; the deck figure is kept as `superseded`, fully visible in history.
- The multiple is **computed** from the two accepted figures and traces back to
  both; if the team later overrides revenue, it recomputes.
- Every number on the deal screen shows its badge and click-through. Nothing was
  silently overwritten; the disagreement is on the record.

## Schema sketch (PostgreSQL DDL)

```sql
create table company (
    id              uuid primary key default gen_random_uuid(),
    name            text not null,
    domain          text,
    static_profile  jsonb not null default '{}'
);

create table deal (
    id            uuid primary key default gen_random_uuid(),
    company_id    uuid not null references company(id),
    current_stage text not null,
    owner_id      uuid,
    status        text not null default 'active',
    created_at    timestamptz not null default now()
);

create table stage_history (
    id          uuid primary key default gen_random_uuid(),
    deal_id     uuid not null references deal(id),
    stage       text not null,
    entered_at  timestamptz not null default now(),
    exited_at   timestamptz,
    stage_data  jsonb not null default '{}'
);

create table document (
    id            uuid primary key default gen_random_uuid(),
    deal_id       uuid not null references deal(id),
    doc_type      text,                       -- pitch_deck | financials | term_sheet | dd_memo
    storage_uri   text not null,
    content_hash  text not null,              -- dedupe + tie extractions to exact bytes
    status        text not null default 'uploaded',
    uploaded_at   timestamptz not null default now()
);

create table extraction (
    id             uuid primary key default gen_random_uuid(),
    document_id    uuid not null references document(id),
    model          text not null,
    prompt_version text not null,
    raw_output     jsonb,
    created_at     timestamptz not null default now()
);

create table metric_definition (
    key             text primary key,         -- revenue | valuation | ev_revenue_multiple ...
    label           text not null,
    unit            text,                      -- USD | ratio | headcount | percent
    value_kind      text not null,            -- numeric | text | money
    default_method  text not null default 'stated',   -- stated | computed
    compute_formula text                       -- formula id/version for computed metrics
);

create table metric_observation (
    id            uuid primary key default gen_random_uuid(),
    company_id    uuid not null references company(id),
    deal_id       uuid references deal(id),
    metric_key    text not null references metric_definition(key),
    period        daterange,                  -- valid time the metric describes (null = point-in-time/deal-level)
    value_numeric numeric,
    value_text    text,
    unit          text,
    currency      text,
    source_type   text not null,              -- document_extraction | enrichment | manual | computed
    source_ref    jsonb not null,             -- {document_id,page,bbox} | {url,retrieved_at} | {user_id}
    method        text not null,              -- stated | computed
    confidence    float,                      -- 0..1
    status        text not null default 'candidate', -- candidate|accepted|rejected|superseded
    extraction_id uuid references extraction(id),
    recorded_at   timestamptz not null default now(), -- transaction time: when we learned it
    reviewed_by   uuid
);
-- fast "history of one metric" + conflict lookup
create index on metric_observation (company_id, metric_key, period);

create table derivation_input (
    derived_observation_id uuid not null references metric_observation(id),
    input_observation_id   uuid not null references metric_observation(id),
    role                   text not null,     -- numerator | denominator | current | prior ...
    primary key (derived_observation_id, input_observation_id)
);

create table conflict (
    id                     uuid primary key default gen_random_uuid(),
    company_id             uuid not null references company(id),
    metric_key             text not null,
    period                 daterange,
    status                 text not null default 'open',  -- open | resolved
    winning_observation_id uuid references metric_observation(id),
    resolution_reason      text,
    resolved_by            uuid
);

create table conflict_member (
    conflict_id    uuid not null references conflict(id),
    observation_id uuid not null references metric_observation(id),
    primary key (conflict_id, observation_id)
);

create table review_item (
    id             uuid primary key default gen_random_uuid(),
    observation_id uuid references metric_observation(id),
    reason         text not null,             -- low_confidence | conflict | high_value_field
    status         text not null default 'open',
    assignee       uuid,
    created_at     timestamptz not null default now()
);
```

## What the prototype implements from this model
The Part 2 prototype works against a simplified, file-backed version of this schema
(SQLite/JSON, no Temporal) — enough to demonstrate the *behavior* the model
enables: observations carrying confidence + provenance, computed metrics with
lineage, conflict detection across sources, and routing to a review queue. The
production shape above is what it would graduate to.
