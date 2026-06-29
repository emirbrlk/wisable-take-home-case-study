# Part 1.1 — Solution Design

## Goal restated

Centralize fragmented deal information, enrich company data, and process deal
documents — using AI to reduce manual work **while keeping data quality and team
trust intact.** The architecture below is organized so that the trust mechanisms
(confidence, provenance, conflict handling, human review) are first-class
components, not bolted on.

## Design principles

1. **The AI proposes; a human disposes.** AI-derived facts never write directly
   to the canonical record. They land as *candidates* with confidence + provenance
   and are promoted to canonical either automatically (high confidence, no
   conflict) or by a human reviewer. This single rule is what makes the rest
   trustworthy.
2. **Every fact is sourced and timestamped.** No number exists in the system
   without an answer to "where did this come from, how sure are we, and as of
   when?" (See the data model.)
3. **Surface disagreement, don't hide it.** When two sources disagree, the system
   raises a conflict rather than silently picking a winner.
4. **Durable, observable workflows.** Document processing and enrichment are
   multi-step, can fail partway, and can pause for human input — so they run on a
   durable orchestrator with retries and full audit, not fire-and-forget jobs.
5. **Boring where it can be, smart where it must be.** A conventional
   web-app + Postgres core, with AI concentrated in a well-bounded agent service.
   This keeps the system maintainable by a small team.

## Architecture diagram

```mermaid
flowchart TB
    subgraph Client["User layer"]
        UI["Web app (Next.js/React)<br/>• Deal list & detail<br/>• Document viewer<br/>• Review queue (AI suggestions)<br/>• Confidence + source badges"]
    end

    subgraph Backend["Backend services (Python / FastAPI)"]
        API["API service<br/>REST + auth + RBAC"]
        ENRICH["Enrichment & extraction<br/>workflow trigger"]
        RESOLVE["Resolution service<br/>conflict detection +<br/>canonical-value policy"]
        REVIEW["Review queue service<br/>human-in-the-loop"]
    end

    subgraph Orchestration["Durable workflow orchestration (Temporal)"]
        WF["Multi-step workflows<br/>• doc → parse → extract → reconcile<br/>• enrich company<br/>retries · timeouts · HITL pauses"]
    end

    subgraph Agent["Agent service (LLM tool-use loop, propose-only)"]
        AGENT["Deal-room agent<br/>LLM decides each action;<br/>adapts to findings;<br/>can only PROPOSE, never commit"]
        TOOLS["Tools the agent calls:<br/>• classify_document<br/>• extract_document (proposes)<br/>• web_research (proposes)<br/>• flag_for_review<br/>• finish"]
    end

    subgraph Data["Storage"]
        PG[("PostgreSQL<br/>deals · companies · stages<br/>metric observations (temporal)<br/>extractions · conflicts · review<br/>+ pgvector embeddings")]
        OBJ[("Object store (S3)<br/>raw documents")]
        EVENTS[("Event / audit log<br/>who-wrote-what-when")]
    end

    subgraph External["External"]
        LLM["Google Gemini API<br/>gemini-3.1-flash-lite"]
        WEB["Web / data sources<br/>(company sites, news, registries)"]
    end

    UI <-->|HTTPS / JSON| API
    API --> PG
    API --> OBJ
    API -->|upload → enqueue| ENRICH
    ENRICH --> WF
    WF --> AGENT
    AGENT -->|structured output| LLM
    TOOLS --> WEB
    TOOLS -->|read context| PG
    TOOLS -->|fetch doc| OBJ
    AGENT -->|candidate facts<br/>+ confidence + provenance| RESOLVE
    RESOLVE --> PG
    RESOLVE -->|conflict / low conf| REVIEW
    REVIEW --> UI
    REVIEW -->|accept / edit / reject| RESOLVE
    API --> EVENTS
    RESOLVE --> EVENTS
    AGENT -.->|cited sources| EVENTS
```

## Components & technology choices

### User interface — Next.js / React
A web app is the right surface for a deal team (shared, browser-based, no install).
The two trust-bearing screens:
- **Deal detail** shows each metric with a **source badge** (📄 term sheet, 🌐 web,
  ✍️ manual, ∑ computed), a **confidence indicator**, and a click-through to the
  exact source (document page / URL).
- **Review queue** is where AI suggestions, low-confidence values, and conflicts
  wait for a human — accept, edit, or reject in one place. This screen is the
  product manifestation of "the AI proposes; a human disposes."

### API service — Python + FastAPI
Python because the entire agent/LLM ecosystem (the Gemini SDK, document parsing,
embeddings) is Python-native — keeping the API and the AI in one language avoids a
service boundary and a second runtime. FastAPI gives typed request/response models
(Pydantic) that we reuse as the structured-output schemas for the LLM, so the
"shape of a fact" is defined once.

### Data storage
- **PostgreSQL** as the system of record. One relational store handles deals,
  stages, the temporal metric history, extractions, conflicts, and the review
  queue with real integrity constraints. JSONB absorbs the genuinely
  variable-shape metadata (different companies expose different metrics) without
  schema churn. **pgvector** lives in the same database for document-chunk
  embeddings — one datastore to operate is the right call for a lightweight tool;
  a dedicated vector DB is an easy later swap if scale demands it.
- **Object store (S3)** for raw documents — cheap, durable, and keeps large blobs
  out of the database. Postgres holds only metadata + a storage URI + a content
  hash (the hash dedupes re-uploads and ties every extraction back to exact bytes).
- **Event / audit log** records every state change (who created the deal, which
  reviewer accepted which value, which sources the agent cited). Trust requires
  an answer to "why does the system believe this?" — the audit log is that answer.

### Workflow orchestration — Temporal (durable execution)
Document processing is inherently multi-step (fetch → parse → chunk → extract →
reconcile → route), each step can fail and need a retry, an extraction can take a
while, and a workflow may **pause for hours waiting on a human** to clear a review
item before continuing. That is exactly the shape durable orchestrators are built
for. Temporal gives retries, timeouts, and human-in-the-loop "signals" with full
execution history — which doubles as audit. *Lean alternative:* for a first cut, a
task queue (Celery/RQ) or Prefect covers the happy path; I'd reach for Temporal
once the human-pause and long-running-retry requirements bite, which for this
product they will.

### Agent service — LLM tool-use loop (sandboxed to propose-only)
The intelligent core. The agent runs a genuine tool-use loop: each step the LLM is
shown the current state (which documents exist and their status, what is still
unknown about the company, what it has already done) and **decides the next action
itself** — classify a document, extract a classified one, research the company on
the web, flag something for a human, or finish. It adapts to results: it classifies
before it extracts, and enriches only when the profile is thin. Its tools:
- `classify_document` — identify a document's type.
- `extract_document` — pull structured data from a classified document (proposes).
- `web_research` — gather company info from the web (proposes).
- `flag_for_review` — escalate when human review is warranted.
- `finish` — stop once gathering is complete.

Crucially, the agent is **sandboxed to propose-only**: `extract_document` and
`web_research` write *candidate* facts (with confidence + provenance), and there is
**no tool that sets a canonical value.** So an autonomous LLM drives the research,
but a model mistake is a bad *suggestion*, never a corrupted record.

The split that makes this safe: **agency for the open-ended research; deterministic
policy for the trust-critical resolution.** Once the agent finishes gathering, a
deterministic resolution step (*not* an agent decision) reconciles the candidates —
detecting conflicts, scoring confidence, routing to human review. You want an agent
deciding *which document to read next*; you do not want a model deciding *which
conflicting valuation wins.* Cheap, high-volume steps (e.g. classification) could
route to a smaller/cheaper model tier to control cost.

### LLM provider — Google Gemini
- **Structured outputs** (a JSON-schema-constrained response) make extraction
  results conform to the data model by construction — the same schema the API and
  DB use.
- **Native document input** (PDF/image parts) means the model reads decks and
  term sheets directly, including layout/tables, rather than relying on lossy
  pre-OCR.
- **Controllable reasoning depth** lets us spend more on a messy diligence memo and
  less on a clean cap table.

## Key data flows

**1. New deal (manual, fast path).** Associate enters company name + website +
contact → API writes `Deal` + `Company` → optionally kicks off enrichment.

**2. Document upload → extraction.**
Upload → API stores raw bytes in S3 + a `Document` row (with content hash) →
enqueues an extraction workflow. The workflow asks the agent to classify the
document, extract structured facts (revenue, valuation, etc.) as **candidate
observations** with confidence + a precise source pointer (doc + page), then hands
them to the **resolution service**.

**3. Resolution → canonical or review.**
The resolution service checks each candidate against what's already known for the
same company/metric/period:
- **No conflict + high confidence** → auto-promote to canonical (still fully
  sourced and reversible).
- **Conflict** (a different source already states a different value) → create a
  `Conflict`, keep both, and route to the review queue. Nothing is silently
  overwritten.
- **Low confidence / high-stakes field** → route to review regardless.

**4. Company enrichment.**
On a new deal or on demand, the agent researches the company on the web, returns
structured candidate facts with citations, and they flow through the **same**
resolution → canonical/review path. Enrichment and extraction share one trust
pipeline, not two.

**5. Human review (the trust loop closes).**
A reviewer sees the suggestion, its confidence, and its source side-by-side with
the current value, and accepts / edits / rejects. The decision commits to the
canonical store, resolves any conflict, and is recorded in the audit log — and is
exactly the labeled signal you'd later use to calibrate the agent's confidence.

## How each trust requirement is met (map to the brief)

| Brief asks for… | Where it lives |
|---|---|
| Reduce manual entry/research | Agent service: extraction + enrichment tools |
| Agent decides actions / tools / adapts | LLM tool-use loop — the model chooses each action and adapts; sandboxed to propose-only |
| Confidence levels | `confidence` on every candidate; thresholds in resolution service |
| Data quality / accuracy | Structured outputs + provenance + conflict detection |
| When human review is needed | Review queue service + `flag_for_review` tool + low-confidence/conflict routing |
| Build user trust | Source badges + click-to-source + audit log in the UI |
| Handle data conflicts | Resolution service + `Conflict` entity + review |

## Maintainability notes

- **One language (Python) across API + agent**, one primary datastore (Postgres
  with pgvector) — a small team can hold the whole system in their head.
- **Schemas defined once** (Pydantic) and reused as API contracts, DB shapes, and
  LLM structured-output formats — no drift between "what the AI returns" and "what
  the system stores."
- **The agent is sandboxed by its tool surface** — it can read and propose but not
  mutate canonical state, so a model mistake is a bad *suggestion*, never a
  corrupted record. This is the property that makes the AI safe to iterate on.
