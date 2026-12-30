"""Dataclass DTOs — the API models of stapel-recordings (never ORM instances)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .schema_fields import ByteSizeField


@dataclass
class PartialSourceDTO:
    """Only part of the uploaded file could be read.

    Attributes:
        reason: Why. Example: truncated_index
        recovered_seconds: Audio that was processed. Example: 244.6
        expected_seconds: Audio the file says it held. Example: 615.4
    """

    reason: str
    recovered_seconds: float
    expected_seconds: float


@dataclass
class RecordingDTO:
    """A recording as seen by the API.

    ``is_processing`` / ``poll_after_seconds`` are the module's answer to
    "when do I ask again": this module serves no socket, so a client learns
    that a recording moved by re-reading it, and the two fields say whether
    that is worth doing and how soon. ``poll_after_seconds`` is ``None``
    exactly when ``is_processing`` is false — the status is terminal, or the
    client itself is holding the next move — which is how the payload says
    *stop* as explicitly as it says *ask again*. The same number travels as
    the ``Retry-After`` header for callers that read HTTP rather than the
    body.

    ``needs_payment_reason`` is set exactly when ``status`` is
    ``needs_payment``: the machine-readable code the park carries
    (``insufficient_credits``, ``free_minutes_exhausted``), so a client can
    render "top up to finish this recording" with the right sentence instead
    of a generic stall. Only the reason crosses the wire — the park's
    ``detail`` can carry balance internals and stays in ``workflow_state``,
    which is the same line the error seam draws.

    ``asr_model`` is the STT wire model (``provider_used`` is the
    registration name); ``summary_model`` / ``summary_generated_at`` come
    from the stamp written with the current summary text. All three are
    null when nothing recorded them — never a guess.
    """

    id: str
    resource_key: str
    #: Null under OWNERSHIP="user": the recording belongs to its owner alone.
    workspace_id: Optional[str]
    title: str
    status: str
    source_type: str
    language: Optional[str]
    duration_seconds: Optional[float]
    segments_count: int
    speakers_count: int
    word_count: int
    provider_used: Optional[str]
    transcript_storage_key: Optional[str]
    summary: Optional[str]
    created_at: str
    is_processing: bool
    poll_after_seconds: Optional[int]
    needs_payment_reason: Optional[str]
    asr_model: Optional[str] = None
    summary_model: Optional[str] = None
    summary_generated_at: Optional[str] = None
    partial_source: Optional[PartialSourceDTO] = None


@dataclass
class UploadSessionDTO:
    """A single-PUT upload session."""

    id: str
    presigned_url: str
    storage_key: str
    max_size_bytes: int = field(metadata={"serializer_field": ByteSizeField()})
    expires_at: str


@dataclass
class RecordingCapabilitiesDTO:
    """What this deployment does with a recording, readable by a client.

    ``summaries`` is ``SUMMARIZE_ENABLED``: off means no recording will carry
    a summary and the re-summarize endpoint answers 503, so a client hides the
    summary surface instead of showing an empty card beside a button that
    cannot work.
    """

    summaries: bool


@dataclass
class UploadLimitsDTO:
    """The upload ceilings, and what will be kept, readable before the first
    byte is sent.

    ``max_upload_bytes`` is what ``error.413.recording_too_large`` enforces;
    ``multipart_part_size`` / ``max_multipart_parts`` bound the multipart
    flow; ``allowed_extensions`` is what ``error.415.recording_unsupported_media``
    enforces. A client that reads this can refuse a file locally and phrase
    the refusal with the real numbers instead of discovering them from a
    rejected request.

    The ``audio_only_ingest`` / ``stored_audio_*`` half says what the
    service does with an accepted file: extracts its audio track, downmixes
    to mono, keeps that and nothing else. It is why ``max_upload_bytes`` can
    be much larger than ``max_stored_bytes`` — and
    ``stored_bytes_per_hour`` is what a UI multiplies to tell someone what
    an hour of recording will cost them.

    ``ownership`` is ``STAPEL_RECORDINGS["OWNERSHIP"]``: ``"workspace"`` —
    a create names the workspace it lands in; ``"user"`` — it names none,
    and one it names is refused. Example: workspace"""

    max_upload_bytes: int = field(metadata={"serializer_field": ByteSizeField()})
    max_stored_bytes: int = field(metadata={"serializer_field": ByteSizeField()})
    audio_only_ingest: bool
    stored_audio_codec: str
    stored_audio_channels: int
    stored_audio_sample_rate: int
    stored_bytes_per_hour: int = field(metadata={"serializer_field": ByteSizeField()})
    multipart_part_size: int = field(metadata={"serializer_field": ByteSizeField()})
    max_multipart_parts: int
    allowed_extensions: list[str]
    ownership: str


@dataclass
class MultipartPartURLDTO:
    """A presigned part URL. ``headers`` are the headers the PUT must send
    exactly (the checksum a verified part URL is signed over); empty for a
    legacy part."""

    part_number: int
    presigned_url: str
    headers: dict[str, str]


@dataclass
class StoredPartDTO:
    """A part the STORE holds; ``sha256`` is the store's own digest (hex),
    ``None`` on a backend that does not report one."""

    part_number: int
    etag: str
    size: int = field(metadata={"serializer_field": ByteSizeField()})
    sha256: Optional[str]


@dataclass
class MultipartStartDTO:
    """A started multipart upload. ``parts`` carries every part URL for a
    legacy upload and is empty for a verified (fingerprint) one — those are
    minted bound to each part's hash."""

    upload_id: str
    recording_id: str
    storage_key: str
    part_size_bytes: int = field(metadata={"serializer_field": ByteSizeField()})
    total_parts: int
    parts: list[MultipartPartURLDTO]
    expires_at: str


@dataclass
class MultipartMintDTO:
    parts: list[MultipartPartURLDTO]
    expires_at: str


@dataclass
class MultipartManifestDTO:
    """What the store holds for an upload, and what is still missing."""

    upload_id: str
    recording_id: str
    part_size_bytes: int = field(metadata={"serializer_field": ByteSizeField()})
    total_parts: int
    expires_at: str
    uploaded_parts: list[StoredPartDTO]
    missing: list[int]
    parts: list[MultipartPartURLDTO]


@dataclass
class UploadLookupDTO:
    """Is this file (by fingerprint) already here?

    ``found`` false: nothing to resume, start a new upload. ``state``
    ``complete``: the recording already has it. ``in_progress``: resume
    ``upload_id`` — ``uploaded_parts`` / ``missing`` are the store's view."""

    found: bool
    state: Optional[str]
    recording_id: Optional[str]
    upload_id: Optional[str]
    part_size_bytes: Optional[int] = field(metadata={"serializer_field": ByteSizeField(allow_null=True)})
    total_parts: Optional[int]
    uploaded_parts: list[StoredPartDTO]
    missing: list[int]
    expires_at: Optional[str]


@dataclass
class CreateRecordingResponse:  # noqa: R004
    recording: RecordingDTO
    upload: UploadSessionDTO


@dataclass
class JobDTO:
    """A background job this module accepted — the receipt for a 202.

    Deliberately not the whole Job row: a caller needs to know WHICH run was
    accepted (so it can poll, and so it can recognize its own retry landing
    on the same one) and what state it is in. ``recording_id`` is here
    because the job reference travels on its own once the client stores it.
    """

    id: str
    recording_id: Optional[str]
    workspace_id: Optional[str]
    type: str
    status: str
    queued_at: str


@dataclass
class MediaURLDTO:
    """A short-lived, authorized URL to a recording's media object.

    The expiry travels *with* the URL because the client has to plan around
    it: the URL stops working, and a player that cached it has to come back
    here rather than retry a dead link forever."""

    url: str
    expires_at: str
    expires_in: int


@dataclass
class ShareUnlockDTO:
    """The token a client presents after passing a share's passcode."""

    unlock_token: str
    expires_in: int


@dataclass
class TranscriptSegmentDTO:
    """One speaker-attributed transcript segment.

    ONE shape for both readers — the owner's paginated transcript read and
    the projection inside a share link — because they are the same thing
    seen from two doors, and a client that renders a transcript must not
    have to write it twice. What differs between the doors is *whether* the
    segments are reachable at all (the share needs the ``transcript``
    grant), never their shape.
    """

    sequence_num: int
    start_time: float
    end_time: float
    speaker: Optional[str]
    text: str


@dataclass
class SharedRecordingDTO:
    """A recording as seen through a public share link.

    Field presence follows the share's granted permissions, not the
    caller's request: ``summary``, ``segments`` and ``media_url`` stay empty
    unless the link grants them. The recording's internal identifiers
    (workspace, storage keys, provider) are not part of this payload at
    all — a public link is not a window into the tenant.
    """

    id: str
    title: str
    status: str
    language: Optional[str]
    duration_seconds: Optional[float]
    created_at: str
    permissions: list[str]
    summary: Optional[str]
    media_url: Optional[str]
    segments: list[TranscriptSegmentDTO]


def poll_after_seconds(status) -> Optional[int]:
    """How long a client should wait before re-reading a recording, or ``None``.

    ``None`` is an answer, not a missing one: it means nothing will change by
    asking again (see :meth:`~stapel_recordings.models.RecordingStatus.is_processing`).
    Single source for the payload field and the ``Retry-After`` header, so the
    two can never say different numbers.
    """
    from .conf import recordings_settings
    from .models import RecordingStatus

    if not RecordingStatus.is_processing(status):
        return None
    return int(recordings_settings.POLL_INTERVAL_SECONDS)


def segment_to_dto(segment) -> TranscriptSegmentDTO:
    """One ``Segment`` row → the wire shape, for either reader.

    The speaker is flattened to the name a reader can print: the human
    ``display_name`` when someone has named the voice, else the provider's
    own label (``speaker_0``). Callers should ``select_related("speaker")``.
    """
    speaker = segment.speaker
    return TranscriptSegmentDTO(
        sequence_num=segment.sequence_num,
        start_time=segment.start_time,
        end_time=segment.end_time,
        speaker=(speaker.display_name or speaker.label) if speaker else None,
        text=segment.text,
    )


def needs_payment_reason(recording) -> Optional[str]:
    """Why the recording is parked on an empty wallet, or ``None``.

    Read from the ``needs_payment`` block the pipeline writes, and only while
    the status still says so: a stale reason left on a recording that has
    since been paid for and completed would be read as current, which is the
    failure ``_clear_last_error`` exists to prevent one field over.
    """
    from .models import RecordingStatus

    if str(recording.status) != RecordingStatus.NEEDS_PAYMENT:
        return None
    block = (recording.workflow_state or {}).get("needs_payment") or {}
    reason = block.get("reason")
    return str(reason) if reason else None


def recording_to_dto(recording) -> RecordingDTO:
    from .resources import resource_key

    poll_after = poll_after_seconds(recording.status)
    return RecordingDTO(
        id=str(recording.id),
        resource_key=resource_key(recording),
        workspace_id=str(recording.workspace_id) if recording.workspace_id else None,
        title=recording.title,
        status=recording.status,
        source_type=recording.source_type,
        language=recording.language,
        duration_seconds=recording.duration_seconds,
        segments_count=recording.segments_count,
        speakers_count=recording.speakers_count,
        word_count=recording.word_count,
        provider_used=recording.provider_used,
        transcript_storage_key=recording.transcript_storage_key,
        summary=recording.summary,
        created_at=recording.created_at.isoformat(),
        is_processing=poll_after is not None,
        poll_after_seconds=poll_after,
        needs_payment_reason=needs_payment_reason(recording),
        asr_model=recording.asr_model,
        partial_source=partial_source(recording),
        **summary_model_fields(recording),
    )


def partial_source(recording) -> Optional[PartialSourceDTO]:
    """The ``partial_source`` block ``convert`` wrote, or ``None``."""
    from .stages import PARTIAL_SOURCE_KEY

    block = (recording.workflow_state or {}).get(PARTIAL_SOURCE_KEY)
    return PartialSourceDTO(**block) if block else None


def summary_model_fields(recording) -> dict:
    """``{summary_model, summary_generated_at}`` from the stamp stored with
    the current summary; both null when there is none (no summary, or a
    summary stored before stamps existed)."""
    from .stages import summary_stamp

    stamp = summary_stamp(recording) or {}
    return {
        "summary_model": stamp.get("model"),
        "summary_generated_at": stamp.get("at"),
    }


def job_to_dto(job) -> JobDTO:
    return JobDTO(
        id=str(job.id),
        recording_id=str(job.recording_id) if job.recording_id else None,
        workspace_id=str(job.workspace_id) if job.workspace_id else None,
        type=job.type,
        status=job.status,
        queued_at=job.queued_at.isoformat(),
    )


def shared_recording_to_dto(access) -> SharedRecordingDTO:
    """Project a recording through a :class:`~stapel_recordings.shares.ShareAccess`.

    The projection is the enforcement point: a field the share does not
    grant is not fetched, not rendered and not reachable by asking again
    with a different query parameter."""
    from . import media, shares
    from .conf import recordings_settings

    recording = access.recording
    segments: list[TranscriptSegmentDTO] = []
    if access.has(shares.PERM_TRANSCRIPT):
        segments = [
            segment_to_dto(s)
            for s in recording.segments.select_related("speaker").all()
        ]

    media_url = None
    if access.has(shares.PERM_MEDIA):
        try:
            media_url = media.issue_media_url(
                recording,
                ttl_seconds=int(recordings_settings.SHARE_MEDIA_URL_TTL_SECONDS),
            ).url
        except media.MediaUnavailable:
            # No object, or a backend that can only produce a permanent URL.
            # The payload says "no media" rather than smuggling out a URL
            # that never expires — a share is the one caller where a leaked
            # forever-URL has no owner to notice it (audit STORE-01).
            media_url = None

    return SharedRecordingDTO(
        id=str(recording.id),
        title=recording.title,
        status=recording.status,
        language=recording.language,
        duration_seconds=recording.duration_seconds,
        created_at=recording.created_at.isoformat(),
        permissions=list(access.permissions),
        summary=recording.summary if access.has(shares.PERM_SUMMARY) else None,
        media_url=media_url,
        segments=segments,
    )


def media_grant_to_dto(grant) -> MediaURLDTO:
    return MediaURLDTO(
        url=grant.url,
        expires_at=grant.expires_at.isoformat(),
        expires_in=int(grant.ttl_seconds),
    )


def capabilities_to_dto() -> RecordingCapabilitiesDTO:
    from .conf import recordings_settings

    return RecordingCapabilitiesDTO(summaries=bool(recordings_settings.SUMMARIZE_ENABLED))


def upload_limits_to_dto() -> UploadLimitsDTO:
    from .services import upload_limits

    return UploadLimitsDTO(**upload_limits())


def upload_session_to_dto(session) -> UploadSessionDTO:
    return UploadSessionDTO(
        id=str(session.id),
        presigned_url=session.presigned_url,
        storage_key=session.storage_key,
        max_size_bytes=session.max_size_bytes,
        expires_at=session.expires_at.isoformat(),
    )
