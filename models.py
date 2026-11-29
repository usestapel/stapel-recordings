"""Models for stapel-recordings.

Owns the recording lifecycle: capture/upload -> storage -> transcribe ->
summarize. The unified transcript (Recording + Speaker + Segment), the
upload sessions (presigned single-PUT and multipart) and the Job ledger.

Speech-to-text and summarization are NOT implemented here — they are
delegated to stapel-agent through the ``llm.transcribe`` / ``llm.summarize``
comm Functions (called by name, no import). Object storage is delegated to
the STORAGE seam (see ``stapel_recordings.storage``).

House rules (docs/library-standard.md §3.8):
- cross-service references are UUID fields, not FKs (``workspace_id``);
- the user is only ``settings.AUTH_USER_MODEL``;
- index names must be <= 30 characters (models.E034).
"""
from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models
from stapel_core.access import access


# =====================================================================
# Enums
# =====================================================================


class SourceType(models.TextChoices):
    MEET = "meet", "Meeting"
    DICTAPHONE = "dictaphone", "Dictaphone"
    UPLOAD = "upload", "Upload"
    OTHER = "other", "Other"


class LanguageMode(models.TextChoices):
    AUTO = "auto", "Auto"
    MANUAL = "manual", "Manual"
    MULTILINGUAL = "multilingual", "Multilingual"


class RecordingStatus(models.TextChoices):
    CREATED = "created", "Created"
    UPLOADING = "uploading", "Uploading"
    QUEUED = "queued", "Queued"
    ANALYZING = "analyzing", "Analyzing"
    NORMALIZING = "normalizing", "Normalizing"
    TRANSCRIBING = "transcribing", "Transcribing"
    DIARIZING = "diarizing", "Diarizing"
    MERGING = "merging", "Merging"
    COMPLETED = "completed", "Completed"
    ERROR = "error", "Error"
    #: The wallet cannot buy the work that is left. A status, not an error:
    #: nothing broke, and the way out is money, not a retry. Parked here the
    #: recording keeps its pipeline cursor and its run identity until
    #: ``pipeline.resume_after_payment`` puts it back in the queue.
    NEEDS_PAYMENT = "needs_payment", "Needs payment"
    DELETED = "deleted", "Deleted"

    @classmethod
    def is_processing(cls, status) -> bool:
        """Is the PIPELINE the one that moves this recording next?

        The three-way split a client has to make, named once here instead of
        being re-derived (differently) by every caller:

          * ``created`` / ``uploading`` wait on the CLIENT — it is holding the
            upload, and polling its own work tells it nothing;
          * ``completed`` / ``error`` / ``deleted`` are terminal — nothing
            further arrives, and a client that keeps asking is asking forever.
            ``needs_payment`` is here too: the pipeline has stopped and will
            not move again on its own, so polling it is polling for a top-up;

          * everything between is pipeline-owned, and re-reading the recording
            is the only way a client learns it moved (this module serves no
            socket).

        Only the third group answers ``True``, and it is what puts a
        ``Retry-After`` on the read and a ``poll_after_seconds`` in the payload.
        """
        return str(status) in PROCESSING_STATUSES


#: Statuses :meth:`RecordingStatus.is_processing` answers ``True`` for.
#: Module-level so a host reading the polling contract can see the set
#: itself, not just the predicate over it.
PROCESSING_STATUSES = frozenset({
    RecordingStatus.QUEUED,
    RecordingStatus.ANALYZING,
    RecordingStatus.NORMALIZING,
    RecordingStatus.TRANSCRIBING,
    RecordingStatus.DIARIZING,
    RecordingStatus.MERGING,
})


class JobStatus(models.TextChoices):
    QUEUED = "queued", "Queued"
    PROCESSING = "processing", "Processing"
    COMPLETED = "completed", "Completed"
    FAILED = "failed", "Failed"
    CANCELLED = "cancelled", "Cancelled"


class JobType(models.TextChoices):
    FULL_PIPELINE = "full_pipeline", "Full Pipeline"
    NORMALIZE_AUDIO = "normalize_audio", "Normalize Audio"
    TRANSCRIBE = "transcribe", "Transcribe"
    DIARIZE = "diarize", "Diarize"
    MERGE = "merge", "Merge"
    SUMMARIZE = "summarize", "Summarize"


# =====================================================================
# Recording + children
# =====================================================================


class Recording(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # Null under OWNERSHIP="user": the recording belongs to its owner alone.
    workspace_id = models.UUIDField(db_index=True, null=True, blank=True)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recordings",
    )
    title = models.CharField(max_length=500)
    source_type = models.CharField(
        max_length=32, choices=SourceType.choices, default=SourceType.UPLOAD
    )
    language_mode = models.CharField(
        max_length=16, choices=LanguageMode.choices, default=LanguageMode.AUTO
    )
    language = models.CharField(max_length=10, null=True, blank=True)
    diarization_enabled = models.BooleanField(default=True)
    status = models.CharField(
        max_length=32, choices=RecordingStatus.choices, default=RecordingStatus.CREATED
    )

    duration_seconds = models.FloatField(null=True, blank=True)
    #: What was RECEIVED — the container's size, measured at finalize. It is
    #: an ingest number (bandwidth, plan accounting), not a storage number:
    #: with audio-only ingest the object it describes stops existing minutes
    #: later.
    file_size_bytes = models.BigIntegerField(null=True, blank=True)
    #: What is KEPT — the extracted mono audio object, measured by the
    #: ``convert`` stage. This is the one a storage bill is made of, and
    #: without it a host reading ``file_size_bytes`` would bill for a 4 GB
    #: video that was deleted before anyone looked.
    stored_size_bytes = models.BigIntegerField(null=True, blank=True)
    #: The uploaded container while it exists. Cleared by ``convert`` the
    #: moment the container is deleted, so an empty value is the truth
    #: ("there is no such object"), not a missing one.
    file_storage_key = models.CharField(max_length=512, null=True, blank=True)
    normalized_storage_key = models.CharField(max_length=512, null=True, blank=True)
    transcript_storage_key = models.CharField(max_length=512, null=True, blank=True)
    #: CLIENT-WRITABLE. Whatever the host lets its users attach to a
    #: recording — a note, a colour, a language they picked. No pipeline
    #: decision is ever made from it. The one server-owned exception lives
    #: here on purpose: ``derived``/``staleness``, the receipt naming the
    #: transcript a summary was built from, because that answer is serialized
    #: onto the wire. Both are in ``metadata.LIBRARY_RESERVED_KEYS``, so a
    #: client can neither write them nor drop them.
    metadata = models.JSONField(default=dict, blank=True)
    #: SERVER-ONLY. The pipeline's own state: the start marker, the
    #: completed-stage cursor, the awaiting-task handle, the carried stage
    #: ``ctx``, the error markers.
    #:
    #: It is a separate column rather than a namespace inside ``metadata``
    #: because a namespace is only as private as every write path that ever
    #: touches the field, and there is always one more write path — a PATCH
    #: that replaces the whole dict, an admin form, a bulk fixup. When the
    #: workflow cursor lives in the same JSON the client can replace, a
    #: client can mark stages complete, suppress the start marker, or inject
    #: the ``ctx`` a stage will read. Two columns make that a type error
    #: rather than a code review question: the serializer for one is not the
    #: serializer for the other. See ``stapel_recordings.metadata`` for the
    #: reserved-key guard that keeps host code from re-merging them.
    workflow_state = models.JSONField(default=dict, blank=True)

    segments_count = models.IntegerField(default=0)
    speakers_count = models.IntegerField(default=0)
    word_count = models.IntegerField(default=0)
    confidence_avg = models.FloatField(null=True, blank=True)

    provider_used = models.CharField(max_length=64, null=True, blank=True)
    #: The wire model id the STT provider was asked for (``scribe_v2``), as
    #: the transcribe reply reported it — ``provider_used`` is the
    #: registration name. Null when the reply did not say (an older agent,
    #: a checkpoint written before the agent recorded models).
    asr_model = models.CharField(max_length=128, null=True, blank=True)
    #: The separate diarizer's model, when one ran; null when the STT model
    #: diarized itself.
    diar_model = models.CharField(max_length=128, null=True, blank=True)
    #: Where ``asr_model`` came from: ``recorded`` (the reply) or another
    #: source a backfill names (``config``). Null with no model.
    asr_model_source = models.CharField(max_length=16, null=True, blank=True)
    provider_override = models.CharField(max_length=64, null=True, blank=True)
    fallback_used = models.BooleanField(default=False)
    processing_latency_ms = models.IntegerField(null=True, blank=True)
    retry_count = models.IntegerField(default=0)

    summary = models.TextField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "recordings_recording"
        indexes = [
            models.Index(fields=["workspace_id", "status"], name="rec_ws_status_idx"),
            models.Index(fields=["owner"], name="rec_owner_idx"),
            models.Index(fields=["status", "updated_at"], name="rec_status_upd_idx"),
            models.Index(fields=["deleted_at"], name="rec_deleted_idx"),
        ]

    def __str__(self):
        return f"{self.title} ({self.status})"

    @property
    def storage_scope(self) -> str:
        """The storage-key segment above this recording: its workspace, or,
        under ``OWNERSHIP="user"`` (no workspace), its owner."""
        if self.workspace_id is not None:
            return str(self.workspace_id)
        return f"user-{self.owner_id}"


class Speaker(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    recording = models.ForeignKey(
        Recording, on_delete=models.CASCADE, related_name="speakers"
    )
    label = models.CharField(max_length=64, help_text="Provider label, e.g. speaker_0")
    display_name = models.CharField(max_length=255, null=True, blank=True)
    total_duration_seconds = models.FloatField(default=0)
    segment_count = models.IntegerField(default=0)
    color = models.CharField(max_length=7, default="#4A90D9")

    SPEAKER_PALETTE = [
        "#4A90D9", "#E84393", "#27AE60", "#F39C12",
        "#8E44AD", "#16A085", "#E74C3C", "#2980B9",
        "#D35400", "#1ABC9C", "#C0392B", "#7F8C8D",
    ]

    @classmethod
    def color_for_index(cls, idx: int) -> str:
        return cls.SPEAKER_PALETTE[idx % len(cls.SPEAKER_PALETTE)]

    class Meta:
        db_table = "recordings_speaker"
        # Load-bearing, not cosmetic. The canonical transcript numbers speakers
        # positionally (``spk_0``, ``spk_1``, ...) from this queryset, and those
        # ids are what segments reference, what the transcript renders to an LLM,
        # and what the transcript version key hashes. Without an ORDER BY the
        # database is free to hand rows back in any order it likes, so the same
        # unedited recording could canonicalize two different ways between reads
        # — one transcript, two version keys, and every derived artifact
        # (summary, extraction, user corrections) reading as stale for no
        # reason. ``label`` is the provider's own numbering; ``id`` only breaks
        # ties so the order is total.
        ordering = ["label", "id"]
        indexes = [models.Index(fields=["recording"], name="rec_speaker_rec_idx")]


class Segment(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    recording = models.ForeignKey(
        Recording, on_delete=models.CASCADE, related_name="segments"
    )
    speaker = models.ForeignKey(
        Speaker, on_delete=models.SET_NULL, null=True, related_name="segments"
    )
    sequence_num = models.IntegerField()
    start_time = models.FloatField()
    end_time = models.FloatField()
    text = models.TextField()
    original_text = models.TextField(null=True, blank=True)
    confidence = models.FloatField(null=True, blank=True)
    is_edited = models.BooleanField(default=False)
    word_count = models.IntegerField(default=0)
    language = models.CharField(max_length=10, null=True, blank=True)
    words_json = models.JSONField(default=list, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "recordings_segment"
        ordering = ["recording", "sequence_num"]
        indexes = [
            models.Index(fields=["recording", "sequence_num"], name="rec_seg_seq_idx"),
            models.Index(fields=["speaker"], name="rec_seg_speaker_idx"),
        ]


# =====================================================================
# Upload sessions + jobs
# =====================================================================


@access.ops  # TTL-bounded upload-in-progress tracker, never staff-authored
# (admin-suite AS-5): rows only ever come from ``services.create_upload_session``
# / ``start_multipart_upload``, mutated by ``finalize_upload``, and deleted by
# ``abort_multipart_upload_session`` or expiry cleanup — no add/change/delete
# workflow through the admin exists to protect.
class UploadSession(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    recording = models.ForeignKey(
        Recording, on_delete=models.CASCADE, related_name="upload_sessions"
    )
    presigned_url = models.TextField(blank=True)
    storage_key = models.CharField(max_length=512)
    max_size_bytes = models.BigIntegerField()
    expires_at = models.DateTimeField()
    finalized_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # Multipart fields (null for single-PUT sessions). ``multipart_upload_id``
    # is whatever the STORAGE backend returns from create_multipart_upload;
    # it is storage-implementation opaque (S3 UploadId, or a synthetic id).
    is_multipart = models.BooleanField(default=False)
    multipart_upload_id = models.CharField(max_length=512, null=True, blank=True)
    # Verified (fingerprint) multipart: null on every other session. The
    # fingerprint is the client's fingerprint v1 of the whole file
    # (``chunked.fingerprint_of``); part size and count are frozen at start
    # so a later settings change cannot reshape an upload in flight.
    fingerprint = models.CharField(max_length=64, null=True, blank=True, db_index=True)
    part_size_bytes = models.IntegerField(null=True, blank=True)
    total_parts = models.IntegerField(null=True, blank=True)

    class Meta:
        db_table = "recordings_upload_session"
        indexes = [models.Index(fields=["recording"], name="rec_upload_rec_idx")]


@access.ops  # link-sharing machinery (admin-suite AS-5): every row is minted
# by ``shares.create_share`` and mutated only by that module's transitions
# (unlock / revoke / rotate). There is no staff-authored share, and a
# hand-edited one would be an access grant written outside the mechanism that
# hashes and versions its secret — precisely what must not be possible.
class RecordingShare(models.Model):
    """A public link to a recording, optionally passcode-protected.

    Why this lives in the library (audit SHARE-01): a share link is an
    *authorization primitive*. It hands a bearer secret to an anonymous
    party and answers "may this request read this recording, and how much
    of it". Every consumer that has to invent one invents the same four
    mistakes — the secret stored in the clear, the unlock token never
    persisted or verified, no rotation on passcode change, no bound on
    guessing. The module that owns recordings therefore owns their sharing
    too.

    Secrets are never stored in the clear:

    - ``link_token_hash`` — SHA-256 of the high-entropy link token. The
      token is shown once, at creation. A database read therefore does not
      yield a working link, and the lookup is by digest, so no comparison
      walks the secret byte by byte.
    - ``passcode_hash`` — Django's configured password hasher (a slow KDF;
      the passcode is human-chosen and low-entropy, unlike the link token).

    ``token_version`` is the revocation lever: unlock tokens are signed and
    carry the version they were minted under, so bumping it (passcode
    change, revoke) invalidates every token already in the wild without
    tracking them individually.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    recording = models.ForeignKey(
        Recording, on_delete=models.CASCADE, related_name="shares"
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recording_shares",
    )
    link_token_hash = models.CharField(max_length=64, unique=True)
    passcode_hash = models.CharField(max_length=255, blank=True, default="")
    #: Subset of ``shares.SHARE_PERMISSIONS`` this link grants.
    permissions = models.JSONField(default=list, blank=True)
    token_version = models.PositiveIntegerField(default=1)
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    access_count = models.BigIntegerField(default=0)
    last_accessed_at = models.DateTimeField(null=True, blank=True)
    failed_unlock_count = models.IntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "recordings_share"
        indexes = [
            models.Index(fields=["recording"], name="rec_share_rec_idx"),
            models.Index(fields=["link_token_hash"], name="rec_share_token_idx"),
        ]

    def __str__(self):
        return f"share of {self.recording_id}"


@access.ops  # processing-job ledger (admin-suite AS-5): status/type tracker in
# the doc's own TaskRecord shape. No code path in this repo writes a Job row
# today (the pipeline driver tracks progress on Recording.status/metadata
# instead — see pipeline.py) or exposes a staff-facing create/retry form; the
# model exists as the ledger a host/consumer may populate. Treated as
# machinery nobody is expected to hand-author through the admin.
class Job(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # Null under OWNERSHIP="user": the recording belongs to its owner alone.
    workspace_id = models.UUIDField(db_index=True, null=True, blank=True)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recording_jobs",
    )
    recording = models.ForeignKey(
        Recording, on_delete=models.CASCADE, null=True, blank=True, related_name="jobs"
    )
    type = models.CharField(max_length=32, choices=JobType.choices)
    status = models.CharField(
        max_length=16, choices=JobStatus.choices, default=JobStatus.QUEUED
    )
    progress_percent = models.IntegerField(default=0)
    current_step = models.CharField(max_length=64, null=True, blank=True)
    options = models.JSONField(default=dict, blank=True)
    result = models.JSONField(null=True, blank=True)
    error = models.JSONField(null=True, blank=True)
    provider_used = models.CharField(max_length=64, null=True, blank=True)
    processing_latency_ms = models.IntegerField(null=True, blank=True)
    retry_count = models.IntegerField(default=0)

    queued_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "recordings_job"
        indexes = [
            models.Index(fields=["workspace_id", "status"], name="rec_job_ws_status_idx"),
            models.Index(fields=["recording"], name="rec_job_rec_idx"),
        ]
