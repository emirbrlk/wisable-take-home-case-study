"""Hybrid LLM client.

The same three cognitive operations — classify a document, extract structured
facts, enrich a company — are served two ways:

  * LIVE  : real Google Gemini API (`gemini-3.1-flash-lite`) with structured JSON
            output, used when GEMINI_API_KEY (or GOOGLE_API_KEY) is set and the
            `google-genai` SDK is installed.
  * MOCK  : deterministic, hand-authored responses over the sample data, so the
            prototype runs for any reviewer with zero setup and zero network.

Both return the same dataclasses (`models.py`), so the rest of the system is
identical regardless of mode. If a live call fails, we fall back to mock for that
call and say so — the demo never hard-crashes on an API hiccup.
"""

from __future__ import annotations

import json
import os
from typing import Optional

from .models import (
    AgentAction,
    Classification,
    EnrichmentResult,
    ExtractedFact,
    ExtractionResult,
)

# Single live model — change this one line to swap models. The mock fallback is
# the reliability guarantee, so there is deliberately no second/backup model and
# no multi-model fallback cascade.
GEMINI_MODEL = "gemini-3.1-flash-lite"
PROMPT_VERSION = "extract-v1"


class LLMClient:
    def __init__(self) -> None:
        self.mode = "mock"
        self._client = None
        self._warned = False
        if os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"):
            try:
                from google import genai

                # Client picks up GEMINI_API_KEY / GOOGLE_API_KEY from the env.
                self._client = genai.Client()
                self.mode = "live"
            except Exception:
                self.mode = "mock"

    # ====================================================================
    # Public cognitive operations
    # ====================================================================
    def classify_document(self, name: str, text: str) -> Classification:
        if self.mode == "live":
            out = self._live_classify(name, text)
            if out is not None:
                return out
        return _mock_classify(name, text)

    def extract_metrics(self, doc_type: str, text: str) -> ExtractionResult:
        if self.mode == "live":
            out = self._live_extract(doc_type, text)
            if out is not None:
                return out
        return _mock_extract(doc_type)

    def enrich_company(self, company_name: str, web_corpus: dict) -> EnrichmentResult:
        if self.mode == "live":
            out = self._live_enrich(company_name, web_corpus)
            if out is not None:
                return out
        return _mock_enrich(web_corpus)

    def decide_next_action(self, state: dict, history: list[str]) -> AgentAction:
        """Choose the agent's next tool call given the current state + history.

        Live: the LLM decides (genuine agency). Mock or on any live failure: a
        deterministic, state-driven policy stands in so the loop still runs and
        still adapts to results.
        """
        if self.mode == "live":
            out = self._live_decide(state, history)
            if out is not None:
                return out
        return _mock_decide(state)

    # ====================================================================
    # Live (Gemini API) implementations
    # ====================================================================
    def _live_classify(self, name: str, text: str) -> Optional[Classification]:
        schema = {
            "type": "object",
            "properties": {
                "doc_type": {"type": "string",
                             "enum": ["term_sheet", "financials", "pitch_deck", "dd_memo", "other"]},
                "confidence": {"type": "number"},
                "reasoning": {"type": "string"},
            },
            "required": ["doc_type", "confidence", "reasoning"],
            "additionalProperties": False,
        }
        prompt = (
            "Classify this deal document into one of: term_sheet, financials, "
            "pitch_deck, dd_memo, other. Give a 0-1 confidence and one sentence of "
            f"reasoning.\n\nFILENAME: {name}\n\nCONTENT:\n{text}"
        )
        data = self._structured(prompt, schema)
        if data is None:
            return None
        return Classification(data["doc_type"], float(data["confidence"]), data["reasoning"])

    def _live_extract(self, doc_type: str, text: str) -> Optional[ExtractionResult]:
        prompt = (
            "You are extracting structured financial facts from a deal document for "
            "an investment team. Extract only facts that are explicitly stated.\n"
            "Rules:\n"
            "- Express money in MILLIONS of USD (e.g. 4.7 for $4,700,000), unit 'USD_M'.\n"
            "- `metric_key` MUST be EXACTLY one of: revenue, valuation, team_size, "
            "sector, headquarters, founded_year. Do not emit any other metric — skip "
            "anything that does not map to one of these.\n"
            "- `period` is a reconciliation key, so it must be normalized:\n"
            "    * for `revenue`, use ONLY the 4-digit fiscal year as a string, e.g. \"2024\";\n"
            "    * for EVERY other metric, use an empty string \"\".\n"
            "  Never use free-form labels like \"current\", \"latest\", \"inception\", "
            "or a financing-round name.\n"
            "- Give each fact a 0-1 `model_confidence` and set `needs_review`=true with a "
            "`review_reason` when the value is ambiguous, hedged, or you are unsure.\n"
            "- Put the exact supporting snippet in `source_quote`.\n\n"
            f"DOCUMENT TYPE: {doc_type}\n\nCONTENT:\n{text}"
        )
        data = self._structured(prompt, _FACTS_SCHEMA)
        if data is None:
            return None
        return ExtractionResult(facts=[_fact_from_json(f) for f in data["facts"]])

    def _live_enrich(self, company_name: str, web_corpus: dict) -> Optional[EnrichmentResult]:
        corpus_text = json.dumps(web_corpus.get("sources", []), indent=2)
        prompt = (
            f"Research the company '{company_name}' using ONLY the web sources below "
            "and return structured facts.\n"
            "Rules:\n"
            "- `metric_key` MUST be EXACTLY one of: sector, headquarters, founded_year, "
            "team_size. Skip anything else.\n"
            "- These are point-in-time profile facts, so `period` MUST be an empty "
            "string \"\" for every fact (never \"current\" or a year).\n"
            "- Express team_size as a number; give each fact a 0-1 `model_confidence`, "
            "set `needs_review`=true with a `review_reason` when a source hedges or "
            "sources disagree, and put the supporting snippet in `source_quote`.\n\n"
            f"WEB SOURCES:\n{corpus_text}"
        )
        data = self._structured(prompt, _FACTS_SCHEMA)
        if data is None:
            return None
        return EnrichmentResult(facts=[_fact_from_json(f) for f in data["facts"]])

    def _live_decide(self, state: dict, history: list[str]) -> Optional[AgentAction]:
        prompt = (
            "You are an autonomous deal-room agent. GOAL: establish a trustworthy set "
            "of facts for this deal by classifying and extracting its documents and "
            "enriching the company profile from the web when it is thin.\n\n"
            "You do NOT write final values — your extraction/enrichment only PROPOSE "
            "candidate facts; a deterministic resolution policy reconciles them and a "
            "human approves later. Your job is to decide the research actions.\n\n"
            "TOOLS (choose exactly one as your next action):\n" + AGENT_TOOLS_DOC + "\n"
            "Adapt to results: classify a document before extracting it; never repeat "
            "work already done (see state/history); enrich only if the profile is "
            "missing fields; use flag_for_review when something genuinely needs a human; "
            "call finish when all documents are processed and the profile is enriched.\n\n"
            f"CURRENT STATE:\n{json.dumps(state, indent=2)}\n\n"
            f"ACTIONS TAKEN SO FAR:\n" + ("\n".join(history) if history else "(none yet)") +
            "\n\nDecide the single next action."
        )
        data = self._structured(prompt, _ACTION_SCHEMA)
        if data is None:
            return None
        return AgentAction(data.get("reasoning", ""), data["action"], data.get("args") or {})

    # ---- low-level structured call with graceful fallback -----------------
    def _structured(self, prompt: str, schema: dict) -> Optional[dict]:
        """One Gemini call with JSON-schema-constrained output.

        Returns the parsed dict, or None on any failure — in which case the
        caller transparently falls back to mock for that step, so the demo
        never hard-crashes on a bad key, a network blip, or a schema the API
        won't accept.
        """
        try:
            from google.genai import types

            resp = self._client.models.generate_content(
                model=GEMINI_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_json_schema=schema,
                ),
            )
            return json.loads(resp.text)
        except Exception as e:  # network / auth / schema / parse — degrade, don't crash
            if not self._warned:
                print(f"  [llm] live call failed ({type(e).__name__}); using mock for this step.")
                self._warned = True
            return None


# JSON schema reused by extraction + enrichment (a list of facts).
_FACTS_SCHEMA = {
    "type": "object",
    "properties": {
        "facts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "metric_key": {"type": "string"},
                    "value_numeric": {"type": ["number", "null"]},
                    "value_text": {"type": ["string", "null"]},
                    "unit": {"type": ["string", "null"]},
                    "currency": {"type": ["string", "null"]},
                    "period": {"type": "string"},
                    "source_quote": {"type": "string"},
                    "model_confidence": {"type": "number"},
                    "needs_review": {"type": "boolean"},
                    "review_reason": {"type": "string"},
                },
                "required": ["metric_key", "period", "source_quote",
                             "model_confidence", "needs_review"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["facts"],
    "additionalProperties": False,
}


# The agent's tool surface. Note there is NO tool that writes a canonical value —
# the strongest write is proposing a candidate (extract/enrich). That sandbox is
# what lets the LLM drive the loop without being able to corrupt the record.
AGENT_TOOLS_DOC = (
    "- classify_document(name): identify a document's type (term_sheet, financials, "
    "pitch_deck, dd_memo, other). Do this before extracting.\n"
    "- extract_document(name): pull structured facts from a classified document and "
    "PROPOSE them as candidates.\n"
    "- web_research(): research the company on the web and PROPOSE company-profile "
    "facts as candidates.\n"
    "- flag_for_review(note): escalate something to a human reviewer.\n"
    "- finish(summary): stop; gathering is complete."
)

_ACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "reasoning": {"type": "string"},
        "action": {"type": "string",
                   "enum": ["classify_document", "extract_document", "web_research",
                            "flag_for_review", "finish"]},
        "args": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "note": {"type": "string"},
                "summary": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    "required": ["reasoning", "action", "args"],
    "additionalProperties": False,
}


def _fact_from_json(f: dict) -> ExtractedFact:
    return ExtractedFact(
        metric_key=f["metric_key"],
        value_numeric=f.get("value_numeric"),
        value_text=f.get("value_text"),
        unit=f.get("unit"),
        currency=f.get("currency"),
        period=f.get("period", ""),
        source_quote=f.get("source_quote", ""),
        model_confidence=float(f.get("model_confidence", 0.5)),
        needs_review=bool(f.get("needs_review", False)),
        review_reason=f.get("review_reason", ""),
    )


# ====================================================================
# Mock (deterministic) implementations over the sample data
# ====================================================================
def _mock_classify(name: str, text: str) -> Classification:
    t = text.lower()
    if "summary of terms" in t or "pre-money valuation" in t:
        return Classification("term_sheet", 0.98, "Contains term-sheet headings and a pre-money valuation clause.")
    if "statement of operations" in t or "audited" in t:
        return Classification("financials", 0.97, "Audited statement of operations with FY revenue lines.")
    if "pitch deck" in t or "slide" in t:
        return Classification("pitch_deck", 0.95, "Slide-structured fundraising narrative with traction figures.")
    return Classification("other", 0.40, "No strong signal for a known deal-document type.")


def _mock_extract(doc_type: str) -> ExtractionResult:
    if doc_type == "term_sheet":
        return ExtractionResult([
            ExtractedFact("valuation", 45.0, None, "USD_M", "USD", "",
                          "the pre-money valuation of the Company shall be $45,000,000", 0.96, False),
        ])
    if doc_type == "financials":
        return ExtractionResult([
            ExtractedFact("revenue", 4.7, None, "USD_M", "USD", "2024",
                          "Revenue $ 4,700,000 (FY2024, audited)", 0.95, False),
            ExtractedFact("revenue", 3.1, None, "USD_M", "USD", "2023",
                          "Revenue $ 3,100,000 (FY2023, audited)", 0.92, False),
        ])
    if doc_type == "pitch_deck":
        return ExtractionResult([
            ExtractedFact("valuation", 50.0, None, "USD_M", "USD", "",
                          "Raising Series B at a $50M valuation", 0.82, False),
            ExtractedFact("revenue", 5.0, None, "USD_M", "USD", "2024",
                          "2024 Revenue: $5.0M", 0.80, False),
            ExtractedFact("revenue", 3.1, None, "USD_M", "USD", "2023",
                          "up from $3.1M in 2023", 0.78, False),
            ExtractedFact("founded_year", 2019.0, None, "year", None, "",
                          "Founded 2019 in Austin, TX", 0.80, False),
            ExtractedFact("headquarters", None, "Austin, TX", "text", None, "",
                          "Founded 2019 in Austin, TX", 0.85, False),
        ])
    return ExtractionResult([])


def _mock_enrich(web_corpus: dict) -> EnrichmentResult:
    facts = [
        ExtractedFact("sector", None, "Logistics SaaS", "text", None, "",
                      "Sector: Logistics / Supply Chain Software", 0.85, False),
        ExtractedFact("headquarters", None, "Austin, TX", "text", None, "",
                      "Headquartered in Austin, Texas.", 0.90, False),
        ExtractedFact("founded_year", 2019.0, None, "year", None, "",
                      "Founded in 2019.", 0.85, False),
        ExtractedFact("team_size", 40.0, None, "headcount", None, "",
                      "employs around 40 people; headcount figures are unconfirmed", 0.55, True,
                      "Headcount is hedged and varies across sources (38–40)."),
    ]
    return EnrichmentResult(facts=facts, summary="Profile assembled from 3 web sources.")


def _mock_decide(state: dict) -> AgentAction:
    """Deterministic stand-in for the LLM's action choice.

    It is *state-driven*, not a fixed script: it reads the current document
    statuses and profile gaps and picks the next sensible action — so it still
    adapts to results (it won't extract a document it couldn't classify, and it
    only enriches when the profile is thin).
    """
    docs = state["documents"]
    for d in docs:                                     # 1) classify anything unclassified
        if d["status"] == "unclassified":
            return AgentAction(
                f"{d['name']} is not classified yet; classify it to pick an extraction strategy.",
                "classify_document", {"name": d["name"]})
    for d in docs:                                     # 2) extract classified-but-unextracted
        if d["status"].startswith("classified:"):
            return AgentAction(
                f"{d['name']} is classified ({d['status'].split(':',1)[1]}) but not extracted; extract it.",
                "extract_document", {"name": d["name"]})
    if state["profile_missing"] and not state["enrichment_done"]:   # 3) enrich if thin
        return AgentAction(
            f"Company profile is missing {state['profile_missing']}; research the web to fill it.",
            "web_research", {})
    return AgentAction(                                 # 4) done
        "All documents are processed and the profile is enriched; gathering is complete.",
        "finish", {"summary": "classified & extracted all documents; enriched company profile"})
