# Part 2 — Agent Prototype

A runnable prototype of the AI Deal Room agent. It takes a brand-new deal with
nothing but a company name, then runs an **LLM-driven tool-use loop** — the agent
decides which document to classify, which to extract, whether to research the
company on the web, and when it's done — and routes everything through a
confidence + provenance + conflict-aware trust layer.

The agent is **sandboxed to propose-only**: it can propose *candidate* facts but
has no tool that writes a canonical value. After it finishes gathering, a
**deterministic** resolution policy reconciles the candidates (conflicts,
confidence, human review). Agency where it adds value; predictable policy where
trust matters — so a model mistake is a bad suggestion, never a corrupted record.

## Run it

> ### ▶ Run the LIVE path — it's the point of Part 2
> The agent is only genuinely *agentic* when the **LLM makes the decisions**. The
> offline run proves the full pipeline, but it uses a deterministic stand-in for the
> model's choices — so to see the intelligent, adaptive behavior the assignment is
> actually about, **run it live.** It takes one extra step and a free key.

**Live (recommended).** Needs a Gemini API key — a free one from **Google AI Studio
(aistudio.google.com → "Get API key")** works:

```bash
cd prototype
pip install -r requirements.txt
GEMINI_API_KEY=your-key-here python3 -m deal_room.cli
```

Now the **LLM itself decides each action** in the loop, and the reasoning printed at
each step (Section 1 of the output) is model-written. The live model is
`gemini-3.1-flash-lite` via the `google-genai` SDK with structured JSON output;
swap it by changing the single `GEMINI_MODEL` constant at the top of
`deal_room/llm.py`.

**Offline fallback (no key, zero setup).** Python 3.9+, standard library only — no
install, no API key, no network. Same code and same trust layer, but a deterministic
policy stands in for the model's decisions, so use this only if you can't get a key:

```bash
cd prototype
python3 -m deal_room.cli      # or: python3 run_demo.py
```

**Everything except who-makes-the-decisions is identical in both modes** (scoring,
conflict detection, review routing, computed-metric lineage are real code, not a
script). If a live call fails (bad key, network, an unsupported schema keyword),
that step degrades to mock and says so — the demo never hard-crashes, so live is a
safe thing to try.

> **Live path status:** implemented against the Gemini API and exercised end-to-end
> on `gemini-3.1-flash-lite` — it classifies, extracts, enriches, and reconciles on
> real model output, which is noisier than the mock and so tends to surface a few
> *more* conflicts for human review (by design).

## Triggering the agent — and watching it decide

Running either command above **is** running the agent: `cli.py` calls
`DealRoomAgent.run()` in `deal_room/agent.py`, which executes the tool-use loop.
Every decision is printed as **Section 1 — "Agent decision log"** of the output,
one line per step:

```
step N: "<the agent's own reasoning>"  ->  <tool>(<args>)
```

The two modes differ only in *who makes the decisions*:

- **Live run** (`GEMINI_API_KEY=... python3 -m deal_room.cli`) — **the LLM itself
  decides each action**, and the reasoning printed at each step is model-written.
  This is the genuinely agentic path, and the one to evaluate Part 2 on.
- **Offline run** (no key) — a deterministic policy stands in for the model's action
  choices so the loop still runs anywhere; the loop, tools, and trust layer are all
  real, but the *decisions* aren't the model's. A fallback, not the main event.

## What the demo shows (and where to look in the output)

The sample deal (`sample_data/`) is deliberately messy — a pitch deck, a term
sheet, and audited financials that **disagree**, plus hedged web data:

| Output section | Trust mechanism demonstrated |
|---|---|
| **1. Agent decision log** | The agent runs an LLM **tool-use loop** — each step it decides the next action (classify which document, extract which, whether to research the web, when to finish) and adapts: it classifies before extracting, and *chooses* to enrich because the profile is thin. In live mode the model writes the reasoning shown at each step. |
| **2. Canonical facts** | Auto-accepted only when confident **and** un-conflicted. `Revenue 2023` auto-accepts because the deck and the audited financials **agree** (corroboration raises confidence). |
| **3. Conflicts** | The deck says \$50M / \$5.0M revenue; the term sheet says \$45M; the financials say \$4.7M. These are **surfaced as conflicts with a suggested winner — not silently resolved.** |
| **4. Review queue** | Low-confidence web `Sector` and the model-flagged, hedged `Team size` are routed to a human. Two distinct routing reasons: `low_confidence` vs the model's own `needs_review` judgment. |
| **5/6/7. Human review → computed metrics** | A human clears the queue; the EV/revenue multiple and YoY growth then compute **with full lineage back to the term sheet and audited financials.** The trust loop closes. |

This is the brief's "manage ambiguity, make judgment calls on data quality,
confidence levels, and when human review is needed" — made concrete.

## How it maps to the brief's three example capabilities

All three are tools the agent chooses to call inside its loop (`agent._execute`):

- **Gather & structure company info from various sources** → the `web_research`
  tool (`llm.enrich_company`): web research → proposed candidate facts.
- **Process & extract data from deal documents** → the `classify_document` +
  `extract_document` tools (`llm.classify_document` / `llm.extract_metrics`):
  classify → strategy → structured extraction → proposed candidates.
- **Classify & organize information** → `llm.classify_document` picks the
  extraction strategy; the deterministic resolution layer organizes the proposed
  facts into canonical / conflict / review buckets.

## Code layout

| File | Responsibility |
|---|---|
| `deal_room/models.py` | The "shape of a fact" (dataclasses), reused as the LLM's output schema. |
| `deal_room/store.py` | SQLite store — a file-backed slice of the Part 1 schema (append-only observations, conflicts, review queue, derivations). |
| `deal_room/llm.py` | Hybrid Gemini/mock client for classify / extract / enrich. |
| `deal_room/confidence.py` | Confidence = source authority × model confidence (+ corroboration). |
| `deal_room/resolution.py` | The trust core: scoring, reconciliation, conflict detection, computed-metric lineage. |
| `deal_room/agent.py` | The agent loop — decides, picks tools, adapts, proposes (never commits). |
| `deal_room/cli.py` | The demo: run agent → show trust state → simulate review → show result. |
| `sample_data/` | Three conflicting documents + a web-research corpus. |

## What is deliberately simplified (prototype vs. the Part 1 design)

This is a prototype, so it makes honest cuts — all called out here rather than
hidden:

- **SQLite + in-memory, not Postgres/Temporal.** The schema mirrors the design but
  drops bitemporal `recorded_at` querying, pgvector/RAG, and durable orchestration.
- **Text sample files, not real PDFs.** Production uses the model's native
  document/PDF input (Gemini accepts document parts directly); here the documents
  are `.txt` so the demo needs no parsing stack. The extraction interface is
  identical.
- **The "web" is a local corpus** (`sample_data/web_corpus.json`) standing in for
  live `web_search`/`web_fetch` tool calls.
- **Confidence calibration is heuristic.** The blend (authority × model confidence
  + corroboration) is intentionally simple and inspectable; in production the
  human accept/reject decisions shown in step 6 are the labels you'd calibrate on.
- **The human reviewer is simulated** in `cli.py` to show the full loop end-to-end;
  in the real product this is the review-queue UI from the system design.
- **Conflict detection keys on `(company_id, metric_key, period)`** — it does not
  include `deal_id`. So a deal-scoped metric like `valuation` could *false-conflict*
  across two different deals for the same company. Known limitation; the one-line
  fix is to scope deal-level metrics by `deal_id` in the reconcile key.
