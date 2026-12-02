from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
class Settings(BaseSettings):
    DATABASE_URL: str
    SECRET_KEY: str
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # Every authenticated request re-derives its User row from the DB (see
    # auth_service._load_user) — on a remote/high-latency Postgres that round
    # trip alone can dominate a request. Cache it in-process for a few
    # seconds: short enough that a deactivation/profile change is picked up
    # almost immediately (and those mutation sites proactively invalidate
    # their own entry anyway — see auth_service.invalidate_user_cache), long
    # enough to collapse the burst of calls a single onboarding wizard makes.
    AUTH_USER_CACHE_TTL_SECONDS: float = 15.0

    # SQLAlchemy issues a liveness check on every pooled-connection checkout
    # when this is True. Confirmed (2026-08-21 latency audit, live probe
    # against Neon) it adds ~1s on top of an already-expensive checkout in
    # this environment, without catching anything a checkout-time reconnect
    # wouldn't already handle. Keep it True in any environment where stale
    # connections actually surface as errors; False is an explicit,
    # measured trade favoring latency once that's been ruled out.
    DB_POOL_PRE_PING: bool = True

    # Same idea as AUTH_USER_CACHE_TTL_SECONDS, for the public widget's
    # tenant+config lookup by widget API key (app/api/frontend/helpers.py:
    # get_tenant_by_widget_api_key). That lookup sits in front of every
    # single widget request (config load, every chat message, escalate,
    # live-status poll) and measured ~1.5s in the 2026-08-17 latency audit —
    # the highest single fixed cost on the hot path, on a query whose result
    # (tenant + chatbot config) rarely changes between one visitor message
    # and the next.
    WIDGET_TENANT_CACHE_TTL_SECONDS: float = 10.0
    APP_NAME: str = "SecureRAG++"
    DEBUG: bool = False
    # Log every SQL statement SQLAlchemy runs. Off by default — very noisy on startup
    # (the schema-ensure step alone emits hundreds of lines). Independent of DEBUG.
    SQL_ECHO: bool = False

    SMTP_HOST: str = "smtp.gmail.com"
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    EMAILS_FROM_EMAIL: str = ""
    EMAILS_FROM_NAME: str = "SecureRAG++"

    BREVO_API_KEY: str = ""
    RESEND_API_KEY: str = ""
    # Resend requires sending from either its own shared test domain or a
    # domain you've verified by DNS — unlike Brevo, it can't send from an
    # arbitrary address like a Gmail inbox. Defaults to the shared test
    # domain so this works with no DNS setup at all.
    RESEND_FROM_EMAIL: str = "onboarding@resend.dev"

    GOOGLE_CLIENT_ID: str = ""

    OTP_EXPIRE_MINUTES: int = 10
    # Wrong OTP guesses allowed before the code is locked and a new one is
    # required — caps brute-force at 5 tries per issued code.
    OTP_MAX_ATTEMPTS: int = 5
    # Reject widget API calls that carry no Origin header (non-browser callers).
    # Real embeds always send one; this closes the scraped-key quota-burning
    # bypass. Set false only for a trusted non-browser integration.
    WIDGET_REQUIRE_ORIGIN: bool = True

    FRONTEND_URL: str = "http://localhost:5173"
    # Extra browser origins allowed by CORS beyond FRONTEND_URL and the local
    # dev ports — comma-separated (e.g. "https://app.example.com,https://example.com").
    CORS_EXTRA_ORIGINS: str = ""

    @property
    def cors_allowed_origins(self) -> list[str]:
        """The full allow-list: the configured frontend origin, the common
        local dev ports, and any CORS_EXTRA_ORIGINS. Deduplicated, order
        preserved. Driving this from config means production no longer silently
        breaks on a hardcoded localhost-only list."""
        origins = [
            self.FRONTEND_URL,
            "http://localhost:5173",
            "http://localhost:5174",
            "http://localhost:5175",
            "http://localhost:3000",
        ]
        origins += [o.strip() for o in self.CORS_EXTRA_ORIGINS.split(",") if o.strip()]
        seen: set[str] = set()
        return [o for o in origins if o and not (o in seen or seen.add(o))]

    MAX_UPLOAD_SIZE_MB: int = 50
    # Hard ceiling on a whole upload request body (multipart), rejected from
    # Content-Length before buffering. Must exceed the largest plan's per-file
    # cap (100MB) plus room for small batches + overhead.
    MAX_REQUEST_BODY_MB: int = 120
    ALLOWED_MIME_TYPES: str = (
        "application/pdf,"
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document,"
        "text/plain,"
        "text/markdown"
    )

    CRAWL4AI_ENABLED: bool = True
    CRAWL4AI_TIMEOUT: int = 30
    CRAWL4AI_MAX_CONTENT_SIZE_MB: int = 50
    # One browser instance started at app startup and reused for every
    # scrape, instead of launching a fresh headless Chromium per URL — a new
    # browser per scrape is slow and memory-heavy on a single worker. Capped
    # concurrency so N simultaneous scrapes can't open N browser pages at once.
    SCRAPE_MAX_CONCURRENT_PAGES: int = 3
    # Identify honestly first (name + contact URL, per crawler convention)
    # before falling back to a browser-like UA for sites that block any
    # recognizable bot outright — see app/core/scraper.py's _HEADER_PROFILES.
    SCRAPE_BOT_USER_AGENT: str = "NexusBot/1.0 (+https://nexus.app/bot)"
    SCRAPE_ROBOTS_TXT_ENABLED: bool = True
    # How long a domain's robots.txt is trusted before re-fetching.
    SCRAPE_ROBOTS_TXT_CACHE_SECONDS: int = 86400
    # Minimum gap between two requests to the same domain — polite pacing,
    # independent of (and in addition to) the per-request retry backoff below.
    SCRAPE_MIN_REQUEST_INTERVAL_SECONDS: float = 1.0
    # On a 429/503, wait out the Retry-After header (capped at this many
    # seconds) and retry, up to this many times, before giving up on that
    # header profile.
    SCRAPE_MAX_RATE_LIMIT_RETRIES: int = 2
    SCRAPE_RATE_LIMIT_MAX_WAIT_SECONDS: float = 30.0

    # ── Whole-site crawl (app/core/site_crawler.py) ──────────────────────────
    SCRAPE_SITE_CRAWL_ENABLED: bool = True
    # Hard cap per crawl request, independent of the plan's own max_urls —
    # one click must never be able to queue thousands of pages. Discovery
    # runs synchronously in the request (politely paced against the target
    # site), so this also bounds how long that request can take in the
    # worst case (no sitemap, falling back to paced link-following) —
    # kept modest rather than the full plan's own URL quota for that reason.
    SCRAPE_SITE_CRAWL_MAX_PAGES: int = 20
    # Same-domain link-following depth when no sitemap is found.
    SCRAPE_SITE_CRAWL_MAX_DEPTH: int = 2

    # ── Scraped-URL weekly refresh (indexing_service.scrape_refresh_sweep_loop)
    SCRAPE_REFRESH_ENABLED: bool = True
    SCRAPE_REFRESH_INTERVAL_DAYS: int = 7

    # ── OCR for scraped images and scanned PDFs (app/core/ocr.py) ─────────
    # Text that only exists as pixels (a menu photo, a flyer, a scanned
    # brochure) is invisible to retrieval without this. Each image/PDF is one
    # Gemini vision call, billed through the tenant's wallet like any other
    # LLM usage (free while their signup trial lasts), so the per-page image
    # cap below is also a cost cap.
    SCRAPE_OCR_ENABLED: bool = True
    # Any Gemini model that accepts image + PDF input; the lite model reads
    # printed text well and is the cheapest option.
    GEMINI_OCR_MODEL: str = "gemini-flash-lite-latest"
    SCRAPE_OCR_MAX_IMAGES: int = 12          # per scraped page, highest-relevance first
    SCRAPE_OCR_MAX_IMAGE_MB: float = 8.0     # skip larger downloads
    SCRAPE_OCR_MIN_IMAGE_PX: int = 120       # skip icons/tracking pixels (either side smaller)
    SCRAPE_OCR_TIMEOUT_SECONDS: float = 30.0
    SCRAPE_OCR_MAX_OUTPUT_TOKENS: int = 2048
    SCRAPE_OCR_CONCURRENCY: int = 3

    CLOUDINARY_CLOUD_NAME: str = ""
    CLOUDINARY_API_KEY: str = ""
    CLOUDINARY_API_SECRET: str = ""

    FILE_ENCRYPTION_KEY: str = ""

    # ── Post-quantum cryptography (NIST FIPS 203/204 — see app/core/pq_crypto.py)
    # Both features are hybrid (classical crypto always remains underneath) and
    # fully reversible: turning a flag off reverts new operations to classical
    # while everything already produced keeps decrypting/verifying.
    # Generate the four keys with: python scripts/generate_pq_keys.py
    # Hybrid ML-KEM-768 envelope encryption for files at rest.
    PQ_FILE_ENCRYPTION_ENABLED: bool = False
    PQ_KEM_PUBLIC_KEY: str = ""
    PQ_KEM_PRIVATE_KEY: str = ""
    # ML-DSA-44 signatures appended to widget session tokens.
    PQ_WIDGET_TOKEN_SIGNING_ENABLED: bool = False
    PQ_SIG_PUBLIC_KEY: str = ""
    PQ_SIG_PRIVATE_KEY: str = ""

    PINECONE_API_KEY: str = ""
    PINECONE_INDEX_NAME: str = "securerag-documents"

    STRIPE_SECRET_KEY: str = ""
    STRIPE_WEBHOOK_SECRET: str = ""
    STRIPE_PRICE_STARTER: str = ""
    STRIPE_PRICE_GROWTH: str = ""
    STRIPE_PRICE_BUSINESS: str = ""

    # Kept even though the active answer_question() call now uses Gemini —
    # the Anthropic call is commented out in rag_service.py, not deleted, so
    # this setting stays valid if it's ever restored.
    ANTHROPIC_API_KEY: str = ""
    GEMINI_API_KEY: str = ""

    # Model names, not hardcoded in rag_service.py, so a Google-side deprecation
    # (has already happened twice) is an env change, not a code change +
    # redeploy. Both default to "-latest" aliases rather than dated pinned
    # versions (e.g. "gemini-2.5-flash") — on this project's free-tier API
    # key, every dated gemini-2.5-* model 404s as "no longer available to new
    # users" while the alias identifiers work fine, since Google moves what
    # they point to instead of retiring them outright.
    # 2026-08-21 latency audit: on this project's API key, gemini-flash-latest
    # (the heavier model) 503/429'd on ~78% of live calls, so most requests
    # were paying for a failed first attempt before falling back anyway.
    # gemini-flash-lite-latest answered fast and reliably in the same audit,
    # so it's primary now — flash-latest stays as the fallback rather than
    # being dropped, in case the lite model degrades or its quota tightens.
    GEMINI_ANSWER_MODEL: str = "gemini-flash-lite-latest"
    GEMINI_FALLBACK_MODELS: str = "gemini-flash-latest"  # comma-separated, tried in order

    # Fixed independently of GEMINI_ANSWER_MODEL/GEMINI_MODEL_CHAIN — the
    # background sentiment/topic classifier (rag_service.classify_
    # conversation_turn) always wants the lighter model regardless of which
    # one is primary for answering. Confirmed live: the heavier model spends
    # an unpredictable chunk of its output budget on internal "thinking"
    # tokens before any visible text, truncating this short reply at
    # MAX_TOKENS with empty/partial text. Previously this used
    # GEMINI_MODEL_CHAIN[-1] as a stand-in for "the lite model" — that broke
    # silently the moment the answer chain's order changed, which is exactly
    # what just happened above.
    GEMINI_CLASSIFICATION_MODEL: str = "gemini-flash-lite-latest"

    # Platform-owner-controlled provider fallback order — NOT per-tenant.
    # A tenant's own selected provider (app/models/tenant_settings.py) is
    # tried first; if every model in that provider's own chain fails, the
    # router falls through to this chain before giving up entirely. With
    # the default single entry, the router reproduces the pre-refactor
    # Gemini-only retry behavior exactly.
    LLM_PROVIDER_CHAIN: str = "gemini"  # comma-separated, e.g. "gemini,anthropic"

    # Externalized rather than hardcoded (the pre-refactor commented-out
    # Anthropic block had "claude-sonnet-5" baked into the code) — same
    # reasoning as GEMINI_ANSWER_MODEL: a provider-side rename shouldn't
    # need a redeploy.
    ANTHROPIC_ANSWER_MODEL: str = "claude-sonnet-5"
    ANTHROPIC_REQUEST_TIMEOUT_SECONDS: float = 20.0

    # $ per 1M tokens, "provider:model:input_price:output_price" entries,
    # comma-separated. Every provider/model this build can route to needs
    # a real entry here — there is no "$0, skip billing" branch in code;
    # the only free usage in the system is the signup trial (a separate
    # message/day counter, not a pricing lookup). Confirm these numbers
    # against each provider's current pricing page before relying on them
    # for real billing — they are config, not verified-at-write-time facts.
    LLM_PRICING_TABLE: str = (
        "gemini:gemini-flash-lite-latest:0.10:0.40,"
        "gemini:gemini-flash-latest:0.30:2.50,"
        "anthropic:claude-sonnet-5:3.00:15.00"
    )

    # ── Prepaid wallet + one-time signup trial ──────────────────────────
    # There is no permanent free tier — see NexusContext plan doc
    # i-want-to-implement-floofy-hickey.md section C. A new tenant gets a
    # small, one-time, non-renewing trial on the platform default provider
    # only (message count AND day window, whichever hits first); once it
    # ends, every provider — including the default — draws real $ from the
    # tenant's wallet at raw cost * WALLET_MARKUP_MULTIPLIER.
    TRIAL_MESSAGE_LIMIT: int = 50
    TRIAL_DURATION_DAYS: int = 3
    WALLET_MARKUP_MULTIPLIER: float = 1.30
    WALLET_LOW_BALANCE_ALERT_THRESHOLD_USD: float = 2.0

    # One-time rollout migration credit for tenants that already existed
    # before this feature shipped — without it, their trial's day-cap fails
    # on their very first post-rollout message (their signup date is
    # already older than TRIAL_DURATION_DAYS) with balance_usd=0, which
    # would silently break every existing tenant's chatbot the moment this
    # deploys. See ensure_frontend_schema()'s migration backfill, guarded by
    # LLM_BILLING_MIGRATION_CUTOFF so it only ever applies once, to tenants
    # that existed before that fixed date — never to a real new signup.
    EXISTING_TENANT_MIGRATION_CREDIT_USD: float = 5.0
    LLM_BILLING_MIGRATION_CUTOFF: str = "2026-08-25"

    # Hard per-attempt ceiling on a Gemini generation call. Without this, a
    # stalled upstream request blocks the whole retry chain from ever
    # reaching the fallback model within a reasonable time — confirmed live
    # (2026-08-17 latency audit): one gemini-flash-lite-latest call hung for
    # 90s with nothing timing it out. Comfortably above the ~5-15s a healthy
    # call actually takes (per that same audit) so this only fires on a
    # genuine stall, not normal variance.
    GEMINI_REQUEST_TIMEOUT_SECONDS: float = 20.0

    # End-to-end budget for one answer across every provider/model retry in
    # app/services/llm/router.py. Without it a bad upstream day stacked the
    # per-attempt timeout (lite 20s → flash 20s → flash again 20s) into a
    # 65-second wait before the user saw an error. Attempts that can't start
    # within the budget are skipped; the last attempt gets only the time left.
    LLM_TOTAL_BUDGET_SECONDS: float = 40.0

    # Redis — optional. When set (e.g. redis://localhost:6379/0), it backs the
    # rate limiter and the query-embedding cache with shared, restart-surviving
    # state across workers. When empty, both fall back to per-process in-memory
    # behaviour, so local dev needs no Redis running.
    REDIS_URL: str = ""
    # TTL for a cached query embedding (seconds). 24h by default — the embedding
    # of a given query never changes, so this only bounds memory growth.
    EMBED_CACHE_TTL_SECONDS: int = 86400

    RAG_CHUNK_SIZE: int = 500
    RAG_CHUNK_OVERLAP: int = 50
    # Chunks fed into the answer prompt. Was 3. Knowledge bases built from
    # short documents / FAQ-style text chunk into ONE-SENTENCE passages, and the
    # reranker scores such fragments poorly (a chunk that directly answers
    # "who do I contact for a refund?" was ranked 3rd at 0.003), so 3 chunks
    # (~300 chars of context) routinely missed the answering sentence. 4 keeps
    # the prompt small but gives the answer one more chance to be present.
    RAG_SEARCH_TOP_K: int = 4
    # A widget conversation that has been idle longer than this auto-splits: the
    # next message starts a fresh conversation instead of appending to the old
    # one. Prevents unrelated chats (and, on a shared device, different people)
    # from being merged into a single conversation thread.
    WIDGET_CONVERSATION_IDLE_MINUTES: int = 30
    # Minimum cosine score a dense match must clear inside hybrid retrieval's
    # vector branch before it's fused with keyword results (see hybrid_search).
    RAG_MIN_VECTOR_SCORE: float = 0.30
    # Toggle hybrid (vector + keyword) retrieval. When off, retrieval is the
    # original pure-vector path, which uses RAG_MIN_RELEVANCE_SCORE below.
    RAG_HYBRID_SEARCH: bool = True
    # Below this cosine similarity, the top retrieved chunk (pure-vector path) is
    # treated as "not actually relevant" — same fallback path as zero chunks
    # (see _prepare_generation) instead of handing the LLM a best-effort context
    # it has to independently judge as off-topic.
    RAG_MIN_RELEVANCE_SCORE: float = 0.75
    # Two-stage retrieval: pull a wider candidate pool from hybrid search,
    # then rerank it down to RAG_SEARCH_TOP_K with Pinecone's hosted reranker
    # (same API key as embeddings — no extra credential). Costs one extra
    # inference round trip (~200-400ms) per question but picks noticeably
    # better chunks once a tenant's corpus outgrows a handful of documents.
    # Only engages when the fused pool is bigger than top_k; any rerank
    # failure falls back to the fused RRF order, never to an error.
    RAG_RERANK_ENABLED: bool = True
    RAG_RERANK_CANDIDATES: int = 20
    RAG_RERANK_MODEL: str = "bge-reranker-v2-m3"
    # Clarify band: when the reply's confidence lands in
    # [confidenceThreshold, confidenceThreshold + RAG_CLARIFY_BAND) — sure
    # enough not to refuse, not sure enough to answer — the bot asks ONE
    # short clarifying question instead of answering or escalating.
    # Default OFF: a free-form clarifying question invented options the knowledge
    # base never mentions ("live chat, email, or phone?", "which plan?"). A
    # borderline match now goes to the grounded generator, which either answers
    # from the context or abstains ([NO_ANSWER]). If re-enabled, the clarify
    # question is constrained to the retrieved context (see _generate_clarify_question).
    RAG_CLARIFY_ENABLED: bool = False
    RAG_CLARIFY_BAND: int = 15
    # Pre-generation confidence (app/services/confidence.py:compute_pregen_confidence):
    #   S = sigmoid(B0 + B1·top_rerank + B2·(top1 - top2) + B3·coverage)
    # computed from retrieval scores BEFORE the LLM is called, so weak evidence
    # is refused/clarified without a generation. The model's self-reported
    # CONFIDENCE line is no longer requested. B0..B3 are hand-set defaults —
    # UNCALIBRATED until fitted offline with scripts/fit_confidence.py on the
    # labelled CSV from scripts/evaluate_rag.py --csv; paste fitted values here.
    # RAG_PREGEN_CONF_ENABLED=False gates (still before the LLM call) on the
    # old hand-weighted retrievalConfidence formula instead of the sigmoid.
    RAG_PREGEN_CONF_ENABLED: bool = True
    # PROVISIONAL (2026-11-25): set from live-measured feature ranges on a tiny
    # (3-chunk) knowledge base — in-scope questions scored top_rerank 0.78-0.84 /
    # gap 0.03-0.08, off-topic 0.70-0.78 / gap < 0.035. The first guess
    # (-4, 6, 1.5, 1.5) put EVERYTHING in the clarify band (65-69). Coverage is
    # weighted 0 because with <= 3 retrieved chunks it carries no signal. These
    # are NOT fitted — replace with scripts/fit_confidence.py output.
    # DEPRECATED: B0..B3 are no longer used by compute_pregen_confidence (see
    # "Evidence gate v2" below). Kept only because scripts/fit_confidence.py
    # still reads them.
    RAG_CONF_B0: float = -19.0
    RAG_CONF_B1: float = 25.0
    RAG_CONF_B2: float = 10.0
    RAG_CONF_B3: float = 0.0
    # ── Evidence gate v2 (replaces the hand-set sigmoid above) ───────────────
    # The cross-encoder's score is near-binary (relevant ≈ 0.9, irrelevant ≈
    # 0.000) and scores conversational / typo'd / short questions at 0.1-0.5
    # even when the right chunk is ranked first. A hard cliff at ~0.76 therefore
    # refused good answers. The gate is now a LOOSE floor on the logit of the
    # top rerank score: confidence = 100·sigmoid(SLOPE·(logit(top) − logit(MIDPOINT))).
    # MIDPOINT is the rerank score that maps to confidence 50 ("some evidence");
    # it is deliberately low. The grounded prompt + [NO_ANSWER] marker + the
    # code-level grounding check below are what actually prevent wrong answers.
    RAG_EVIDENCE_MIDPOINT: float = 0.02
    RAG_EVIDENCE_SLOPE: float = 1.2
    # When no rerank score exists (reranker failed / timed out) the raw cosine
    # (multilingual-e5 compresses it into ~0.69-0.87) and ts_rank are NOT usable
    # as absolute evidence, so the gate stays neutral and lets the grounded
    # generator decide. Must be >= threshold + clarify band to pass the gate.
    RAG_NO_RERANK_CONFIDENCE: int = 70
    # Rerank any candidate pool of at least this many chunks. It used to run only
    # when the pool was LARGER than top_k, so small knowledge bases skipped the
    # reranker and fell onto a formula that could never clear the threshold.
    RAG_RERANK_MIN_POOL: int = 2
    # Grounded generation: the model must answer ONLY from the retrieved context
    # and reply with RAG_NO_ANSWER_MARKER when the context does not contain the
    # answer; the marker becomes the tenant's fallback message.
    RAG_STRICT_GROUNDING: bool = True
    RAG_NO_ANSWER_MARKER: str = "[NO_ANSWER]"
    # Deterministic post-check: every number / email / URL in the answer must
    # appear in the retrieved context (or the user's own question / a cited
    # document name), otherwise the answer is replaced by the fallback.
    RAG_GROUNDING_CHECK: bool = True
    # NOTE: because the guard needs the whole answer, streaming replies are held
    # until generation finishes and are then sent as a single token event
    # (see answer_question_stream). This is intentional and not configurable:
    # streaming an answer the guard would later reject cannot be undone.
    # A short message (<= this many words) in a chat that already has history
    # is a follow-up ("yes", "tell me more") — retrieval on it alone is weak
    # by nature, so the pre-gate never refuses it.
    RAG_FOLLOWUP_MAX_WORDS: int = 6
    # Cross-document conflict detection (see app/services/confidence.py):
    # retrieved chunks are compared for numeric contradictions and the score
    # distribution's entropy; detected conflicts are disclosed in the answer
    # rather than silently resolved. Tenant-boundary-aware by construction —
    # retrieval is already namespace-scoped, so chunks compared here can only
    # ever belong to one tenant.
    RAG_CONFLICT_DETECTION_ENABLED: bool = True
    # Also compare near-identical statements *within* one document (reported
    # with scope="intra_document"; disclosure-only, never affects the gate).
    RAG_CONFLICT_INTRA_DOCUMENT: bool = True
    # Confirm heuristic *semantic* (polarity/antonym) candidates with one
    # cheap classification call per pair, cached in Redis for a week. Numeric
    # and date conflicts are exact and never use a model. Off → candidates
    # are disclosed as "possible" disagreements without confirmation.
    RAG_CONFLICT_LLM_VERIFY: bool = True
    RAG_CONFLICT_LLM_MAX_PAIRS: int = 3
    RAG_CONFLICT_MAX_REPORTED: int = 5
    # How many reranked candidates (≥ RAG_SEARCH_TOP_K) are scanned for
    # contradictions with the top-k context. Two versions of one policy rank
    # next to each other and only one fits in top-k; scanning a short tail
    # lets the resolver swap in the current one. Same single rerank call.
    RAG_CONFLICT_SCAN_POOL: int = 8
    # A conflict is only worth reporting when one side is a chunk that actually
    # matched the question. Chunks whose rerank score is below this floor still
    # fill the context window (top_k) but do not count as "in context" for
    # conflict scoping — otherwise an unrelated pair (trial length 3 vs 7 days)
    # was disclosed under every answer once a stray chunk landed in the top-k.
    RAG_CONFLICT_RELEVANCE_FLOOR: float = 0.01
    # What to do when a cross-document conflict relevant to the question
    # cannot be resolved from admin-verified metadata
    # (app/services/conflict_resolution.py):
    #   disclose — generate, then guarantee (in code, not just by prompt) that
    #              the reply presents both positions with their sources
    #   handoff  — skip generation and hand off to a human (falls back to
    #              refuse when the tenant has handoff disabled)
    #   refuse   — skip generation and return the tenant's fallback message
    RAG_UNRESOLVED_CONFLICT_ACTION: str = "disclose"

    # ── Small-talk gate (see app/services/small_talk_gate.py) ───────────────
    # A plain greeting/pleasantry ("hi", "thanks") needs no knowledge-base
    # lookup, but without this it still pays the full retrieval cost —
    # embedding, Pinecone, Postgres hybrid search, rerank, and conflict
    # detection — before the model ever sees it. When this gate matches,
    # all of that is skipped and the model is asked directly, with no
    # CONTEXT block. Conservative by construction: anything not an
    # unambiguous greeting/pleasantry falls through to the normal pipeline
    # — a missed real question is worse than an occasional wasted retrieval.
    RAG_SMALL_TALK_GATE_ENABLED: bool = True
    # For a short message the free regex pass doesn't catch, confirm with
    # one cheap classification call (same lite model as sentiment tagging)
    # before skipping retrieval. Off → only the free regex pass runs.
    RAG_SMALL_TALK_LLM_CHECK: bool = True

    # ── Audit trail & response traceability (see app/services/audit_service.py,
    # app/services/trace_service.py, app/core/audit_middleware.py) ──────────
    # Every mutating dashboard/API request plus explicit auth events are
    # recorded in audit_logs (hash-chained per tenant, UPDATE/DELETE blocked
    # by a trigger). Every generated reply is recorded in answer_traces.
    AUDIT_ENABLED: bool = True
    # Rows older than this are purged by the daily retention sweep (the only
    # path allowed to delete from audit_logs). 0 disables purging.
    AUDIT_RETENTION_DAYS: int = 365
    TRACE_RETENTION_DAYS: int = 180
    # Cap on the chunk snippet kept in a trace; the full text stays in
    # document_chunks and is recoverable by document_id + chunk_id.
    TRACE_SNIPPET_CHARS: int = 300

    # Background-job recovery: how long a document may sit in "processing"
    # before a startup sweep assumes the worker died and reschedules it.
    INDEXING_STALE_MINUTES: int = 15

    # How long an Open/Handed-off conversation may sit with no new message
    # before a recurring sweep auto-closes it — otherwise nothing ever marks
    # a conversation Resolved except an agent doing it by hand, so an
    # abandoned/unanswered chat (or a stray test message) stays "open"
    # forever and the inbox only ever grows.
    CONVERSATION_AUTO_RESOLVE_DAYS: int = 7

    # How long a soft-deleted conversation stays recoverable before
    # trash_purge_loop() (app/services/conversation_service.py) hard-deletes it.
    CONVERSATION_TRASH_RETENTION_DAYS: int = 3

    # Presence (live-agent-handoff). The dashboard pings roughly every 20s
    # while open (Frontend/src/api/presence.api.ts) — this window needs
    # enough margin over that interval that one dropped ping doesn't flip an
    # owner to "offline" (a laptop going to sleep or losing network is what
    # should actually flip it, not one missed request).
    PRESENCE_ONLINE_WINDOW_SECONDS: int = 60

    # How long the widget shows "connecting..." after a visitor escalates
    # before falling back to "no one's available right now" — real people
    # don't respond in 20s, but a visitor shouldn't wait indefinitely either.
    LIVE_JOIN_TIMEOUT_SECONDS: int = 90

    # How recently the widget must have polled/messaged for the visitor to
    # still count as "here" — gates whether an owner is allowed to join a
    # waiting chat. Deliberately generous (minutes, not seconds): a
    # backgrounded browser tab (visitor switched to another tab) gets its
    # JS timers throttled or fully paused by the browser, so the poll that
    # refreshes this can silently stall for well over a minute during
    # completely normal tab-switching — not just when the chat is actually
    # abandoned. A short window (originally 45s) was mistaking that for the
    # visitor having left. See the widget's visibilitychange handler
    # (WidgetPage.tsx), which also fires an immediate poll the moment the
    # tab regains focus, to recover from this faster than waiting for the
    # next scheduled tick.
    VISITOR_PRESENCE_WINDOW_SECONDS: int = 180

    # Message-text retention (manual, admin-triggered — not a recurring
    # sweep; see NexusContext/LIVE_AGENT_HANDOFF_PLAN.md gap #4). Only
    # applies to Resolved conversations — Open/Handed-off ones are either
    # still active or will auto-resolve via CONVERSATION_AUTO_RESOLVE_DAYS
    # first, which is what actually makes them eligible. The parent
    # Conversation row (and its summary columns) is never deleted by this —
    # only the ConversationMessage rows, so Overview stats stay accurate
    # without keeping transcript text around indefinitely.
    MESSAGE_RETENTION_DAYS_BOT_ONLY: int = 30
    MESSAGE_RETENTION_DAYS_AGENT_INVOLVED: int = 365

    # FAQ entries (question + answer pairs added directly, no file involved).
    FAQ_QUESTION_MAX_LEN: int = 500
    FAQ_ANSWER_MAX_LEN: int = 5000

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        # A .env legitimately carries variables this branch doesn't define —
        # keys for features on other branches (e.g. the post-quantum work),
        # or deployment-only settings. pydantic-settings' default `forbid`
        # turns every such key into a startup crash; ignore them instead.
        extra="ignore",
    )

    @property
    def GEMINI_MODEL_CHAIN(self) -> list[str]:
        """GEMINI_ANSWER_MODEL first, then each GEMINI_FALLBACK_MODELS entry,
        skipping blanks/duplicates. Shared by rag_service.py's retry loop and
        its startup reachability check, so the parsing logic lives once."""
        chain = [self.GEMINI_ANSWER_MODEL]
        for name in self.GEMINI_FALLBACK_MODELS.split(","):
            name = name.strip()
            if name and name not in chain:
                chain.append(name)
        return chain

    @property
    def LLM_PROVIDER_CHAIN_LIST(self) -> list[str]:
        """LLM_PROVIDER_CHAIN parsed the same "skip blanks/dedupe" way as
        GEMINI_MODEL_CHAIN — shared by app/services/llm/router.py and its
        startup reachability check."""
        chain: list[str] = []
        for name in self.LLM_PROVIDER_CHAIN.split(","):
            name = name.strip()
            if name and name not in chain:
                chain.append(name)
        return chain

    @model_validator(mode="after")
    def _validate_chunk_overlap(self) -> "Settings":
        if self.RAG_CHUNK_OVERLAP >= self.RAG_CHUNK_SIZE:
            raise ValueError(
                f"RAG_CHUNK_OVERLAP ({self.RAG_CHUNK_OVERLAP}) must be smaller than "
                f"RAG_CHUNK_SIZE ({self.RAG_CHUNK_SIZE}); otherwise chunking degrades "
                "to near-1-token steps."
            )
        if self.PQ_FILE_ENCRYPTION_ENABLED and not (
            self.PQ_KEM_PUBLIC_KEY and self.PQ_KEM_PRIVATE_KEY
        ):
            raise ValueError(
                "PQ_FILE_ENCRYPTION_ENABLED is on but PQ_KEM_PUBLIC_KEY/"
                "PQ_KEM_PRIVATE_KEY are not set — run scripts/generate_pq_keys.py "
                "and add the printed values to .env, or turn the flag off."
            )
        if self.PQ_WIDGET_TOKEN_SIGNING_ENABLED and not (
            self.PQ_SIG_PUBLIC_KEY and self.PQ_SIG_PRIVATE_KEY
        ):
            raise ValueError(
                "PQ_WIDGET_TOKEN_SIGNING_ENABLED is on but PQ_SIG_PUBLIC_KEY/"
                "PQ_SIG_PRIVATE_KEY are not set — run scripts/generate_pq_keys.py "
                "and add the printed values to .env, or turn the flag off."
            )
        return self

settings = Settings()
