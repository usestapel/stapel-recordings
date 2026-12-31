"""Storage seam: default Django backend round-trip + backend swap."""
from unittest import mock

import pytest
from django.test import override_settings

from stapel_recordings import storage
from stapel_recordings.storage import DjangoStorageBackend, S3Backend, get_storage

pytestmark = pytest.mark.django_db


def test_default_backend_is_django_storage():
    assert isinstance(get_storage(), DjangoStorageBackend)


def test_default_backend_round_trip(tmp_path):
    backend = get_storage()
    key = "recordings/ws/rec/audio.bin"
    backend.put_bytes(key, b"hello-bytes", content_type="application/octet-stream")

    exists, size = backend.head_object(key)
    assert exists and size == len(b"hello-bytes")
    assert backend.get_bytes(key) == b"hello-bytes"

    dst = tmp_path / "out.bin"
    backend.download_to_file(key, str(dst))
    assert dst.read_bytes() == b"hello-bytes"

    backend.delete_object(key)
    assert backend.head_object(key) == (False, None)


def test_default_backend_upload_from_file_and_urls(tmp_path):
    backend = get_storage()
    src = tmp_path / "in.bin"
    src.write_bytes(b"file-content")
    key = "recordings/ws/rec/from_file.bin"
    backend.upload_from_file(key, str(src), content_type="audio/wav")
    assert backend.get_bytes(key) == b"file-content"
    # Presigned URLs degrade to the served URL on the Django backend.
    assert isinstance(backend.presigned_get_url(key), str)
    assert isinstance(backend.presigned_put_url(key), str)
    backend.delete_object(key)


def test_synthetic_multipart_on_default_backend():
    backend = get_storage()
    key = "recordings/ws/rec/multi.bin"
    upload_id = backend.create_multipart_upload(key)
    assert upload_id == key  # synthetic id
    url = backend.presigned_upload_part_url(key, upload_id, 1)
    assert isinstance(url, str)
    backend.complete_multipart_upload(key, upload_id, [])


def test_backend_swap_via_setting():
    with override_settings(STAPEL_RECORDINGS={"STORAGE": "stapel_recordings.tests.fakes.FakeStorage"}):
        storage.reset_storage_cache()
        backend = get_storage()
        from stapel_recordings.tests.fakes import FakeStorage

        assert isinstance(backend, FakeStorage)
        backend.put_bytes("k", b"x")
        assert backend.get_bytes("k") == b"x"
        assert backend.presigned_get_url("k").startswith("https://fake.invalid/get/")


def test_s3_internal_get_url_signs_for_the_internal_endpoint(settings):
    pytest.importorskip("boto3")
    from stapel_recordings.storage import S3Backend

    settings.STAPEL_RECORDINGS = {
        **getattr(settings, "STAPEL_RECORDINGS", {}),
        "S3_ENDPOINT_URL": "http://s3:8333",
        "S3_PUBLIC_URL": "http://localhost:8333",
        "S3_ACCESS_KEY": "k",
        "S3_SECRET_KEY": "s",
        "S3_BUCKET": "b",
    }
    backend = S3Backend()
    assert backend.presigned_get_url("a/b").startswith("http://localhost:8333/b/a/b?")
    assert backend.internal_get_url("a/b").startswith("http://s3:8333/b/a/b?")
    assert backend.presigned_put_url("a/b").startswith("http://localhost:8333/b/a/b?")
    assert backend.internal_put_url("a/b").startswith("http://s3:8333/b/a/b?")


# ── what the S3 backend tells ────────────────────────────────────────────


class _StoreError(Exception):
    """An object store's refusal, shaped like botocore's ``ClientError``."""

    def __init__(self, code, status):
        super().__init__(code)
        self.response = {
            "Error": {"Code": code},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }


def _s3_backend(**methods):
    backend = S3Backend()
    stub = mock.Mock(**methods)
    backend._client = lambda public: stub
    backend._bucket = lambda: "b"
    return backend


def test_s3_absent_object():
    backend = _s3_backend(**{
        "head_object.side_effect": _StoreError("404", 404),
        "get_object.side_effect": _StoreError("NoSuchKey", 404),
    })
    assert backend.head_object("k") == (False, None)


@pytest.mark.parametrize("error", [
    _StoreError("NoSuchBucket", 404), _StoreError("404", 404),  # a proxy's own 404
    _StoreError("AccessDenied", 403), ConnectionError("refused"),
])
def test_s3_a_404_that_does_not_name_the_object_is_no_answer(error):
    backend = _s3_backend(**{
        "head_object.side_effect": _StoreError("404", 404), "get_object.side_effect": error,
    })
    with pytest.raises(type(error)):
        backend.head_object("k")


def test_s3_an_object_that_lands_between_the_two_questions_is_there():
    body = mock.Mock()
    backend = _s3_backend(**{
        "head_object.side_effect": _StoreError("404", 404),
        "get_object.return_value": {"ContentLength": 7, "Body": body},
    })
    assert backend.head_object("k") == (True, 7)
    body.close.assert_called_once_with()


def test_s3_an_object_that_is_there_costs_one_request():
    backend = _s3_backend(**{"head_object.return_value": {"ContentLength": 7}})
    assert backend.head_object("k") == (True, 7)
    backend._client(False).get_object.assert_not_called()


@pytest.mark.parametrize(
    "error", [_StoreError("403", 403), _StoreError("503", 503), ConnectionError("refused")]
)
def test_s3_a_failed_question_is_not_an_absent_object(error):
    backend = _s3_backend(**{"head_object.side_effect": error})
    with pytest.raises(type(error)):
        backend.head_object("k")


@pytest.mark.parametrize("error", [
    _StoreError("403", 403), _StoreError("503", 503), _StoreError("NoSuchBucket", 404),
    ConnectionError("refused"),
])
def test_s3_a_failed_abort_is_not_an_abort(error):
    backend = _s3_backend(**{"abort_multipart_upload.side_effect": error})
    with pytest.raises(type(error)):
        backend.abort_multipart_upload("k", "u")


def test_s3_an_upload_the_store_does_not_know_is_aborted():
    gone = _StoreError("NoSuchUpload", 404)
    _s3_backend(**{"abort_multipart_upload.side_effect": gone}).abort_multipart_upload("k", "u")
