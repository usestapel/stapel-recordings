"""Settings namespace for stapel-recordings.

All configuration is read through ``recordings_settings`` (lazily, at call
time) — never via module-level ``os.getenv`` (values would freeze at import).
Resolution order per key: ``settings.STAPEL_RECORDINGS`` dict -> flat Django
setting of the same name -> environment variable -> default below.

Dotted-path keys listed in ``import_strings`` are resolved with
``import_string`` — the fork-free escape hatch for swappable behavior
(the STORAGE / NORMALIZER strategies and the PIPELINE_RESOLVER seam).

The flagship extension point is the **pipeline**: an ordered list of stage
names (``PIPELINE``) run by a generic driver over an open stage registry
(``STAGES`` overlay + ``register_stage`` runtime API). Reorder, subset,
insert or replace stages without forking. See MODULE.md.
"""
from stapel_core.conf import AppSettings

#: Default pipeline: the five built-in stages in canonical order. Hosts
#: override with STAPEL_RECORDINGS["PIPELINE"] (reorder / subset / extend)
#: or a PIPELINE_RESOLVER for runtime/per-recording definitions. ``embed``
#: is a no-op unless the opt-in vector app is installed AND enabled (the
#: DiarizeStage pattern) — its presence costs nothing.
DEFAULT_PIPELINE = ("convert", "transcribe", "diarize", "merge", "embed")

#: Defaults for the opt-in vector/search layer (``stapel_recordings.vector``
#: app + the ``[vector]`` extra). One nested block, not top-level keys: the
#: whole layer is optional and everything in here is tuning for it. Hosts
#: override any subset — :func:`vector_config` merges their block over these
#: defaults (one level deep for the nested dicts), so a host sets only what
#: it changes. Know-how (which embedding model, chunking, ranking weights)
#: deliberately stays host-side via this block.
DEFAULT_VECTOR = {
    # Master switch for the embed stage. The stage additionally requires
    # "stapel_recordings.vector" in INSTALLED_APPS — without both it is a
    # no-op (checked: W006 warns on ENABLED without the app).
    "ENABLED": False,
    # Embedding dimensionality — must match what llm.embed returns for the
    # chosen MODEL. Read by the vector app's models AND its migration, so
    # set it before the first migrate; changing it later means a host-side
    # migration + re-embed.
    "DIM": 1536,
    # Embedding model name forwarded to llm.embed ("" = agent default) and
    # stored on every embedding row. Pin it to make re-embeds per model
    # explicit.
    "MODEL": "",
    # Optional provider override forwarded to llm.embed ("" = agent default).
    "PROVIDER": "",
    # Vector arm: restrict ANN candidates to rows stamped with the model
    # that embedded the query (the model llm.embed REPORTS, not the MODEL
    # pin above — they can differ in spelling, and "" means "agent
    # default"). Vectors from two models are two incomparable spaces of
    # the same width; mixing them makes cosine ranking silently garbage.
    # Set False only to deliberately search across models (e.g. mid
    # re-embed) — the reindex path is the `recordings_reembed` command.
    "SEARCH_MODEL_FILTER": True,
    # Texts per llm.embed call.
    "BATCH_SIZE": 64,
    # Optional SECOND bound on a batch: split it once the accumulated text
    # reaches this many characters (0 = count only, the historical
    # behaviour). It exists because BATCH_SIZE is the wrong unit for the
    # limit real embedding servers actually enforce. A text-embeddings
    # server caps a batch in TOKENS (TEI's `--max-batch-tokens`), so a
    # batch size tuned for 37-character utterances refuses the same number
    # of 600-character windows — and refuses it as a dropped connection,
    # which the embed stage can only read as a transient failure, retry,
    # and eventually park in the DLQ. Anything that changes the size of the
    # embedded unit (SEGMENT_SCHEME above, a longer summary chunk) walks
    # into that, so the bound belongs next to the unit, not in a host's
    # memory. Set it to roughly `max_batch_tokens * chars_per_token`, with
    # room to spare.
    "BATCH_MAX_CHARS": 0,
    # timeout_seconds forwarded to llm.embed.
    "TIMEOUT_SECONDS": 120,
    # Recording summaries are chunked to this many characters before
    # embedding (0 = never chunk); consecutive chunks overlap by
    # SUMMARY_CHUNK_OVERLAP characters.
    "SUMMARY_CHUNK_CHARS": 2000,
    "SUMMARY_CHUNK_OVERLAP": 200,
    # Which embedded unit the vector arm searches: "segment" (one row per
    # STT utterance — the historical scheme) or "window" (consecutive
    # utterances grouped into answer-sized passages carrying speaker and
    # timestamps; see SEGMENT_WINDOW below). Rows are STAMPED with the
    # scheme that produced them, so both can coexist in the table and the
    # switch is one setting in either direction — build the new scheme with
    # `manage.py recordings_reembed --scheme window`, flip this key when
    # the eval says it is better, flip it back if it is not.
    "SEGMENT_SCHEME": "segment",
    # Windowing parameters for the "window" scheme. An STT utterance is a
    # sentence fragment (median 37 characters on a real deployment) — too
    # small to contain an answer and too small for an embedding to mean
    # much. Consecutive utterances of one recording are packed to
    # TARGET_CHARS and never exceed MAX_CHARS; OVERLAP_CHARS of the
    # previous window's tail is carried into the next so an answer split
    # across a boundary survives. Each window is rendered with a
    # "[mm:ss Speaker]" prefix per utterance, so the retrieved passage
    # carries who said it and when.
    "SEGMENT_WINDOW": {
        "TARGET_CHARS": 600,
        "MAX_CHARS": 800,
        "OVERLAP_CHARS": 100,
    },
    # HNSW parameters. M / EF_CONSTRUCTION are BUILD-time (read by the
    # vector app's migration at migrate time). The rest are QUERY-time and
    # exist because an ANN index scan and a tenant predicate do not
    # compose: the workspace filter is applied AFTER the index scan, so a
    # tenant holding a few percent of the corpus loses nearly all of its
    # candidates to the post-index filter and the vector arm silently
    # under-returns (measured: 0 rows for a LIMIT 5 query over a workspace
    # with 234 eligible rows).
    #
    # ITERATIVE_SCAN is the real fix and needs pgvector >= 0.8:
    # "relaxed_order" (the default here) lets the scan resume until the
    # LIMIT is satisfied, bounded by MAX_SCAN_TUPLES; results come back
    # slightly out of distance order, which the arm re-sorts. Set
    # "strict_order" for in-index ordering at some recall cost, or "" to
    # leave the server's setting alone. On pgvector < 0.8 the setting does
    # not exist and the arm falls back to widening EF_SEARCH by the
    # tenant's measured share of the corpus.
    #
    # EF_SEARCH 0 = derive it (max of the server default and a small
    # multiple of the fetch size), capped at EF_SEARCH_MAX. Pin a number to
    # take manual control.
    "HNSW": {
        "M": 16,
        "EF_CONSTRUCTION": 64,
        "EF_SEARCH": 0,
        "EF_SEARCH_MAX": 1000,
        "ITERATIVE_SCAN": "relaxed_order",
        "MAX_SCAN_TUPLES": 20000,
    },
    # Postgres FTS config per recording language, keyed on the ISO 639-1
    # subtag. Recording languages are NORMALIZED before this lookup —
    # regional subtags are dropped and ISO 639-2/3 codes (which is what
    # speech-to-text providers emit: "rus", "eng", "spa", "zho") are mapped
    # to their 639-1 equivalent, so a host keys this map on one alphabet
    # only. Anything still unmapped falls back to FTS_FALLBACK_CONFIG.
    "FTS_CONFIGS": {
        "en": "english", "de": "german", "fr": "french", "es": "spanish",
        "it": "italian", "pt": "portuguese", "nl": "dutch", "ru": "russian",
    },
    "FTS_FALLBACK_CONFIG": "simple",
    # How the query string becomes a tsquery on the text arm:
    #   "plain"     — plainto_tsquery: every term must be present (AND).
    #                 Precise; a question-shaped query usually matches
    #                 nothing, so the arm contributes nothing to fusion.
    #   "websearch" — websearch_to_tsquery: quoted phrases and -exclusion,
    #                 still AND between the remaining terms.
    #   "any"       — the terms OR'd together, ranked by ts_rank. Recall
    #                 over precision; ranking, not filtering, decides.
    # Whatever the shape, the arm now applies a REAL match predicate
    # (tsvector @@ tsquery) — ts_rank is a ranking function and answers
    # 1e-20, not 0, for a multi-term query that matches nothing, so it can
    # never be used as one.
    "FTS_SEARCH_TYPE": "plain",
    # Hybrid search: reciprocal-rank fusion. score(hit) = Σ over arms of
    # WEIGHT_arm / (RRF_K + rank_arm). ARM_LIMIT caps how many candidates
    # each arm contributes before fusion.
    "RRF_K": 60,
    "RRF_WEIGHTS": {"text": 1.0, "vector": 1.0},
    "ARM_LIMIT": 50,
    # Optional LLM rerank pass over search results (any mode — applied
    # post-fusion / post-text-ranking). The top TOP_K hits' segment texts
    # are sent to the ``llm.rerank`` comm Function (stapel-agent >= 0.5)
    # and that block is re-ordered by rerank score; hits beyond TOP_K keep
    # their prior order after it. TOP_N is forwarded to the provider
    # (score only the N best; 0 = score everything). FAIL_OPEN: True →
    # a rerank failure logs a warning and returns the un-reranked order;
    # False → VectorSearchUnavailable. Note: segment texts DO go to the
    # rerank provider — same trust boundary as llm.transcribe/summarize.
    "RERANK": {
        "ENABLED": False,
        "PROVIDER": "",
        "TOP_K": 50,
        "TOP_N": 20,
        "TIMEOUT_SECONDS": 60,
        "FAIL_OPEN": True,
    },
    # ── Question answering over transcripts (vector/qa.py) ────────────
    # How long to WAIT for llm.complete. Without an explicit argument the
    # call falls back to FUNCTION_TIMEOUT (default 5s), which a real answer
    # over eight excerpts won't fit in. 120s leaves headroom while staying
    # bounded — a human is waiting on an open page behind this call.
    "QA_TIMEOUT_SECONDS": 120,
    # Model size for the answer (llm.complete alias: small|medium|large).
    # medium, not large: answering from eight retrieved excerpts is reading
    # with citation, not reasoning, so large buys cost, not quality. Hosts
    # that disagree change one line.
    "QA_MODEL": "medium",
    # Optional provider pin ("" = the agent's default).
    "QA_PROVIDER": "",
    # Cap on a SINGLE excerpt in the prompt. This exists for transport, not
    # taste: llm.complete goes through comm, NATS caps messages at 1 MiB,
    # and going over loses work that's already been done (and paid for).
    "QA_CONTEXT_CHARS": 1200,
}

#: AppSettings-shaped literal dict (capability-config.md §2): a top-level
#: DEFAULTS lets the capabilities.json emitter introspect axis keys/kinds
#: without re-parsing the AppSettings() call.
DEFAULTS = {
        # ── Pipeline (flagship extension point) ──────────────────────
        # Ordered stage-name list run by the generic driver. A host can
        # reorder, drop (e.g. skip "diarize") or insert stages (e.g. a
        # "redact_pii" before "merge") purely by changing this list.
        "PIPELINE": list(DEFAULT_PIPELINE),
        # Overlay of custom/replacement stage handlers: {name: dotted-path}.
        # Merge-over-builtins semantics; a value of None removes a built-in.
        "STAGES": {},
        # Resolver seam: dotted path to ``(recording) -> list[str]``. The
        # default returns the PIPELINE setting; point it at a DB / per-
        # workspace source to let operators edit pipelines at runtime.
        "PIPELINE_RESOLVER": "stapel_recordings.pipeline.default_pipeline_resolver",

        # ── Storage seam (single strategy, replace) ──────────────────
        # Dotted path to a RecordingStorage implementation. Default is a
        # Django-storage backend (works with any DEFAULT_FILE_STORAGE);
        # swap for the bundled S3/MinIO backend or your own.
        "STORAGE": "stapel_recordings.storage.DjangoStorageBackend",
        "STORAGE_PREFIX": "recordings",

        # ── Audio normalization seam (single strategy, replace) ──────
        # Dotted path to ``(src_path, dst_path) -> float|None`` returning
        # duration seconds. Default shells out to ffmpeg; a passthrough is
        # provided for environments without ffmpeg / for tests.
        "NORMALIZER": "stapel_recordings.normalize.ffmpeg_normalize",
        # The executables ffmpeg_normalize shells out to, and the timeout on
        # a single call. Settings, not `os.environ` read at import: these
        # are argv[0] of a subprocess run over user-supplied media, so
        # "which binary" is a trust decision and does not belong to whatever
        # happens to be exported in the pod (hence `no_env` below too). A
        # name is resolved on PATH; give an absolute path to pin it.
        "FFMPEG_BIN": "ffmpeg",
        "FFPROBE_BIN": "ffprobe",
        "FFMPEG_TIMEOUT_SECONDS": 30 * 60,

        # ── Audio-only ingest: what this module KEEPS ────────────────
        # This is an audio service. A container is transport: its audio
        # track is extracted, downmixed to mono and stored, and the
        # container itself is deleted, whatever its size, whether or not it
        # carried video — unless some of its audio may not have been
        # extracted (MODULE.md, "When the upload is kept"). Turning this off is a documented
        # exception for a host that genuinely wants the originals it was
        # sent; it is not the shape this module is designed around, and
        # with it off the accepted-upload ceiling drops to what the host is
        # willing to STORE (see MAX_UPLOAD_BYTES below).
        "AUDIO_ONLY_INGEST": True,
        # A refused MP4/M4A whose index was cut off is processed as far as
        # its audio can be located and strictly decodes; the recording says
        # so in ``partial_source`` and keeps the upload.
        "SALVAGE_DAMAGED_SOURCE": True,
        # The stored object's profile. Mono, because these are recordings
        # of speech and every downstream consumer (STT, diarization,
        # embeddings) reads a single mixed track — the module has downmixed
        # to mono since its first release, so this names an existing
        # invariant rather than introducing one. A host whose provider
        # separates speakers BY CHANNEL sets AUDIO_CHANNELS = 2 and pays
        # for it in stored bytes.
        "AUDIO_CHANNELS": 1,
        # 16 kHz: the sample rate every speech model this module talks to
        # works at. Higher rates cost bytes and buy nothing for speech.
        "AUDIO_SAMPLE_RATE": 16000,
        # "opus" (Ogg/Opus, the default) or "wav" (16-bit PCM). Opus at
        # 24 kbps mono is ~10.8 MB per hour against PCM's ~115 MB — the
        # difference between a storage bill that scales with hours of
        # speech and one that scales with what a user recorded on. Every
        # STT provider this module delegates to accepts Ogg/Opus; a host
        # whose provider does not sets "wav".
        "AUDIO_CODEC": "opus",
        # Opus target bitrate. 24 kbps mono is transparent for speech at
        # 16 kHz; 16 kbps still transcribes, 32 kbps is the ceiling worth
        # paying for. Ignored for "wav".
        "AUDIO_BITRATE_BPS": 24000,
        # ── S3/MinIO call timeouts ────────────────────────────────────
        # The bare botocore defaults (connect 60s, read 60s, five retries)
        # turn an unreachable store into near-five-minutes of SILENCE
        # instead of an error: the HTTP worker sits busy and the user just
        # sees a spinner.
        #
        # These values are deliberately tight: presigning is local and
        # instant, while list/upload hit the store over the network. A
        # fast failure beats a wait that never resolves.
        "S3_CONNECT_TIMEOUT": 5,
        "S3_READ_TIMEOUT": 15,
        "S3_MAX_ATTEMPTS": 2,

        # ── Upload sessions ──────────────────────────────────────────
        "UPLOAD_SESSION_TTL_SECONDS": 15 * 60,
        "MULTIPART_SESSION_TTL_SECONDS": 24 * 60 * 60,
        "MULTIPART_PART_SIZE": 10 * 1024 * 1024,
        # The same owner uploading the same file again (duplicates.py): two
        # completed runs with the same stored size whose durations differ by
        # at most this many seconds are the same file for the charge guard.
        "DUPLICATE_DURATION_TOLERANCE_SECONDS": 0.5,
        # Two ceilings, because with AUDIO_ONLY_INGEST on they answer two
        # different questions and one number cannot answer both:
        #
        #   MAX_CONTAINER_UPLOAD_BYTES — what we are willing to RECEIVE and
        #     run through extraction. The container is transport; it is
        #     deleted minutes later, so this bounds bandwidth, temp disk and
        #     ffmpeg time, not the storage bill. 16 GiB ≈ 8 h of 4 Mbps
        #     screen-recorded video.
        #   MAX_STORED_BYTES — what we are willing to KEEP, enforced on the
        #     extracted audio. 512 MiB ≈ 47 h at the Opus default, which is
        #     longer than any single recording is; a source that would
        #     exceed it is a source that should have been split.
        #   MAX_UPLOAD_BYTES — the ceiling when nothing is extracted
        #     (AUDIO_ONLY_INGEST off): received and stored are the same
        #     object, so the smaller, storage-shaped number applies.
        #
        # ``services.accepted_upload_limit()`` picks between the first and
        # the last, and it is that number the 413 and the upload-limits read
        # both quote. Never read MAX_UPLOAD_BYTES directly for that.
        "MAX_UPLOAD_BYTES": 2 * 1024 * 1024 * 1024,
        "MAX_CONTAINER_UPLOAD_BYTES": 16 * 1024 * 1024 * 1024,
        "MAX_STORED_BYTES": 512 * 1024 * 1024,
        # Hard ceiling on how many presigned part URLs one multipart session
        # may mint. MAX_UPLOAD_BYTES already bounds this for sane part
        # sizes; the cap is what keeps a tiny MULTIPART_PART_SIZE (or a
        # future caller-chosen one) from turning one request into tens of
        # thousands of signatures. 10000 is also the S3 protocol limit.
        "MAX_MULTIPART_PARTS": 10000,
        # Content gate applied to the STORED object at finalize time (see
        # media_types.py): "reject_known_bad" (default — refuse executables,
        # archives and renderable markup), "require_known_media" (accept
        # only recognized media containers) or "off".
        "UPLOAD_CONTENT_POLICY": "reject_known_bad",
        # Allowlist of upload file extensions (lower-case, no dot) for the
        # required ``filename`` on ``create_upload_session`` — the object
        # key is suffixed with the validated extension. Tuning,
        # not an axis: extend it for whatever media your NORMALIZER handles.
        "UPLOAD_EXTENSION_ALLOWLIST": [
            "mp3", "m4a", "wav", "ogg", "oga", "opus", "webm", "flac",
            "aac", "aiff", "amr", "wma", "mp4", "mov", "mkv", "3gp",
        ],

        # ── Public share links (shares.py) ────────────────────────────
        # Lifetime of an unlock token issued after a correct passcode. It
        # is a signed token, so this is the only thing bounding how long a
        # copied header keeps working — keep it short enough that a leaked
        # one dies on its own, long enough to read a meeting transcript.
        "SHARE_UNLOCK_TOKEN_TTL_SECONDS": 60 * 60,
        # Failed passcode attempts before unlocking is locked out, and how
        # long the lockout lasts. A passcode is human-chosen (four to six
        # characters in practice); without a bound it is not a secret.
        "SHARE_UNLOCK_MAX_ATTEMPTS": 5,
        "SHARE_UNLOCK_LOCKOUT_SECONDS": 5 * 60,
        # Consecutive failed passcodes after which the passcode is disabled
        # until the owner sets one again (set_share_passcode). The lock above
        # paces guessing; this bounds it per passcode (NIST SP 800-63B: at
        # most 100 consecutive failures). 0 turns the cap off.
        "SHARE_UNLOCK_FAILURE_CAP": 100,
        # TTL of the media URL handed to a share that carries the "media"
        # permission. Short: the URL leaves the trust boundary.
        "SHARE_MEDIA_URL_TTL_SECONDS": 5 * 60,

        # ── Processing progress: polling, because there is no socket ──
        # This module serves no WebSocket, so a client learns that a
        # recording moved by READING it again. That makes the poll interval
        # part of the contract rather than a guess each frontend makes: it
        # travels back on every recording payload
        # (``RecordingDTO.poll_after_seconds``) and as a ``Retry-After``
        # header, but ONLY while the pipeline owns the next transition
        # (``RecordingStatus.is_processing``) — a terminal or
        # client-owned status carries neither, which is how a client is
        # told to stop.
        # Seconds. Raise it on a deployment whose stages are long (a
        # 40-minute meeting) to cut the request count; lower it for a
        # visible progress UI on short dictaphone clips.
        "POLL_INTERVAL_SECONDS": 5,
        # Seconds for the ``Retry-After`` on a 202 that accepted background
        # work (re-summary). Longer than the poll interval: nothing can have
        # finished in the moment between accepting the job and the first
        # re-read.
        "JOB_POLL_INTERVAL_SECONDS": 10,
        # Page size / ceiling for the owner transcript read
        # (GET /recordings/{id}/transcript). A transcript of a long meeting
        # is thousands of segments; the endpoint is anchored on
        # ``sequence_num`` so a page is stable while the pipeline is still
        # appending.
        "TRANSCRIPT_PAGE_SIZE": 200,
        "TRANSCRIPT_MAX_PAGE_SIZE": 1000,
        # Page size / ceiling for the recordings list (GET /recordings) when
        # the client opts into pages with ``anchor`` or ``limit``. Without
        # either the list answers the plain array it always has.
        "LIST_PAGE_SIZE": 50,
        "LIST_MAX_PAGE_SIZE": 200,

        # ── Authorized media delivery (media.py, audit STORE-01) ──────
        # TTL of the presigned GET issued to an authorized OWNER request.
        # Short by construction: the URL is a bearer credential for the
        # object — once minted, whoever holds it reads the bytes without
        # passing the policy again. Long enough to start playback and to
        # survive a seek, short enough that a copied URL dies on its own.
        "MEDIA_URL_TTL_SECONDS": 5 * 60,
        # Tri-state answer to "does the storage backend mint EXPIRING,
        # credentialed GET URLs": None (default) = ask the backend's
        # ``signs_get_urls``. Set True only when the configured Django
        # storage backend really signs its ``url()`` (e.g. S3Boto3Storage
        # with querystring_auth=True) — the default for DjangoStorageBackend
        # is False because a plain ``storage.url()`` never expires, and
        # handing one out IS the anonymous-bucket delivery this module
        # refuses to depend on. False forces the refusal even for a signing
        # backend (useful to prove a stand no longer serves media at all).
        "STORAGE_SIGNS_GET_URLS": None,
        # TTL of the presigned GET the transcribe stage hands to the ASR
        # provider. Not client-facing — but with a private bucket it is the
        # ONLY way the provider reads the audio, so it must outlive
        # TRANSCRIBE_TIMEOUT_SECONDS: a provider that starts late (queued
        # behind other work) must still be able to fetch. W007 warns if it
        # does not.
        "TRANSCRIBE_AUDIO_URL_TTL_SECONDS": 60 * 60,
        # Which address the presigned URLs handed to ``llm.transcribe`` (the
        # audio GET and the transcript-handoff PUT) are signed for. "public"
        # (default) = S3_PUBLIC_URL: a hosted ASR vendor reaches them from the
        # internet. "internal" = S3_ENDPOINT_URL: the ASR reads and writes from
        # inside the deployment's network (a local engine behind
        # stapel-agent), where the public address — on a laptop
        # ``http://localhost:8333`` — reaches nothing.
        "TRANSCRIBE_AUDIO_URL_ENDPOINT": "public",
        # Does the transcribe stage hand ``llm.transcribe`` a presigned PUT
        # and take back a KEY instead of the transcript body?
        #
        # "auto" (default) = whenever the storage backend can sign a PUT
        # (``RecordingStorage.signs_put_urls``). True / False force it.
        #
        # The audio has always travelled to the agent as a URL; the answer
        # travelled as bulk, and a 2h28m meeting's transcript is 8.6 MB
        # against a broker that carries 8 MiB — measured on a client stand
        # 2026-09-09, two recordings of one meeting lost. So the reply
        # travels as a reference into this recording's own prefix.
        #
        # "auto" resolves once from configuration, never per recording: a
        # rule that depended on how big THIS transcript came out would be
        # the same cliff with a longer fuse. The deployments it leaves off
        # are the ones whose backend cannot sign — which are the ones with
        # no broker between the two services, and so no ceiling to hit.
        #
        # Needs stapel-agent >= 0.22.0 (the release that accepts
        # ``transcript_put_url``); older agents REJECT the payload, because
        # the llm.* schemas are additionalProperties:false. checks.W009.
        "TRANSCRIPT_HANDOFF": "auto",

        # Extra ``Recording.metadata`` keys the HOST reserves for server
        # decisions (a billing waiver, an entitlement stamp). Rejected in
        # client-supplied metadata at any depth by
        # stapel_recordings.metadata.sanitize_user_metadata / the
        # UserMetadataField. The library's own reserved keys are added to
        # this list, never replaced by it.
        "RESERVED_METADATA_KEYS": [],

        # ── Who a recording belongs to ────────────────────────────────
        # "workspace" (default): every recording is filed under a workspace
        # the creator is a member of (``workspace_id`` required on create,
        # membership asked of stapel-workspaces, storage keys and events
        # carry the workspace). "user": recordings belong to their owner
        # alone — no workspace, ``workspace_id`` is null and refused on
        # create, storage keys are namespaced by the owner. For a deployment
        # without stapel-workspaces (a single-team stand, a personal tool).
        # Read by clients through ``GET /recordings/upload-limits``.
        "OWNERSHIP": "workspace",

        # ── Workspace membership gate on create ───────────────────────
        # ``POST /recordings`` names the workspace the new recording lands
        # in, and the caller supplies that id. True (default): the id is
        # verified against the workspaces module — the same membership
        # question the workspace LISTING already asks — BEFORE any row,
        # upload session or object key exists. Without it, any account can
        # mint a recording inside any organization's workspace (storage keys
        # are namespaced by workspace id, and that workspace's members then
        # see the injected row in their listing).
        #
        # Set False ONLY where recordings runs without stapel-workspaces
        # (single-tenant stand, workspace ids minted by the host itself):
        # membership cannot be answered there, and the check fails CLOSED,
        # so it would refuse every create. Opening is the explicit act.
        "REQUIRE_WORKSPACE_MEMBERSHIP_ON_CREATE": True,

        # Who a member SEES in ``GET /recordings?workspace_id=<uuid>``.
        # False (default): the listing is what RECORDING_POLICY makes
        # visible, narrowed to that workspace — so the listing and the
        # per-recording endpoints answer the same question, and a host that
        # tightens the policy tightens both. True: every non-deleted
        # recording in a workspace the caller is a verified member of,
        # whoever owns it — the pre-0.14 behaviour, and a deliberate
        # widening of the READ surface (the destructive verbs still ask the
        # policy per object, which is the whole point of REC-03).
        "WORKSPACE_LISTING_MEMBERS_SEE_ALL": False,

        # ── Object policy seam (single strategy, replace) ─────────────
        # Dotted path to the class answering "may this user do this to this
        # recording". Default: owner-only for every verb. A host that wants
        # workspace members to read (or edit) subclasses it and points this
        # here — the decision stops being spread across view bodies.
        # The metered verbs (can_reprocess / can_resummarize) may answer with
        # a ``PolicyDecision`` instead of a bool, which carries the status and
        # error key of the refusal (402 + a host key for an empty balance)
        # rather than collapsing every denial into this module's 404.
        "RECORDING_POLICY": "stapel_recordings.policy.OwnerOnlyPolicy",

        # ── Source-type registry (merge-over-builtins extension point) ─
        # Recording source kinds (meet / dictaphone / upload / other by
        # default) are an OPEN registry, not a hardcoded enum: a host adds
        # ``zoom`` / ``teams`` / ``phone`` by overlaying this map — merged
        # OVER stapel_recordings.sources.DEFAULT_SOURCE_TYPES, the same
        # merge-registry idiom as STAGES / notifications.TYPES. ``{key:
        # label}``. See stapel_recordings/sources.py.
        "SOURCE_TYPES": {},

        # ── Transcription / summarization (delegated to stapel-agent) ─
        "TRANSCRIBE_TIMEOUT_SECONDS": 1800,
        "MAX_STAGE_RETRIES": 3,
        # How many times the TASK primitive itself re-runs a priced
        # transcription. ONE, because the call is not idempotent at the
        # transport level: the provider charges for a job it completed
        # even when our side never read the answer, so a transport retry
        # is a second invoice for the first transcript. A deliberate
        # re-run is the stage's to make, and stapel-agent's checkpoint
        # (>=0.24.0) makes it free.
        #
        # This is the number the ceiling is built from — see
        # stages.transcribe_attempt_ceiling(): the stage ladder and the
        # task ladder MULTIPLY, and production measured that product as
        # six paid calls for one recording.
        "TRANSCRIBE_TASK_MAX_ATTEMPTS": 1,
        # Audio at least this long that comes back with NO words and NO
        # utterances is a failed transcription (stage DLQ, reason
        # ``empty_transcript``), not a finished one — see
        # stages.refuse_empty_transcript. Below it, silence is a result.
        # 0 disables the check.
        "EMPTY_TRANSCRIPT_MIN_AUDIO_SECONDS": 5.0,
        "SUMMARIZE_ENABLED": True,
        "SUMMARIZE_MODEL": "medium",
        # Ask llm.summarize, in the same call, for the names the transcript
        # states for its speaker labels (stapel-agent >= 0.39.0, whose
        # schema accepts ``speaker_names``). The guesses are checked
        # (speaker_names.py) and stored with the summary they came with.
        # Off, the payload is exactly the previous one.
        "SUMMARIZE_SPEAKER_NAMES": False,
        # How long to WAIT for llm.summarize. Without an explicit argument
        # the call falls back to FUNCTION_TIMEOUT (default 5s), and a
        # meeting summary doesn't get written in five seconds — the failure
        # is swallowed as best-effort, so the summary just silently never
        # appears.
        "SUMMARIZE_TIMEOUT_SECONDS": 300,
        # ...and how much longer for a LONG one. 300s is right for a
        # 20-minute meeting and wrong for a four-hour one: summarisation
        # is map-reduce, so the work grows with the transcript while this
        # number did not. The budget for one call is
        #
        #     SUMMARIZE_TIMEOUT_SECONDS + hours × SUMMARIZE_SECONDS_PER_HOUR
        #
        # clamped at SUMMARIZE_TIMEOUT_MAX_SECONDS — see
        # stages.summarize_budget_seconds().
        "SUMMARIZE_SECONDS_PER_HOUR": 300,
        "SUMMARIZE_TIMEOUT_MAX_SECONDS": 3600,
        # How many times the task primitive re-runs a summary. TWO, and
        # only because the call is now checkpointed per map-reduce part
        # (stapel-agent >= 0.29.0, idempotency_key on llm.summarize): the
        # second attempt re-buys nothing it already has. Raising this
        # without that checkpoint raises the bill by the same factor.
        "SUMMARIZE_TASK_MAX_ATTEMPTS": 2,
        # ── Host seams around the summary call (stages.py) ───────────
        # SUMMARY_PURPOSE_PROVIDER: dotted path to ``fn(recording)`` that
        # returns None or {guidance, label, version} (a mapping or an object
        # with those attributes). With both texts, llm.summarize gets
        # purpose_guidance + purpose_label and the idempotency key gains
        # ``:<purpose_prompt_digest>``. None: payload unchanged.
        "SUMMARY_PURPOSE_PROVIDER": None,
        # SUMMARY_SKIP_POLICY: dotted path to ``fn(recording, transcript)``
        # that returns None (summarize) or a reason string (no summarize
        # call; the outcome lands in workflow_state["summary_skipped"]).
        # Asked by the merge stage and by every non-staff re-summary.
        "SUMMARY_SKIP_POLICY": None,
        # ── Summary repair (stapel_recordings.summary_repair) ────────
        # A summary the PROVIDER refused (failure_class=provider: out of
        # credits, rate, outage) is owed, and the reconcile watchdog asks
        # again through the summarize-only path, origin=pipeline_repair,
        # doubling from FIRST_DELAY to MAX_DELAY until DEADLINE. One probe
        # per tick while the last repair failed; BATCH after a success.
        # A client fleet, 2026-09-29: 23 summaries lost to a 28-hour 402 that
        # nothing ever retried. False turns the watchdog half off.
        "SUMMARY_REPAIR_ENABLED": True,
        "SUMMARY_REPAIR_FIRST_DELAY_SECONDS": 15 * 60,
        "SUMMARY_REPAIR_MAX_DELAY_SECONDS": 2 * 60 * 60,
        "SUMMARY_REPAIR_DEADLINE_SECONDS": 72 * 60 * 60,
        "SUMMARY_REPAIR_BATCH": 10,
        # Slack between "one attempt's budget × the attempts it declares"
        # and the task's DEADLINE. Without it the two were the same
        # number, so the first timeout already left the row past its
        # deadline and the sweep failed it as "deadline exceeded" before
        # attempt two existed — a merge stage that declared three
        # attempts and could never take them (a client stand, 2026-09-13).
        # Covers the 60s sweep interval and the retry backoff between
        # attempts.
        "TASK_DEADLINE_HEADROOM_SECONDS": 420,
        # Who executes llm.* tasks in THIS process. True (default): if no
        # real handler is nearby (microservices — the agent has its own
        # database and can't see this process's task record), register the
        # bridge that hands work to the agent via a Function call. False is
        # for deployments that execute llm.* some other way.
        "DELEGATE_TASKS_TO_AGENT": True,

        # ── Reconcile watchdog ───────────────────────────────────────
        # STUCK_THRESHOLD_SECONDS MUST exceed the longest legitimate stage
        # duration (for the built-ins: TRANSCRIBE_TIMEOUT_SECONDS), or the
        # watchdog will re-emit recording.stage for stages that are still
        # running — the duplicate then piles up on the row lock. Default:
        # transcribe timeout (1800) + 5 min headroom. If you raise
        # TRANSCRIBE_TIMEOUT_SECONDS (or add a slower custom stage), raise
        # this too — a system check (W005) warns on inconsistency.
        "STUCK_THRESHOLD_SECONDS": 35 * 60,
        "ABANDONED_UPLOAD_THRESHOLD_SECONDS": 60 * 60,
        # How many times the watchdog may re-drive ONE recording that
        # never moves on. Every other ladder here declares a ceiling; this
        # one declared none, and a re-drive does not consume retry_count,
        # so a recording the pipeline cannot finish was re-emitted every
        # STUCK_THRESHOLD_SECONDS for as long as it existed. Five passes
        # is ~1.5 hours of patience at the default threshold, after which
        # the recording is failed with reason=reconcile_exhausted and a
        # person can see it. The counter resets whenever a stage actually
        # completes, so a slow pipeline is not a failing one. 0 restores
        # the old unbounded behaviour, and is written down here rather
        # than reachable by accident.
        "RECONCILE_MAX_REDRIVES": 5,

        # ── Erasure / retention (stapel_recordings.tasks) ─────────────
        # How long a soft-deleted recording is kept before the scheduled
        # purge opens a gdpr erasure for it. 30 days is the platform's
        # purge SLA (STAPEL_GDPR["ERASURE_SLA_DAYS"]); a host that promises
        # its users a shorter window sets a smaller number here, and the
        # erasure — not this task — is what actually destroys the data.
        "PURGE_AFTER_DAYS": 30,
        # Cadence of that purge as crontab kwargs, so the schedule is
        # configuration rather than a literal buried in a factory.
        "PURGE_SCHEDULE": {"hour": 4, "minute": 20},
        # How this module ASKS for an erasure (it never deletes outside the
        # receipts path). Dotted path to an ErasureClient; the default uses
        # stapel-gdpr's orchestrator in-process when that app is installed,
        # and reports itself unavailable when it is not.
        "ERASURE_CLIENT": "stapel_recordings.erasure.GDPRErasureClient",

        # ── Opt-in vector/search layer (stapel_recordings.vector) ─────
        # Nested tuning block for the optional embeddings app; see
        # DEFAULT_VECTOR above and vector_config() below. Not an axis —
        # the capability switch is installing the vector app itself.
        "VECTOR": dict(DEFAULT_VECTOR),
}

recordings_settings = AppSettings(
    "STAPEL_RECORDINGS",
    defaults=DEFAULTS,
    import_strings=(
        "STORAGE", "NORMALIZER", "PIPELINE_RESOLVER", "RECORDING_POLICY",
        "ERASURE_CLIENT", "SUMMARY_PURPOSE_PROVIDER", "SUMMARY_SKIP_POLICY",
    ),
    # Keys that must NOT fall back to an environment variable. AppSettings
    # reads os.environ for every key not listed here, and these names are
    # generic enough to collide in a shared pod or a compose file
    # (STORAGE, NORMALIZER, RECORDING_POLICY…) while each of them decides
    # something a stray value must never decide:
    #
    #   * the five dotted-path seams are IMPORTED and then called — one env
    #     var swaps the authorization policy (RECORDING_POLICY), where the
    #     bytes go (STORAGE), which stages run (PIPELINE_RESOLVER), what
    #     runs at the pipeline's subprocess entrance (NORMALIZER) or who is
    #     asked to open an erasure (ERASURE_CLIENT — a stray value there
    #     silently unhooks retention from the receipts path), with
    #     FFMPEG_BIN / FFPROBE_BIN the literal argv[0] that entrance execs;
    #   * UPLOAD_CONTENT_POLICY="off" disables the finalize-time content
    #     gate, and STORAGE_SIGNS_GET_URLS vouches that a backend mints
    #     EXPIRING URLs — set wrongly, media delivery hands out permanent
    #     ones (both are also the kind of value copied between stands);
    #   * AUDIO_ONLY_INGEST is the module's stated contract — what it keeps
    #     of what it is sent. An env var that switches it off turns every
    #     later upload's container into a stored artifact, at the ceiling
    #     that was raised on the promise the container would be discarded;
    #   * the two membership/listing switches can only ever be flipped OPEN,
    #     and OWNERSHIP decides whether workspace membership is asked at all.
    #
    # They still resolve via STAPEL_RECORDINGS, a flat Django setting, or the
    # default: these are deployment declarations, so they are stated in
    # settings where they can be reviewed, not inherited from the process.
    no_env=(
        "STORAGE",
        "NORMALIZER",
        "FFMPEG_BIN",
        "FFPROBE_BIN",
        "PIPELINE_RESOLVER",
        "RECORDING_POLICY",
        "ERASURE_CLIENT",
        "SUMMARY_PURPOSE_PROVIDER",
        "SUMMARY_SKIP_POLICY",
        "UPLOAD_CONTENT_POLICY",
        "AUDIO_ONLY_INGEST",
        "STORAGE_SIGNS_GET_URLS",
        "REQUIRE_WORKSPACE_MEMBERSHIP_ON_CREATE",
        "WORKSPACE_LISTING_MEMBERS_SEE_ALL",
        "OWNERSHIP",
    ),
)

#: The two answers ``OWNERSHIP`` may take.
OWNERSHIP_WORKSPACE = "workspace"
OWNERSHIP_USER = "user"
OWNERSHIPS = frozenset({OWNERSHIP_WORKSPACE, OWNERSHIP_USER})


def ownership() -> str:
    """The effective ``OWNERSHIP``. An unknown value reads as ``"workspace"``
    (the stricter mode: it asks for membership); ``stapel_recordings.E013``
    names it at boot."""
    raw = str(recordings_settings.OWNERSHIP or "").strip().lower()
    return raw if raw in OWNERSHIPS else OWNERSHIP_WORKSPACE


def user_owned() -> bool:
    """True when recordings belong to their owner alone (``OWNERSHIP="user"``)."""
    return ownership() == OWNERSHIP_USER

#: Spellings :func:`flag` accepts. Anything else is "not a boolean".
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


def _coerce_bool(value, *, unrecognized: bool) -> bool:
    """``bool()`` that does not read ``"false"`` as True."""
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUTHY:
            return True
        if text in _FALSY:
            return False
        return unrecognized
    return bool(value)


def flag(key: str) -> bool:
    """Read a boolean setting without the ``bool("false") is True`` trap.

    ``AppSettings`` does no coercion, so a value that arrives as a STRING —
    a flat Django setting written as ``"false"``, a value copied out of a
    compose file — is truthy for every non-empty spelling. On a security
    switch that reverses the answer silently. Unrecognized text falls back
    to the library DEFAULT, which is the closed answer for every switch
    here, so garbage can never open something.
    """
    return _coerce_bool(getattr(recordings_settings, key), unrecognized=bool(DEFAULTS[key]))


def optional_flag(key: str) -> bool | None:
    """Same, for a TRI-STATE key where ``None`` means "not stated".

    ``STORAGE_SIGNS_GET_URLS`` is the case: None = ask the backend, True =
    the host vouches that it signs. Unrecognized text answers False rather
    than the default — for a key whose True is the permissive answer,
    "I could not read this" must not read as a host vouching for anything.
    """
    value = getattr(recordings_settings, key)
    if value is None or (isinstance(value, str) and value.strip().lower() in {"", "none", "null"}):
        return None
    return _coerce_bool(value, unrecognized=False)


def vector_config() -> dict:
    """Effective VECTOR block: the host's ``STAPEL_RECORDINGS["VECTOR"]``
    merged over :data:`DEFAULT_VECTOR` (AppSettings replaces dict values
    wholesale, so the merge lives here). The nested dicts (``HNSW`` /
    ``FTS_CONFIGS`` / ``RRF_WEIGHTS`` / ``RERANK``) merge one level deep
    too — a host flipping ``RERANK["ENABLED"]`` keeps the other knobs."""
    host = recordings_settings.VECTOR or {}
    merged = {**DEFAULT_VECTOR, **host}
    for key in ("HNSW", "FTS_CONFIGS", "RRF_WEIGHTS", "RERANK"):
        merged[key] = {**DEFAULT_VECTOR[key], **(host.get(key) or {})}
    return merged


__all__ = [
    "recordings_settings",
    "flag",
    "optional_flag",
    "vector_config",
    "DEFAULT_PIPELINE",
    "DEFAULT_VECTOR",
]
