"""
Tests for the computed-confidence signals, cross-document conflict detection
(app/services/confidence.py) and the central gate decision in rag_service.

Run with:  PYTHONPATH=. ./venv/bin/pytest tests/ -v
"""

import pytest

from app.config import settings
from app.services.confidence import (
    compute_pregen_confidence,
    compute_retrieval_metrics,
    conflict_prompt_note,
    detect_conflicts,
    is_no_answer,
    ungrounded_facts,
)
from app.services.rag_service import _gate_decision, _pregen_confidence, _pregen_gate


# ── Retrieval metrics (similarity / coverage / entropy formula) ──────────────

def test_empty_retrieval_is_zero_confidence():
    m = compute_retrieval_metrics([])
    assert m["retrievalConfidence"] == 0
    assert m["similarity"] == 0.0 and m["coverage"] == 0.0


def test_strong_concentrated_evidence_scores_high():
    chunks = [{"rerank_score": 0.98}, {"rerank_score": 0.1}, {"rerank_score": 0.05}]
    m = compute_retrieval_metrics(chunks)
    assert m["similarity"] == 0.98
    assert 0 < m["entropy"] < 1  # concentrated, but not single-chunk
    assert m["retrievalConfidence"] >= 60


def test_weak_evidence_scores_low():
    chunks = [{"score": 0.2}, {"score": 0.18}, {"score": 0.21}]
    m = compute_retrieval_metrics(chunks)
    assert m["coverage"] == 0.0  # nothing clears the support floor
    assert m["entropy"] > 0.9  # evenly spread = maximal ambiguity
    assert m["retrievalConfidence"] < 40


def test_rerank_score_preferred_over_cosine():
    m = compute_retrieval_metrics([{"rerank_score": 0.9, "score": 0.1}])
    assert m["similarity"] == 0.9


def test_single_chunk_has_zero_entropy():
    assert compute_retrieval_metrics([{"score": 0.8}])["entropy"] == 0.0


# ── Conflict detection ───────────────────────────────────────────────────────

def _chunk(doc, text):
    return {"document_id": doc, "text": text}


def test_price_conflict_across_documents_detected():
    chunks = [
        _chunk("doc-a", "The premium plan price is $10 per month for all users."),
        _chunk("doc-b", "Our premium plan price is 15 per month, billed yearly."),
    ]
    conflicts = detect_conflicts(chunks)
    assert len(conflicts) == 1
    c = conflicts[0]
    assert {c["valueA"], c["valueB"]} == {10.0, 15.0}
    assert "premium" in c["context"] or "price" in c["context"]


def test_same_document_not_flagged_in_cross_document_mode():
    chunks = [
        _chunk("doc-a", "The plan price is 10 dollars per month."),
        _chunk("doc-a", "The plan price is 15 dollars per month."),
    ]
    assert detect_conflicts(chunks, intra_document=False) == []


def test_same_document_flagged_as_intra_document_scope():
    chunks = [
        _chunk("doc-a", "The plan price is 10 dollars per month."),
        _chunk("doc-a", "The plan price is 15 dollars per month."),
    ]
    conflicts = detect_conflicts(chunks, intra_document=True)
    assert len(conflicts) == 1
    assert conflicts[0]["scope"] == "intra_document"


def test_unrelated_numbers_do_not_conflict():
    chunks = [
        _chunk("doc-a", "Our office opened in 2019 near the station."),
        _chunk("doc-b", "Delivery takes 5 business days on average."),
    ]
    assert detect_conflicts(chunks) == []


def test_identical_values_do_not_conflict():
    chunks = [
        _chunk("doc-a", "The plan price is 10 per month."),
        _chunk("doc-b", "Yes — the plan price is 10 per month."),
    ]
    assert detect_conflicts(chunks) == []


def test_conflict_note_renders_document_names():
    chunks = [
        _chunk("doc-a", "Standard shipping cost is 10 dollars nationwide."),
        _chunk("doc-b", "Standard shipping cost is 25 dollars nationwide."),
    ]
    conflicts = detect_conflicts(chunks)
    note = conflict_prompt_note(conflicts, {"doc-a": "Pricing.pdf", "doc-b": "FAQ.md"})
    assert "Pricing.pdf" in note and "FAQ.md" in note
    assert "disagree" in note
    assert conflict_prompt_note([], {}) == ""


# ── Gate decision (answer / clarify / handoff / refuse) ─────────────────────

def test_gate_low_confidence_with_handoff_hands_off():
    assert _gate_decision(30, 60, handoff_enabled=True) == "handoff"


def test_gate_low_confidence_without_handoff_refuses():
    # The previously-missing case: handoff OFF no longer ships weak answers.
    assert _gate_decision(30, 60, handoff_enabled=False) == "refuse"


def test_gate_borderline_clarifies():
    saved = settings.RAG_CLARIFY_ENABLED
    settings.RAG_CLARIFY_ENABLED = True
    try:
        assert _gate_decision(60, 60, handoff_enabled=True) == "clarify"
        assert _gate_decision(60 + settings.RAG_CLARIFY_BAND - 1, 60, False) == "clarify"
        assert _gate_decision(60 + settings.RAG_CLARIFY_BAND, 60, False) == "answer"
    finally:
        settings.RAG_CLARIFY_ENABLED = saved


def test_gate_clarify_disabled_answers():
    saved = settings.RAG_CLARIFY_ENABLED
    settings.RAG_CLARIFY_ENABLED = False
    try:
        assert _gate_decision(60, 60, handoff_enabled=True) == "answer"
    finally:
        settings.RAG_CLARIFY_ENABLED = saved


def test_gate_high_confidence_answers():
    assert _gate_decision(95, 60, handoff_enabled=True) == "answer"


def test_pregen_confidence_prefers_sigmoid_then_legacy():
    assert _pregen_confidence({"pregenConfidence": 80, "retrievalConfidence": 20}) == 80
    assert _pregen_confidence({"retrievalConfidence": 42}) == 42
    assert _pregen_confidence({}) is None
    # None → "answer": without any signal the gate cannot judge.
    assert _gate_decision(None, 60, handoff_enabled=True) == "answer"


# ── Pre-generation confidence (sigmoid over rerank / gap / coverage) ─────────

def test_pregen_empty_is_zero():
    m = compute_pregen_confidence([])
    assert m["pregenConfidence"] == 0 and m["rerankAvailable"] is False


def test_pregen_monotonic_in_rerank_score():
    low = compute_pregen_confidence([{"rerank_score": 0.004}, {"rerank_score": 0.001}])
    mid = compute_pregen_confidence([{"rerank_score": 0.06}, {"rerank_score": 0.001}])
    high = compute_pregen_confidence([{"rerank_score": 0.95}, {"rerank_score": 0.1}])
    assert low["pregenConfidence"] < mid["pregenConfidence"] < high["pregenConfidence"]
    assert high["pregenConfidence"] > 90 and low["pregenConfidence"] < 15


def test_pregen_accepts_real_but_low_rerank_scores():
    """Regression: the correct chunk for 'what is the refund policy?' scored
    0.127 and the old sigmoid (needed ~0.76) turned that into confidence 0."""
    for score in (0.127, 0.2, 0.49):
        m = compute_pregen_confidence([{"rerank_score": score}, {"rerank_score": 0.04}])
        assert m["pregenConfidence"] >= 75, (score, m)
        assert _gate_decision(m["pregenConfidence"], 60, True) == "answer"


def test_pregen_still_rejects_unrelated_text():
    for score in (0.0, 0.0004, 0.002, 0.0045):
        m = compute_pregen_confidence([{"rerank_score": score}, {"rerank_score": 0.0}])
        assert m["pregenConfidence"] <= 15, (score, m)
        assert _gate_decision(m["pregenConfidence"], 60, True) == "handoff"


def test_pregen_ignores_gap_and_coverage():
    """Two chunks on the same topic (small gap) must not lower confidence."""
    one = compute_pregen_confidence([{"rerank_score": 0.5}, {"rerank_score": 0.0}])
    two = compute_pregen_confidence([{"rerank_score": 0.5}, {"rerank_score": 0.49}])
    assert one["pregenConfidence"] == two["pregenConfidence"]


def test_pregen_single_chunk_gap_is_zero():
    m = compute_pregen_confidence([{"rerank_score": 0.9}])
    assert m["gap"] == 0.0 and m["topRerank"] == 0.9


def test_pregen_gap_is_top1_minus_top2():
    m = compute_pregen_confidence([{"rerank_score": 0.3}, {"rerank_score": 0.9}])
    assert m["topRerank"] == 0.9 and m["gap"] == 0.6


def test_pregen_without_rerank_is_neutral():
    # Raw cosine (e5: ~0.7-0.9) and ts_rank are not absolute evidence, so with no
    # rerank score the gate neither refuses nor over-trusts: the grounded
    # generator decides.
    chunks = [{"score": 0.8}, {"score": 0.7}]
    m = compute_pregen_confidence(chunks)
    assert m["rerankAvailable"] is False
    assert m["pregenConfidence"] == settings.RAG_NO_RERANK_CONFIDENCE
    assert _gate_decision(m["pregenConfidence"], 60, True) == "answer"


def test_pregen_disabled_flag_uses_legacy_formula():
    chunks = [{"rerank_score": 0.9}, {"rerank_score": 0.1}]
    saved = settings.RAG_PREGEN_CONF_ENABLED
    settings.RAG_PREGEN_CONF_ENABLED = False
    try:
        m = compute_pregen_confidence(chunks)
        assert m["pregenConfidence"] == compute_retrieval_metrics(chunks)["retrievalConfidence"]
    finally:
        settings.RAG_PREGEN_CONF_ENABLED = saved


def test_pregen_gate_refuses_weak_evidence():
    weak = {"pregenConfidence": 10}
    assert _pregen_gate(weak, "what is the refund policy", None, 60, False) == ("refuse", 10)
    assert _pregen_gate(weak, "what is the refund policy", None, 60, True) == ("handoff", 10)


def test_pregen_gate_relaxes_short_followup():
    weak = {"pregenConfidence": 10}
    history = [{"role": "user", "text": "hi"}, {"role": "bot", "text": "hello"}]
    # Short message + history → never refused.
    assert _pregen_gate(weak, "yes please", history, 60, False)[0] == "answer"
    # A long standalone question with history is still gated.
    long_q = "what is the full refund policy for annual plans please"
    assert _pregen_gate(weak, long_q, history, 60, False)[0] == "refuse"


@pytest.mark.asyncio
async def test_weak_evidence_refused_without_llm_call(monkeypatch):
    """The whole point: a refusal must not spend an LLM generation."""
    from app.services import rag_service

    chunks = [{"rerank_score": 0.001, "text": "unrelated", "document_id": "d1"}]
    metrics = {**compute_retrieval_metrics(chunks), **compute_pregen_confidence(chunks), "conflicts": []}

    async def fake_prepare(*a, **k):
        return chunks, "PROMPT", 200, False, metrics

    async def boom(*a, **k):
        raise AssertionError("LLM must not be called when the pre-gate refuses")

    monkeypatch.setattr(rag_service, "_prepare_generation", fake_prepare)
    monkeypatch.setattr(rag_service.llm_router, "generate", boom)

    config = {"identity": {"fallbackMessage": "FALLBACK"}, "behavior": {"confidenceThreshold": 60}}
    result = await rag_service.answer_question("t1", "completely unrelated question here", config=config, doc_names={"d1": "a.pdf"})
    assert result["answer"] == "FALLBACK" and result["refused"] is True and result["sources"] == []


# ── Grounding guard ──────────────────────────────────────────────────────────

_CTX = [
    "Refunds are available within 14 days of purchase for any paid plan, provided fewer than 100 messages have been used.",
    "To request a refund, go to Settings > Billing > Request Refund, or contact support@nexus-demo.com.",
    "The Pro plan costs $49/month and includes 5,000 messages. Refunds take 3-5 business days.",
]


def test_grounded_answer_passes():
    ans = "Refunds are available within 14 days (fewer than 100 messages). Email support@nexus-demo.com. Pro is $49/month with 5,000 messages."
    assert ungrounded_facts(ans, _CTX) == []


def test_invented_number_email_and_url_are_flagged():
    assert "30" in ungrounded_facts("You have 30 days to ask for a refund.", _CTX)
    assert "help@nexus-demo.com" in ungrounded_facts("Write to help@nexus-demo.com.", _CTX)
    assert ungrounded_facts("See https://nexus-demo.com/refunds for details.", _CTX)


def test_list_numbering_is_not_a_claim():
    ans = "1. Open Settings\n2. Choose Billing\n3) Click Request Refund"
    assert ungrounded_facts(ans, _CTX) == []


def test_number_echoed_from_question_or_doc_name_is_allowed():
    assert ungrounded_facts("A 60 day request is outside the window.", _CTX, extra_allowed=["can I refund after 60 days?"]) == []
    assert ungrounded_facts("See Refund_Policy_2025_Archive.pdf.", _CTX, extra_allowed=["Refund_Policy_2025_Archive.pdf"]) == []


def test_thousands_separator_is_normalised():
    assert ungrounded_facts("It includes 5000 messages.", _CTX) == []


def test_is_no_answer_variants():
    assert is_no_answer("[NO_ANSWER]")
    assert is_no_answer("  [no_answer]  ")
    assert is_no_answer("NO_ANSWER")
    assert not is_no_answer("Refunds are available within 14 days.")
    assert not is_no_answer("")


def test_strict_prompt_names_the_marker():
    from app.services.rag_service import _build_behavior_prompt

    prompt, _, _ = _build_behavior_prompt({"identity": {}, "behavior": {}}, "ctx", "q")
    assert settings.RAG_NO_ANSWER_MARKER in prompt
    saved = settings.RAG_STRICT_GROUNDING
    settings.RAG_STRICT_GROUNDING = False
    try:
        prompt, _, _ = _build_behavior_prompt({"identity": {}, "behavior": {}}, "ctx", "q")
        assert settings.RAG_NO_ANSWER_MARKER not in prompt
    finally:
        settings.RAG_STRICT_GROUNDING = saved


# ── End-to-end through answer_question / answer_question_stream (no network) ──

class _FakeUsage:
    model = "fake"; provider = "fake"
    prompt_tokens = 1; completion_tokens = 1


class _FakeResult:
    def __init__(self, text):
        self.text = text; self.usage = _FakeUsage()


def _wire(monkeypatch, model_text, rerank=0.2):
    from app.services import rag_service

    chunks = [
        {"rerank_score": rerank, "text": _CTX[0], "document_id": "d1"},
        {"rerank_score": 0.01, "text": _CTX[1], "document_id": "d1"},
    ]
    metrics = {**compute_retrieval_metrics(chunks), **compute_pregen_confidence(chunks), "conflicts": []}

    async def fake_prepare(*a, **k):
        return chunks, "PROMPT", 200, False, metrics

    async def fake_generate(*a, **k):
        return _FakeResult(model_text)

    async def fake_stream(*a, **k):
        from types import SimpleNamespace
        yield SimpleNamespace(text=model_text, usage=_FakeUsage())

    monkeypatch.setattr(rag_service, "_prepare_generation", fake_prepare)
    monkeypatch.setattr(rag_service.llm_router, "generate", fake_generate)
    monkeypatch.setattr(rag_service.llm_router, "generate_stream", fake_stream)
    return rag_service


CFG = {"identity": {"fallbackMessage": "FALLBACK"}, "behavior": {"confidenceThreshold": 60}}
DOCS = {"d1": "Refund_and_Returns_Policy.pdf"}


@pytest.mark.asyncio
async def test_low_rerank_but_relevant_chunk_now_answers(monkeypatch):
    rag = _wire(monkeypatch, "Refunds are available within 14 days of purchase.", rerank=0.127)
    r = await rag.answer_question("t", "what is the refund policy?", config=CFG, doc_names=DOCS)
    assert r["answer"].startswith("Refunds are available") and r["sources"]


@pytest.mark.asyncio
async def test_no_answer_marker_becomes_fallback_knowledge_gap(monkeypatch):
    rag = _wire(monkeypatch, "[NO_ANSWER]")
    r = await rag.answer_question("t", "do you accept paypal?", config=CFG, doc_names=DOCS)
    assert r["answer"] == "FALLBACK" and r["sources"] == [] and not r["handoff"]
    assert r["trace"]["decision"] == "no_answer"


@pytest.mark.asyncio
async def test_invented_fact_becomes_fallback(monkeypatch):
    rag = _wire(monkeypatch, "Refunds are available within 30 days of purchase.")
    r = await rag.answer_question("t", "what is the refund policy?", config=CFG, doc_names=DOCS)
    assert r["answer"] == "FALLBACK" and r["sources"] == []
    assert r["trace"]["decision"] == "ungrounded"


@pytest.mark.asyncio
async def test_followup_with_zero_confidence_is_still_grounding_checked(monkeypatch):
    rag = _wire(monkeypatch, "Yes, 45 days.", rerank=0.0)
    hist = [{"role": "user", "text": "hi"}, {"role": "bot", "text": "hello"}]
    r = await rag.answer_question("t", "and after that?", config=CFG, doc_names=DOCS, history=hist)
    assert r["answer"] == "FALLBACK"


async def _collect(agen):
    return [e async for e in agen]


@pytest.mark.asyncio
async def test_stream_never_leaks_the_marker(monkeypatch):
    rag = _wire(monkeypatch, "[NO_ANSWER]")
    events = await _collect(rag.answer_question_stream("t", "do you accept paypal?", config=CFG, doc_names=DOCS))
    tokens = "".join(e["text"] for e in events if e["type"] == "token")
    assert "NO_ANSWER" not in tokens and tokens == "FALLBACK"
    assert events[-1]["type"] == "final" and events[-1]["answer"] == "FALLBACK"


@pytest.mark.asyncio
async def test_stream_grounded_answer_is_delivered_once(monkeypatch):
    rag = _wire(monkeypatch, "Refunds are available within 14 days of purchase.")
    events = await _collect(rag.answer_question_stream("t", "refund window?", config=CFG, doc_names=DOCS))
    tokens = [e["text"] for e in events if e["type"] == "token"]
    assert tokens == ["Refunds are available within 14 days of purchase."]
    assert events[-1]["answer"] == tokens[0]


@pytest.mark.asyncio
async def test_stream_invented_fact_is_replaced_before_any_token_is_sent(monkeypatch):
    rag = _wire(monkeypatch, "Refunds are available within 30 days.")
    events = await _collect(rag.answer_question_stream("t", "refund window?", config=CFG, doc_names=DOCS))
    tokens = "".join(e["text"] for e in events if e["type"] == "token")
    assert "30" not in tokens and tokens == "FALLBACK"


def test_conflict_scope_counts_only_relevant_chunks():
    from app.services.rag_service import _relevant_context_size

    ranked = [{"rerank_score": 0.9}, {"rerank_score": 0.2}, {"rerank_score": 0.0004}, {"rerank_score": 0.0001}]
    assert _relevant_context_size(ranked) == 2          # the two junk tail chunks don't count
    assert _relevant_context_size([{"rerank_score": 0.0}]) == 1   # always at least the top chunk
    assert _relevant_context_size([{"score": 0.8}, {"score": 0.7}]) == 2  # no rerank → all count


def test_unrelated_conflict_is_not_reported_for_an_unrelated_question():
    """Trial 3-vs-7-days disagreement must not attach to a question about pricing."""
    chunks = [
        {"document_id": "pri", "text": "The Pro plan costs $49/month and includes 5,000 messages.", "rerank_score": 0.99},
        {"document_id": "t7", "text": "The free trial lasts 7 days for all new signups.", "rerank_score": 0.0003},
        {"document_id": "t3", "text": "The free trial lasts 3 days for all new signups.", "rerank_score": 0.0002},
    ]
    from app.services.rag_service import _relevant_context_size

    assert detect_conflicts(chunks, None, len(chunks))  # sanity: the conflict exists when scoped to everything
    assert detect_conflicts(chunks, None, _relevant_context_size(chunks)) == []
    # …but a trial question keeps it:
    trial_q = [{**chunks[1], "rerank_score": 0.98}, {**chunks[2], "rerank_score": 0.97}, {**chunks[0], "rerank_score": 0.0}]
    assert detect_conflicts(trial_q, None, _relevant_context_size(trial_q))
