"""Shared data shapes.

These dataclasses are the prototype's analogue of the "define the shape of a fact
once" principle from the design: the same structures are what the LLM is asked to
return (in live mode), what the mock returns, and what flows into the store.

Plain stdlib dataclasses (no pydantic) so the prototype runs with zero installs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

# Document types the classifier can assign, ordered loosely by source authority.
DOC_TYPES = ["term_sheet", "financials", "pitch_deck", "dd_memo", "other"]


@dataclass
class Classification:
    """Result of classifying a single document."""

    doc_type: str
    confidence: float
    reasoning: str


@dataclass
class ExtractedFact:
    """One structured fact pulled from a document or the web.

    Carries the model's *own* judgment (`model_confidence`, `needs_review`) so the
    agent can make a judgment call on data quality — not just a numeric threshold.
    """

    metric_key: str
    value_numeric: Optional[float] = None
    value_text: Optional[str] = None
    unit: Optional[str] = None
    currency: Optional[str] = None
    period: str = ""  # valid-time the metric describes, e.g. "2024"; "" = point-in-time
    source_quote: str = ""  # the snippet the value came from (provenance you can read)
    model_confidence: float = 0.5
    needs_review: bool = False
    review_reason: str = ""


@dataclass
class ExtractionResult:
    facts: list[ExtractedFact] = field(default_factory=list)


@dataclass
class EnrichmentResult:
    facts: list[ExtractedFact] = field(default_factory=list)
    summary: str = ""


@dataclass
class AgentAction:
    """One decision in the agent's tool-use loop: pick a tool and its args.

    In live mode this is what the LLM returns each step (it chooses the next
    action); in mock mode a deterministic policy produces the same shape so the
    loop runs offline.
    """

    reasoning: str
    action: str               # classify_document | extract_document | web_research | flag_for_review | finish
    args: dict = field(default_factory=dict)
