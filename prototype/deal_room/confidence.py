"""Confidence scoring.

Confidence is *not* the model's raw self-report. As described in the data-model
doc, the resolution layer combines:
  - the model's reported confidence,
  - the structural authority of the source (a term sheet outranks a pitch deck),
  - cross-source corroboration (an independent second source raises confidence).

Keeping this explicit and inspectable is part of building trust — a reviewer can
see *why* a number scored the way it did.
"""

from __future__ import annotations

# Source authority prior, by document type / source channel.
# Higher = the kind of source a deal team would believe more.
AUTHORITY: dict[str, float] = {
    "term_sheet": 0.97,
    "financials": 0.95,   # audited statement of operations
    "dd_memo": 0.85,
    "pitch_deck": 0.70,   # management's own framing — useful but self-reported
    "enrichment_web": 0.60,
    "manual": 1.00,       # a human typed it
    "computed": 0.90,     # derived; real confidence comes from its inputs
}

# A value at/above this is trustworthy enough to auto-promote to canonical
# (provided there is no conflict and the model didn't flag it for review).
AUTO_ACCEPT_THRESHOLD = 0.85


def authority_of(source_key: str) -> float:
    return AUTHORITY.get(source_key, 0.60)


def score(source_key: str, model_confidence: float, corroborated: bool = False) -> float:
    """Blend source authority with the model's own confidence.

    A 50/50 blend is deliberately simple and explainable. Corroboration by a
    second independent source adds a bounded bonus.
    """
    base = 0.5 * authority_of(source_key) + 0.5 * max(0.0, min(1.0, model_confidence))
    if corroborated:
        base = min(1.0, base + 0.10)
    return round(base, 2)


def derived_confidence(input_confidences: list[float]) -> float:
    """A computed metric is no more trustworthy than its weakest input."""
    if not input_confidences:
        return 0.0
    return round(min(input_confidences) * 0.97, 2)  # small penalty for being derived
