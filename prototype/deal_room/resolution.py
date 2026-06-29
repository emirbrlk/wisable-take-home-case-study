"""Resolution service — where trust is enforced.

This is the layer that turns raw AI output into trustworthy state. It:
  1. scores every proposed fact (confidence = source authority x model confidence),
  2. reconciles all proposals for the same (company, metric, period):
       - sources agree              -> accept (corroboration raises confidence),
       - one weak/uncertain source  -> route to human review,
       - sources disagree           -> open a CONFLICT, route to review,
                                       never silently pick a winner,
  3. computes derived metrics (multiples, growth) with full lineage, only from
     accepted inputs, and reports when it is *blocked* by an unresolved conflict.

Nothing here mutates a value in place. New facts are appended; superseded ones are
kept. That append-only discipline is what makes the history auditable.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from . import confidence
from .models import ExtractedFact
from .store import Store

_REL_TOL = 0.01  # 1% relative tolerance for "the same number"


@dataclass
class Decision:
    """A single resolution outcome, for the agent's decision log / the report."""

    kind: str          # accept | corroborate | review | conflict | computed | blocked
    metric: str
    period: str
    detail: str


def _values_equal(a: Store, o1, o2) -> bool:
    v1n, v2n = o1["value_numeric"], o2["value_numeric"]
    if v1n is not None and v2n is not None:
        return abs(v1n - v2n) <= _REL_TOL * max(abs(v1n), abs(v2n), 1e-9)
    return (o1["value_text"] or "").strip().lower() == (o2["value_text"] or "").strip().lower()


def _cluster(store: Store, obs: list) -> list[list]:
    """Greedily group observations whose values are equal."""
    groups: list[list] = []
    for o in obs:
        for g in groups:
            if _values_equal(store, o, g[0]):
                g.append(o)
                break
        else:
            groups.append([o])
    return groups


class ResolutionService:
    def __init__(self, store: Store) -> None:
        self.store = store

    @staticmethod
    def authority_key(source_type: str, doc_type: Optional[str]) -> str:
        if source_type == "document_extraction":
            return doc_type or "other"
        if source_type == "enrichment":
            return "enrichment_web"
        return source_type

    # ---- step 1: propose a candidate (always with confidence + provenance) --
    def propose(
        self, company_id: int, deal_id: Optional[int], fact: ExtractedFact,
        source_type: str, source_ref: dict, doc_type: Optional[str] = None,
        extraction_id: Optional[int] = None,
    ) -> int:
        authkey = self.authority_key(source_type, doc_type)
        conf = confidence.score(authkey, fact.model_confidence)
        ref = {
            **source_ref,
            "quote": fact.source_quote,
            "model_confidence": fact.model_confidence,
            "needs_review": fact.needs_review,
            "review_reason": fact.review_reason,
            "authority": authkey,
        }
        return self.store.insert_observation(
            company_id=company_id, deal_id=deal_id, metric_key=fact.metric_key,
            period=fact.period, value_numeric=fact.value_numeric,
            value_text=fact.value_text, unit=fact.unit, currency=fact.currency,
            source_type=source_type, source_ref=ref, method="stated",
            confidence=conf, status="candidate", extraction_id=extraction_id,
        )

    # ---- step 2: reconcile all fresh candidates ---------------------------
    def reconcile(self, company_id: int) -> list[Decision]:
        decisions: list[Decision] = []
        for metric, period in self.store.metric_keys(company_id):
            obs = [
                o for o in self.store.observations_for(company_id, metric, period)
                if o["status"] == "candidate" and o["method"] == "stated"
            ]
            if not obs:
                continue
            groups = _cluster(self.store, obs)
            if len(groups) > 1:
                decisions.append(self._handle_conflict(company_id, metric, period, obs))
            else:
                decisions.append(self._handle_agreement(metric, period, groups[0]))
        return decisions

    def _handle_agreement(self, metric: str, period: str, group: list) -> Decision:
        winner = max(group, key=lambda o: o["confidence"])
        authorities = {self.store.source_ref(o)["authority"] for o in group}
        corroborated = len(authorities) > 1
        eff = min(1.0, winner["confidence"] + 0.10) if corroborated else winner["confidence"]
        flagged = any(self.store.source_ref(o)["needs_review"] for o in group)

        label = _label(self.store, winner)
        if eff >= confidence.AUTO_ACCEPT_THRESHOLD and not flagged:
            self.store.set_observation(winner["id"], status="accepted", confidence=eff)
            for o in group:
                if o["id"] != winner["id"]:
                    self.store.set_observation(o["id"], status="superseded")
            note = "corroborated by " + ", ".join(sorted(authorities)) if corroborated \
                else f"single high-confidence source ({label})"
            return Decision("accept" if not corroborated else "corroborate", metric, period,
                            f"auto-accepted {_val(winner)} ({note}); conf {eff:.2f}")
        # not trustworthy enough to auto-apply -> human
        reason = "model_flag" if flagged else "low_confidence"
        detail = (self.store.source_ref(winner)["review_reason"]
                  if flagged else f"effective confidence {eff:.2f} < {confidence.AUTO_ACCEPT_THRESHOLD}")
        self.store.add_review_item(reason=reason, detail=detail, observation_id=winner["id"])
        return Decision("review", metric, period,
                        f"routed {_val(winner)} ({label}) to review — {reason} ({detail})")

    def _handle_conflict(self, company_id: int, metric: str, period: str, obs: list) -> Decision:
        # suggest, but do not finalize, the highest-authority/-confidence source
        suggested = max(obs, key=lambda o: (confidence.authority_of(self.store.source_ref(o)["authority"]),
                                            o["confidence"]))
        reason = (f"highest source authority ({self.store.source_ref(suggested)['authority']})")
        cid = self.store.open_conflict(
            company_id, metric, period, [o["id"] for o in obs], suggested["id"], reason,
        )
        values = "; ".join(f"{_val(o)} [{_label(self.store, o)}]" for o in obs)
        self.store.add_review_item(
            reason="conflict", detail=f"sources disagree: {values}", conflict_id=cid,
        )
        return Decision("conflict", metric, period,
                        f"CONFLICT — {values}. Suggested: {_val(suggested)} ({reason}). "
                        f"Not auto-applied; sent to review.")

    # ---- step 3: computed metrics with lineage ----------------------------
    def compute_derived(self, company_id: int) -> list[Decision]:
        decisions: list[Decision] = []
        acc = lambda m, p: self.store.accepted(company_id, m, p)
        rev24, rev23, val = acc("revenue", "2024"), acc("revenue", "2023"), acc("valuation", "")

        # EV / Revenue multiple = valuation / latest revenue
        if not acc("ev_revenue_multiple", ""):
            if val and rev24 and rev24["value_numeric"]:
                mult = round(val["value_numeric"] / rev24["value_numeric"], 1)
                conf = confidence.derived_confidence([val["confidence"], rev24["confidence"]])
                oid = self._insert_computed(company_id, "ev_revenue_multiple", "", mult, "ratio", conf,
                                            "valuation / revenue(2024)")
                self.store.add_derivation(oid, val["id"], "numerator")
                self.store.add_derivation(oid, rev24["id"], "denominator")
                decisions.append(Decision("computed", "ev_revenue_multiple", "",
                                          f"= {mult}x  (${val['value_numeric']}M / ${rev24['value_numeric']}M); conf {conf:.2f}"))
            else:
                decisions.append(Decision("blocked", "ev_revenue_multiple", "",
                                          "needs accepted valuation and revenue(2024) — blocked by open conflict"))

        # Revenue growth YoY
        if not acc("revenue_growth_yoy", "2024"):
            if rev24 and rev23 and rev23["value_numeric"]:
                growth = round((rev24["value_numeric"] - rev23["value_numeric"]) / rev23["value_numeric"] * 100, 1)
                conf = confidence.derived_confidence([rev24["confidence"], rev23["confidence"]])
                oid = self._insert_computed(company_id, "revenue_growth_yoy", "2024", growth, "percent", conf,
                                            "(rev2024 - rev2023) / rev2023")
                self.store.add_derivation(oid, rev24["id"], "current")
                self.store.add_derivation(oid, rev23["id"], "prior")
                decisions.append(Decision("computed", "revenue_growth_yoy", "2024",
                                          f"= {growth}%  (FY24 ${rev24['value_numeric']}M vs FY23 ${rev23['value_numeric']}M); conf {conf:.2f}"))
            else:
                decisions.append(Decision("blocked", "revenue_growth_yoy", "2024",
                                          "needs accepted revenue(2024) and revenue(2023)"))
        return decisions

    def _insert_computed(self, company_id, metric, period, value, unit, conf, formula) -> int:
        return self.store.insert_observation(
            company_id=company_id, deal_id=None, metric_key=metric, period=period,
            value_numeric=value, value_text=None, unit=unit, currency=None,
            source_type="computed", source_ref={"formula": formula, "authority": "computed"},
            method="computed", confidence=conf, status="accepted",
        )


# ---- small display helpers (kept here so resolution logic reads cleanly) ----
def _val(o) -> str:
    """Human-readable value with unit (e.g. $45M, 9.6x, 51.6%, 2019)."""
    if o["value_numeric"] is None:
        return o["value_text"] or ""
    n, unit = o["value_numeric"], (o["unit"] or "")
    return {
        "USD_M": f"${n:g}M",
        "ratio": f"{n:g}x",
        "percent": f"{n:g}%",
        "year": f"{n:g}",
        "headcount": f"{n:g} people",
    }.get(unit, f"{n:g} {unit}".strip())


def _label(store: Store, obs) -> str:
    """Short provenance label, e.g. 'term_sheet.txt' or 'enrichment_web'."""
    ref = store.source_ref(obs)
    return ref.get("label") or ref.get("authority") or obs["source_type"]
