"""Difficulty classifier behind the `auto` alias.

Method: engineered task-type signals, not prompt length. Difficulty depends on
*what is asked*, not how much context is pasted in, so the router scores
weighted regex signals that describe the requested task:

  complex (+): proofs/derivations, estimation, "show your reasoning", design,
               trade-offs, comparison + recommendation, causal "why", diagnosis
               ("most likely causes", "how would you confirm"), algorithmic
               complexity bounds, plans with rollback, multi-part enumerations,
               and distributed-systems / data-modelling depth terms (capped).
  simple  (-): lookups ("capital of", "who is", "what does X mean"),
               conversions, translations, extraction, rewriting/rephrasing,
               trivial arithmetic checks, explicitly short outputs.

score >= COMPLEX_THRESHOLD -> "complex" (smart tier), otherwise "simple" (fast).
Long prompts are truncated to their head and tail before scoring: the task
instruction is almost always at the start or the end of a pasted blob.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Tuple

COMPLEX_THRESHOLD = 2
_HEAD_CHARS, _TAIL_CHARS = 3000, 1000
_DEPTH_TERM_CAP = 3

_F = re.IGNORECASE

# (pattern, weight, label)
COMPLEX_SIGNALS: List[Tuple[re.Pattern, int, str]] = [
    (re.compile(r"\b(prove|disprove|proof|derive|derivation)\b", _F), 3, "proof/derivation"),
    (re.compile(r"\bestimate\b", _F), 2, "estimation"),
    (re.compile(r"\b(show|explain) (your|the) (reasoning|work)\b|\bstep[- ]by[- ]step\b", _F), 2, "asks for reasoning"),
    (re.compile(r"\b(design|architect)\b", _F), 2, "design task"),
    (re.compile(r"\b(trade-?offs?|pros and cons)\b", _F), 2, "trade-off analysis"),
    (re.compile(r"\b(compare|comparison|versus)\b", _F), 1, "comparison"),
    (re.compile(r"\b(recommend|justify|justification)\b", _F), 2, "recommendation/justification"),
    (re.compile(r"(^|[.?!]\s+)why\b|\bwhy (can|does|do|is|are|would|might|could)\b", _F), 2, "causal 'why' question"),
    (re.compile(r"\bexplain (how|why|what)\b", _F), 1, "explanatory depth"),
    (re.compile(r"\b(most likely causes?|root cause|diagnose|troubleshoot|debug)\b", _F), 2, "diagnosis"),
    (re.compile(r"\bhow (would )?you (would )?(confirm|verify|validate|test)\b", _F), 1, "verification plan"),
    (re.compile(r"\b(in order of likelihood|rank|prioriti[sz]e)\b", _F), 1, "ranking judgement"),
    (re.compile(r"\bO\([^)]*\)|\btime complexity\b|\bbetter than O\b", _F), 2, "complexity bound"),
    (re.compile(r"\b(plan|strategy|roadmap)\b", _F), 1, "planning"),
    (re.compile(r"\broll ?back\b", _F), 1, "rollback reasoning"),
    (re.compile(r"\b(mechanisms?|failure modes?|anomal(y|ies))\b", _F), 1, "mechanism analysis"),
    (re.compile(r"\b(give|list|name) (two|three|four|five|several|multiple|\d+)\b", _F), 1, "multi-part answer"),
    (re.compile(r"\bincluding\b", _F), 1, "multi-requirement"),
]

DEPTH_TERMS = re.compile(
    r"\b(consistency|quorum|partition|distributed|concurrency|race condition|p9\d|throughput|"
    r"idempoten\w*|schema|migration|zero-downtime|algorithm|multi-tenant|event sourcing|"
    r"proration|ledger|consensus|replication|sharding|deadlock|cache invalidation|guarantees)\b", _F)

SIMPLE_SIGNALS: List[Tuple[re.Pattern, int, str]] = [
    (re.compile(r"\b(capital of|population of)\b", _F), -2, "fact lookup"),
    (re.compile(r"\bwhat (does|do) .{1,60}\b(mean|stand for)\b", _F), -2, "definition"),
    (re.compile(r"\b(convert|translate|spell|define)\b", _F), -2, "conversion/translation"),
    (re.compile(r"\b(extract|rewrite|rephrase|reword|paraphrase|proofread)\b", _F), -2, "text transform"),
    (re.compile(r"\b(who is|who's|when is|which day)\b|\bwhat is the (timestamp|date|time|name|value)\b", _F),
     -2, "lookup in provided context"),
    (re.compile(r"\bis \d+ (divisible by|a prime|even|odd)\b|\bwhat is \d+ ?[-+*/x] ?\d+\b", _F), -2,
     "simple arithmetic"),
    (re.compile(r"\b(one-line|one line|one sentence|single word|yes or no)\b", _F), -1, "short output"),
]


@dataclass
class RouteDecision:
    difficulty: str  # "simple" | "complex"
    score: int
    signals: List[str] = field(default_factory=list)

    @property
    def reason(self) -> str:
        matched = ", ".join(self.signals) if self.signals else "no difficulty signals"
        return f"{self.difficulty} (score={self.score}, threshold={COMPLEX_THRESHOLD}): {matched}"


def _focus(text: str) -> str:
    if len(text) <= _HEAD_CHARS + _TAIL_CHARS:
        return text
    return text[:_HEAD_CHARS] + " \n " + text[-_TAIL_CHARS:]


def classify(prompt: str) -> RouteDecision:
    text = _focus(prompt or "")
    score, signals = 0, []
    for pattern, weight, label in COMPLEX_SIGNALS + SIMPLE_SIGNALS:
        if pattern.search(text):
            score += weight
            signals.append(f"{label}({weight:+d})")
    depth = {m.group(0).lower() for m in DEPTH_TERMS.finditer(text)}
    if depth:
        bonus = min(len(depth), _DEPTH_TERM_CAP)
        score += bonus
        signals.append(f"technical depth [{', '.join(sorted(depth))}](+{bonus})")
    return RouteDecision("complex" if score >= COMPLEX_THRESHOLD else "simple", score, signals)


def prompt_text(messages) -> str:
    """The text the router judges: the last user message (the actual ask)."""
    for m in reversed(messages or []):
        if isinstance(m, dict) and m.get("role") == "user":
            return content_text(m.get("content"))
    return ""


def content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # OpenAI content parts
        return " ".join(p.get("text", "") for p in content if isinstance(p, dict))
    return "" if content is None else str(content)
