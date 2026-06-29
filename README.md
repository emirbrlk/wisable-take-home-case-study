# AI Deal Room — Take-Home Submission

Foundation design + working agent prototype for a lightweight "AI Deal Room": an
internal tool that centralizes deal information, enriches company data, and
processes deal documents for an investment team — using AI to cut manual entry
and research **without ever silently overwriting the team's data.**

## The one idea this submission is built around

Investment teams don't adopt AI tools because the AI is clever. They adopt them
when they can **trust** the numbers enough to put them in front of an IC. So the
spine of this design is a **trust/confidence model**: every AI-derived value
carries a *confidence score* and *provenance* (where it came from), conflicting
sources are *detected and surfaced* rather than silently reconciled, and anything
the AI isn't sure about is *routed to a human* instead of committed. The agent's
job is to do the legwork and show its work — a human stays the source of truth.

## Repository structure

| Path | What it is | Brief part |
|---|---|---|
| `docs/01-system-design.md` | Architecture: components, data flows, tech choices | Part 1.1 |
| `docs/02-data-model.md` | Schema: entities, temporal metrics, extraction, conflicts | Part 1.2 |
| `prototype/` | Runnable Python CLI agent (enrichment + extraction + classification) | Part 2 |
| `docs/genai-usage.md` | Which GenAI tools were used and how (required by the brief) | — |

## Run the prototype

**Run it live — that's where Part 2 actually happens.** The agent is only genuinely
agentic when the LLM makes the decisions, so please run the live path; it needs only
a free Gemini API key (Google AI Studio → "Get API key"):

```bash
cd prototype
pip install -r requirements.txt
GEMINI_API_KEY=your-key-here python3 -m deal_room.cli
```

This command **is** the Part 2 agent: it invokes `DealRoomAgent.run()`, whose
tool-use loop — with the **LLM deciding each action** — is printed as Section 1
("Agent decision log") of the output. (Verified end-to-end on `gemini-3.1-flash-lite`.)

No key handy? It also runs **fully offline** (Python 3.9+, standard library only,
zero setup) — `python3 -m deal_room.cli` with no key — but offline uses a
deterministic stand-in for the model's decisions, so it shows the pipeline without
the live agentic behavior. See `prototype/README.md` → *"Triggering the agent"* for
exactly where to look.

## Assumptions

These are explicit per the brief's instruction to note high-level assumptions:

- **Team size & scale.** A single investment team (≈5–20 users), hundreds to low
  thousands of active deals, tens of documents per deal. This is a "lightweight
  internal tool," not a multi-tenant SaaS — so the design favors clarity and
  maintainability over horizontal-scale machinery.
- **Document types.** Pitch decks, financial statements/models, term sheets, and
  diligence memos — mostly PDF/XLSX/DOCX, some scanned.
- **Data sensitivity.** Deal data is confidential and access-controlled, but this
  is an internal trusted-user tool, so the threat model is "honest users + an
  AI that can be wrong," not adversarial multi-tenant isolation.
- **The team already has a workflow.** They track stage, valuation, and key
  metrics today (in spreadsheets/email). The tool centralizes that, so the data
  model must mirror how they already think (deals → stages → metrics over time),
  not impose a new mental model.

## GenAI usage disclosure

Per the brief, two separate uses of AI (kept distinct):

- **Authoring tool:** this submission was produced with **Claude (Anthropic), via
  Claude Code (CLI)** acting as a pair-engineer; all architecture, data-model, and
  trust-mechanism decisions were directed and reviewed by me.
- **Runtime LLM in the prototype:** the prototype itself calls the **Google Gemini
  API** (`gemini-3.1-flash-lite`) for the agent's extraction/enrichment/classification
  reasoning (or deterministic mock responses offline) — see `prototype/`.

The main prompts and the precise division of labor are recorded in
`docs/genai-usage.md`.
