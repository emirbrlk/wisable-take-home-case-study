"""Demo runner for the AI Deal Room prototype.

Run it:
    cd prototype && python -m deal_room.cli       # offline/mock (zero setup)
    GEMINI_API_KEY=... python -m deal_room.cli     # live Gemini API

It seeds one deal, runs the agent's tool-use loop (classify / extract / research,
the agent's own choices), prints the resulting trust state (canonical facts,
conflicts, review queue), then simulates a human clearing the queue — including
overriding the AI on one conflict — and shows the computed metrics that unlocks.
"""

from __future__ import annotations

import json
from pathlib import Path

from .agent import DealRoomAgent
from .llm import LLMClient
from .resolution import ResolutionService, _val as fmt_value
from .store import Store

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"
REVIEWER = "alex@northstar.vc"

BADGE = {
    "term_sheet": "TERM SHEET", "financials": "FINANCIALS", "pitch_deck": "PITCH DECK",
    "dd_memo": "DD MEMO", "enrichment_web": "WEB", "manual": "MANUAL", "computed": "COMPUTED",
}


# ---- tiny print helpers ---------------------------------------------------
def hr(title: str = "") -> None:
    if title:
        print(f"\n{'='*74}\n{title}\n{'='*74}")
    else:
        print("-" * 74)


def badge(store: Store, obs) -> str:
    return BADGE.get(store.source_ref(obs).get("authority", ""), "?")


def metric_label(store: Store, key: str) -> str:
    row = store.conn.execute("select label from metric_definition where key=?", (key,)).fetchone()
    return row["label"] if row else key


def print_canonical(store: Store, company_id: int) -> None:
    rows = store.canonical_metrics(company_id)
    if not rows:
        print("  (nothing accepted yet)")
        return
    print(f"  {'METRIC':<26}{'VALUE':<18}{'SOURCE':<12}{'CONF':<6}{'METHOD'}")
    for o in rows:
        period = f" {o['period']}" if o["period"] else ""
        name = f"{metric_label(store, o['metric_key'])}{period}"
        value = (fmt_value(o)[:16] + "…") if len(fmt_value(o)) > 17 else fmt_value(o)
        print(f"  {name:<26}{value:<18}{badge(store, o):<12}"
              f"{o['confidence']:<6.2f}{o['method']}")


def print_conflicts(store: Store, company_id: int) -> None:
    conflicts = store.open_conflicts(company_id)
    if not conflicts:
        print("  (no open conflicts)")
        return
    for c in conflicts:
        period = f" {c['period']}" if c["period"] else ""
        print(f"  ⚠ {metric_label(store, c['metric_key'])}{period} — sources disagree:")
        for m in store.conflict_members(c["id"]):
            ref = store.source_ref(m)
            mark = "  ← suggested" if m["id"] == c["suggested_winner_id"] else ""
            print(f"        {fmt_value(m):<10} [{badge(store, m)}]  conf {m['confidence']:.2f}"
                  f"   \"{ref.get('quote','')[:46]}\"{mark}")
        print(f"        suggestion: {c['suggestion_reason']} — awaiting human decision")


def print_review_queue(store: Store) -> None:
    items = store.review_queue()
    if not items:
        print("  (review queue empty)")
        return
    for it in items:
        print(f"  • [{it['reason']}] {it['detail']}")


def print_computed_lineage(store: Store, company_id: int) -> None:
    rows = [o for o in store.canonical_metrics(company_id) if o["method"] == "computed"]
    if not rows:
        print("  (none computable yet — blocked by open conflicts)")
        return
    for o in rows:
        period = f" {o['period']}" if o["period"] else ""
        print(f"  {metric_label(store, o['metric_key'])}{period} = {fmt_value(o)} "
              f"(conf {o['confidence']:.2f})")
        for inp in store.derivation_inputs(o["id"]):
            print(f"        {inp['role']:<12}{fmt_value(inp):<10} [{badge(store, inp)}]")


# ---- the demo -------------------------------------------------------------
def main() -> None:
    store = Store(":memory:")
    llm = LLMClient()
    resolver = ResolutionService(store)
    agent = DealRoomAgent(store, llm, resolver)

    # seed: a brand-new deal with only the basics an associate would type in
    company_id = store.add_company("Northwind Logistics, Inc.", domain="northwindlogistics.example")
    deal_id = store.add_deal(company_id, stage="diligence", owner=REVIEWER)

    documents = [(p.name, p.read_text()) for p in sorted(SAMPLE_DIR.glob("*.txt"))]
    web_corpus = json.loads((SAMPLE_DIR / "web_corpus.json").read_text())

    hr("AI DEAL ROOM — agent run")
    print(f"Deal: Northwind Logistics (Series B)   ·   LLM mode: {llm.mode.upper()}")
    if llm.mode == "mock":
        print("(no GEMINI_API_KEY set — running deterministic offline demo)")

    run = agent.run(deal_id, company_id, documents, web_corpus)

    hr("1. AGENT DECISION LOG  (what it did, and why)")
    for line in run.log:
        print(line)
    print("\n  reconciliation & metric outcomes:")
    for d in run.decisions:
        print(f"    [{d.kind:<10}] {d.metric}{(' '+d.period) if d.period else ''}: {d.detail}")

    hr("2. CANONICAL FACTS  (auto-accepted: high confidence, no conflict)")
    print_canonical(store, company_id)

    hr("3. CONFLICTS  (sources disagree — surfaced, NOT silently resolved)")
    print_conflicts(store, company_id)

    hr("4. HUMAN REVIEW QUEUE  (the AI asked for help here)")
    print_review_queue(store)

    hr("5. COMPUTED METRICS")
    print_computed_lineage(store, company_id)

    # ---- simulate the human working the queue -------------------------
    # The human is the source of truth, not a rubber stamp: on one conflict they
    # OVERRIDE the system's suggestion (picking the value the system did NOT
    # suggest); on the other they accept it. The system's suggestion logic is
    # untouched — the human simply decides differently. Which conflict to override
    # is a scripted demo choice here (valuation), not system behavior.
    hr("6. SIMULATED HUMAN REVIEW  (the human decides — and can overrule the AI)")
    for c in store.open_conflicts(company_id):
        members = store.conflict_members(c["id"])
        suggested = store.observation(c["suggested_winner_id"])
        if c["metric_key"] == "valuation":
            # OVERRIDE: e.g. a partner carries a more recent internal mark than the
            # opening term sheet, so they choose the non-suggested value.
            winner = next(m for m in members if m["id"] != c["suggested_winner_id"])
            store.resolve_conflict(c["id"], winner["id"], REVIEWER)
            print(f"  {REVIEWER} OVERRODE the AI on {metric_label(store, c['metric_key'])}: "
                  f"system suggested {fmt_value(suggested)} [{badge(store, suggested)}], "
                  f"human chose {fmt_value(winner)} [{badge(store, winner)}]")
        else:
            store.resolve_conflict(c["id"], suggested["id"], REVIEWER)
            print(f"  {REVIEWER} accepted the AI's suggestion on "
                  f"{metric_label(store, c['metric_key'])} → {fmt_value(suggested)} "
                  f"[{badge(store, suggested)}]")
    for it in store.review_queue():
        if it["observation_id"]:
            obs = store.observation(it["observation_id"])
            store.set_observation(obs["id"], status="accepted")
            store.resolve_review_item(it["id"])
            print(f"  {REVIEWER} confirmed {metric_label(store, obs['metric_key'])} "
                  f"→ accepted {fmt_value(obs)} [{badge(store, obs)}]")

    print("\n  re-running metric computation now that conflicts are resolved...")
    for d in resolver.compute_derived(company_id):
        print(f"    [{d.kind:<10}] {d.metric}: {d.detail}")

    hr("7. FINAL STATE  (canonical, after review)")
    print_canonical(store, company_id)
    print("\n  computed metrics with full lineage:")
    print_computed_lineage(store, company_id)

    hr()
    print("Every value above carries a source and a confidence. The AI proposed; a "
          "human disposed; nothing was silently overwritten.")


if __name__ == "__main__":
    main()
