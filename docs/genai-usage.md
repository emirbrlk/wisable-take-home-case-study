# GenAI Usage Disclosure

The brief permits GenAI tools and asks which were used, how, and the main prompts.

There are two distinct, separate uses of AI here — keep them apart:

## 1. Authoring tool (how this submission was written)

**Claude (Anthropic), via Claude Code** — the agentic CLI — used as a pair-engineer
throughout, in a single interactive session. The model was Claude Opus 4.8.

## 2. Runtime LLM inside the prototype (a feature of the deliverable)

The **prototype itself** calls the **Google Gemini API** (`gemini-3.1-flash-lite`, via
the `google-genai` SDK) at runtime for its classify / extract / enrich steps when a
`GEMINI_API_KEY` is provided; it runs fully offline with deterministic responses
otherwise. The live path is **implemented against the Gemini API and has been
exercised end-to-end against `gemini-3.1-flash-lite`** (offline/mock mode remains the
zero-setup default for reviewers).

## How it was used

- **Direction and decisions were mine.** I set the framing (a trust/confidence
  throughline and a lean-scope constraint), and every architectural and
  data-model decision was reviewed and approved by me — including an explicit
  design checkpoint between Part 1 and Part 2 before any code was written.
- **Claude Code did the drafting and implementation** under that direction: it read
  the brief, proposed the architecture and schema, wrote the design docs, and
  built and tested the runnable prototype.
- I verified the prototype runs and produces the intended behavior end-to-end.

## Main prompts (paraphrased)

The session was driven by a handful of substantive instructions rather than many
small ones:

1. *"Read the attached case study in full first; it is the source of truth. Where
   my emphasis (a trust/confidence throughline and lean scope) adds to it, follow
   it — but if anything I say contradicts the brief, the brief wins; flag the
   contradiction."*
2. In response to scoping questions: *prototype should run in a **hybrid** way (a
   real LLM API when a key is present, deterministic mock otherwise); sequence the
   work **design-first with a checkpoint** before building.*
3. *"Build Part 2 now."* (after reviewing and approving the Part 1 design)
4. Revision passes: *repoint the runtime LLM from Anthropic to Google Gemini
   (single model, no fallback cascade); make the simulated human override the AI on
   one conflict; tighten honesty across the docs; and — after re-reading the brief's
   "agentic system" requirement — rebuild the agent as a genuine LLM tool-use loop
   (the model decides each action) that is sandboxed to propose-only, with the
   conflict-resolution policy kept deterministic.*

From there Claude Code proposed the trust-centric architecture, the append-only
observation data model, and the conflict/confidence/review mechanics, and
implemented the prototype around them.
