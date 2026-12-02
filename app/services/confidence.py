"""
Computed answer-confidence signals and cross-document conflict detection.

This module gives the pipeline a *mathematical* confidence signal computed
from retrieval evidence — independent of the LLM's self-reported
'CONFIDENCE: NN' line — plus a detector for retrieved chunks that contradict
each other. Three signals, all derived from the retrieval scores and texts
the pipeline already has (no extra model calls, no added latency):

  similarity  — how strong the single best piece of evidence is
                (max of the chunks' relevance scores).
  coverage    — how much of the retrieved set is strong evidence
                (fraction of chunks whose score clears a support floor).
  entropy     — how *spread out* the score distribution is (normalized
                Shannon entropy). Scores concentrated on one chunk → low
                entropy → the evidence agrees on where the answer lives;
                scores spread evenly → high entropy → ambiguity.

  retrieval_confidence = 100 · (0.5·similarity + 0.3·coverage + 0.2·(1 − entropy))

Conflict detection compares the retrieved chunks pairwise for numeric
contradictions — the same quantity described in overlapping words but with
different values ("the price is $10" vs "the price is $15"). Detected
conflicts are *disclosed* in the answer (the prompt instructs the model to
point out the discrepancy and cite both sources) rather than silently
resolved. Tenant-boundary safety is by construction: retrieval is already
scoped to one tenant's Pinecone namespace and Postgres rows, so any two
chunks compared here can only ever belong to the same tenant — a flagged
conflict is a genuine inconsistency in that tenant's own knowledge base,
never a cross-tenant data leak.
"""

from __future__ import annotations

import math
import re
from typing import Iterable, List

# A chunk whose best available score clears this is counted as "strong
# support" for coverage purposes. Calibrated to the cross-encoder reranker's
# output (rerank_score), whose relevant/irrelevant separation sits far from
# this floor in practice; cosine scores from the pure-vector path cluster
# higher, which only makes coverage more generous there.
_SUPPORT_FLOOR = 0.5

def _chunk_score(chunk: dict) -> float:
    """Best available relevance score for a chunk, clamped to [0, 1].
    Preference order mirrors retrieval quality: cross-encoder rerank score,
    then dense cosine score. Keyword-only chunks carry a ts_rank (tiny,
    unbounded scale) — clamping keeps it from polluting the distribution."""
    for key in ("rerank_score", "score"):
        value = chunk.get(key)
        if value is not None:
            return max(0.0, min(1.0, float(value)))
    return 0.0


def compute_retrieval_metrics(chunks: List[dict]) -> dict:
    """similarity / coverage / entropy / retrieval_confidence for a retrieved
    set. Empty input means nothing was retrieved: all-zero confidence."""
    if not chunks:
        return {
            "similarity": 0.0,
            "coverage": 0.0,
            "entropy": 0.0,
            "retrievalConfidence": 0,
        }

    scores = [_chunk_score(c) for c in chunks]
    similarity = max(scores)
    coverage = sum(1 for s in scores if s >= _SUPPORT_FLOOR) / len(scores)

    # Normalized Shannon entropy of the score distribution. One chunk, or a
    # zero-mass distribution, carries no spread information → entropy 0.
    total = sum(scores)
    if len(scores) < 2 or total <= 0:
        entropy = 0.0
    else:
        probs = [s / total for s in scores if s > 0]
        raw = -sum(p * math.log(p) for p in probs)
        entropy = raw / math.log(len(scores))

    confidence = 100 * (0.5 * similarity + 0.3 * coverage + 0.2 * (1 - entropy))
    return {
        "similarity": round(similarity, 4),
        "coverage": round(coverage, 4),
        "entropy": round(entropy, 4),
        "retrievalConfidence": round(confidence),
    }


def _sigmoid(x: float) -> float:
    # Numerically stable for large |x|.
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    e = math.exp(x)
    return e / (1.0 + e)


def _logit(p: float) -> float:
    p = min(1.0 - 1e-6, max(1e-6, p))
    return math.log(p / (1.0 - p))


def compute_pregen_confidence(chunks: List[dict]) -> dict:
    """Pre-generation EVIDENCE score from retrieval alone (no model call).

    With a rerank score available:

        confidence = 100 · sigmoid(SLOPE · (logit(top_rerank) − logit(MIDPOINT)))

    It is a loose "is there ANY relevant evidence?" floor, not a correctness
    judgement. The cross-encoder's output is near-binary (relevant ≈ 0.9,
    irrelevant ≈ 0.000) but scores short, conversational or misspelled
    questions at 0.1-0.5 even when the right chunk ranks first, so the old
    sigmoid over (top, gap, coverage) — which needed top_rerank ≳ 0.76 —
    refused most of those. Working in logit space keeps the 0.1-0.5 band
    clearly separated from the ~0.000-0.01 band of genuinely unrelated text.
    Whether the evidence actually ANSWERS the question is decided downstream
    by the grounded prompt ([NO_ANSWER]) and the grounding check.

    Without any rerank score (reranker disabled / failed) the raw scores are
    on incomparable scales (cosine compressed to ~0.7-0.9 by the e5 model,
    ts_rank tiny), so the gate is neutral: RAG_NO_RERANK_CONFIDENCE.

    `gap` and `coverage` are still reported (traces / evaluation) but no
    longer feed the score: with one-sentence chunks coverage is ~0 even for a
    perfect hit, and a small gap just means two chunks agree on the topic.

    Returns 0-100 `pregenConfidence` so the per-tenant `confidenceThreshold`
    and RAG_CLARIFY_BAND keep their meaning.
    """
    from app.config import settings

    base = compute_retrieval_metrics(chunks)
    if not chunks:
        return {"pregenConfidence": 0, "topRerank": 0.0, "gap": 0.0,
                "coverage": 0.0, "rerankAvailable": False}

    rerank_available = any(c.get("rerank_score") is not None for c in chunks)
    scores = sorted((_chunk_score(c) for c in chunks), reverse=True)
    top_rerank = scores[0]
    gap = scores[0] - scores[1] if len(scores) > 1 else 0.0
    coverage = base["coverage"]

    if rerank_available and settings.RAG_PREGEN_CONF_ENABLED:
        z = settings.RAG_EVIDENCE_SLOPE * (_logit(top_rerank) - _logit(settings.RAG_EVIDENCE_MIDPOINT))
        value = round(100 * _sigmoid(z))
    elif rerank_available:
        value = base["retrievalConfidence"]  # legacy blend, only behind the explicit kill-switch
    else:
        value = settings.RAG_NO_RERANK_CONFIDENCE

    return {
        "pregenConfidence": int(value),
        "topRerank": round(top_rerank, 4),
        "gap": round(gap, 4),
        "coverage": round(coverage, 4),
        "rerankAvailable": rerank_available,
    }


# ── Grounding guard (deterministic, no model call) ───────────────────────────
#
# The prompt tells the model to answer only from the context; this is the
# code-level backstop. Any number, email address or URL the answer asserts must
# literally occur in the retrieved context (or in the user's own question, or in
# a cited document name). Numbers, prices, dates and contact details are the
# facts a small model most often invents, and the ones that hurt most.

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_URL_RE = re.compile(r"https?://[^\s)>\]]+|www\.[^\s)>\]]+", re.I)
_NUM_RE = re.compile(r"\d+(?:[.,]\d+)*")
_LIST_MARKER_RE = re.compile(r"(?m)^\s*\d+[.)]\s+")  # "1. step" numbering is not a claim


def _numbers(text: str) -> set:
    """Digit groups with thousands separators normalised: '5,000' → '5000',
    '$49.50' → '49.50'. A range like '3-5' yields {'3','5'}."""
    out = set()
    for m in _NUM_RE.findall(text):
        out.add(m.replace(",", "").rstrip("."))
    return out


def ungrounded_facts(answer: str, sources: Iterable[str], extra_allowed: Iterable[str] = ()) -> List[str]:
    """Facts (numbers / emails / URLs) present in `answer` but absent from every
    string in `sources` and `extra_allowed`. Empty list == grounded."""
    allowed_text = "\n".join([*sources, *extra_allowed]).lower()
    allowed_nums = _numbers(allowed_text)
    body = _LIST_MARKER_RE.sub("", answer)
    bad: List[str] = []
    for email in _EMAIL_RE.findall(body):
        if email.lower() not in allowed_text:
            bad.append(email)
    for url in _URL_RE.findall(body):
        if url.lower().rstrip(".,;") not in allowed_text:
            bad.append(url)
    # Strip emails/URLs before scanning numbers so "billing2@x.com" digits aren't double-counted.
    scrub = _URL_RE.sub(" ", _EMAIL_RE.sub(" ", body))
    for n in sorted(_numbers(scrub)):
        if n not in allowed_nums:
            bad.append(n)
    return bad


def is_no_answer(text: str, marker: str = "[NO_ANSWER]") -> bool:
    """True when the model abstained with the marker (tolerates case, missing
    brackets and stray whitespace/punctuation around it)."""
    core = marker.strip("[]")
    return bool(re.search(r"\[?\s*" + re.escape(core) + r"\s*\]?", text or "", re.I))


# Conflict detection and prompt rendering moved to
# app/services/conflict_detection.py (numeric + date + semantic detectors);
# resolution lives in app/services/conflict_resolution.py. Re-exported here
# so existing imports and tests keep working.
from app.services.conflict_detection import (  # noqa: E402,F401
    conflict_prompt_note,
    detect_conflicts,
    verify_semantic_conflicts,
)
