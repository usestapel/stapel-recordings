"""An uploaded file is deleted only when a check that ran refused its content.

Every scenario runs on the in-memory store and on a real S3-compatible one.
The second needs an address and keys of a THROWAWAY store (a bucket is
created and emptied)::

    STAPEL_RECORDINGS_TEST_S3_URL=http://127.0.0.1:9000
    STAPEL_RECORDINGS_TEST_S3_ACCESS_KEY=…
    STAPEL_RECORDINGS_TEST_S3_SECRET_KEY=…
"""
import contextlib
import hashlib
import os
import urllib.request
import uuid
from datetime import timedelta
from unittest import mock

import pytest
from django.test import TestCase, override_settings
from django.utils import timezone

from stapel_recordings import chunked, events, media_types, services
from stapel_recordings import storage as storage_module
from stapel_recordings.management.commands import recordings_reconcile as reconcile
from stapel_recordings.models import Recording, RecordingStatus, UploadSession
from stapel_recordings.storage import S3Backend, get_storage
from stapel_recordings.tests import fakes

pytestmark = pytest.mark.django_db

API = "/recordings/api/v1/recordings"
S3_URL = os.environ.get("STAPEL_RECORDINGS_TEST_S3_URL", "")
needs_s3 = pytest.mark.skipif(
    not S3_URL, reason="needs a real object store: set STAPEL_RECORDINGS_TEST_S3_URL"
)


class StoreError(Exception):
    """An object store's refusal, shaped like botocore's ``ClientError``."""

    def __init__(self, code, status):
        super().__init__(code)
        self.response = {
            "Error": {"Code": code},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }


class _Fake:
    part = 4
    data = b"0123456789"
    settings = {"STORAGE": "stapel_recordings.tests.fakes.FakeStorage"}

    def send_part(self, session, n, chunk):
        fakes.put_part(
            session.multipart_upload_id, n, chunk,
            sha256_b64=chunked.hex_to_b64(hashlib.sha256(chunk).hexdigest()),
        )
        return hashlib.md5(chunk).hexdigest()

    @contextlib.contextmanager
    def trouble(self, what, only=None):
        answers = {
            "down": StoreError("ServiceUnavailable", 503),
            "forbidden": StoreError("AccessDenied", 403),
            "no_bucket": StoreError("NoSuchBucket", 404),
        }

        def fail(self, *args, **kwargs):
            raise answers[what]

        names = only or [
            "head_object", "read_prefix", "delete_object", "list_parts",
            "complete_multipart_upload", "abort_multipart_upload",
        ]
        with contextlib.ExitStack() as stack:
            for name in names:
                stack.enter_context(mock.patch.object(fakes.FakeStorage, name, fail))
            yield


class _S3:
    part = 5 * 1024 * 1024  # the smallest part S3 assembles
    data = bytes(range(1, 252)) * (part // 251 + 1)

    def __init__(self, bucket):
        self.settings = {
            "STORAGE": "stapel_recordings.storage.S3Backend",
            "S3_ENDPOINT_URL": S3_URL,
            "S3_ACCESS_KEY": os.environ.get("STAPEL_RECORDINGS_TEST_S3_ACCESS_KEY", ""),
            "S3_SECRET_KEY": os.environ.get("STAPEL_RECORDINGS_TEST_S3_SECRET_KEY", ""),
            "S3_BUCKET": bucket,
        }

    def send_part(self, session, n, chunk):
        """The way a client sends it: a PUT to the address it was given."""
        b64 = (
            chunked.hex_to_b64(hashlib.sha256(chunk).hexdigest())
            if session.fingerprint else None
        )
        storage = get_storage()
        request = urllib.request.Request(
            storage.presigned_upload_part_url(
                session.storage_key, session.multipart_upload_id, n, sha256_b64=b64
            ),
            data=chunk, method="PUT",
            headers=storage.part_checksum_headers(b64) if b64 else {},
        )
        with urllib.request.urlopen(request, timeout=30) as answer:
            return answer.headers["ETag"]

    @contextlib.contextmanager
    def trouble(self, what, only=None):
        """The real client, sent somewhere it cannot succeed."""
        good = get_storage()
        wrong = {
            "down": {"S3_ENDPOINT_URL": "http://127.0.0.1:1"},  # refuses connections
            "forbidden": {"S3_SECRET_KEY": "not-the-key"},
            "no_bucket": {"S3_BUCKET": "no-such-bucket"},
        }[what]
        with override_settings(STAPEL_RECORDINGS={**self.settings, **wrong}):
            bad = S3Backend()
            client, bucket = bad._client(False), bad._bucket()
        bad._client, bad._bucket = lambda public: client, lambda: bucket
        names = only or [
            "head_object", "read_prefix", "delete_object", "list_parts",
            "complete_multipart_upload", "abort_multipart_upload",
        ]
        with mock.patch.multiple(good, create=True, **{n: getattr(bad, n) for n in names}):
            yield


@pytest.fixture(params=["fake", pytest.param("s3", marks=needs_s3)])
def store(request):
    impl = _Fake() if request.param == "fake" else _S3(f"t-{uuid.uuid4().hex}")
    impl.common = {
        "NORMALIZER": "stapel_recordings.normalize.passthrough_normalize",
        "PIPELINE": ["record"],
        "STAGES": {"record": "stapel_recordings.tests.fakes.RecordStage"},
        "MULTIPART_PART_SIZE": impl.part,
        **impl.settings,
    }
    with override_settings(STAPEL_RECORDINGS=impl.common):
        storage_module.reset_storage_cache()
        if request.param == "s3":
            s3, bucket = get_storage()._client(False), impl.settings["S3_BUCKET"]
            s3.create_bucket(Bucket=bucket)
        yield impl
        if request.param == "s3":
            for item in s3.list_objects_v2(Bucket=bucket).get("Contents") or []:
                s3.delete_object(Bucket=bucket, Key=item["Key"])
            s3.delete_bucket(Bucket=bucket)
        storage_module.reset_storage_cache()


@pytest.fixture
def client(api_client, user):
    api_client.force_authenticate(user=user)
    api_client.raise_request_exception = False
    return api_client


@pytest.fixture
def created(make_recording):
    return make_recording(status=RecordingStatus.CREATED)


def _finalize(client, recording, **body):
    return client.post(f"{API}/{recording.pk}/finalize", body, format="json")


def _complete(client, session, parts):
    return client.post(
        f"{API}/{session.recording_id}/multipart/{session.pk}/complete",
        {"parts": parts}, format="json",
    )


def _start(store, recording, verified):
    return services.start_multipart_upload(
        recording=recording, file_size_bytes=len(store.data), filename="a.mp3",
        fingerprint=(
            chunked.fingerprint_bytes(store.data, store.part)[0] if verified else None
        ),
    )[0]


def _send(store, session):
    return [
        {
            "part_number": i // store.part + 1,
            "etag": store.send_part(session, i // store.part + 1, store.data[i:i + store.part]),
        }
        for i in range(0, len(store.data), store.part)
    ]


def _uploaded_events():
    from stapel_core.django.outbox.models import OutboxEvent

    return OutboxEvent.objects.filter(topic=events.ACTION_UPLOADED).count()


def _put(recording, data, **kwargs):
    session = services.create_upload_session(recording=recording, filename="a.mp3", **kwargs)
    get_storage().put_bytes(session.storage_key, data)
    return session


def _assert_kept(session, data):
    recording = Recording.objects.get(pk=session.recording_id)
    assert recording.file_storage_key is None
    assert recording.status == RecordingStatus.UPLOADING
    assert UploadSession.objects.filter(pk=session.pk, finalized_at__isnull=True).exists()
    assert get_storage().get_bytes(session.storage_key) == data
    assert _uploaded_events() == 0


def _assert_finished(answer, session, data):
    assert answer.status_code == 200, answer.content
    recording = Recording.objects.get(pk=session.recording_id)
    assert recording.status == RecordingStatus.QUEUED
    assert recording.file_storage_key == session.storage_key
    assert recording.file_size_bytes == len(data)
    assert get_storage().get_bytes(session.storage_key) == data
    assert _uploaded_events() == 1


# ── the store cannot say ─────────────────────────────────────────────────


@pytest.mark.parametrize("what", ["down", "forbidden", "no_bucket"])
def test_a_store_that_cannot_answer_loses_nothing(store, client, created, what):
    session = _put(created, store.data)
    with store.trouble(what):
        answer = _finalize(client, created)
    assert answer.status_code == 503, answer.content
    _assert_kept(session, store.data)
    _assert_finished(_finalize(client, created), session, store.data)


@pytest.mark.parametrize("what", ["down", "forbidden", "no_bucket"])
def test_a_store_that_fails_between_the_size_and_the_content(store, client, created, what):
    session = _put(created, store.data)
    with store.trouble(what, only=["read_prefix"]):
        answer = _finalize(client, created)
    assert answer.status_code == 503, answer.content
    _assert_kept(session, store.data)
    _assert_finished(_finalize(client, created), session, store.data)


def test_a_store_that_fails_after_the_finish_loses_nothing(store, client, created):
    session = _put(created, store.data)
    _assert_finished(_finalize(client, created), session, store.data)
    with store.trouble("down"):
        answer = _finalize(client, created)  # a repeat asks the store nothing
    _assert_finished(answer, session, store.data)


def test_one_false_404_loses_nothing(store, client, created):
    session = _put(created, store.data)
    with mock.patch.object(type(get_storage()), "head_object", return_value=(False, None)):
        assert _finalize(client, created).status_code == 409
    _assert_kept(session, store.data)
    _assert_finished(_finalize(client, created), session, store.data)


@pytest.mark.parametrize("verified", [True, False], ids=["verified", "plain"])
@pytest.mark.parametrize("what", ["down", "forbidden", "no_bucket"])
def test_a_multipart_finish_against_a_failing_store(store, client, created, verified, what):
    session = _start(store, created, verified)
    parts = _send(store, session)
    with store.trouble(what):
        assert _complete(client, session, parts).status_code == 503
    assert UploadSession.objects.filter(pk=session.pk).exists()
    _assert_finished(_complete(client, session, parts), session, store.data)


@pytest.mark.parametrize("verified", [True, False], ids=["verified", "plain"])
@pytest.mark.parametrize("what", ["down", "forbidden", "no_bucket"])
@pytest.mark.parametrize("call", ["head_object", "read_prefix"])
def test_a_store_that_fails_once_the_parts_are_assembled(
    store, client, created, verified, what, call
):
    session = _start(store, created, verified)
    parts = _send(store, session)
    with store.trouble(what, only=[call]):
        answer = _complete(client, session, parts)
    assert answer.status_code == 503, answer.content
    _assert_kept(session, store.data)
    # The store has dropped the upload id: the repeat must not ask for it.
    gone = StoreError("NoSuchUpload", 404)
    with mock.patch.object(
        type(get_storage()), "complete_multipart_upload", side_effect=gone
    ):
        answer = _complete(client, session, parts)
    _assert_finished(answer, session, store.data)


@pytest.mark.parametrize("verified", [True, False], ids=["verified", "plain"])
@pytest.mark.parametrize("what", ["down", "forbidden", "no_bucket"])
def test_a_store_that_fails_only_at_the_assembly(store, client, created, verified, what):
    session = _start(store, created, verified)
    parts = _send(store, session)
    with store.trouble(what, only=["complete_multipart_upload"]):
        assert _complete(client, session, parts).status_code == 503
    session.refresh_from_db()
    assert session.multipart_upload_id
    _assert_finished(_complete(client, session, parts), session, store.data)


@pytest.mark.parametrize("verified", [True, False], ids=["verified", "plain"])
def test_an_assembly_whose_answer_was_lost_keeps_the_file(store, client, created, verified):
    session = _start(store, created, verified)
    parts = _send(store, session)
    backend = type(get_storage())
    real = backend.complete_multipart_upload

    def lost(self, *args):
        real(self, *args)
        raise TimeoutError("read timed out")

    with mock.patch.object(backend, "complete_multipart_upload", lost):
        assert _complete(client, session, parts).status_code == 503
    _assert_kept(session, store.data)
    if isinstance(store, _S3):  # the upload id is gone, the row does not know
        assert _complete(client, session, parts).status_code == 503
        _assert_kept(session, store.data)
        # A new start keeps it too.
        with TestCase.captureOnCommitCallbacks(execute=True):
            services.create_upload_session(recording=created, filename="b.wav")
        row = UploadSession.objects.get(pk=session.pk)
        assert services.is_replaced(row) and row.multipart_upload_id == ""
        assert get_storage().get_bytes(session.storage_key) == store.data


@pytest.mark.parametrize("verified", [True, False], ids=["verified", "plain"])
def test_an_assembly_whose_commit_failed_is_finished_by_the_retry(
    store, client, created, verified
):
    session = _start(store, created, verified)
    parts = _send(store, session)
    with mock.patch.object(events, "emit_uploaded", side_effect=RuntimeError("lost")):
        assert _complete(client, session, parts).status_code == 500
    _assert_kept(session, store.data)
    _assert_finished(_complete(client, session, parts), session, store.data)


# ── the file is not there yet ────────────────────────────────────────────


def test_a_file_that_lands_while_the_finish_is_refused(store, client, created):
    session = services.create_upload_session(recording=created, filename="a.mp3")
    backend = type(get_storage())
    real = backend.head_object

    def then_it_lands(self, key):
        answer = real(self, key)
        get_storage().put_bytes(key, store.data)
        return answer

    with mock.patch.object(backend, "head_object", then_it_lands):
        assert _finalize(client, created).status_code == 409
    _assert_kept(session, store.data)
    _assert_finished(_finalize(client, created), session, store.data)


def test_a_file_that_lands_after_the_finish_was_refused(store, client, created):
    session = services.create_upload_session(recording=created, filename="a.mp3")
    assert _finalize(client, created).status_code == 409
    get_storage().put_bytes(session.storage_key, store.data)
    _assert_finished(_finalize(client, created), session, store.data)


def test_an_empty_object_is_replaced_by_the_file(store, client, created):
    session = _put(created, b"")
    assert _finalize(client, created).status_code == 409
    get_storage().put_bytes(session.storage_key, store.data)
    _assert_finished(_finalize(client, created), session, store.data)


def test_an_upload_that_never_came_is_closed_by_the_sweep(store, client, created):
    """The sweep closes the RECORDING; the session row is left, and a file
    that comes after all is still accepted."""
    session = services.create_upload_session(recording=created, filename="a.mp3")
    assert _finalize(client, created).status_code == 409
    Recording.objects.filter(pk=created.pk).update(
        updated_at=timezone.now() - timedelta(days=1)
    )
    assert reconcile.Command().cleanup_abandoned_uploads() == 1
    created.refresh_from_db()
    assert created.status == RecordingStatus.ERROR
    assert created.workflow_state["last_error"]["reason"] == "upload_abandoned"
    assert UploadSession.objects.filter(pk=session.pk).exists()
    get_storage().put_bytes(session.storage_key, store.data)
    _assert_finished(_finalize(client, created), session, store.data)


def test_an_upload_that_never_came_gives_way_to_the_next(store, client, created):
    session = services.create_upload_session(recording=created, filename="a.mp3")
    assert _finalize(client, created).status_code == 409
    again = _put(created, store.data)
    assert list(created.upload_sessions.values_list("pk", flat=True)) == [again.pk]
    assert again.pk != session.pk
    _assert_finished(_finalize(client, created), again, store.data)


@needs_s3
def test_an_identity_that_may_not_ask_about_the_bucket(client, created):
    """``HeadBucket`` is refused to it: "not uploaded yet" is still a 409."""
    import json

    import boto3
    from botocore import UNSIGNED
    from botocore.client import Config
    from botocore.exceptions import ClientError

    impl = _S3(f"t-{uuid.uuid4().hex}")
    bucket = impl.settings["S3_BUCKET"]
    with override_settings(STAPEL_RECORDINGS=impl.settings):
        storage_module.reset_storage_cache()
        backend = get_storage()
        root = backend._client(False)
        root.create_bucket(Bucket=bucket)
        root.put_bucket_policy(Bucket=bucket, Policy=json.dumps({
            "Version": "2012-10-17", "Statement": [{
                "Effect": "Allow", "Principal": {"AWS": ["*"]},
                "Action": ["s3:GetObject"], "Resource": [f"arn:aws:s3:::{bucket}/*"],
            }],
        }))
        limited = boto3.client(
            "s3", endpoint_url=S3_URL, region_name="us-east-1",
            config=Config(signature_version=UNSIGNED),
        )
        with pytest.raises(ClientError) as refused:
            limited.head_bucket(Bucket=bucket)
        assert refused.value.response["ResponseMetadata"]["HTTPStatusCode"] == 403
        session = services.create_upload_session(recording=created, filename="a.mp3")
        with mock.patch.object(backend, "_client", lambda public: limited):
            assert _finalize(client, created).status_code == 409
            root.put_object(Bucket=bucket, Key=session.storage_key, Body=impl.data)
            assert _finalize(client, created).status_code == 200
        root.delete_object(Bucket=bucket, Key=session.storage_key)
        root.delete_bucket(Bucket=bucket)
    storage_module.reset_storage_cache()


# ── the check did not run, or a client's number is wrong ─────────────────


def test_content_that_cannot_be_checked_is_kept(store, client, created):
    session = _put(created, store.data)
    with mock.patch.object(
        type(get_storage()), "read_prefix", side_effect=NotImplementedError
    ):
        assert _finalize(client, created).status_code == 503
    _assert_kept(session, store.data)
    _assert_finished(_finalize(client, created), session, store.data)


def test_a_cut_answer_refuses_nothing(store, client, created):
    data = b"ID3\x03" + bytes(200)
    session = _put(created, data)
    with override_settings(STAPEL_RECORDINGS={
        **store.common, "UPLOAD_CONTENT_POLICY": media_types.POLICY_REQUIRE_KNOWN_MEDIA,
    }):
        with mock.patch.object(type(get_storage()), "read_prefix", return_value=b"I"):
            assert _finalize(client, created).status_code == 503
        _assert_kept(session, data)
        _assert_finished(_finalize(client, created), session, data)


def test_an_oversized_claim_of_the_client_deletes_nothing(store, client, created):
    session = _put(created, store.data)
    answer = _finalize(client, created, file_size_bytes=session.max_size_bytes + 1)
    assert answer.status_code == 413
    _assert_kept(session, store.data)
    _assert_finished(_finalize(client, created), session, store.data)


def test_a_file_larger_than_the_client_declared_is_kept(store, client, created):
    session = _put(created, store.data, declared_size_bytes=len(store.data) - 1)
    assert _finalize(client, created).status_code == 413
    _assert_kept(session, store.data)


@pytest.mark.parametrize("error", [TimeoutError(), OSError("io")])
def test_a_size_the_django_backend_could_not_read(client, created, tmp_path, error):
    from django.core.files.storage import FileSystemStorage

    data = b"0123456789"
    with override_settings(MEDIA_ROOT=str(tmp_path), STAPEL_RECORDINGS={
        "STORAGE": "stapel_recordings.storage.DjangoStorageBackend",
    }):
        storage_module.reset_storage_cache()
        session = _put(created, data)
        with mock.patch.object(FileSystemStorage, "size", side_effect=error):
            assert _finalize(client, created).status_code == 503
        _assert_kept(session, data)
        _assert_finished(_finalize(client, created), session, data)
    storage_module.reset_storage_cache()


# ── what is really refused is still deleted ──────────────────────────────


def test_refused_content_is_deleted(store, client, created):
    session = _put(created, b"MZ\x90\x00" + bytes(200))
    assert _finalize(client, created).status_code == 415
    assert get_storage().head_object(session.storage_key) == (False, None)
    assert not UploadSession.objects.filter(pk=session.pk).exists()


def _refused_but_not_deleted(store, client, recording):
    session = _put(recording, b"MZ\x90\x00" + bytes(200))
    with store.trouble("down", only=["delete_object"]):
        assert _finalize(client, recording).status_code == 415
    return session


def test_a_repeat_accepts_the_file_sent_instead_of_a_refused_one(store, client, created):
    session = _refused_but_not_deleted(store, client, created)
    get_storage().put_bytes(session.storage_key, store.data)
    _assert_finished(_finalize(client, created), session, store.data)


def test_a_late_repeat_does_not_delete_the_file_of_the_next_upload(store, client, created):
    """The repeat has read the refused bytes; before it deletes them the
    client starts again, under the same key, and sends another file."""
    session = _refused_but_not_deleted(store, client, created)
    real, sent = services._cleanup_failed_upload, []

    def cleanup(late):
        sent.append(_put(created, store.data))
        return real(late)

    with mock.patch.object(services, "_cleanup_failed_upload", cleanup):
        assert _finalize(client, created).status_code == 415
    assert sent[0].storage_key == session.storage_key
    _assert_kept(sent[0], store.data)
    _assert_finished(_finalize(client, created), sent[0], store.data)


def test_a_late_refusal_does_not_delete_a_file_accepted_since(store, client, created):
    session = _put(created, b"MZ\x90\x00" + bytes(200))
    real = services._cleanup_failed_upload

    def cleanup(late):
        get_storage().put_bytes(session.storage_key, store.data)
        services.finalize_upload(session=UploadSession.objects.get(pk=session.pk))
        return real(late)

    with mock.patch.object(services, "_cleanup_failed_upload", cleanup):
        assert _finalize(client, created).status_code == 415
    assert get_storage().get_bytes(session.storage_key) == store.data
    assert UploadSession.objects.filter(pk=session.pk).exists()


def test_refused_parts_that_were_not_deleted_are_refused_again(store, client, created):
    store.data = b"MZ\x90\x00" + store.data
    session = _start(store, created, False)
    parts = _send(store, session)
    with store.trouble("down", only=["delete_object"]):
        assert _complete(client, session, parts).status_code == 415
    assert get_storage().head_object(session.storage_key)[0]
    assert _complete(client, session, parts).status_code == 415
    assert get_storage().head_object(session.storage_key) == (False, None)
    assert not UploadSession.objects.filter(pk=session.pk).exists()


def test_a_file_above_the_deployments_ceiling_is_deleted(store, client, created):
    session = _put(created, store.data)
    limit = len(store.data) - 1
    UploadSession.objects.filter(pk=session.pk).update(max_size_bytes=limit)
    with override_settings(STAPEL_RECORDINGS={**store.common, "MAX_UPLOAD_BYTES": limit}):
        assert _finalize(client, created).status_code == 413
    assert get_storage().head_object(session.storage_key) == (False, None)
    assert not UploadSession.objects.filter(pk=session.pk).exists()


# ── a new upload over one that could not be aborted ──────────────────────


@pytest.mark.parametrize("what", ["down", "forbidden", "no_bucket"])
def test_a_failed_abort_keeps_the_upload_id(store, created, what):
    old = _start(store, created, True)
    _send(store, old)
    with (
        store.trouble(what, only=["abort_multipart_upload"]),
        TestCase.captureOnCommitCallbacks(execute=True),
    ):
        new = services.create_upload_session(recording=created, filename="a.mp3")
    kept = UploadSession.objects.get(pk=old.pk)
    assert kept.multipart_upload_id == old.multipart_upload_id
    assert services.is_replaced(kept)
    assert len(get_storage().list_parts(kept.storage_key, kept.multipart_upload_id)) == len(
        range(0, len(store.data), store.part)
    )
    # The next start finishes the cleanup.
    with TestCase.captureOnCommitCallbacks(execute=True):
        newest = services.create_upload_session(recording=created, filename="a.mp3")
    assert list(created.upload_sessions.values_list("pk", flat=True)) == [newest.pk]
    assert new.pk != newest.pk


def test_an_upload_the_store_has_dropped_does_not_stay_open(store, client, created):
    old = _start(store, created, False)
    get_storage().abort_multipart_upload(old.storage_key, old.multipart_upload_id)
    with TestCase.captureOnCommitCallbacks(execute=True):
        new = services.create_upload_session(recording=created, filename="a.mp3")
    get_storage().put_bytes(new.storage_key, store.data)
    assert list(created.upload_sessions.values_list("pk", flat=True)) == [new.pk]
    _assert_finished(_finalize(client, created), new, store.data)


def test_the_abort_endpoint_keeps_what_it_could_not_abort(store, client, created):
    session = _start(store, created, False)
    url = f"{API}/{created.pk}/multipart/{session.pk}/abort"
    for what in ("down", "no_bucket"):
        with store.trouble(what, only=["abort_multipart_upload"]):
            assert client.delete(url).status_code >= 500
    assert UploadSession.objects.filter(pk=session.pk).exists()
    assert client.delete(url).status_code == 204
    assert not UploadSession.objects.filter(pk=session.pk).exists()
