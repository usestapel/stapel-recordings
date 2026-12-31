# ruff: noqa: F811  (the imported fixtures)
"""Nothing of an upload outlives the erasure of its recording, however the
upload ended; and no start, abort or refusal drops the last pointer to a file.

Runs on the in-memory store and on a real one, see ``test_keep_upload``. The
races need PostgreSQL (``STAPEL_RECORDINGS_TEST_DB``).
"""
import contextlib
import threading
from unittest import mock

import pytest
from django.db import OperationalError, connection, transaction
from django.test import TestCase
from django.utils import timezone

from stapel_recordings import chunked, erasure, services, stages
from stapel_recordings.erasure import GDPRStorageDeleteError, erase
from stapel_recordings.models import Recording, RecordingStatus, UploadSession
from stapel_recordings.storage import get_storage
from stapel_recordings.tests import fakes
from stapel_recordings.tests.test_keep_upload import (  # noqa: F401
    API,
    _assert_finished,
    _complete,
    _finalize,
    _put,
    _send,
    _start,
    client,
    created,
    store,
)

pytestmark = pytest.mark.django_db
postgres_only = pytest.mark.skipif(
    "connection.vendor != 'postgresql'", reason="needs row locks"
)


def _objects():
    storage = get_storage()
    if isinstance(storage, fakes.FakeStorage):
        return sorted(fakes._STORE)
    found = storage._client(False).list_objects_v2(Bucket=storage._bucket())
    return sorted(item["Key"] for item in found.get("Contents") or [])


def _open_uploads(sessions):
    """How many of the sessions' multipart uploads the store still holds."""
    storage = get_storage()
    if isinstance(storage, fakes.FakeStorage):
        return len(fakes._MULTIPART)
    client = storage._client(False)
    held = 0
    for s in sessions:
        try:
            client.list_parts(Bucket=storage._bucket(), Key=s[0], UploadId=s[1])
            held += 1
        except Exception:
            pass
    return held


def _upload_ids():
    """The multipart uploads the store holds, for a bucket of its own."""
    storage = get_storage()
    if isinstance(storage, fakes.FakeStorage):
        return sorted(fakes._MULTIPART)
    found = storage._client(False).list_multipart_uploads(Bucket=storage._bucket())
    return sorted(item["UploadId"] for item in found.get("Uploads") or [])


def _assembled(store, client, recording, verified=True):
    """An upload whose parts are one object and whose finish then failed."""
    session = _start(store, recording, verified)
    parts = _send(store, session)
    with store.trouble("down", only=["read_prefix"]):
        assert _complete(client, session, parts).status_code == 503
    session.refresh_from_db()
    assert session.multipart_upload_id == ""
    return session, parts


def _erase(by, recording, user):
    subject = {"recording": recording.pk, "account": user.pk}[by]
    return erase(by, subject)


# ── every way an upload can end, then the erasure ────────────────────────


def _never_finalized(store, client, r):
    _put(r, store.data)


def _failed_finish(store, client, r):
    _put(r, store.data)
    with store.trouble("down", only=["head_object"]):
        assert _finalize(client, r).status_code == 503


def _oversized_claim(store, client, r):
    _put(r, store.data)
    assert _finalize(client, r, file_size_bytes=2**45).status_code == 413


def _failed_after_assembly(store, client, r):
    _assembled(store, client, r)


def _open_multipart(store, client, r):
    _send(store, _start(store, r, True))


def _another_extension(store, client, r):
    _failed_finish(store, client, r)
    services.create_upload_session(recording=r, filename="b.wav")


def _assembled_then_another(store, client, r):
    _assembled(store, client, r)
    services.create_upload_session(recording=r, filename="b.wav")


def _assembled_then_aborted(store, client, r):
    session, _ = _assembled(store, client, r)
    assert client.delete(f"{API}/{r.pk}/multipart/{session.pk}/abort").status_code == 204


def _abort_failed_then_another(store, client, r):
    _send(store, _start(store, r, True))
    with store.trouble("down", only=["abort_multipart_upload"]):
        services.create_upload_session(recording=r, filename="b.wav")


def _refused_and_not_deleted(store, client, r):
    _put(r, b"<html><script>alert(1)</script></html>")
    with store.trouble("down", only=["delete_object"]):
        assert _finalize(client, r).status_code == 415


def _refused_then_sent_again(store, client, r):
    key = _put(r, b"<html><script>alert(1)</script></html>").storage_key
    assert _finalize(client, r).status_code == 415
    get_storage().put_bytes(key, store.data)  # the address is still valid


def _stage_lost_its_commit(store, client, r):
    for name in ("audio.normalized.opus", "transcript.json", "transcript.raw.json"):
        get_storage().put_bytes(stages._key(r, name), b"x")


@pytest.mark.parametrize("by", ["recording", "account"])
@pytest.mark.parametrize("ended", [
    _never_finalized, _failed_finish, _oversized_claim, _failed_after_assembly,
    _open_multipart, _another_extension, _assembled_then_another,
    _assembled_then_aborted, _abort_failed_then_another, _refused_and_not_deleted,
    _refused_then_sent_again, _stage_lost_its_commit,
], ids=lambda f: f.__name__[1:])
def test_nothing_is_left(store, client, created, user, ended, by):
    ended(store, client, created)
    uploads = list(
        created.upload_sessions.exclude(multipart_upload_id=None)
        .exclude(multipart_upload_id="").values_list("storage_key", "multipart_upload_id")
    )
    before = len(_objects())
    counts = _erase(by, created, user)
    assert _objects() == []
    assert _open_uploads(uploads) == 0
    assert counts.get("storage_objects", 0) == before
    assert not Recording.objects.exists()
    assert _erase(by, created, user) == {}


@pytest.mark.parametrize("what", ["down", "forbidden", "no_bucket"])
def test_a_failed_delete_keeps_the_row_and_a_repeat_finishes(store, client, created, what):
    session = _put(created, store.data)
    with store.trouble(what), pytest.raises(GDPRStorageDeleteError):
        erase("recording", created.pk)
    assert UploadSession.objects.get(pk=session.pk).storage_key == session.storage_key
    assert _objects() == [session.storage_key]
    assert erase("recording", created.pk)["storage_objects"] == 1
    assert _objects() == []


def test_a_failed_abort_keeps_the_upload_id_for_the_repeat(store, created):
    session = _start(store, created, True)
    _send(store, session)
    ids = [(session.storage_key, session.multipart_upload_id)]
    for what in ("down", "no_bucket"):
        with (
            store.trouble(what, only=["abort_multipart_upload"]),
            pytest.raises(GDPRStorageDeleteError),
        ):
            erase("recording", created.pk)
        assert UploadSession.objects.get(pk=session.pk).multipart_upload_id == ids[0][1]
    erase("recording", created.pk)
    assert _open_uploads(ids) == 0


def test_a_probe_that_fails_is_not_read_as_absent(store, created):
    """The transcript handed over: the delete settles what the probe did not."""
    key = stages.handoff_key(created)
    get_storage().put_bytes(key, b"words")
    with store.trouble("forbidden", only=["head_object"]):
        erase("recording", created.pk)
    assert _objects() == []


@pytest.mark.parametrize("what", ["down", "forbidden", "no_bucket"])
def test_a_handoff_that_cannot_be_deleted_keeps_the_row(store, created, what):
    """No column and no session names it: only the store can say it is there."""
    get_storage().put_bytes(stages.handoff_key(created), b"words")
    with (
        store.trouble(what, only=["head_object", "delete_object"]),
        pytest.raises(GDPRStorageDeleteError),
    ):
        erase("recording", created.pk)
    assert Recording.objects.filter(pk=created.pk).exists()


def test_the_file_of_a_session_is_deleted_whatever_the_probe_says(store, created):
    _put(created, store.data)
    with mock.patch.object(type(get_storage()), "head_object", return_value=(False, None)):
        erase("recording", created.pk)
    assert _objects() == []


def test_leftovers_are_looked_for_only_in_the_recordings_own_folder(store, make_recording):
    r = make_recording(file_storage_key="shared/audio.mp3")
    for name in ("audio.mp3", "transcript.json", "audio.normalized.opus"):
        get_storage().put_bytes(f"shared/{name}", b"x")
    erase("recording", r.pk)
    assert _objects() == ["shared/audio.normalized.opus", "shared/transcript.json"]


def test_an_open_upload_to_the_key_of_another_recording(store, created, make_recording):
    session = _start(store, created, True)
    get_storage().put_bytes(session.storage_key, store.data)
    make_recording(file_storage_key=session.storage_key)
    erase("recording", created.pk)
    assert _objects() == [session.storage_key]


@pytest.mark.parametrize("field", [
    "file_storage_key", "normalized_storage_key", "transcript_storage_key", "session",
])
def test_an_object_of_another_recording_stays(store, created, make_recording, field):
    session = _put(created, store.data)
    other = make_recording()
    if field == "session":
        UploadSession.objects.create(
            recording=other, storage_key=session.storage_key, max_size_bytes=1,
            expires_at=timezone.now(),
        )
    else:
        Recording.objects.filter(pk=other.pk).update(**{field: session.storage_key})
    assert "storage_objects" not in erase("recording", created.pk)
    assert _objects() == [session.storage_key]
    assert erase("recording", other.pk)["storage_objects"] == 1
    assert _objects() == []


@pytest.mark.parametrize("name", [
    "audio.normalized.opus", "audio.normalized.wav", "transcript.json", "audio.m4a", "audio.mp3",
])
@pytest.mark.parametrize("field", [
    "file_storage_key", "normalized_storage_key", "transcript_storage_key", "session", "replaced",
])
def test_a_file_no_row_of_the_recording_names_but_another_does(
    store, created, make_recording, name, field
):
    """A host that lets two recordings share a file."""
    key = stages._key(created, name)
    get_storage().put_bytes(key, store.data)
    get_storage().put_bytes(stages._key(created, "transcript.raw.json"), b"words")
    other = make_recording(deleted_at=timezone.now())
    if field in ("session", "replaced"):
        UploadSession.objects.create(
            recording=other, storage_key=key, max_size_bytes=1, expires_at=timezone.now(),
            presigned_url=services.REPLACED_PUT if field == "replaced" else "",
        )
    else:
        Recording.objects.filter(pk=other.pk).update(**{field: key})
    assert erase("recording", created.pk)["storage_objects"] == 1
    assert _objects() == [key]
    assert erase("recording", other.pk)["storage_objects"] == 1
    assert _objects() == []


def test_a_file_another_recording_names_stays_when_the_probe_fails(store, created, make_recording):
    key = stages._key(created, "audio.normalized.opus")
    get_storage().put_bytes(key, store.data)
    make_recording(normalized_storage_key=key)
    with store.trouble("down", only=["head_object"]):
        erase("recording", created.pk)
    assert _objects() == [key]


def test_a_guessed_file_of_two_erased_recordings_goes(store, created, make_recording, user):
    key = stages._key(created, "audio.normalized.opus")
    get_storage().put_bytes(key, store.data)
    make_recording(normalized_storage_key=key)
    assert erase("account", user.pk)["storage_objects"] == 1
    assert _objects() == []


def test_one_object_of_two_erased_recordings_goes(store, created, make_recording, user):
    session = _put(created, store.data)
    make_recording(file_storage_key=session.storage_key)
    erase("account", user.pk)
    assert _objects() == []


def test_leftovers_are_found_after_a_change_of_owner(store, make_recording, user):
    """Without a workspace the owner is a part of every key."""
    from django.contrib.auth import get_user_model

    r = make_recording(status=RecordingStatus.CREATED, workspace_id=None)
    _put(r, store.data)
    get_storage().put_bytes(stages.handoff_key(r), b"words")
    into = get_user_model().objects.create(username="survivor")
    Recording.objects.filter(pk=r.pk).update(owner=into)
    erase("account", into.pk)
    assert _objects() == []


# ── a replaced upload ────────────────────────────────────────────────────


def _replaced(store, client, r):
    """(old, new): a kept file, then a start under another extension."""
    old = _put(r, store.data)
    with store.trouble("down", only=["head_object"]):
        assert _finalize(client, r).status_code == 503
    new = services.create_upload_session(recording=r, filename="b.wav")
    old = UploadSession.objects.get(pk=old.pk)
    assert services.is_replaced(old)
    return old, new


def test_a_new_start_keeps_the_file_until_the_new_one_is_accepted(store, client, created):
    old, new = _replaced(store, client, created)
    assert _finalize(client, created).status_code == 409  # not sent yet
    assert _objects() == [old.storage_key]
    get_storage().put_bytes(new.storage_key, store.data)
    with TestCase.captureOnCommitCallbacks(execute=True):
        _assert_finished(_finalize(client, created), new, store.data)
        assert old.storage_key in _objects()  # not before the commit
    assert _objects() == [new.storage_key]
    # Its address may still be written to: the row stays and erasure looks.
    get_storage().put_bytes(old.storage_key, store.data)
    erase("recording", created.pk)
    assert _objects() == []


def test_a_replaced_file_that_cannot_be_deleted_keeps_its_row(store, client, created):
    session, _ = _assembled(store, client, created)
    new = services.create_upload_session(recording=created, filename="b.wav")
    get_storage().put_bytes(new.storage_key, store.data)
    with store.trouble("down", only=["delete_object"]):
        with TestCase.captureOnCommitCallbacks(execute=True):
            assert _finalize(client, created).status_code == 200
    assert UploadSession.objects.filter(pk=session.pk).exists()
    assert session.storage_key in _objects()
    services._delete_replaced_objects(created.pk)
    assert not UploadSession.objects.filter(pk=session.pk).exists()
    assert _objects() == [new.storage_key]


def test_a_file_that_arrives_after_another_start_is_erased(store, created):
    late = services.create_upload_session(recording=created, filename="a.mp3")
    new = services.create_upload_session(recording=created, filename="b.wav")
    get_storage().put_bytes(new.storage_key, store.data)
    services.finalize_upload(session=new)
    get_storage().put_bytes(late.storage_key, store.data)  # the PUT was running
    erase("recording", created.pk)
    assert _objects() == []


def test_a_row_replaced_twice_still_says_what_it_was(store, client, created):
    session, _ = _assembled(store, client, created)
    for name in ("b.wav", "c.ogg"):
        services.create_upload_session(recording=created, filename=name)
    assert UploadSession.objects.get(pk=session.pk).presigned_url == services.REPLACED_PARTS


def test_parts_that_could_not_be_aborted_go_with_the_next_accepted_upload(
    store, client, created
):
    session = _start(store, created, True)
    _send(store, session)
    with store.trouble("down", only=["abort_multipart_upload"]):
        new = services.create_upload_session(recording=created, filename="b.wav")
    get_storage().put_bytes(new.storage_key, store.data)
    with TestCase.captureOnCommitCallbacks(execute=True):
        assert _finalize(client, created).status_code == 200
    assert _open_uploads([(session.storage_key, session.multipart_upload_id)]) == 0
    assert not UploadSession.objects.filter(pk=session.pk).exists()


def _another_start(recording, ext="wav", multipart=False):
    if multipart:
        return services.start_multipart_upload(
            recording=recording, file_size_bytes=10, filename=f"a.{ext}"
        )[0]
    return services.create_upload_session(recording=recording, filename=f"a.{ext}")


class _Broken(Exception):
    pass


@contextlib.contextmanager
def _failing(step):
    """The next start fails at *step*, all of them after the old upload was
    superseded."""
    storage = type(get_storage())
    broken = mock.Mock(side_effect=_Broken)
    if step == "commit":
        with pytest.raises(_Broken), transaction.atomic():
            yield
            raise _Broken
        return
    where = {
        "insert": (type(UploadSession.objects), "create"),
        "status": (Recording, "save"),
    }.get(step, (storage, step))
    with pytest.raises(_Broken), mock.patch.object(*where, broken):
        yield
    assert broken.called


def _still_whole(store, client, session, parts):
    """The upload goes on as if nobody had started another."""
    session.refresh_from_db()
    assert session.finalized_at is None and session.multipart_upload_id
    if session.fingerprint:
        found = chunked.lookup(session.recording.workspace_id, session.fingerprint)
        assert found["state"] == "in_progress" and found["session"].pk == session.pk
    listed = client.get(f"{API}/{session.recording_id}/multipart/{session.pk}/parts?mint=none")
    assert listed.status_code == 200 and listed.json()["missing"] == []
    answer = _complete(client, session, parts)
    if not connection.in_atomic_block:  # really committed: the pipeline ran on
        assert answer.status_code == 200
        assert Recording.objects.get(pk=session.recording_id).status == RecordingStatus.COMPLETED
    else:
        _assert_finished(answer, session, store.data)


@pytest.mark.parametrize("verified", [True, False], ids=["verified", "plain"])
@pytest.mark.parametrize("ext", ["mp3", "wav"])
@pytest.mark.parametrize("multipart,step", [
    (False, "presigned_put_url"), (False, "insert"), (False, "status"), (False, "commit"),
    (True, "create_multipart_upload"), (True, "presigned_upload_part_url"),
    (True, "insert"), (True, "status"), (True, "commit"),
])
def test_a_start_that_fails_leaves_the_old_upload_whole(
    store, client, created, verified, ext, multipart, step
):
    session = _start(store, created, verified)
    parts = _send(store, session)
    created.status = RecordingStatus.CREATED  # so that the start writes it
    with TestCase.captureOnCommitCallbacks(execute=True) as callbacks:
        with _failing(step):
            _another_start(created, ext, multipart)
    assert callbacks == []
    _still_whole(store, client, session, parts)


@pytest.mark.django_db(transaction=True)
def test_a_commit_that_fails_leaves_the_old_upload_whole(store, client, created):
    session = _start(store, created, True)
    parts = _send(store, session)
    with pytest.raises(OperationalError), mock.patch.object(
        connection, "_commit", side_effect=OperationalError
    ):
        _another_start(created, "mp3", True)
    _still_whole(store, client, session, parts)


@pytest.mark.parametrize("ext", ["mp3", "wav"])
@pytest.mark.parametrize("multipart", [True, False], ids=["multipart", "single"])
def test_the_old_upload_is_aborted_after_the_commit(store, created, ext, multipart):
    session = _start(store, created, True)
    _send(store, session)
    ids = (session.storage_key, session.multipart_upload_id)
    with TestCase.captureOnCommitCallbacks(execute=True):
        new = _another_start(created, ext, multipart)
        # What is committed names the upload that the store still holds.
        row = UploadSession.objects.get(pk=session.pk)
        assert (row.storage_key, row.multipart_upload_id) == ids
        assert row.presigned_url == services.REPLACED_PARTS
        # What a 0.48.4 process beside this one goes by.
        assert row.finalized_at and not row.is_multipart and row.fingerprint is None
        assert ids[1] in _upload_ids()
    assert _upload_ids() == ([new.multipart_upload_id] if multipart else [])
    assert list(created.upload_sessions.all()) == [new]


@pytest.mark.parametrize("ext", ["mp3", "wav"])
@pytest.mark.parametrize("then", ["start", "finish", "erase"])
@pytest.mark.parametrize("why", ["died", "failed"])
def test_an_upload_not_aborted_after_the_commit(store, client, created, ext, then, why):
    """The process died before the abort, or the store refused it."""
    session = _start(store, created, True)
    _send(store, session)
    with store.trouble("down", only=["abort_multipart_upload"]):
        with TestCase.captureOnCommitCallbacks(execute=why == "failed"):
            new = _another_start(created, ext)
    assert _upload_ids() == [session.multipart_upload_id]
    assert UploadSession.objects.get(pk=session.pk).multipart_upload_id == _upload_ids()[0]
    if then == "start":
        with TestCase.captureOnCommitCallbacks(execute=True):
            new = _another_start(created, ext)
    elif then == "finish":
        get_storage().put_bytes(new.storage_key, store.data)
        with TestCase.captureOnCommitCallbacks(execute=True):
            _assert_finished(_finalize(client, created), new, store.data)
        assert get_storage().get_bytes(new.storage_key) == store.data
        if isinstance(get_storage(), fakes.FakeStorage) and ext == "mp3":
            # Its abort would delete the accepted file: the erasure does it.
            assert UploadSession.objects.get(pk=session.pk).multipart_upload_id
            erase("recording", created.pk)
            assert _upload_ids() == [] and _objects() == []
            return
    if then == "erase":
        erase("recording", created.pk)
        assert not UploadSession.objects.exists()
    else:
        assert list(created.upload_sessions.all()) == [new]
    assert _upload_ids() == []


def test_a_failing_start_after_an_upload_that_was_not_aborted(store, created):
    session = _start(store, created, True)
    _send(store, session)
    _another_start(created)  # its process died before the abort
    with TestCase.captureOnCommitCallbacks(execute=True):
        with _failing("commit"):
            _another_start(created)
    assert UploadSession.objects.get(pk=session.pk).multipart_upload_id == _upload_ids()[0]


def test_an_abort_beside_a_file_of_the_same_key(store, client, created):
    """An assembled file, then two starts of the same extension."""
    first, _ = _assembled(store, client, created)
    second = _start(store, created, True)
    with TestCase.captureOnCommitCallbacks(execute=True):
        new = _another_start(created, "mp3")
    assert get_storage().get_bytes(first.storage_key) == store.data
    keeps = getattr(get_storage(), "abort_keeps_object", False)
    assert UploadSession.objects.filter(pk=second.pk).exists() is not keeps
    assert _upload_ids() == ([] if keeps else [second.multipart_upload_id])
    _assert_finished(_finalize(client, created), new, store.data)


@pytest.mark.parametrize("aborted", [True, False])
def test_a_replaced_upload_whose_key_another_recording_uses(
    store, created, make_recording, aborted
):
    session = _start(store, created, True)
    get_storage().put_bytes(session.storage_key, store.data)
    make_recording(file_storage_key=session.storage_key)
    with TestCase.captureOnCommitCallbacks(execute=aborted):
        new = _another_start(created)
    assert _objects() == [session.storage_key]
    get_storage().put_bytes(new.storage_key, store.data)
    with TestCase.captureOnCommitCallbacks(execute=True):
        services.finalize_upload(session=new)
    assert _objects() == sorted([session.storage_key, new.storage_key])
    keeps = getattr(get_storage(), "abort_keeps_object", False)
    row = UploadSession.objects.get(pk=session.pk)  # the pointer stays
    assert (row.multipart_upload_id == "") is keeps
    assert len(_upload_ids()) == (0 if keeps else 1)


def test_a_backend_that_gives_one_id_to_every_upload_of_a_key(created, client, settings, tmp_path):
    """DjangoStorageBackend: its abort deletes the object."""
    settings.MEDIA_ROOT = str(tmp_path)
    settings.STAPEL_RECORDINGS = {
        "STORAGE": "stapel_recordings.storage.DjangoStorageBackend",
        "UPLOAD_CONTENT_POLICY": "off",
    }
    old = _another_start(created, "mp3", True)
    get_storage().put_bytes(old.storage_key, b"0123")
    with TestCase.captureOnCommitCallbacks(execute=True):
        new = _another_start(created, "mp3", True)
        assert new.multipart_upload_id == old.multipart_upload_id
        get_storage().put_bytes(new.storage_key, b"0123456789")
    assert list(created.upload_sessions.all()) == [new]
    services.finalize_upload(session=new, parts=[{"PartNumber": 1, "ETag": "x"}])
    assert get_storage().get_bytes(new.storage_key) == b"0123456789"


def test_an_unfinished_upload_of_such_a_backend_goes_with_the_next_start(
    created, settings, tmp_path
):
    settings.MEDIA_ROOT = str(tmp_path)
    settings.STAPEL_RECORDINGS = {"STORAGE": "stapel_recordings.storage.DjangoStorageBackend"}
    old = _another_start(created, "mp3", True)
    get_storage().put_bytes(old.storage_key, b"0123")
    with TestCase.captureOnCommitCallbacks(execute=True):
        new = _another_start(created)
    assert list(created.upload_sessions.all()) == [new]


def test_an_abort_after_the_erasure_finds_nothing(store, created):
    _start(store, created, True)
    pk = created.pk
    erase("recording", pk)
    assert services._abort_replaced_uploads(pk) is None


def test_an_abort_that_breaks_does_not_break_the_start(store, created):
    _start(store, created, True)
    with mock.patch.object(services, "_abort_replaced_uploads", side_effect=RuntimeError):
        with TestCase.captureOnCommitCallbacks(execute=True) as callbacks:
            new = _another_start(created)
    assert UploadSession.objects.get(finalized_at=None) == new
    # Django 5 names the callback in the log, and fails when it has no name.
    assert callbacks and all(hasattr(call, "__qualname__") for call in callbacks)


def test_a_cleanup_that_breaks_does_not_break_the_finish(store, client, created):
    _old, new = _replaced(store, client, created)
    get_storage().put_bytes(new.storage_key, store.data)
    with mock.patch.object(services, "_delete_replaced_objects", side_effect=RuntimeError):
        with TestCase.captureOnCommitCallbacks(execute=True):
            _assert_finished(_finalize(client, created), new, store.data)
    erase("recording", created.pk)
    assert services._delete_replaced_objects(created.pk) is None  # nothing to do


# ── a session object read before something else happened to its row ───────


def test_a_finish_with_a_session_that_is_gone(store, created):
    stale = _put(created, store.data)
    services.create_upload_session(recording=created, filename="a.mp3")
    with pytest.raises(services.StapelServiceError) as refused:
        services.finalize_upload(session=stale)
    assert refused.value.http_status == 404
    assert services.abort_multipart_upload_session(session=stale) is None


def test_a_second_finish_after_the_source_was_converted_away(store, created):
    stale = _put(created, store.data)
    services.finalize_upload(session=UploadSession.objects.get(pk=stale.pk))
    get_storage().delete_object(stale.storage_key)
    Recording.objects.filter(pk=created.pk).update(file_storage_key=None)
    assert services.finalize_upload(session=stale).pk == created.pk


def test_a_finish_that_did_not_see_the_assembly(store, client, created):
    session = _start(store, created, True)
    parts = _send(store, session)
    stale = UploadSession.objects.get(pk=session.pk)
    with store.trouble("down", only=["read_prefix"]):
        assert _complete(client, session, parts).status_code == 503
    with mock.patch.object(
        type(get_storage()), "complete_multipart_upload", side_effect=AssertionError
    ):
        services.finalize_upload(session=stale, parts=parts)
    created.refresh_from_db()
    assert created.file_storage_key == session.storage_key


@pytest.mark.parametrize("first,status", [("finish", 409), ("erase", 404)])
def test_an_abort_that_comes_second(store, client, created, first, status):
    session = _start(store, created, False)
    parts = _send(store, session)
    real = services.abort_multipart_upload_session

    def abort(session):
        if first == "finish":
            fresh = UploadSession.objects.get(pk=session.pk)
            services.finalize_upload(session=fresh, parts=[
                {"PartNumber": p["part_number"], "ETag": p["etag"]} for p in parts
            ])
        else:
            erase("recording", created.pk)
        return real(session=session)

    with mock.patch.object(services, "abort_multipart_upload_session", abort):
        answer = client.delete(f"{API}/{created.pk}/multipart/{session.pk}/abort")
    assert answer.status_code == status
    assert _objects() == ([session.storage_key] if first == "finish" else [])


@pytest.mark.parametrize("what", ["down", "forbidden", "no_bucket"])
def test_a_file_the_store_could_not_look_for_keeps_its_row(store, client, created, what):
    session, _ = _assembled(store, client, created)
    with store.trouble(what, only=["head_object"]):
        services.create_upload_session(recording=created, filename="b.wav")
    assert services.is_replaced(UploadSession.objects.get(pk=session.pk))
    erase("recording", created.pk)
    assert _objects() == []


def test_nothing_is_deleted_while_no_new_upload_is_accepted(store, client, created):
    old, _new = _replaced(store, client, created)
    services._delete_replaced_objects(created.pk)
    assert _objects() == [old.storage_key]


def test_a_replaced_file_under_the_key_of_the_new_one_is_not_touched(store, client, created):
    """a.mp3, b.wav, a.mp3 again: two rows, one key."""
    old, wav = _replaced(store, client, created)
    UploadSession.objects.create(  # as another start would have left it
        recording=created, storage_key=wav.storage_key, max_size_bytes=1, expires_at=wav.expires_at,
        presigned_url=services.REPLACED_PUT, finalized_at=timezone.now(),
    )
    get_storage().put_bytes(wav.storage_key, store.data)
    with TestCase.captureOnCommitCallbacks(execute=True):
        assert _finalize(client, created).status_code == 200
    assert _objects() == [wav.storage_key]


def test_a_replaced_upload_is_closed_for_the_client(store, client, created):
    session, parts = _assembled(store, client, created)
    services.create_upload_session(recording=created, filename="b.wav")
    base = f"{API}/{created.pk}/multipart/{session.pk}"
    assert client.get(f"{base}/parts").status_code == 404
    assert _complete(client, session, parts).status_code == 404
    assert client.delete(f"{base}/abort").status_code == 404
    assert chunked.lookup(created.workspace_id, session.fingerprint) is None
    for stale in (session, UploadSession.objects.get(pk=session.pk)):
        with pytest.raises(services.StapelServiceError) as refused:
            services.finalize_upload(session=stale)
        assert refused.value.http_status == 404
    created.refresh_from_db()
    assert created.file_storage_key is None
    # What a 0.48.4 process beside this one goes by.
    row = UploadSession.objects.get(pk=session.pk)
    assert row.finalized_at and not row.is_multipart and row.fingerprint is None


def test_a_host_that_looks_for_its_own_session_makes_a_new_one(store, client, created):
    """``get_or_create`` by recording, no multipart, no upload id."""
    _old, new = _replaced(store, client, created)
    new.delete()
    session, made = UploadSession.objects.get_or_create(
        recording=created, is_multipart=False, multipart_upload_id=None,
        defaults={
            "storage_key": new.storage_key, "max_size_bytes": len(store.data),
            "expires_at": new.expires_at,
        },
    )
    assert made
    get_storage().put_bytes(session.storage_key, store.data)
    services.finalize_upload(session=session)
    created.refresh_from_db()
    assert created.file_storage_key == session.storage_key


def test_finalize_without_a_live_upload_does_not_pick_a_replaced_one(store, client, created):
    _old, new = _replaced(store, client, created)
    new.delete()
    assert _finalize(client, created).status_code == 404


def test_a_replaced_fingerprint_is_no_duplicate(store, client, created, make_recording, user):
    from stapel_recordings import duplicates

    fingerprint = "a" * 64
    _put(created, store.data, fingerprint=fingerprint)
    new = services.create_upload_session(recording=created, filename="b.wav")
    get_storage().put_bytes(new.storage_key, store.data)
    assert _finalize(client, created).status_code == 200
    assert duplicates.find_upload_duplicate(user.pk, fingerprint) is None


# ── an assembled upload: every endpoint says the same ────────────────────


@pytest.mark.parametrize("verified", [True, False], ids=["verified", "plain"])
def test_an_assembled_upload_asks_only_to_be_finished(store, client, created, verified):
    session, _ = _assembled(store, client, created, verified)
    base = f"{API}/{created.pk}/multipart/{session.pk}"
    storage = type(get_storage())
    never = mock.Mock(side_effect=AssertionError("a call with no upload id"))
    with (
        mock.patch.object(storage, "list_parts", never),
        mock.patch.object(storage, "presigned_upload_part_url", never),
        mock.patch.object(storage, "complete_multipart_upload", never),
        mock.patch.object(storage, "abort_multipart_upload", never),
    ):
        listed = client.get(f"{base}/parts?mint=1,2")
        assert listed.status_code == 200, listed.content
        listed = listed.json()
        n = -(-len(store.data) // store.part)
        assert [p["part_number"] for p in listed["uploaded_parts"]] == list(range(1, n + 1))
        assert sum(p["size"] for p in listed["uploaded_parts"]) == len(store.data)
        assert listed["missing"] == [] and listed["parts"] == []
        if verified:
            found = chunked.lookup(created.workspace_id, session.fingerprint)
            assert found["state"] == "in_progress" and found["session"].pk == session.pk
            assert chunked.manifest(found["session"])["missing"] == []
            minted = client.post(
                f"{base}/parts", {"parts": [{"part_number": 1, "sha256": "0" * 64}]}, format="json"
            )
            assert minted.status_code == 200 and minted.json()["parts"] == []
        parts = [
            {"part_number": p["part_number"], "etag": p["etag"]} for p in listed["uploaded_parts"]
        ]
        _assert_finished(_complete(client, session, parts), session, store.data)


# ── at the same moment ───────────────────────────────────────────────────


def _beside(call):
    """Run *call* on a connection of its own; ``(thread, outcome)``."""
    outcome = []

    def run():
        try:
            outcome.append(call())
        except Exception as exc:
            outcome.append(exc)
        finally:
            connection.close()

    thread = threading.Thread(target=run)
    thread.start()
    return thread, outcome


@postgres_only
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("verb", ["finish", "start", "abort"])
def test_an_erasure_first_leaves_nothing_to_the_upload(store, created, verb):
    session = _start(store, created, True)
    parts = _send(store, session)
    calls = {
        "finish": lambda: services.finalize_upload(session=session, parts=parts),
        "start": lambda: _start(store, created, True),
        "abort": lambda: services.abort_multipart_upload_session(session=session),
    }
    beside = []
    real = erasure._erase_objects

    def erase_objects(*args):
        beside.extend(_beside(calls[verb]))
        beside[0].join(1)
        assert beside[0].is_alive()  # waits for the lock
        return real(*args)

    with mock.patch.object(erasure, "_erase_objects", erase_objects):
        erase("recording", created.pk)
    beside[0].join(20)
    assert beside[1][0].http_status == 404
    assert _objects() == []
    assert _open_uploads([(session.storage_key, session.multipart_upload_id)]) == 0


@postgres_only
@pytest.mark.django_db(transaction=True)
def test_a_finish_first_is_erased_whole(store, created):
    session = _start(store, created, True)
    parts = _send(store, session)
    beside = []
    real = services._verify_stored_object

    def verify(s):
        beside.extend(_beside(lambda: erase("recording", created.pk)))
        beside[0].join(1)
        assert beside[0].is_alive()
        return real(s)

    with mock.patch.object(services, "_verify_stored_object", verify):
        services.finalize_upload(session=session, parts=parts)
    beside[0].join(20)
    assert beside[1][0]["storage_objects"] == 1
    assert _objects() == []


@postgres_only
@pytest.mark.django_db(transaction=True)
def test_a_start_under_the_replaced_key_waits_for_its_cleanup(store, client, created):
    """a.mp3 was replaced by an accepted b.wav; while its file is deleted the
    client starts a.mp3 again."""
    old, new = _replaced(store, client, created)
    get_storage().put_bytes(new.storage_key, store.data)
    beside = []
    real = type(get_storage()).delete_object

    def delete(self, key):
        if key == old.storage_key and not beside:
            beside.extend(_beside(
                lambda: services.create_upload_session(recording=created, filename="a.mp3")
            ))
            beside[0].join(1)
            assert beside[0].is_alive()  # no address before the delete is over
        return real(self, key)

    with mock.patch.object(type(get_storage()), "delete_object", delete):
        assert _finalize(client, created).status_code == 200
    beside[0].join(20)
    again = beside[1][0]
    assert again.storage_key == old.storage_key
    assert _objects() == [new.storage_key]
    get_storage().put_bytes(again.storage_key, store.data)
    services._delete_replaced_objects(created.pk)
    assert _objects() == sorted([new.storage_key, again.storage_key])


@postgres_only
@pytest.mark.django_db(transaction=True)
def test_a_cleanup_waits_for_a_start_under_the_replaced_key(store, client, created):
    """The other order: the cleanup finds the key in use."""
    old, new = _replaced(store, client, created)
    get_storage().put_bytes(new.storage_key, store.data)
    with mock.patch.object(services, "_delete_replaced_objects"):
        assert _finalize(client, created).status_code == 200
    # A second row of the old key: a start drops only what it supersedes.
    beside = []
    real = type(get_storage()).presigned_put_url

    def presign(self, key, **kwargs):
        beside.extend(_beside(lambda: services._delete_replaced_objects(created.pk)))
        beside[0].join(1)
        assert beside[0].is_alive()
        return real(self, key, **kwargs)

    with mock.patch.object(services, "_supersede_open_sessions"), mock.patch.object(
        type(get_storage()), "presigned_put_url", presign
    ):
        again = services.create_upload_session(recording=created, filename="a.mp3")
    get_storage().put_bytes(again.storage_key, store.data)
    beside[0].join(20)
    assert beside[1] == [None]
    assert again.storage_key == old.storage_key
    assert _objects() == sorted([new.storage_key, again.storage_key])


@postgres_only
@pytest.mark.django_db(transaction=True)
def test_a_replaced_upload_and_the_new_one_finish_together(store, client, created):
    session, parts = _assembled(store, client, created)
    new = services.create_upload_session(recording=created, filename="b.wav")
    get_storage().put_bytes(new.storage_key, store.data)
    beside = []
    real = services._verify_stored_object

    def verify(s):
        beside.extend(_beside(
            lambda: services.finalize_upload(session=session, parts=parts)
        ))
        beside[0].join(1)
        assert beside[0].is_alive()
        return real(s)

    with mock.patch.object(services, "_verify_stored_object", verify):
        services.finalize_upload(session=new)
    beside[0].join(20)
    created.refresh_from_db()
    assert created.file_storage_key == new.storage_key
    assert _objects() == [new.storage_key]
    assert beside[1][0].pk == created.pk  # "already accepted"


@postgres_only
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("ext", ["a.mp3", "b.wav"])
def test_a_late_refusal_leaves_the_next_upload_alone(store, client, created, ext):
    """The refusal deletes under the lock a start waits for."""
    session = _put(created, b"MZ\x90\x00" + bytes(200))
    beside = []
    real = type(get_storage()).delete_object

    def delete(self, key):
        beside.extend(_beside(
            lambda: services.create_upload_session(recording=created, filename=ext)
        ))
        beside[0].join(1)
        assert beside[0].is_alive()
        return real(self, key)

    with mock.patch.object(type(get_storage()), "delete_object", delete):
        assert _finalize(client, created).status_code == 415
    beside[0].join(20)
    assert not UploadSession.objects.filter(pk=session.pk).exists()
    get_storage().put_bytes(beside[1][0].storage_key, store.data)
    assert _finalize(client, created).status_code == 200


@postgres_only
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("ext", ["mp3", "wav"])
def test_two_starts_at_once(store, client, created, ext):
    """The second waits for the first and replaces it; the first one's abort
    comes when the second is committed and touches only what is replaced."""
    old = _start(store, created, True)
    _send(store, old)
    beside = []
    insert, abort = UploadSession.objects.create, services._abort_replaced_uploads

    def create(**kwargs):
        session = insert(**kwargs)
        if not beside:
            beside.extend(_beside(lambda: _another_start(created, ext, True)))
            beside[0].join(1)
            assert beside[0].is_alive()
        return session

    def late(recording_id):
        if threading.current_thread() is not beside[0]:
            beside[0].join(20)
        abort(recording_id)

    with (
        mock.patch.object(type(UploadSession.objects), "create", side_effect=create),
        mock.patch.object(services, "_abort_replaced_uploads", late),
    ):
        first = _another_start(created, "mp3", True)
    second = beside[1][0]
    assert _upload_ids() == [second.multipart_upload_id]
    assert not UploadSession.objects.filter(pk=first.pk).exists()
    assert list(created.upload_sessions.all()) == [second]


@postgres_only
@pytest.mark.django_db(transaction=True)
def test_a_start_during_the_abort_waits_for_it(store, created):
    old = _start(store, created, True)
    beside, waited = [], []
    real = type(get_storage()).abort_multipart_upload

    def abort(self, key, upload_id):
        if not beside:
            beside.extend(_beside(lambda: _another_start(created, "mp3", True)))
            beside[0].join(1)
            waited.append(beside[0].is_alive())  # a failure here would only be logged
        return real(self, key, upload_id)

    with mock.patch.object(type(get_storage()), "abort_multipart_upload", abort):
        _another_start(created, "mp3", True)
        beside[0].join(20)
    assert waited == [True]
    assert old.multipart_upload_id not in _upload_ids()
    assert _upload_ids() == [beside[1][0].multipart_upload_id]
    assert list(created.upload_sessions.all()) == [beside[1][0]]
