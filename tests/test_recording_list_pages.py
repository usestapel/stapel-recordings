"""GET /recordings: the legacy array, and the opt-in anchor pages.

Without ``anchor`` and ``limit`` the list is the plain array it always was
(newest first, at most 200). With either, it is the core anchor envelope,
keyed on ``(created_at, id)`` so recordings that share a ``created_at`` are
each walked exactly once.
"""
import datetime
import uuid

import pytest
from django.contrib.auth import get_user_model
from django.test import override_settings

URL = "/recordings/api/v1/recordings"
T0 = datetime.datetime(2026, 3, 1, tzinfo=datetime.timezone.utc)


def _stamp(recording, when):
    type(recording).objects.filter(pk=recording.pk).update(created_at=when)


def _expected(recordings):
    rows = type(recordings[0]).objects.filter(pk__in=[r.pk for r in recordings])
    return [str(r.pk) for r in sorted(rows, key=lambda r: (r.created_at, r.pk), reverse=True)]


def _walk(api_client, limit, **extra):
    seen, anchor, hops = [], None, 0
    while True:
        params = {"limit": limit, **extra}
        if anchor:
            params["anchor"] = anchor
        resp = api_client.get(URL, params)
        assert resp.status_code == 200, resp.content
        body = resp.json()
        assert set(body) == {"items", "next_anchor", "prev_anchor", "has_next", "has_prev", "count"}
        seen += [r["id"] for r in body["items"]]
        hops += 1
        assert hops < 100, "the walk does not terminate"
        if not body["has_next"]:
            return seen
        anchor = body["next_anchor"]


@pytest.fixture
def tied(make_recording):
    """Eight recordings, five of them sharing one created_at."""
    recs = [make_recording(title=f"r{i}") for i in range(8)]
    stamps = [T0, T0 + datetime.timedelta(hours=1)] + [T0 + datetime.timedelta(hours=2)] * 5 + [
        T0 + datetime.timedelta(hours=3)
    ]
    for rec, when in zip(recs, stamps):
        _stamp(rec, when)
    return recs


def test_without_anchor_or_limit_the_list_is_the_legacy_array(api_client, user, make_recording):
    recs = [make_recording(title=f"r{i}") for i in range(203)]
    for i, rec in enumerate(recs):
        _stamp(rec, T0 + datetime.timedelta(minutes=i))
    api_client.force_authenticate(user=user)
    resp = api_client.get(URL)
    assert resp.status_code == 200
    body = resp.json()
    assert isinstance(body, list)
    assert len(body) == 200
    assert [r["id"] for r in body] == [str(r.pk) for r in reversed(recs)][:200]


@pytest.mark.parametrize("limit", [1, 2, 3, 5])
def test_paged_walk_returns_every_recording_once_across_ties(api_client, user, tied, limit):
    api_client.force_authenticate(user=user)
    assert _walk(api_client, limit) == _expected(tied)


def test_paged_walk_backwards_returns_every_recording_once(api_client, user, tied):
    api_client.force_authenticate(user=user)
    order = _expected(tied)
    head = api_client.get(URL, {"limit": len(order) - 1}).json()
    tail = api_client.get(URL, {"limit": 1, "anchor": head["next_anchor"]}).json()
    assert [r["id"] for r in tail["items"]] == order[-1:]
    pages, anchor = [[r["id"] for r in tail["items"]]], tail["prev_anchor"]
    while anchor:
        body = api_client.get(URL, {"limit": 2, "anchor": anchor, "direction": "prev"}).json()
        pages.insert(0, [r["id"] for r in body["items"]])
        anchor = body["prev_anchor"] if body["has_prev"] else None
    assert [pk for page in pages for pk in page] == order


def test_anchor_alone_opts_into_pages(api_client, user, tied):
    api_client.force_authenticate(user=user)
    first = api_client.get(URL, {"limit": 3}).json()
    with override_settings(STAPEL_RECORDINGS={"LIST_PAGE_SIZE": 2}):
        body = api_client.get(URL, {"anchor": first["next_anchor"]}).json()
    assert [r["id"] for r in body["items"]] == _expected(tied)[3:5]


def test_limit_is_capped(api_client, user, tied):
    api_client.force_authenticate(user=user)
    with override_settings(STAPEL_RECORDINGS={"LIST_MAX_PAGE_SIZE": 3}):
        body = api_client.get(URL, {"limit": 1000}).json()
    assert body["count"] == 3 and body["has_next"] is True


def test_paged_walk_never_returns_another_owners_recordings(api_client, user, make_recording, tied):
    other = get_user_model().objects.create(username=f"o-{uuid.uuid4().hex[:8]}")
    # Same timestamps as the caller's rows, so foreign rows sit inside every tie.
    for i in range(6):
        foreign = make_recording(owner=other, title=f"foreign{i}")
        _stamp(foreign, T0 + datetime.timedelta(hours=2))
    api_client.force_authenticate(user=user)
    seen = _walk(api_client, 2)
    assert seen == _expected(tied)
    foreign_ids = {str(r.pk) for r in type(tied[0]).objects.filter(owner=other)}
    assert not foreign_ids & set(seen)


def test_paged_workspace_walk_stays_inside_the_policy(
    api_client, user, make_recording, stub_membership
):
    other = get_user_model().objects.create(username=f"o-{uuid.uuid4().hex[:8]}")
    ws = uuid.uuid4()
    mine = [make_recording(workspace_id=ws, title=f"m{i}") for i in range(4)]
    theirs = [make_recording(owner=other, workspace_id=ws, title=f"t{i}") for i in range(4)]
    for rec in mine + theirs:
        _stamp(rec, T0)
    stub_membership.grant(ws, user.pk)
    api_client.force_authenticate(user=user)
    assert _walk(api_client, 1, workspace_id=str(ws)) == _expected(mine)


@pytest.mark.parametrize("anchor", ["yesterday", "2026-03-01T02:00:00+00:00~not-a-uuid"])
def test_malformed_anchor_is_a_400(api_client, user, tied, anchor):
    api_client.force_authenticate(user=user)
    resp = api_client.get(URL, {"anchor": anchor})
    assert resp.status_code == 400


def test_microsecond_stamps_walk_once_each_way(api_client, user, make_recording):
    """Equal microseconds next to stamps one microsecond apart, on UUID pks."""
    t = datetime.datetime(2026, 3, 1, 9, 0, 0, 500000, tzinfo=datetime.timezone.utc)
    us = datetime.timedelta(microseconds=1)
    recs = [make_recording(title=f"u{i}") for i in range(9)]
    for rec, when in zip(recs, [t - us, t, t, t, t + us, t + us, t + 2 * us, t + 2 * us, t + 3 * us]):
        _stamp(rec, when)
    api_client.force_authenticate(user=user)
    order = _expected(recs)
    for limit in (1, 2, 4):
        assert _walk(api_client, limit) == order
    head = api_client.get(URL, {"limit": len(order) - 1}).json()
    tail = api_client.get(URL, {"limit": 1, "anchor": head["next_anchor"]}).json()
    pages, anchor = [[r["id"] for r in tail["items"]]], tail["prev_anchor"]
    while anchor:
        body = api_client.get(URL, {"limit": 2, "anchor": anchor, "direction": "prev"}).json()
        pages.insert(0, [r["id"] for r in body["items"]])
        anchor = body["prev_anchor"] if body["has_prev"] else None
    assert [pk for page in pages for pk in page] == order
    for i in range(len(order) - 1):
        anchor = api_client.get(URL, {"limit": i + 1}).json()["next_anchor"]
        body = api_client.get(URL, {"limit": 4, "anchor": anchor, "direction": "center"}).json()
        assert [r["id"] for r in body["items"]] == order[max(0, i - 2):i + 3]


def test_backend_under_test_is_named(db):
    import os

    from django.db import connection

    print(f"recordings list backend: {connection.vendor}")
    if os.environ.get("STAPEL_RECORDINGS_TEST_DB"):
        assert connection.vendor == "postgresql"
