"""OWNERSHIP="user": recordings belong to their owner, no workspace anywhere.

A deployment without stapel-workspaces (a single-team stand) used to have no
way to accept an upload: ``workspace_id`` was required and membership asked
of a module that was not there, failing closed. Opting out of the membership
gate still left it minting fake workspace ids. "user" says what such a
deployment is instead.
"""
import uuid

import pytest
from django.test import override_settings

from stapel_recordings import storage
from stapel_recordings.models import Recording, RecordingStatus

pytestmark = pytest.mark.django_db

URL = "/recordings/api/v1/recordings"
BASE = {
    "STORAGE": "stapel_recordings.tests.fakes.FakeStorage",
    "NORMALIZER": "stapel_recordings.normalize.passthrough_normalize",
}


@pytest.fixture
def user_owned():
    with override_settings(STAPEL_RECORDINGS={**BASE, "OWNERSHIP": "user"}):
        storage.reset_storage_cache()
        yield


def test_create_without_a_workspace(user_owned, api_client, user):
    api_client.force_authenticate(user=user)
    resp = api_client.post(URL, {"title": "Note", "filename": "n.mp3"}, format="json")
    assert resp.status_code == 201, resp.content
    body = resp.json()
    assert body["recording"]["workspace_id"] is None
    assert body["recording"]["status"] == RecordingStatus.UPLOADING
    rec = Recording.objects.get(pk=body["recording"]["id"])
    assert rec.workspace_id is None and rec.owner_id == user.pk
    assert f"/user-{user.pk}/{rec.id}/audio" in body["upload"]["storage_key"]


def test_a_named_workspace_is_refused_not_dropped(user_owned, api_client, user):
    api_client.force_authenticate(user=user)
    resp = api_client.post(
        URL, {"workspace_id": str(uuid.uuid4()), "title": "x", "filename": "x.mp3"}, format="json"
    )
    assert resp.status_code == 400
    assert not Recording.objects.exists()


def test_upload_finalize_and_list(user_owned, api_client, user, django_user_model):
    from stapel_recordings.storage import get_storage

    api_client.force_authenticate(user=user)
    created = api_client.post(URL, {"title": "Mine", "filename": "m.mp3"}, format="json").json()
    get_storage().put_bytes(created["upload"]["storage_key"], b"audio")
    rec_id = created["recording"]["id"]
    fin = api_client.post(f"{URL}/{rec_id}/finalize", {"file_size_bytes": 5}, format="json")
    assert fin.status_code == 200, fin.content
    assert [r["id"] for r in api_client.get(URL).json()] == [rec_id]

    stranger = django_user_model.objects.create_user(username="other", password="x-pass-123")
    api_client.force_authenticate(user=stranger)
    assert api_client.get(URL).json() == []
    assert api_client.get(f"{URL}/{rec_id}").status_code == 404


def test_upload_lookup_needs_no_workspace(user_owned, api_client, user):
    api_client.force_authenticate(user=user)
    resp = api_client.get(f"{URL}/uploads/lookup", {"fingerprint": "a" * 64})
    assert resp.status_code == 200, resp.content
    assert resp.json()["found"] is False


def test_upload_limits_say_which_mode(api_client, user):
    api_client.force_authenticate(user=user)
    assert api_client.get(f"{URL}/upload-limits").json()["ownership"] == "workspace"
    with override_settings(STAPEL_RECORDINGS={**BASE, "OWNERSHIP": "user"}):
        assert api_client.get(f"{URL}/upload-limits").json()["ownership"] == "user"


def test_workspace_mode_still_requires_one(use_fakes, api_client, user):
    api_client.force_authenticate(user=user)
    resp = api_client.post(URL, {"title": "x", "filename": "x.mp3"}, format="json")
    assert resp.status_code == 400
    assert "workspace_id" in resp.content.decode()


def test_an_unknown_mode_fails_the_check():
    from stapel_recordings.checks import check_ownership

    with override_settings(STAPEL_RECORDINGS={**BASE, "OWNERSHIP": "team"}):
        assert [e.id for e in check_ownership(None)] == ["stapel_recordings.E013"]
    with override_settings(STAPEL_RECORDINGS={**BASE, "OWNERSHIP": "user"}):
        assert check_ownership(None) == []


def test_events_carry_a_null_workspace(user_owned, make_recording):
    from stapel_recordings.events import _workspace

    rec = make_recording(workspace_id=None)
    assert _workspace(rec) is None
    assert rec.storage_scope == f"user-{rec.owner_id}"
