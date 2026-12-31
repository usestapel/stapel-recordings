"""In-memory test doubles for the storage seam and pipeline stages."""
from __future__ import annotations

import base64
import hashlib
import itertools

from stapel_recordings.stages import Stage
from stapel_recordings.storage import RecordingStorage

# Shared object store so every FakeStorage() instance (get_storage() builds a
# fresh one per resolved class) sees the same bytes.
_STORE: dict[str, bytes] = {}
_MULTIPART: dict[str, dict] = {}
_IDS = itertools.count(1)
#: complete_multipart_upload calls, in order: {key, upload_id, parts}.
COMPLETED: list[dict] = []


def reset_fake_storage() -> None:
    _STORE.clear()
    _MULTIPART.clear()
    COMPLETED.clear()


class FakeStorage(RecordingStorage):
    """Deterministic in-memory backend — no ffmpeg, no network."""

    # Stands in for a signing backend: its GET URLs carry the TTL they were
    # minted with, so a test can read back what the caller asked for.
    signs_get_urls = True

    # And it can take a PUT: the transcribe stage asks for a transcript
    # handoff only against a backend that signs one, so the fake has to say
    # yes for the pipeline tests to exercise the production path.
    signs_put_urls = True

    def presigned_put_url(self, key, *, expires_seconds=900, content_type=None):
        return f"memory://put/{key}"

    def presigned_get_url(self, key, *, expires_seconds=3600):
        # An http(s) URL, not a memory:// one: consumers hand this to a
        # player or to a redirect, and both refuse an unknown scheme.
        return f"https://fake.invalid/get/{key}?expires_in={int(expires_seconds)}"

    def internal_get_url(self, key, *, expires_seconds=3600):
        return f"http://fake-internal:8333/get/{key}?expires_in={int(expires_seconds)}"

    def internal_put_url(self, key, *, expires_seconds=900, content_type=None):
        return f"http://fake-internal:8333/put/{key}"

    def head_object(self, key):
        if key in _STORE:
            return True, len(_STORE[key])
        return False, None

    def read_prefix(self, key, length):
        return _STORE[key][:length]

    def download_to_file(self, key, dst_path):
        with open(dst_path, "wb") as fh:
            fh.write(_STORE[key])

    def upload_from_file(self, key, src_path, content_type=None):
        with open(src_path, "rb") as fh:
            _STORE[key] = fh.read()

    def put_bytes(self, key, data, content_type="application/octet-stream"):
        _STORE[key] = bytes(data)

    def get_bytes(self, key):
        return _STORE[key]

    def delete_object(self, key):
        _STORE.pop(key, None)

    def create_multipart_upload(self, key, content_type=None, *, checksum_algorithm=None):
        upload_id = f"upload-{next(_IDS)}-{key}"
        _MULTIPART[upload_id] = {"key": key, "verified": bool(checksum_algorithm), "parts": {}}
        return upload_id

    def presigned_upload_part_url(
        self, key, upload_id, part_number, *, expires_seconds=3600, sha256_b64=None
    ):
        suffix = f"?sha256={sha256_b64}" if sha256_b64 else ""
        return f"memory://part/{upload_id}/{part_number}{suffix}"

    def part_checksum_headers(self, sha256_b64):
        return {"x-amz-checksum-sha256": sha256_b64, "x-amz-sdk-checksum-algorithm": "SHA256"}

    def list_parts(self, key, upload_id):
        state = _MULTIPART.get(upload_id)
        if state is None:
            return []
        out = []
        for n in sorted(state["parts"]):
            data = state["parts"][n]
            out.append(
                {
                    "part_number": n,
                    "etag": hashlib.md5(data).hexdigest(),
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest() if state["verified"] else None,
                }
            )
        return out

    def complete_multipart_upload(self, key, upload_id, parts):
        state = _MULTIPART.pop(upload_id, None)
        stored = (state or {}).get("parts") or {}
        if stored:
            numbers = sorted(int(p["PartNumber"]) for p in parts)
            _STORE[key] = b"".join(stored[n] for n in numbers)
        else:
            _STORE.setdefault(key, b"assembled")
        COMPLETED.append({"key": key, "upload_id": upload_id, "parts": list(parts)})

    def abort_multipart_upload(self, key, upload_id):
        _MULTIPART.pop(upload_id, None)
        _STORE.pop(key, None)


def put_part(upload_id: str, part_number: int, data: bytes, *, sha256_b64: str | None = None) -> None:
    """A client PUT of one part. A verified upload refuses a part without
    the checksum header or with a digest other than the bytes' (as MinIO
    does); returns normally when the store accepted it."""
    state = _MULTIPART[upload_id]
    if state["verified"]:
        if not sha256_b64:
            raise ValueError("MissingChecksum")
        if base64.b64encode(hashlib.sha256(data).digest()).decode() != sha256_b64:
            raise ValueError("XAmzContentChecksumMismatch")
    state["parts"][int(part_number)] = bytes(data)


def put_raw_part(upload_id: str, part_number: int, data: bytes) -> None:
    """Place a part bypassing the checksum gate (a store gone wrong)."""
    _MULTIPART[upload_id]["parts"][int(part_number)] = bytes(data)


class NoRangedReadStorage(FakeStorage):
    """A backend that cannot serve a ranged read — which is what a host's
    own backend is by default, since it inherits ``read_prefix`` from
    ``RecordingStorage`` and that raises ``NotImplementedError``.

    Deliberately delegates to the base implementation instead of raising
    itself: the path being pinned is the one a backend gets by writing no
    code at all."""

    def read_prefix(self, key, length):
        return RecordingStorage.read_prefix(self, key, length)


class UnsignedFakeStorage(FakeStorage):
    """A backend that can only produce a PERMANENT URL — what
    DjangoStorageBackend does with ``storage.url()``. Media delivery must
    refuse it rather than hand the URL out (audit STORE-01)."""

    signs_get_urls = False

    def presigned_get_url(self, key, *, expires_seconds=3600):
        return f"https://public.example/bucket/{key}"


# ─── Custom stages used by pipeline extension-point tests ──────────────

STAGE_TRACE: list[str] = []


class RecordStage(Stage):
    """A trivial stage that appends its name to STAGE_TRACE."""

    name = "record"
    status = ""

    def run(self, recording, ctx):
        STAGE_TRACE.append("record")
        ctx = dict(ctx)
        ctx["record_ran"] = True
        return ctx


def redact_pii_stage(recording, ctx):
    """A callable stage — inserted before merge in a custom pipeline."""
    STAGE_TRACE.append("redact_pii")
    recording.metadata = {**(recording.metadata or {}), "redacted": True}
    recording.save(update_fields=["metadata", "updated_at"])
    return ctx


class SpyMergeStage(Stage):
    """Replacement for the built-in merge stage (swap-a-built-in test)."""

    name = "merge"
    status = ""

    def run(self, recording, ctx):
        STAGE_TRACE.append("spy_merge")
        recording.transcript_storage_key = "spy://transcript"
        recording.save(update_fields=["transcript_storage_key", "updated_at"])
        return ctx


def only_record_resolver(recording):
    """PIPELINE_RESOLVER seam double — a runtime/DB-sourced pipeline that
    ignores the PIPELINE setting and returns a single 'record' stage."""
    return ["record"]


def unaffordable_normalize(src_path, dst_path):
    """NORMALIZER seam double standing in for a host's affordability gate —
    the free-cap / balance check iron-recordings does before transcoding."""
    from stapel_recordings.normalize import NormalizePaymentRequired

    raise NormalizePaymentRequired("insufficient_credits", "balance 0, needs 47 min")


def broken_resolver(recording):
    """PIPELINE_RESOLVER double that fails (missing per-workspace row, DB
    glitch) — used to assert bounded retry -> DLQ instead of a crash loop."""
    raise RuntimeError("pipeline definition unavailable")


# ── ERASURE_CLIENT seam double ────────────────────────────────────────
#
# The scheduled purge asks a gdpr client to OPEN an erasure; it never
# deletes anything itself. stapel-gdpr is not installed in this suite (this
# package does not depend on it), so the seam is what the tests drive.

#: (subject_type, subject_key, workspace_id) triples the purge asked for.
ERASURE_REQUESTS: list[tuple] = []
#: Subjects the fake reports as already having an erasure in flight.
OPEN_ERASURES: set[tuple] = set()


def reset_fake_erasures() -> None:
    ERASURE_REQUESTS.clear()
    OPEN_ERASURES.clear()


class FakeErasureClient:
    """Records what the purge asked for. Available by construction."""

    def available(self) -> bool:
        return True

    def has_open_erasure(self, subject_type, subject_key) -> bool:
        return (subject_type, str(subject_key)) in OPEN_ERASURES

    def request_erasure(self, subject_type, subject_key, *, workspace_id=None):
        ERASURE_REQUESTS.append((subject_type, str(subject_key), workspace_id))
        OPEN_ERASURES.add((subject_type, str(subject_key)))
        return f"corr-{len(ERASURE_REQUESTS)}"


class UnavailableErasureClient(FakeErasureClient):
    """No gdpr in this deployment: the purge must report, not destroy."""

    def available(self) -> bool:
        return False
