"""Service-layer helpers: recording creation, upload sessions, finalize.

Object I/O goes through the STORAGE seam; the pipeline is kicked by
emitting ``recording.uploaded`` through the transactional outbox (no inline
publish → no publish-after-commit loss).

Upload invariants
-----------------
A presigned URL is an unattended write into the bucket: between issuing it
and finalizing, the only party in the loop is the client. Everything the
client says about the object (its name, its size, its type) is therefore a
*request*, and the server's own reading of the stored object is the only
fact. This module is written around that split:

- a declared size is checked **before** any storage state exists, and is
  what the session binds the object to — not a number recorded for
  display (``UploadSession.max_size_bytes`` is an enforced ceiling);
- the number of presigned part URLs one session mints is capped;
- one recording has at most one live upload session — a new one supersedes
  and aborts the old one instead of leaving orphan multiparts behind;
- ``finalize_upload`` accepts nothing on the client's word: the object must
  exist, its measured size must be within the session ceiling, and its
  leading bytes must pass the content policy. A failure aborts and cleans
  up, leaves the recording out of ``queued``, and **does not enqueue the
  pipeline** — no downstream work is started by an upload that never
  satisfied its invariants;
- and a check that cannot RUN counts as a failure, not as a pass: if the
  storage backend cannot serve the ranged read the content policy needs,
  finalize refuses (:class:`UploadContentUncheckable`) instead of accepting
  bytes nothing has looked at. Accepting them is a decision, and it is
  spelled ``UPLOAD_CONTENT_POLICY = "off"``.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from stapel_core.django.api.errors import ERR_500_INTERNAL, StapelServiceError

from . import chunked, duplicates, events, media_types
from .conf import ownership, recordings_settings
from .errors import (
    ERR_400_MULTIPART_PARTS_INVALID,
    ERR_400_UPLOAD_SIZE_INVALID,
    ERR_404_NOT_FOUND,
    ERR_409_INVALID_STATE,
    ERR_413_TOO_LARGE,
    ERR_415_UNSUPPORTED_MEDIA,
    ERR_503_UPLOAD_UNVERIFIABLE,
)
from .models import Recording, RecordingStatus, UploadSession
from .storage import get_storage

logger = logging.getLogger(__name__)

#: Comm Function the workspaces module exposes to answer membership questions
#: by name (no import of that app). See stapel_workspaces.functions.
WORKSPACES_CHECK_MEMBERSHIP = "workspaces.check_membership"


# Every refusal below is a StapelServiceError: it carries its HTTP status,
# registry key and params, so ``stapel_exception_handler`` turns it into the
# standard error envelope wherever it escapes a DRF view — a host view that
# calls this module directly needs no try/except of its own. Each keeps its
# original built-in base (ValueError / RuntimeError) so existing
# ``except ValueError`` callers still catch it.


class UploadTooLarge(StapelServiceError, ValueError):
    """A declared or measured upload size exceeds the allowed ceiling.

    HTTP: ``413 error.413.recording_too_large`` with ``{size, limit}``."""

    def __init__(self, size, limit):
        super().__init__(413, ERR_413_TOO_LARGE, params={"size": size, "limit": limit})
        self.args = (f"upload size {size!r} exceeds limit {limit}",)
        self.size = size
        self.limit = limit


class InvalidUploadSize(UploadTooLarge):
    """A declared upload size is not a size: missing when required,
    non-numeric, zero or negative.

    HTTP: ``400 error.400.recording_upload_size_invalid`` with ``{limit}``.
    A subclass of :class:`UploadTooLarge` so a caller that caught that for
    every size problem keeps catching this one."""

    def __init__(self, size, limit):
        StapelServiceError.__init__(
            self, 400, ERR_400_UPLOAD_SIZE_INVALID, params={"limit": limit}
        )
        self.args = (f"upload size {size!r} is not a positive size (limit {limit})",)
        self.size = size
        self.limit = limit


class UploadNotStored(StapelServiceError, ValueError):
    """Finalize was asked to complete an upload whose object is missing or
    empty in storage.

    HTTP: ``409 error.409.recording_invalid_state``. Nothing is deleted: the
    session stays open, so the client sends the file (again) and finalizes
    again, or just finalizes again if the file was on its way."""

    def __init__(self, key: str):
        super().__init__(409, ERR_409_INVALID_STATE)
        self.args = (f"no stored object for upload key {key!r}",)
        self.key = key


class InvalidMultipartParts(StapelServiceError, ValueError):
    """The caller-supplied multipart part list is malformed or oversized.

    HTTP: ``400 error.400.recording_multipart_parts_invalid`` with
    ``{max_parts}``."""

    def __init__(self, detail: str, *, max_parts: int | None = None):
        if max_parts is None:
            max_parts = int(recordings_settings.MAX_MULTIPART_PARTS)
        super().__init__(400, ERR_400_MULTIPART_PARTS_INVALID, params={"max_parts": max_parts})
        self.args = (detail,)
        self.detail = detail
        self.max_parts = max_parts


class MultipartMisconfigured(InvalidMultipartParts):
    """``MAX_UPLOAD_BYTES / MULTIPART_PART_SIZE`` needs more parts than
    ``MAX_MULTIPART_PARTS`` allows — the deployment's settings, not the
    caller's request. Also reported by the ``stapel_recordings.E005``
    system check, so a checked deployment never reaches this.

    HTTP: ``500 error.500.internal`` — a 4xx would blame the client."""

    def __init__(self, detail: str, *, max_parts: int | None = None):
        super().__init__(detail, max_parts=max_parts)
        self.http_status = 500
        self.error_key = ERR_500_INTERNAL
        self.error_params = {}


class UploadContentUncheckable(StapelServiceError, RuntimeError):
    """The stored upload could not be checked, or its parts not assembled: the
    store did not answer, or
    ``UPLOAD_CONTENT_POLICY`` is on and the storage backend cannot serve the
    ranged read the gate needs.

    A deployment fault, not a caller fault: the upload may well be fine, but
    nothing here can tell. A gate that cannot run refuses — the alternative
    is that the policy silently does not apply — and deletes nothing, so a
    later finalize of the same upload can still accept it.

    HTTP: ``503 error.503.recording_upload_unverifiable``."""

    def __init__(self, key: str, backend: str, policy: str, detail: str | None = None):
        super().__init__(503, ERR_503_UPLOAD_UNVERIFIABLE)
        self.args = (
            f"{backend} {detail or 'cannot serve a ranged read'}, so "
            f"UPLOAD_CONTENT_POLICY {policy!r} could not be applied to {key!r}",
        )
        self.key = key
        self.backend = backend
        self.policy = policy


class UnsupportedUploadExtension(StapelServiceError, ValueError):
    """Raised when a caller-supplied upload filename is missing, has no
    extension, or one outside ``UPLOAD_EXTENSION_ALLOWLIST``.

    HTTP: ``415 error.415.recording_unsupported_media``."""

    def __init__(self, ext: str):
        super().__init__(415, ERR_415_UNSUPPORTED_MEDIA)
        self.args = (f"unsupported upload extension: {ext!r}",)
        self.ext = ext


#: Declared media type -> object-key extension, for a file whose NAME
#: carries no extension. Audio and video types only: a declared type is a
#: hint, the content gate and the convert stage's probe are what decide.
CONTENT_TYPE_EXTENSIONS = {
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/m4a": "m4a",
    "audio/aac": "aac",
    "audio/x-aac": "aac",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/ogg": "ogg",
    "audio/opus": "opus",
    "audio/webm": "webm",
    "audio/flac": "flac",
    "audio/x-flac": "flac",
    "audio/amr": "amr",
    "audio/3gpp": "3gp",
    "audio/aiff": "aiff",
    "audio/x-aiff": "aiff",
    "audio/x-ms-wma": "wma",
    "video/mp4": "mp4",
    "video/quicktime": "mov",
    "video/webm": "webm",
    "video/x-matroska": "mkv",
    "video/3gpp": "3gp",
}


def _name_extension(filename: str) -> str | None:
    """The extension a file NAME carries, or None when it carries none.

    "notulen 1" has none, and neither do "Meeting 25.09" or "Diego. Mision
    y Vision": a suffix after the last dot counts as an extension only when
    it looks like one (1-5 characters, letters or digits, at least one
    letter). Otherwise a name a phone recorder or a person chose is read as
    a file type and refused.
    """
    _, dot, ext = filename.rpartition(".")
    ext = ext.strip().lower()
    if not dot or not ext:
        return None
    if len(ext) > 5 or not ext.isalnum() or ext.isdigit():
        return None
    return ext


def validated_upload_ext(filename: str, content_type: str | None = None) -> str:
    """Return the object-key suffix (``.mp3``) for *filename*.

    A name with an extension outside ``UPLOAD_EXTENSION_ALLOWLIST`` raises
    :class:`UnsupportedUploadExtension` — the person named a file type we
    do not take. A name with NO extension falls back to the declared
    *content_type* (audio/video types only, see
    :data:`CONTENT_TYPE_EXTENSIONS`); with neither, it raises."""
    if not filename:
        raise UnsupportedUploadExtension(filename)
    allowlist = {e.lower() for e in (recordings_settings.UPLOAD_EXTENSION_ALLOWLIST or [])}
    ext = _name_extension(filename)
    if ext is None:
        declared = (content_type or "").split(";")[0].strip().lower()
        ext = CONTENT_TYPE_EXTENSIONS.get(declared)
        if ext is None:
            raise UnsupportedUploadExtension(filename)
    if ext not in allowlist:
        raise UnsupportedUploadExtension(ext)
    return f".{ext}"


def _storage_key(
    recording: Recording, *, filename: str, content_type: str | None = None
) -> str:
    prefix = recordings_settings.STORAGE_PREFIX.strip("/")
    base = f"{prefix}/{recording.storage_scope}/{recording.id}/audio"
    return f"{base}{validated_upload_ext(filename, content_type)}"


def check_workspace_membership(*, user_id, workspace_id) -> bool:
    """True iff *user_id* is an accepted member of *workspace_id*.

    Asks the workspaces module by comm name (``workspaces.check_membership``)
    — no import of that app, the transport is deployment config. **Fails
    closed**: any wiring/provider failure (workspaces not deployed, route not
    configured, provider error) denies access rather than leaking another
    member's recordings."""
    from stapel_core.comm import call
    from stapel_core.comm.exceptions import CommError

    if user_id is None or workspace_id is None:
        return False
    try:
        result = call(
            WORKSPACES_CHECK_MEMBERSHIP,
            {"workspace_id": str(workspace_id), "user_id": str(user_id)},
        )
    except CommError:
        return False
    return bool(isinstance(result, dict) and result.get("is_member"))


def accepted_upload_limit() -> int:
    """The size ceiling this deployment will accept for one upload.

    Two different numbers, because with audio-only ingest active the thing
    received and the thing kept are not the same object: the container is
    transport, deleted minutes after its audio track is extracted, so what
    bounds it is bandwidth and ffmpeg time
    (``MAX_CONTAINER_UPLOAD_BYTES``), not the storage bill. Switch the
    policy off — or drop ``convert`` from the ``PIPELINE``, or point
    NORMALIZER at the passthrough — and the upload IS the stored object, so
    the storage-shaped ``MAX_UPLOAD_BYTES`` applies again, without anyone
    having to remember to lower a second setting.

    The single source for the 413 line: :func:`_checked_declared_size`
    enforces this number and :func:`upload_limits` publishes it, so a
    frontend's local refusal and the server's cannot disagree.
    """
    from .normalize import audio_only_ingest_active

    if audio_only_ingest_active():
        return int(recordings_settings.MAX_CONTAINER_UPLOAD_BYTES)
    return int(recordings_settings.MAX_UPLOAD_BYTES)


def _checked_declared_size(declared: int | None, *, required: bool) -> int:
    """Validate a caller-declared upload size against the accepted ceiling.

    Runs before any storage state is created: an oversized request must not
    leave a session row, a multipart upload id or a signed URL behind."""
    limit = accepted_upload_limit()
    if declared is None:
        if required:
            raise InvalidUploadSize(declared, limit)
        return limit
    try:
        size = int(declared)
    except (TypeError, ValueError) as exc:
        raise InvalidUploadSize(declared, limit) from exc
    if size <= 0:
        raise InvalidUploadSize(size, limit)
    if size > limit:
        raise UploadTooLarge(size, limit)
    return size


def upload_limits() -> dict:
    """The upload ceilings a client should know BEFORE it sends a byte.

    The same numbers :func:`_checked_declared_size` and
    :func:`start_multipart_upload` enforce, read from the live settings —
    served by ``GET /recordings/api/v1/recordings/upload-limits`` so a
    frontend can refuse an oversized file locally and phrase the refusal
    with the real limit.

    It also says what will be KEPT of that file: with ``audio_only_ingest``
    true the container is transport and the stored object is the mono audio
    track at ``stored_audio_*``, which is why ``max_upload_bytes`` is the
    larger of the two ceilings. ``stored_bytes_per_hour`` is the number a
    UI needs to tell someone what an hour of recording costs them.
    """
    from .normalize import audio_only_ingest_active, audio_profile

    profile = audio_profile()
    return {
        "max_upload_bytes": accepted_upload_limit(),
        "max_stored_bytes": int(recordings_settings.MAX_STORED_BYTES),
        "audio_only_ingest": audio_only_ingest_active(),
        "stored_audio_codec": profile.codec,
        "stored_audio_channels": profile.channels,
        "stored_audio_sample_rate": profile.sample_rate,
        "stored_bytes_per_hour": profile.bytes_per_hour,
        "multipart_part_size": int(recordings_settings.MULTIPART_PART_SIZE),
        "max_multipart_parts": int(recordings_settings.MAX_MULTIPART_PARTS),
        "allowed_extensions": sorted(
            e.lower() for e in (recordings_settings.UPLOAD_EXTENSION_ALLOWLIST or [])
        ),
        "ownership": ownership(),
    }


#: ``presigned_url`` of a session row kept only because it names an object
#: that is, or may still come to be, in the store. Such a row is no upload any
#: more: ``finalized_at`` is set, ``is_multipart`` and ``fingerprint`` are
#: cleared, so no version of this library finishes, resumes, finds or drops
#: it. ``PUT``: its address may still be written to; ``PARTS``: a multipart
#: upload, which cannot once it is aborted (``multipart_upload_id`` empty).
REPLACED = "replaced:"
REPLACED_PUT = REPLACED + "put"
REPLACED_PARTS = REPLACED + "parts"


def is_replaced(session: UploadSession) -> bool:
    return session.presigned_url.startswith(REPLACED)


def _gone() -> StapelServiceError:
    return StapelServiceError(404, ERR_404_NOT_FOUND)


def _lock_recording(recording_id) -> Recording:
    """The row, locked. 404 when an erasure removed it first: whoever holds
    this lock may create objects for the recording, nobody else."""
    recording = Recording.objects.select_for_update().filter(pk=recording_id).first()
    if recording is None:
        raise _gone()
    return recording


def _replace_session(session: UploadSession) -> None:
    """Close *session* and keep its row as the pointer to its object."""
    if not is_replaced(session):
        session.presigned_url = REPLACED_PARTS if session.is_multipart else REPLACED_PUT
    session.finalized_at = session.finalized_at or timezone.now()
    session.is_multipart = False
    # Never NULL: a host looks its own single-PUT session up by that.
    session.multipart_upload_id = session.multipart_upload_id or ""
    session.fingerprint = None
    session.save(update_fields=[
        "presigned_url", "finalized_at", "is_multipart", "fingerprint",
        "multipart_upload_id",
    ])


def _after_commit(call, recording_id) -> None:
    """Run ``call(recording_id)`` once the current transaction is committed.
    What it raises is logged and does not reach the caller."""

    def run():  # Django logs the ``__qualname__``, which a partial has not
        call(recording_id)

    transaction.on_commit(run, robust=True)


def _let_go(session: UploadSession, *, successor_keys=()) -> None:
    """End an unfinished session. Its row goes only when it is not the last
    pointer to an object that may exist. Raises when the store did not abort
    the upload; nothing is changed then."""
    if session.multipart_upload_id:
        get_storage().abort_multipart_upload(session.storage_key, session.multipart_upload_id)
        session.multipart_upload_id = ""
    if session.storage_key in successor_keys:
        session.delete()
        return
    if session.is_multipart or session.presigned_url == REPLACED_PARTS:
        try:
            exists, _size = get_storage().head_object(session.storage_key)
        except Exception:
            exists = True  # not known to be absent
        if not exists:
            session.delete()
            return
    _replace_session(session)


def _supersede_open_sessions(recording: Recording, key: str) -> None:
    """Close any not-yet-finalized session of *recording*, for a new one that
    writes to *key*. Runs under the recording's lock.

    One recording, one live upload session. Without this, every retry of the
    client's "start upload" call mints another presigned URL and (for
    multipart) another server-side upload id that nothing ever aborts —
    unbounded orphan state in the bucket, paid for by the tenant.

    The store is only asked here, not changed: when the new start fails, the
    old session comes back and its upload must be whole. The aborts follow the
    commit; until one is certain the closed row holds the upload id."""
    to_abort = False
    for stale in recording.upload_sessions.filter(
        Q(finalized_at__isnull=True) | Q(presigned_url__startswith=REPLACED)
    ):
        if stale.multipart_upload_id:
            _replace_session(stale)
            to_abort = True
        else:
            _let_go(stale, successor_keys={key})
    if to_abort:
        _after_commit(_abort_replaced_uploads, recording.pk)


@transaction.atomic
def create_upload_session(
    *,
    recording: Recording,
    filename: str,
    declared_size_bytes: int | None = None,
    content_type: str | None = None,
    fingerprint: str | None = None,
    allow_duplicate: bool = False,
) -> UploadSession:
    """Create a single-PUT presigned upload session.

    The *filename* extension is validated against
    ``UPLOAD_EXTENSION_ALLOWLIST`` and appended to the object key
    (``…/audio.mp3``).

    *declared_size_bytes*, when given, is validated against
    ``MAX_UPLOAD_BYTES`` up front and becomes the session's enforced
    ceiling — finalize rejects an object measured above it. Without it the
    ceiling is ``MAX_UPLOAD_BYTES``. *content_type* is bound into the
    presigned URL where the backend supports it, so the signature only
    admits an upload declaring that type.

    *fingerprint* (fingerprint v1 of the whole file, as the client computed
    it) is kept on the session so a later upload of the same file by the
    same owner is recognised; it is the client's claim, not verified, and
    only ever refuses that owner's own uploads. A live recording of the
    owner already holding it raises :class:`.duplicates.UploadDuplicate`
    unless *allow_duplicate*."""
    if fingerprint is not None and not chunked.is_sha256_hex(fingerprint):
        raise InvalidMultipartParts("fingerprint must be 64 lower-case hex chars")
    if fingerprint is not None:
        duplicates.refuse_duplicate(
            owner_id=recording.owner_id,
            fingerprint=fingerprint,
            allow_duplicate=allow_duplicate,
            recording=recording,
        )
    max_size = _checked_declared_size(declared_size_bytes, required=False)
    storage = get_storage()
    key = _storage_key(recording, filename=filename, content_type=content_type)
    ttl = int(recordings_settings.UPLOAD_SESSION_TTL_SECONDS)
    _lock_recording(recording.pk)
    _supersede_open_sessions(recording, key)
    presigned_url = storage.presigned_put_url(
        key, expires_seconds=ttl, content_type=content_type
    )
    session = UploadSession.objects.create(
        recording=recording,
        presigned_url=presigned_url,
        storage_key=key,
        max_size_bytes=max_size,
        expires_at=timezone.now() + timedelta(seconds=ttl),
        fingerprint=fingerprint,
    )
    if recording.status == RecordingStatus.CREATED:
        recording.status = RecordingStatus.UPLOADING
        recording.save(update_fields=["status", "updated_at"])
    return session


@transaction.atomic
def start_multipart_upload(
    *,
    recording: Recording,
    file_size_bytes: int,
    content_type: str | None = None,
    filename: str,
    fingerprint: str | None = None,
    allow_duplicate: bool = False,
) -> tuple[UploadSession, list[dict], int]:
    """Initiate a multipart upload. Returns (session, parts, part_size).

    *filename* behaves as in :func:`create_upload_session` (validated
    extension appended to the object key). *file_size_bytes* is required,
    must be positive and within ``MAX_UPLOAD_BYTES``, and becomes the
    session's enforced ceiling; the derived part count is additionally
    capped by ``MAX_MULTIPART_PARTS``.

    With *fingerprint* (fingerprint v1, :mod:`.chunked`) the upload is
    VERIFIED: the store refuses a part without its SHA-256, the session
    freezes fingerprint / part size / part count, and ``parts`` is empty —
    part URLs are minted later, bound to each part's hash
    (:func:`.chunked.mint_part_urls`).

    A live recording of the same owner already holding *fingerprint* raises
    :class:`.duplicates.UploadDuplicate` (409) before any storage state
    exists, unless *allow_duplicate* — then the explicit request is recorded
    on *recording* (:func:`.duplicates.judge_run` charges that run)."""
    if fingerprint is not None and not chunked.is_sha256_hex(fingerprint):
        raise InvalidMultipartParts("fingerprint must be 64 lower-case hex chars")
    if fingerprint is not None:
        duplicates.refuse_duplicate(
            owner_id=recording.owner_id,
            fingerprint=fingerprint,
            allow_duplicate=allow_duplicate,
            recording=recording,
        )
    max_size = _checked_declared_size(file_size_bytes, required=True)
    part_size = int(recordings_settings.MULTIPART_PART_SIZE)
    num_parts = max(1, (max_size + part_size - 1) // part_size)
    part_cap = int(recordings_settings.MAX_MULTIPART_PARTS)
    if num_parts > part_cap:
        raise MultipartMisconfigured(
            f"{num_parts} parts exceeds MAX_MULTIPART_PARTS ({part_cap}) — "
            "raise MULTIPART_PART_SIZE or lower MAX_UPLOAD_BYTES",
            max_parts=part_cap,
        )

    storage = get_storage()
    key = _storage_key(recording, filename=filename, content_type=content_type)
    ttl = int(recordings_settings.MULTIPART_SESSION_TTL_SECONDS)
    _lock_recording(recording.pk)
    _supersede_open_sessions(recording, key)

    if fingerprint is not None:
        upload_id = storage.create_multipart_upload(
            key, content_type=content_type, checksum_algorithm=chunked.CHECKSUM_ALGORITHM
        )
        parts = []
    else:
        upload_id = storage.create_multipart_upload(key, content_type=content_type)
        parts = [
            {
                "part_number": n,
                "presigned_url": storage.presigned_upload_part_url(
                    key, upload_id, n, expires_seconds=ttl
                ),
            }
            for n in range(1, num_parts + 1)
        ]
    session = UploadSession.objects.create(
        recording=recording,
        presigned_url="",
        storage_key=key,
        max_size_bytes=max_size,
        expires_at=timezone.now() + timedelta(seconds=ttl),
        is_multipart=True,
        multipart_upload_id=upload_id,
        fingerprint=fingerprint,
        part_size_bytes=part_size if fingerprint is not None else None,
        total_parts=num_parts if fingerprint is not None else None,
    )
    if recording.status == RecordingStatus.CREATED:
        recording.status = RecordingStatus.UPLOADING
        recording.save(update_fields=["status", "updated_at"])
    return session, parts, part_size


@transaction.atomic
def abort_multipart_upload_session(*, session: UploadSession) -> None:
    """Drop an unfinished upload. A file that was already assembled stays,
    and so does the closed row that names it, until the recording is erased
    or another upload of it is accepted. A finished upload is left alone."""
    _lock_recording(session.recording_id)
    current = UploadSession.objects.filter(pk=session.pk).first()
    if current is None:
        return
    session.finalized_at = current.finalized_at
    if current.finalized_at is None:
        _let_go(current)


def _validated_parts(session: UploadSession, parts: list[dict] | None) -> list[dict]:
    """Check the caller's part list before it is sent to storage.

    Validation happens *before* ``complete_multipart_upload`` because a
    completed multipart is a materialized object: rejecting afterwards means
    the bad object already exists and has to be cleaned up."""
    items = list(parts or [])
    cap = int(recordings_settings.MAX_MULTIPART_PARTS)
    if len(items) > cap:
        raise InvalidMultipartParts(
            f"{len(items)} parts exceeds MAX_MULTIPART_PARTS ({cap})", max_parts=cap
        )
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            raise InvalidMultipartParts(f"part entry is not an object: {item!r}")
        number = item.get("PartNumber", item.get("part_number"))
        try:
            number = int(number)
        except (TypeError, ValueError) as exc:
            raise InvalidMultipartParts(f"part entry without a part number: {item!r}") from exc
        if number < 1 or number > cap:
            raise InvalidMultipartParts(f"part number out of range: {number}")
        if number in seen:
            raise InvalidMultipartParts(f"duplicate part number: {number}")
        seen.add(number)
    return items


def _assemble(session: UploadSession, parts: list[dict]) -> None:
    """Have the store make one object of the parts."""
    storage = get_storage()
    try:
        storage.complete_multipart_upload(
            session.storage_key, session.multipart_upload_id, parts
        )
    except Exception as exc:
        # The object may be there all the same: an answer can get lost.
        logger.warning(
            "upload: the store did not confirm the assembly of %s; the upload is kept",
            session.storage_key, exc_info=True,
        )
        raise UploadContentUncheckable(
            session.storage_key, type(storage).__name__,
            str(recordings_settings.UPLOAD_CONTENT_POLICY), "did not confirm the assembly",
        ) from exc


def _verify_stored_object(session: UploadSession) -> int:
    """Measure the stored object and enforce every invariant on it.

    Returns the measured size. Raises :class:`UploadNotStored`,
    :class:`UploadTooLarge`,
    :class:`~stapel_recordings.media_types.UnsupportedUploadContent`, or
    :class:`UploadContentUncheckable` when the content policy is on and the
    backend cannot serve the ranged read it needs.

    The caller-declared size is deliberately NOT a fallback here: a HEAD
    that finds nothing, or finds a zero-byte object, means the presigned
    write never landed, and believing the client at that point is how an
    empty recording enters the pipeline with a size someone will be billed
    for."""
    storage = get_storage()
    policy = str(recordings_settings.UPLOAD_CONTENT_POLICY)

    def unanswered(what: str) -> UploadContentUncheckable:
        logger.warning(
            "upload: the store did not answer for %s (%s); the upload is kept",
            session.storage_key, what, exc_info=True,
        )
        return UploadContentUncheckable(
            session.storage_key, type(storage).__name__, policy, f"did not answer ({what})"
        )

    try:
        exists, actual_size = storage.head_object(session.storage_key)
    except Exception as exc:
        raise unanswered("size") from exc
    if exists and actual_size is None:
        raise unanswered("size")
    if not exists or not actual_size:
        raise UploadNotStored(session.storage_key)
    actual_size = int(actual_size)
    if actual_size > int(session.max_size_bytes):
        too_large = UploadTooLarge(actual_size, int(session.max_size_bytes))
        # Above a size the client declared itself is no reason to delete.
        too_large.object_refused = actual_size > accepted_upload_limit()
        raise too_large

    if policy != media_types.POLICY_OFF:
        try:
            prefix = storage.read_prefix(session.storage_key, media_types.PREFIX_BYTES)
        except NotImplementedError as exc:
            # A gate that cannot run must refuse, not wave the object
            # through. Falling through here (the old behaviour) meant
            # UPLOAD_CONTENT_POLICY silently did not apply on any backend
            # without ranged reads — including a host's OWN backend, which
            # inherits that NotImplementedError from RecordingStorage by
            # doing nothing, so the gate switched itself off by omission and
            # an executable or HTML polyglot landed under an audio.mp3 key.
            # Turning the gate off is a decision, so it has to be stated:
            # UPLOAD_CONTENT_POLICY = "off".
            logger.error(
                "upload: storage backend %s cannot read a prefix — content "
                "policy %r could not be applied to %s; refusing the upload "
                "(implement RecordingStorage.read_prefix, or set "
                "UPLOAD_CONTENT_POLICY='off' to accept unchecked bytes)",
                type(storage).__name__, policy, session.storage_key,
            )
            raise UploadContentUncheckable(
                session.storage_key, type(storage).__name__, policy
            ) from exc
        except Exception as exc:
            raise unanswered("content") from exc
        try:
            media_types.check_prefix(prefix, policy=policy)
        except media_types.UnsupportedUploadContent as exc:
            if len(prefix) < min(media_types.PREFIX_BYTES, actual_size):
                # Judged on less than was asked for: a cut answer.
                raise unanswered("content") from exc
            raise
    return actual_size


@transaction.atomic
def _cleanup_failed_upload(session: UploadSession) -> bool:
    """Remove the object and session of an upload whose stored content was
    checked and refused, so a rejected upload costs the tenant nothing.

    False when the store did not delete: the session stays with the object it
    names, and a repeated finalize refuses and deletes again."""
    # Another upload may have taken the key over since the content was read;
    # none can while the recording is locked.
    Recording.objects.select_for_update().filter(pk=session.recording_id).first()
    row = UploadSession.objects.filter(pk=session.pk, finalized_at__isnull=True)
    if not row.exists():
        return True
    try:
        get_storage().delete_object(session.storage_key)
    except Exception:
        logger.warning(
            "upload: could not delete rejected object %s", session.storage_key, exc_info=True
        )
        return False
    row.delete()
    return True


def finalize_upload(
    *, session: UploadSession, file_size_bytes: int | None = None, parts: list[dict] | None = None
) -> Recording:
    """Finalize an upload and enqueue the pipeline.

    Idempotent: if the recording already has a ``file_storage_key`` (a
    concurrent finalize won), returns it without re-emitting. Emits
    ``recording.uploaded`` through the outbox — the event leaves iff this
    transaction commits, and it is only reached once every invariant in
    :func:`_verify_stored_object` holds.

    *file_size_bytes* is a client claim, kept for API compatibility. It is
    checked against the session ceiling and otherwise ignored: the recorded
    size is what storage reports.

    Raises :class:`UploadNotStored`, :class:`UploadTooLarge`,
    :class:`InvalidMultipartParts`,
    :class:`~stapel_recordings.media_types.UnsupportedUploadContent` or
    :class:`UploadContentUncheckable` when the upload is not acceptable — or,
    for the last one, cannot be shown to be. In every one of those cases the
    recording stays out of ``queued`` and no ``recording.uploaded`` event is
    emitted.

    The object and the session are deleted only when a check that ran refused
    the stored content: its type, or a measured size above
    :func:`accepted_upload_limit`. An absent object, a store that did not
    answer and a number the client sent delete nothing.

    The same finalize can be repeated. After a multipart upload was assembled
    it finishes if the store's answer to the assembly had arrived here and a
    later step failed. If that answer was lost, or the process died before it
    was recorded, the row still holds an upload id the store has dropped:
    every repeat raises :class:`UploadContentUncheckable`, the recording stays
    ``uploading`` and the file stays in the store.

    A verified (fingerprint) session is checked against the store first
    (:func:`.chunked.verify_manifest`): :class:`.chunked.UploadPartsMissing`
    and :class:`.chunked.UploadPartMismatch` leave the session and its
    parts in place, so the client re-sends and completes again.
    """
    try:
        return _finalize_upload_locked(
            session=session, file_size_bytes=file_size_bytes, parts=parts
        )
    except Exception as exc:
        # OUTSIDE the finalize transaction on purpose: that transaction has
        # just been unwound by this exception, so anything written inside it
        # would roll back with it.
        refused = isinstance(exc, media_types.UnsupportedUploadContent) or getattr(
            exc, "object_refused", False
        )
        if refused and _cleanup_failed_upload(session):
            raise
        if getattr(session, "_assembled", False):
            # The store said it assembled the parts and has dropped the upload
            # id: a repeat must check the object, not assemble again.
            session.multipart_upload_id = ""
            UploadSession.objects.filter(pk=session.pk, finalized_at__isnull=True).update(
                multipart_upload_id=""
            )
        raise


@transaction.atomic
def _finalize_upload_locked(
    *, session: UploadSession, file_size_bytes: int | None = None, parts: list[dict] | None = None
) -> Recording:
    recording = _lock_recording(session.recording_id)
    # Two independent "already done" markers, and the session's is the one
    # that keeps holding after the pipeline has run: with audio-only ingest
    # the ``convert`` stage deletes the source container and CLEARS
    # ``file_storage_key``, so a late duplicate finalize would otherwise
    # find an empty key, re-verify an object that no longer exists, and
    # answer 409 for an upload that in fact succeeded.
    if recording.file_storage_key or (session.finalized_at and not is_replaced(session)):
        return recording  # already finalized
    # What happened to the upload while this waited for the lock.
    current = UploadSession.objects.filter(pk=session.pk).first()
    if current is None or is_replaced(current):
        raise _gone()
    if current.finalized_at:
        return recording
    session.multipart_upload_id = current.multipart_upload_id

    if file_size_bytes is not None and int(file_size_bytes) > int(session.max_size_bytes):
        raise UploadTooLarge(int(file_size_bytes), int(session.max_size_bytes))

    if session.fingerprint and session.multipart_upload_id:
        # Verified upload: the store's own part list is checked and used.
        checked = chunked.verify_manifest(session, _validated_parts(session, parts))
        _assemble(session, checked)
    elif session.is_multipart and session.multipart_upload_id:
        _assemble(session, _validated_parts(session, parts))

    if session.is_multipart:
        session._assembled = True
    actual_size = _verify_stored_object(session)

    session.finalized_at = timezone.now()
    session.save(update_fields=["finalized_at"])

    recording.file_storage_key = session.storage_key
    recording.file_size_bytes = actual_size
    recording.status = RecordingStatus.QUEUED
    recording.save(update_fields=["file_storage_key", "file_size_bytes", "status", "updated_at"])

    events.emit_uploaded(recording)
    if recording.upload_sessions.filter(presigned_url__startswith=REPLACED).exists():
        _after_commit(_delete_replaced_objects, recording.pk)
    return recording


def _abort_replaced(session: UploadSession, live: list[UploadSession], in_use) -> bool:
    """Abort the multipart upload a replaced row still names.

    False when that could delete a file in use: a backend may drop the object
    along with the upload. Raises when the store did not abort. The row keeps
    the upload id in both cases."""
    if not session.multipart_upload_id:
        return True
    key, upload_id = session.storage_key, session.multipart_upload_id
    # A backend without uploads of its own gives one id to every upload of a key.
    if (key, upload_id) not in {(s.storage_key, s.multipart_upload_id) for s in live}:
        storage = get_storage()
        if (
            key in in_use
            and not getattr(storage, "abort_keeps_object", False)
            and storage.head_object(key)[0]
        ):
            return False
        storage.abort_multipart_upload(key, upload_id)
    session.multipart_upload_id = ""
    session.save(update_fields=["multipart_upload_id"])
    return True


@transaction.atomic
def _abort_replaced_uploads(recording_id) -> None:
    """Abort what a committed start has replaced. What fails here keeps its
    row and upload id for the next start, the next accepted upload or the
    erasure."""
    recording = Recording.objects.select_for_update().filter(pk=recording_id).first()
    if recording is None:
        return
    sessions = list(recording.upload_sessions.all())
    live = [s for s in sessions if not is_replaced(s)]
    replaced = [s for s in sessions if is_replaced(s) and s.multipart_upload_id]
    in_use = _keys_in_use({s.storage_key for s in replaced}, cleaning=recording_id)
    for session in replaced:
        try:
            if _abort_replaced(session, live, in_use):
                _let_go(session, successor_keys={s.storage_key for s in live})
        except Exception:
            logger.warning(
                "upload: could not abort superseded session %s for recording %s",
                session.pk, recording_id, exc_info=True,
            )


@transaction.atomic
def _delete_replaced_objects(recording_id) -> None:
    """Delete what earlier uploads of a recording left, once a later one is
    accepted. Whatever fails here stays, with its row, until erasure."""
    recording = Recording.objects.select_for_update().filter(pk=recording_id).first()
    if recording is None:
        return
    storage = get_storage()
    sessions = list(recording.upload_sessions.all())
    replaced = [s for s in sessions if is_replaced(s)]
    live = [s for s in sessions if not is_replaced(s)]
    if not any(s.finalized_at for s in live):
        return  # nothing was accepted
    in_use = _keys_in_use({s.storage_key for s in replaced}, cleaning=recording_id)
    elsewhere = in_use - {s.storage_key for s in live}
    for session in replaced:
        try:
            aborted = _abort_replaced(session, live, in_use)
            if session.storage_key not in in_use:
                storage.delete_object(session.storage_key)
        except Exception:
            logger.warning(
                "upload: could not delete the replaced object %s (its row is kept)",
                session.storage_key, exc_info=True,
            )
            continue
        if (
            aborted and session.presigned_url == REPLACED_PARTS
            and session.storage_key not in elsewhere
        ):
            session.delete()


def _keys_in_use(keys, *, outside=(), cleaning=None) -> set[str]:
    """Those of *keys* a recording (a soft-deleted one too) or an upload
    session points at. Recordings whose id is in *outside* are not asked, nor
    are the replaced sessions of the recording *cleaning*."""
    keys, found = set(keys), set()
    if not keys:
        return found
    recordings = Recording.objects.exclude(pk__in=outside)
    for field in ("file_storage_key", "normalized_storage_key", "transcript_storage_key"):
        found.update(
            recordings.filter(**{f"{field}__in": keys}).values_list(field, flat=True)
        )
    found.update(
        UploadSession.objects.exclude(recording_id__in=outside)
        .exclude(recording_id=cleaning, presigned_url__startswith=REPLACED)
        .filter(storage_key__in=keys)
        .values_list("storage_key", flat=True)
    )
    return found


__all__ = [
    "create_upload_session",
    "start_multipart_upload",
    "abort_multipart_upload_session",
    "finalize_upload",
    "validated_upload_ext",
    "CONTENT_TYPE_EXTENSIONS",
    "upload_limits",
    "accepted_upload_limit",
    "UnsupportedUploadExtension",
    "UploadTooLarge",
    "InvalidUploadSize",
    "UploadNotStored",
    "UploadContentUncheckable",
    "InvalidMultipartParts",
    "MultipartMisconfigured",
    "check_workspace_membership",
    "WORKSPACES_CHECK_MEMBERSHIP",
]
