"""``search_recordings_with_total``: hits plus an exact total, or an honest None.

Runs on SQLite (the ``icontains`` text arm) and on PostgreSQL (the FTS arm,
``STAPEL_RECORDINGS_TEST_DB=postgres://…``).
"""
import uuid

import pytest

from stapel_recordings.vector import search as search_mod
from stapel_recordings.vector.search import (
    TOTAL_UNBOUNDED_SIMILARITY,
    SearchHit,
    SearchResult,
    search_recordings,
    search_recordings_with_total,
)

pytestmark = pytest.mark.django_db


def _segments(recording, texts):
    from stapel_recordings.models import Segment

    for i, text in enumerate(texts):
        Segment.objects.create(
            recording=recording, sequence_num=i, start_time=float(i),
            end_time=float(i + 1), text=text,
        )


@pytest.fixture
def workspace():
    return uuid.uuid4()


@pytest.fixture
def mine(make_recording, workspace):
    rec = make_recording(status="completed", language="en", workspace_id=workspace)
    _segments(rec, [f"needle number {i}" for i in range(7)] + ["haystack only"])
    return rec


@pytest.fixture
def foreign(make_recording, mine):
    """Another owner's matching segments, in another workspace, plus matching
    segments on recordings that are not searchable (unfinished, deleted)."""
    from django.contrib.auth import get_user_model
    from django.utils import timezone

    other = get_user_model().objects.create(username=f"o-{uuid.uuid4().hex[:8]}")
    theirs = make_recording(owner=other, status="completed", language="en")
    _segments(theirs, [f"needle foreign {i}" for i in range(5)])
    unfinished = make_recording(status="transcribing", language="en", workspace_id=mine.workspace_id)
    _segments(unfinished, ["needle unfinished"])
    deleted = make_recording(
        status="completed", language="en", workspace_id=mine.workspace_id,
        deleted_at=timezone.now(),
    )
    _segments(deleted, ["needle deleted"])
    return theirs


def test_text_total_is_exact_while_hits_are_truncated(mine, foreign, workspace):
    result = search_recordings_with_total("needle", workspace_id=workspace, mode="text", limit=3)
    assert isinstance(result, SearchResult)
    assert len(result.hits) == 3
    assert result.total == 7
    assert result.total_reason is None


def test_text_total_never_counts_another_scope(mine, foreign, workspace):
    by_recording = search_recordings_with_total(
        "needle", recording_ids=[mine.id], mode="text", limit=50
    )
    assert by_recording.total == 7
    assert {h.recording_id for h in by_recording.hits} == {mine.id}

    theirs = search_recordings_with_total(
        "needle", workspace_id=foreign.workspace_id, mode="text", limit=50
    )
    assert theirs.total == 5
    assert {h.recording_id for h in theirs.hits} == {foreign.id}


def test_text_total_matches_the_hit_count_when_nothing_is_cut(mine, workspace):
    result = search_recordings_with_total("needle", workspace_id=workspace, mode="text", limit=50)
    assert result.total == len(result.hits) == 7


def test_text_total_of_no_match_and_empty_query_is_zero(mine, workspace):
    assert search_recordings_with_total("zzzqqq", workspace_id=workspace, mode="text").total == 0
    empty = search_recordings_with_total("   ", workspace_id=workspace, mode="text")
    assert empty == SearchResult([], 0, None)


@pytest.fixture
def vector_arm_canned(mine, monkeypatch):
    """Unlock vector/hybrid without pgvector: no-op the availability gate and
    can the vector arm. The total must not depend on what the arm returns."""
    seg = mine.segments.order_by("sequence_num").first()
    canned = [SearchHit(seg.id, mine.id, 0.9, "needle number 0")]
    monkeypatch.setattr(search_mod, "_require_vector_search", lambda: None)
    monkeypatch.setattr(
        search_mod, "_vector_arm", lambda query, ws, rec, limit, cfg, **kw: canned[:limit]
    )
    return canned


@pytest.mark.parametrize("mode", ["vector", "hybrid"])
def test_vector_and_hybrid_total_is_none_with_a_reason(vector_arm_canned, workspace, mode):
    result = search_recordings_with_total("needle", workspace_id=workspace, mode=mode, limit=3)
    assert result.total is None
    assert result.total_reason == TOTAL_UNBOUNDED_SIMILARITY == "unbounded_similarity"
    assert result.hits == search_recordings("needle", workspace_id=workspace, mode=mode, limit=3)


def test_existing_callers_still_get_a_list_of_hits(mine, workspace):
    hits = search_recordings("needle", workspace_id=workspace, mode="text", limit=3)
    assert type(hits) is list
    assert len(hits) == 3
    assert all(type(h) is SearchHit for h in hits)
    assert search_recordings_with_total(
        "needle", workspace_id=workspace, mode="text", limit=3
    ).hits == hits


def test_unknown_mode_is_refused_the_same_way():
    with pytest.raises(ValueError):
        search_recordings_with_total("needle", mode="fuzzy")
