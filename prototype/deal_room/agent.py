"""The Deal Room agent — an LLM-driven tool-use loop.

The agent is given a deal, a set of documents, and a tool surface, and it **decides
its own actions**: which document to classify, which to extract, whether to research
the company on the web, when to flag something for a human, and when it is done.
Each step the LLM picks the next tool (live mode); a deterministic, state-driven
policy stands in offline (mock mode). It adapts to results — it won't extract a
document it couldn't classify, and it only enriches when the profile is thin.

The agent is **sandboxed to propose-only**: its strongest write is proposing a
*candidate* fact (via extract/enrich). It has no tool that sets a canonical value.
After the agent finishes gathering, a **deterministic resolution policy** (not an
agent decision) reconciles the candidates — detecting conflicts, scoring
confidence, and routing to human review. That split is deliberate: the open-ended
research is where agency adds value; conflict resolution is where you want
predictable, auditable policy, not model whim. Every step is logged so a human can
audit exactly what the agent did and why.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from .llm import GEMINI_MODEL, PROMPT_VERSION, LLMClient
from .models import AgentAction
from .resolution import Decision, ResolutionService
from .store import Store

# Safety backstop so a misbehaving live loop can't run forever.
MAX_STEPS = 16

# Static-profile fields that, when missing, make web enrichment worthwhile.
PROFILE_FIELDS = ["sector", "headquarters", "founded_year"]


@dataclass
class AgentRun:
    log: list[str] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)

    def note(self, msg: str) -> None:
        self.log.append(msg)


def _fmt_call(action: AgentAction) -> str:
    inner = ", ".join(f"{k}={v}" for k, v in (action.args or {}).items() if v != "")
    return f"{action.action}({inner})"


class DealRoomAgent:
    def __init__(self, store: Store, llm: LLMClient, resolver: ResolutionService) -> None:
        self.store = store
        self.llm = llm
        self.resolver = resolver

    def run(
        self, deal_id: int, company_id: int,
        documents: list[tuple[str, str]], web_corpus: dict,
    ) -> AgentRun:
        run = AgentRun()
        company_name = self.store.company(company_id)["name"]

        # Register the uploaded documents; the agent discovers and processes them.
        docs: dict[str, dict] = {}
        for name, text in documents:
            doc_id = self.store.add_document(
                deal_id, name, hashlib.sha256(text.encode()).hexdigest()[:12])
            docs[name] = {"id": doc_id, "text": text, "status": "unclassified"}
        ctx = {"enriched": False}

        run.note(f"Agent engaged on '{company_name}' (LLM mode: {self.llm.mode}). "
                 "It chooses its own actions; extract/enrich only PROPOSE candidate "
                 "facts — a deterministic policy reconciles them and a human approves.")

        # ---- the agentic loop: LLM decides the next tool each step ---------
        history: list[str] = []
        stuck = 0
        for step in range(1, MAX_STEPS + 1):
            action = self.llm.decide_next_action(self._snapshot(company_id, company_name, docs, ctx),
                                                 history)
            run.note(f"step {step}: \"{action.reasoning}\"  ->  {_fmt_call(action)}")
            if action.action == "finish":
                run.note(f"  agent finished: {action.args.get('summary', 'gathering complete')}")
                break
            result = self._execute(deal_id, company_id, company_name, docs, ctx, web_corpus, action)
            run.note(f"     result: {result}")
            history.append(f"{_fmt_call(action)} -> {result}")
            stuck = stuck + 1 if result.startswith(("already", "cannot", "error", "no ")) else 0
            if stuck >= 3:
                run.note("  no progress for several steps; stopping the loop.")
                break
        else:
            run.note("  reached max steps; stopping the loop.")

        # ---- deterministic trust policy (NOT an agent decision) ------------
        run.note("Resolution policy (deterministic): reconcile proposed facts → accept / conflict / review.")
        run.decisions += self.resolver.reconcile(company_id)
        run.note("Resolution policy (deterministic): compute derived metrics from accepted facts.")
        run.decisions += self.resolver.compute_derived(company_id)
        run.note("Agent run complete; open conflicts and low-confidence facts await human review.")
        return run

    # ----------------------------------------------------------------------
    def _snapshot(self, company_id: int, company_name: str, docs: dict, ctx: dict) -> dict:
        """The state the agent perceives before each decision."""
        profile = json.loads(self.store.company(company_id)["static_profile"])
        n_cand = self.store.conn.execute(
            "select count(*) c from metric_observation where company_id=? and status='candidate'",
            (company_id,),
        ).fetchone()["c"]
        return {
            "company": company_name,
            "documents": [{"name": n, "status": d["status"]} for n, d in docs.items()],
            "profile_missing": [f for f in PROFILE_FIELDS if not profile.get(f)],
            "enrichment_done": ctx["enriched"],
            "candidate_facts": n_cand,
        }

    def _execute(self, deal_id, company_id, company_name, docs, ctx, web_corpus,
                 action: AgentAction) -> str:
        """Run one tool. Returns a short result string (also used as memory)."""
        a, args = action.action, (action.args or {})

        if a == "classify_document":
            name = args.get("name")
            if name not in docs:
                return f"error: no document named '{name}'"
            d = docs[name]
            if d["status"] != "unclassified":
                return f"already handled ({d['status']})"
            cls = self.llm.classify_document(name, d["text"])
            self.store.set_document_type(d["id"], cls.doc_type)
            if cls.doc_type == "other" or cls.confidence < 0.5:
                d["status"] = f"skipped:{cls.doc_type}"
                self.store.add_review_item(reason="unclassified_document",
                                           detail=f"{name}: {cls.reasoning}")
                return f"classified {cls.doc_type} (conf {cls.confidence:.2f}) — too low to extract; flagged"
            d["status"] = f"classified:{cls.doc_type}"
            return f"classified {cls.doc_type} (conf {cls.confidence:.2f})"

        if a == "extract_document":
            name = args.get("name")
            if name not in docs:
                return f"error: no document named '{name}'"
            d = docs[name]
            if d["status"] == "extracted":
                return "already extracted"
            if not d["status"].startswith("classified:"):
                return "cannot extract — document is not classified yet (classify it first)"
            doc_type = d["status"].split(":", 1)[1]
            model = GEMINI_MODEL if self.llm.mode == "live" else "mock"
            extraction_id = self.store.add_extraction(d["id"], model, PROMPT_VERSION)
            result = self.llm.extract_metrics(doc_type, d["text"])
            for fact in result.facts:
                self.resolver.propose(
                    company_id, deal_id, fact, source_type="document_extraction",
                    source_ref={"label": name, "document_id": d["id"], "page": None},
                    doc_type=doc_type, extraction_id=extraction_id)
            d["status"] = "extracted"
            metrics = ", ".join(sorted({f.metric_key for f in result.facts}))
            return f"proposed {len(result.facts)} candidate fact(s): {metrics or '(none)'}"

        if a == "web_research":
            if ctx["enriched"]:
                return "already researched the web"
            result = self.llm.enrich_company(company_name, web_corpus)
            url = (web_corpus.get("sources") or [{}])[0].get("url", "")
            for fact in result.facts:
                self.resolver.propose(
                    company_id, deal_id, fact, source_type="enrichment",
                    source_ref={"label": "enrichment_web", "url": url})
            ctx["enriched"] = True
            metrics = ", ".join(sorted({f.metric_key for f in result.facts}))
            return f"proposed {len(result.facts)} company fact(s): {metrics or '(none)'}"

        if a == "flag_for_review":
            note = args.get("note", "(no detail)")
            self.store.add_review_item(reason="agent_flag", detail=note)
            return f"flagged for human review: {note}"

        return f"error: unknown action '{a}'"
