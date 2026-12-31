"""Object-storage seam for recordings.

Recordings never talks to a specific S3 client directly. All object I/O
goes through a ``RecordingStorage`` implementation resolved from the
``STAPEL_RECORDINGS["STORAGE"]`` dotted path (single-strategy replace
seam). Two backends ship:

- :class:`DjangoStorageBackend` (default) — rides on Django's configured
  ``default_storage`` (local filesystem in dev, any django-storages
  backend in prod). Presigned URLs degrade to ``storage.url(key)``; a
  synthetic multipart shim keeps the API total for backends without a
  native multipart protocol.
- :class:`S3Backend` — boto3 presigned/multipart
  helpers. ``boto3`` is an optional dependency (``pip install
  stapel-recordings[s3]``); imported lazily with a clear error.

Contract (all keys are storage-relative strings):

    presigned_put_url(key, *, expires_seconds, content_type=None) -> str
    presigned_get_url(key, *, expires_seconds) -> str
    head_object(key) -> (exists: bool, size: int | None)
    read_prefix(key, length) -> bytes                # optional, see below
    download_to_file(key, dst_path) -> None
    upload_from_file(key, src_path, content_type=None) -> None
    put_bytes(key, data, content_type=...) -> None
    get_bytes(key) -> bytes
    delete_object(key) -> None
    create_multipart_upload(key, content_type=None, *, checksum_algorithm=None) -> str
    presigned_upload_part_url(key, upload_id, part_number, *, expires_seconds,
                              sha256_b64=None) -> str
    part_checksum_headers(sha256_b64) -> dict        # headers a bound PUT must send
    list_parts(key, upload_id) -> [{part_number, etag, size, sha256}]
    complete_multipart_upload(key, upload_id, parts) -> None
    abort_multipart_upload(key, upload_id) -> None

Verified multipart (``checksum_algorithm="SHA256"``): the store refuses a
part that does not carry ``x-amz-checksum-sha256``, each part URL is signed
over that header, and ``list_parts`` reports the digest the STORE computed.
The checksum keywords are passed only when a caller asks for verification,
so a host backend written before them keeps working for plain uploads.
"""
from __future__ import annotations

import base64
import binascii
import io
from abc import ABC, abstractmethod
from functools import lru_cache
from typing import Optional


class RecordingStorage(ABC):
    """Interface every storage backend implements. Methods raise on hard
    failure so pipeline stages can classify transient vs fatal I/O."""

    #: Does :meth:`presigned_get_url` return a **credentialed, expiring**
    #: URL? Declared per backend and defaulted to ``False`` because the
    #: honest answer for a backend that cannot sign is "no", and the caller
    #: that asks (``media.issue_media_url``) refuses to hand out a URL it
    #: cannot bound in time (audit STORE-01). A backend whose "presigned"
    #: URL is really a permanent public one is not a delivery mechanism —
    #: it is an anonymous bucket with extra steps.
    signs_get_urls: bool = False

    #: Does :meth:`presigned_put_url` return a URL another service can
    #: actually WRITE to? Same question as ``signs_get_urls``, asked of the
    #: other direction, and it has its own answer: the Django backend's
    #: "presigned put" is the SERVED url, which a writer cannot use.
    #:
    #: The pipeline reads it to decide whether ``llm.transcribe`` is asked
    #: to write the transcript to storage and answer with a key instead of
    #: 8 MB of JSON on the broker (``stages.transcript_handoff_enabled``).
    #: Declared per backend, defaulted to False, because the honest answer
    #: for a backend that cannot sign is "no" — and a handoff URL that
    #: silently is not writable would fail a transcription that had already
    #: been paid for.
    signs_put_urls: bool = False

    #: Does :meth:`abort_multipart_upload` leave an object that is already
    #: stored under the key alone? Declared per backend, defaulted to False: a
    #: backend that emulates multipart may delete that object. An upload that
    #: was replaced is then not aborted while a file lies under a key in use;
    #: its row keeps the upload id until a later upload or the erasure aborts
    #: it. An erasure does not when another recording names the same key.
    abort_keeps_object: bool = False

    # ── URLs ─────────────────────────────────────────────────────────
    @abstractmethod
    def presigned_put_url(self, key: str, *, expires_seconds: int = 900, content_type: Optional[str] = None) -> str: ...

    @abstractmethod
    def presigned_get_url(self, key: str, *, expires_seconds: int = 3600) -> str: ...

    def internal_get_url(self, key: str, *, expires_seconds: int = 3600) -> str:
        """A GET URL for a reader inside the deployment's network.

        Same as :meth:`presigned_get_url` unless the backend has a separate
        internal endpoint (``S3Backend``: ``S3_ENDPOINT_URL`` rather than
        ``S3_PUBLIC_URL``).
        """
        return self.presigned_get_url(key, expires_seconds=expires_seconds)

    def internal_put_url(
        self, key: str, *, expires_seconds: int = 900, content_type: Optional[str] = None
    ) -> str:
        """A PUT URL for a writer inside the deployment's network.

        Same as :meth:`presigned_put_url` unless the backend has a separate
        internal endpoint.
        """
        return self.presigned_put_url(
            key, expires_seconds=expires_seconds, content_type=content_type
        )

    # ── Objects ──────────────────────────────────────────────────────
    @abstractmethod
    def head_object(self, key: str) -> tuple[bool, Optional[int]]:
        """Is the object there, and how large is it?

        ``(False, None)`` means the store SAID the object is absent: files are
        forgotten on that answer. A question that could not be asked (an
        outage, a refused credential, a missing bucket) must raise."""

    def read_prefix(self, key: str, length: int) -> bytes:
        """Return at most *length* leading bytes of the object.

        Not abstract, and deliberately not implemented in terms of
        ``get_bytes``: a finalize-time content check must never pull a
        multi-gigabyte object into memory. A backend that cannot serve a
        ranged read says so by raising ``NotImplementedError`` (the default
        here) rather than downloading everything.

        Note what that costs a backend which leaves this default in place:
        with ``UPLOAD_CONTENT_POLICY`` on (it is by default), finalize
        **refuses** the upload rather than accepting bytes the gate never
        saw. Implement this method, or state the trade-off with
        ``UPLOAD_CONTENT_POLICY = "off"``.
        """
        raise NotImplementedError(
            f"{type(self).__name__} does not support ranged reads"
        )

    @abstractmethod
    def download_to_file(self, key: str, dst_path: str) -> None: ...

    @abstractmethod
    def upload_from_file(self, key: str, src_path: str, content_type: Optional[str] = None) -> None: ...

    @abstractmethod
    def put_bytes(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None: ...

    @abstractmethod
    def get_bytes(self, key: str) -> bytes: ...

    @abstractmethod
    def delete_object(self, key: str) -> None: ...

    # ── Multipart ────────────────────────────────────────────────────
    # ``checksum_algorithm`` / ``sha256_b64`` are passed only for a verified
    # upload; a backend that predates them still serves plain multipart.
    @abstractmethod
    def create_multipart_upload(
        self, key: str, content_type: Optional[str] = None, *, checksum_algorithm: Optional[str] = None
    ) -> str: ...

    @abstractmethod
    def presigned_upload_part_url(
        self, key: str, upload_id: str, part_number: int, *,
        expires_seconds: int = 3600, sha256_b64: Optional[str] = None,
    ) -> str: ...

    @abstractmethod
    def complete_multipart_upload(self, key: str, upload_id: str, parts: list[dict]) -> None: ...

    @abstractmethod
    def abort_multipart_upload(self, key: str, upload_id: str) -> None:
        """Drop the parts. Raises when the store did not do it: the caller
        then keeps the upload id."""

    def part_checksum_headers(self, sha256_b64: str) -> dict:
        """Headers a client must send with a part URL minted for *sha256_b64*.

        Empty on a backend that does not bind a checksum into the URL."""
        return {}

    def list_parts(self, key: str, upload_id: str) -> list[dict]:
        """Parts the store holds: ``[{part_number, etag, size, sha256}]``,
        sorted by part number; ``sha256`` is lower-case hex or ``None``.

        Not abstract: a backend that cannot answer raises
        ``NotImplementedError``, and a verified upload refuses to complete
        on it rather than trusting the client's list."""
        raise NotImplementedError(f"{type(self).__name__} cannot list multipart parts")


# ─────────────────────────────────────────────────────────────────────
# Default: Django default_storage backend
# ─────────────────────────────────────────────────────────────────────


class DjangoStorageBackend(RecordingStorage):
    """Backend over Django's ``default_storage``.

    Works out of the box with the filesystem backend and any
    django-storages provider. Presigned URLs fall back to ``storage.url``
    (public/served URL); native multipart is emulated with a single-part
    shim so the client-facing flow is uniform in dev.
    """

    #: ``storage.url()`` is whatever the underlying Django backend serves —
    #: for the filesystem backend a permanent ``MEDIA_URL`` path, for an
    #: unsigned S3 backend a permanent object URL. Neither expires, so this
    #: backend declares "no" and authorized delivery refuses rather than
    #: leaking a forever-URL. A host whose backend really does sign (e.g.
    #: ``S3Boto3Storage`` with ``querystring_auth=True``) says so with
    #: ``STAPEL_RECORDINGS["STORAGE_SIGNS_GET_URLS"] = True``.
    signs_get_urls = False

    #: ``presigned_put_url`` below returns ``storage.url(key)`` — a READ
    #: url. Nothing can PUT to it, so this backend says no and the pipeline
    #: keeps the transcript inline. Which is right for it: this backend is
    #: the zero-infrastructure one, and a deployment on it has no broker
    #: between the services and therefore no message ceiling to hit.
    signs_put_urls = False

    def _storage(self):
        from django.core.files.storage import default_storage

        return default_storage

    def presigned_put_url(self, key, *, expires_seconds=900, content_type=None):
        # No native presigned PUT — host uploads via the finalize endpoint
        # (server-side put_bytes/upload_from_file). Return the served URL
        # so clients still have a stable reference.
        try:
            return self._storage().url(key)
        except Exception:
            return key

    def presigned_get_url(self, key, *, expires_seconds=3600):
        try:
            return self._storage().url(key)
        except Exception:
            return key

    def head_object(self, key):
        storage = self._storage()
        if not storage.exists(key):
            return False, None
        try:
            return True, storage.size(key)
        except Exception:
            return True, None

    def read_prefix(self, key, length):
        with self._storage().open(key, "rb") as fh:
            return fh.read(length)

    def download_to_file(self, key, dst_path):
        storage = self._storage()
        with storage.open(key, "rb") as src, open(dst_path, "wb") as dst:
            for chunk in src.chunks():
                dst.write(chunk)

    def upload_from_file(self, key, src_path, content_type=None):
        from django.core.files import File

        with open(src_path, "rb") as fh:
            self._save(key, File(fh))

    def put_bytes(self, key, data, content_type="application/octet-stream"):
        from django.core.files.base import ContentFile

        self._save(key, ContentFile(data))

    def _save(self, key, content):
        storage = self._storage()
        if storage.exists(key):
            storage.delete(key)
        storage.save(key, content)

    def get_bytes(self, key):
        with self._storage().open(key, "rb") as fh:
            return fh.read()

    def delete_object(self, key):
        storage = self._storage()
        if storage.exists(key):
            storage.delete(key)

    # Synthetic multipart: one part is a plain PUT. ``upload_id`` == key.
    # No checksum binding, so a verified upload works here only for a file
    # that fits one part.
    def create_multipart_upload(self, key, content_type=None, *, checksum_algorithm=None):
        return key

    def presigned_upload_part_url(
        self, key, upload_id, part_number, *, expires_seconds=3600, sha256_b64=None
    ):
        return self.presigned_put_url(key, expires_seconds=expires_seconds)

    def list_parts(self, key, upload_id):
        exists, size = self.head_object(key)
        if not exists or not size:
            return []
        return [{"part_number": 1, "etag": "", "size": int(size), "sha256": None}]

    def complete_multipart_upload(self, key, upload_id, parts):
        return None

    def abort_multipart_upload(self, key, upload_id):
        # Best-effort cleanup of a never-finalized object.
        try:
            self.delete_object(key)
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────
# Optional: S3 / MinIO backend (boto3)
# ─────────────────────────────────────────────────────────────────────


class S3Backend(RecordingStorage):
    """S3-compatible (AWS S3 / MinIO) backend with native presigned URLs
    and multipart. Configured from ``STAPEL_RECORDINGS`` keys:

        S3_ENDPOINT_URL, S3_PUBLIC_URL, S3_ACCESS_KEY, S3_SECRET_KEY,
        S3_REGION, S3_BUCKET.
    """

    #: SigV4 query-string signatures with an explicit ``X-Amz-Expires`` —
    #: the URL carries its own deadline, so the bucket itself can (and
    #: should) stay private.
    signs_get_urls = True

    #: SigV4 signs a PUT the same way it signs a GET, and multipart upload
    #: already depends on it (``presigned_upload_part_url``).
    signs_put_urls = True

    abort_keeps_object = True

    MULTIPART_PART_SIZE = 10 * 1024 * 1024

    def _conf(self, key, default=None):
        from .conf import recordings_settings

        try:
            return getattr(recordings_settings, key)
        except AttributeError:
            return default

    def _bucket(self) -> str:
        return self._conf("S3_BUCKET", "stapel-recordings")

    @lru_cache(maxsize=2)  # noqa: B019 — instance is a process-wide singleton
    def _client(self, public: bool):
        try:
            import boto3
            from botocore.client import Config
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError(
                "S3Backend requires boto3 — install stapel-recordings[s3]"
            ) from exc
        endpoint = self._conf("S3_PUBLIC_URL") if public else self._conf("S3_ENDPOINT_URL")
        return boto3.client(
            "s3",
            endpoint_url=endpoint or self._conf("S3_ENDPOINT_URL"),
            aws_access_key_id=self._conf("S3_ACCESS_KEY"),
            aws_secret_access_key=self._conf("S3_SECRET_KEY"),
            region_name=self._conf("S3_REGION", "us-east-1"),
            # TIMEOUTS SET EXPLICITLY. A bare `Config(signature_version="s3v4")`
            # falls back to botocore defaults — connect 60s, read 60s, legacy
            # retries with five attempts. An unreachable store then produces
            # not an error but near-five-minutes of SILENCE: the HTTP worker
            # sits busy while the user watches a spinner.
            #
            # These are a safety margin, not a diagnosis of an incident: the
            # store is fast in practice. Timeouts are set because the path to
            # storage is a network call, not because it has ever misbehaved.
            #
            # Owner's call: fail fast rather than hang. A failure in seconds
            # beats a wait that never resolves.
            config=Config(
                signature_version="s3v4",
                connect_timeout=self._conf("S3_CONNECT_TIMEOUT", 5),
                read_timeout=self._conf("S3_READ_TIMEOUT", 15),
                retries={
                    "max_attempts": self._conf("S3_MAX_ATTEMPTS", 2),
                    "mode": "standard",
                },
            ),
        )

    def presigned_put_url(self, key, *, expires_seconds=900, content_type=None):
        params = {"Bucket": self._bucket(), "Key": key}
        if content_type:
            params["ContentType"] = content_type
        return self._client(True).generate_presigned_url(
            "put_object", Params=params, ExpiresIn=expires_seconds
        )

    def presigned_get_url(self, key, *, expires_seconds=3600):
        return self._client(True).generate_presigned_url(
            "get_object",
            Params={"Bucket": self._bucket(), "Key": key},
            ExpiresIn=expires_seconds,
        )

    def internal_get_url(self, key, *, expires_seconds=3600):
        return self._client(False).generate_presigned_url(
            "get_object",
            Params={"Bucket": self._bucket(), "Key": key},
            ExpiresIn=expires_seconds,
        )

    def internal_put_url(self, key, *, expires_seconds=900, content_type=None):
        params = {"Bucket": self._bucket(), "Key": key}
        if content_type:
            params["ContentType"] = content_type
        return self._client(False).generate_presigned_url(
            "put_object", Params=params, ExpiresIn=expires_seconds
        )

    def head_object(self, key):
        client, where = self._client(False), {"Bucket": self._bucket(), "Key": key}
        try:
            resp = client.head_object(**where)
        except Exception as exc:
            if _http_status(exc) != 404:
                raise
            # A HEAD has no body, so its 404 may also mean "no such bucket".
            # A GET of the same key names what is missing, and needs no right
            # that HEAD does not.
            try:
                resp = client.get_object(**where)
            except Exception as named:
                if _error_code(named) == "NoSuchKey":
                    return False, None
                raise
            resp["Body"].close()  # it has just arrived
        return True, int(resp.get("ContentLength", 0))

    def read_prefix(self, key, length):
        resp = self._client(False).get_object(
            Bucket=self._bucket(), Key=key, Range=f"bytes=0-{max(0, length - 1)}"
        )
        return resp["Body"].read(length)

    def download_to_file(self, key, dst_path):
        self._client(False).download_file(self._bucket(), key, dst_path)

    def upload_from_file(self, key, src_path, content_type=None):
        extra = {"ContentType": content_type} if content_type else None
        self._client(False).upload_file(src_path, self._bucket(), key, ExtraArgs=extra)

    def put_bytes(self, key, data, content_type="application/octet-stream"):
        self._client(False).upload_fileobj(
            io.BytesIO(data), self._bucket(), key, ExtraArgs={"ContentType": content_type}
        )

    def get_bytes(self, key):
        buf = io.BytesIO()
        self._client(False).download_fileobj(self._bucket(), key, buf)
        return buf.getvalue()

    def delete_object(self, key):
        self._client(False).delete_object(Bucket=self._bucket(), Key=key)

    def create_multipart_upload(self, key, content_type=None, *, checksum_algorithm=None):
        params = {"Bucket": self._bucket(), "Key": key}
        if content_type:
            params["ContentType"] = content_type
        if checksum_algorithm:
            # Verified mode: the store refuses a part without the header.
            params["ChecksumAlgorithm"] = checksum_algorithm
        return self._client(False).create_multipart_upload(**params)["UploadId"]

    def presigned_upload_part_url(
        self, key, upload_id, part_number, *, expires_seconds=3600, sha256_b64=None
    ):
        params = {
            "Bucket": self._bucket(),
            "Key": key,
            "UploadId": upload_id,
            "PartNumber": part_number,
        }
        if sha256_b64:
            # Signed over x-amz-checksum-sha256 + x-amz-sdk-checksum-algorithm:
            # the URL admits only the bytes it was minted for.
            params["ChecksumAlgorithm"] = "SHA256"
            params["ChecksumSHA256"] = sha256_b64
        return self._client(True).generate_presigned_url(
            "upload_part", Params=params, ExpiresIn=expires_seconds
        )

    def part_checksum_headers(self, sha256_b64):
        return {
            "x-amz-checksum-sha256": sha256_b64,
            "x-amz-sdk-checksum-algorithm": "SHA256",
        }

    def list_parts(self, key, upload_id):
        client = self._client(False)
        parts: list[dict] = []
        marker = 0
        while True:
            answer = client.list_parts(
                Bucket=self._bucket(), Key=key, UploadId=upload_id, PartNumberMarker=marker
            )
            for part in answer.get("Parts") or []:
                b64 = part.get("ChecksumSHA256")
                parts.append(
                    {
                        "part_number": int(part["PartNumber"]),
                        "etag": str(part.get("ETag") or "").strip('"'),
                        "size": int(part.get("Size") or 0),
                        "sha256": _b64_to_hex(b64) if b64 else None,
                    }
                )
            if not answer.get("IsTruncated"):
                break
            next_marker = int(answer.get("NextPartNumberMarker") or 0)
            if next_marker <= marker:
                break
            marker = next_marker
        parts.sort(key=lambda p: p["part_number"])
        return parts

    def complete_multipart_upload(self, key, upload_id, parts):
        self._client(False).complete_multipart_upload(
            Bucket=self._bucket(),
            Key=key,
            UploadId=upload_id,
            MultipartUpload={"Parts": sorted(parts, key=lambda p: p["PartNumber"])},
        )

    def abort_multipart_upload(self, key, upload_id):
        try:
            self._client(False).abort_multipart_upload(
                Bucket=self._bucket(), Key=key, UploadId=upload_id
            )
        except Exception as exc:
            # Not by the status: a missing bucket is a 404 too.
            if _error_code(exc) != "NoSuchUpload":
                raise


def _http_status(exc: Exception) -> int | None:
    """The HTTP status of a store's refusal; ``None`` when it never answered."""
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return None
    return (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")


def _error_code(exc: Exception) -> str | None:
    """The code a store's refusal carries; ``None`` when it never answered."""
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return None
    return (response.get("Error") or {}).get("Code")


def _b64_to_hex(value: str) -> str | None:
    """A store's base64 SHA-256 as lower-case hex; ``None`` for anything
    that is not a single 32-byte digest (a composite ``…-N`` checksum)."""
    try:
        raw = base64.b64decode(str(value), validate=True)
    except (binascii.Error, ValueError):
        return None
    return raw.hex() if len(raw) == 32 else None


# ─────────────────────────────────────────────────────────────────────
# Resolution
# ─────────────────────────────────────────────────────────────────────

_backend_instance: Optional[RecordingStorage] = None
_backend_class = None


def get_storage() -> RecordingStorage:
    """Return the configured storage backend (cached per resolved class)."""
    global _backend_instance, _backend_class
    from .conf import recordings_settings

    cls = recordings_settings.STORAGE  # import_strings resolves the dotted path
    if _backend_instance is None or _backend_class is not cls:
        _backend_instance = cls()
        _backend_class = cls
    return _backend_instance


def reset_storage_cache() -> None:
    """Tests / settings-change hook."""
    global _backend_instance, _backend_class
    _backend_instance = None
    _backend_class = None


__all__ = [
    "RecordingStorage",
    "DjangoStorageBackend",
    "S3Backend",
    "get_storage",
    "reset_storage_cache",
]
