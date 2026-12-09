"""A resumed run finalizes however old it is, and a run whose finalize failed
can still be finished.

Found in production: a recording that had failed weeks earlier was resumed
with ``retry_recording``. Every stage succeeded, then ``_finalize`` wrote
``processing_latency_ms`` measured from the run's ORIGINAL start — about
2.5e9 ms — into a 32-bit integer column. PostgreSQL refused the UPDATE
(``integer out of range``), the bus retried and parked the event, and the
recording stayed in its last stage status with every stage done.

SQLite does not enforce a 32-bit range, so nothing in this suite could see
that. ``int4_columns`` below makes it: under it a save of an out-of-range
``IntegerField`` raises ``DataError`` exactly as PostgreSQL does, and the
module also runs as is under the postgres harness
(``STAPEL_RECORDINGS_TEST_DB``), where the database refuses on its own.
"""
import json
from datetime import timedelta

import pytest
from django.db import DataError, models
from django.db.models.signals import pre_save
from django.test import override_settings
from django.utils import timezone

from stapel_recordings import events, pipeline, stages
from stapel_recordings.models import Recording, RecordingStatus
from stapel_recordings.tests import fakes

pytestmark = pytest.mark.django_db

INT4_MAX = 2**31 - 1
#: A host's own stage status (``Stage.status``); not one of the built-ins.
STUCK_STATUS = "processing"
STAGES = ("lat_a", "lat_b")


def _trace(name):
    def _stage(recording, ctx):
        fakes.STAGE_TRACE.append(name)
        return ctx

    return _stage


@pytest.fixture
def two_stages():
    for n in STAGES:
        stages.register_stage(n, _trace(n))
    with override_settings(STAPEL_RECORDINGS={"PIPELINE": list(STAGES)}):
        yield
    for n in STAGES:
        stages.unregister_stage(n)


@pytest.fixture
def int4_columns():
    """Refuse an out-of-range ``IntegerField`` value on save, as PostgreSQL
    does (SQLite stores it silently)."""

    def _refuse(sender, instance, update_fields=None, **kwargs):
        for field in instance._meta.concrete_fields:
            if field.get_internal_type() != "IntegerField":
                continue
            if update_fields is not None and field.name not in update_fields:
                continue
            value = getattr(instance, field.attname)
            if isinstance(value, int) and not -(2**31) <= value <= INT4_MAX:
                raise DataError(f"integer out of range ({field.name}={value})")

    pre_save.connect(_refuse, sender=Recording, dispatch_uid="int4_columns")
    yield
    pre_save.disconnect(sender=Recording, dispatch_uid="int4_columns")


def _outbox(topic):
    from stapel_core.django.outbox.models import OutboxEvent

    return [json.loads(row.event_json)["payload"] for row in OutboxEvent.objects.filter(topic=topic)]


def _age_run(recording, days=30):
    """Move this run's recorded start *days* into the past."""
    recording.refresh_from_db()
    state = dict(recording.workflow_state or {})
    pl = dict(state.get("pipeline") or {})
    pl["started_at"] = (timezone.now() - timedelta(days=days)).isoformat()
    state["pipeline"] = pl
    Recording.objects.filter(pk=recording.pk).update(workflow_state=state)


def _stuck_after_failed_finalize(make_recording, days=30):
    """The production state: every stage done, finalize never committed,
    the run started *days* ago, status still the last stage's."""
    r = make_recording(status=STUCK_STATUS)
    started = (timezone.now() - timedelta(days=days)).isoformat()
    Recording.objects.filter(pk=r.pk).update(workflow_state={"pipeline": {
        "started_at": started,
        "run_id": "00000000-0000-4000-8000-0000000000aa",
        "attempt": 1,
        "completed": list(STAGES),
        "completed_index": len(STAGES) - 1,
        "stage": STAGES[-1],
        "stage_index": len(STAGES) - 1,
    }})
    return Recording.objects.get(pk=r.pk)


def test_the_guard_refuses_what_postgres_refuses(make_recording, int4_columns):
    r = make_recording()
    r.processing_latency_ms = INT4_MAX + 1
    with pytest.raises(DataError):
        r.save(update_fields=["processing_latency_ms"])


class TestResumeOfAnOldRun:
    def test_a_run_started_30_days_ago_finalizes_after_retry(
        self, make_recording, two_stages, int4_columns, drain
    ):
        r = make_recording(status=RecordingStatus.QUEUED)
        pipeline.start_pipeline(str(r.id))
        pipeline.run_stage(str(r.id), 0)  # lat_a completes
        _age_run(r, days=30)
        Recording.objects.filter(pk=r.pk).update(status=RecordingStatus.ERROR)

        assert pipeline.retry_recording(str(r.id)) is True
        drain()

        r.refresh_from_db()
        assert r.status == RecordingStatus.COMPLETED
        # Processing time of the resumed run, not the age of the first one.
        assert 0 <= r.processing_latency_ms < 60_000
        assert len(_outbox(events.ACTION_COMPLETED)) == 1

    def test_a_run_resumed_after_payment_measures_from_the_resume(
        self, make_recording, two_stages, int4_columns, drain
    ):
        r = make_recording(status=RecordingStatus.QUEUED)
        pipeline.start_pipeline(str(r.id))
        pipeline.run_stage(str(r.id), 0)
        _age_run(r, days=30)
        Recording.objects.filter(pk=r.pk).update(status=RecordingStatus.NEEDS_PAYMENT)

        assert pipeline.resume_after_payment(str(r.id)) is True
        drain()

        r.refresh_from_db()
        assert r.status == RecordingStatus.COMPLETED
        assert 0 <= r.processing_latency_ms < 60_000

    def test_a_reprocess_measures_its_own_run(self, make_recording, two_stages, drain):
        r = make_recording(status=RecordingStatus.QUEUED)
        pipeline.start_pipeline(str(r.id))
        drain()
        _age_run(r, days=30)
        r.refresh_from_db()
        state = r.workflow_state
        state["pipeline"]["resumed_at"] = (timezone.now() - timedelta(days=29)).isoformat()
        Recording.objects.filter(pk=r.pk).update(
            status=RecordingStatus.COMPLETED, workflow_state=state
        )

        assert pipeline.reprocess_recording(str(r.id)) is True
        r.refresh_from_db()
        assert "resumed_at" not in r.workflow_state["pipeline"]
        drain()
        r.refresh_from_db()
        assert 0 <= r.processing_latency_ms < 60_000


class TestTheValueIsBounded:
    @pytest.mark.parametrize("days", [24, 25, 30, 400])
    def test_finalize_writes_a_value_that_fits_the_column(
        self, make_recording, two_stages, int4_columns, days
    ):
        r = _stuck_after_failed_finalize(make_recording, days=days)
        pipeline.run_stage(str(r.id), len(STAGES))

        r.refresh_from_db()
        assert r.status == RecordingStatus.COMPLETED
        assert 0 <= r.processing_latency_ms <= INT4_MAX

    def test_a_short_run_is_written_unclamped(self, make_recording, two_stages, int4_columns):
        r = _stuck_after_failed_finalize(make_recording, days=0)
        state = r.workflow_state
        state["pipeline"]["started_at"] = (timezone.now() - timedelta(seconds=90)).isoformat()
        Recording.objects.filter(pk=r.pk).update(workflow_state=state)

        pipeline.run_stage(str(r.id), len(STAGES))
        r.refresh_from_db()
        assert 90_000 <= r.processing_latency_ms < 150_000

    def test_a_start_in_the_future_writes_zero(self, make_recording, two_stages):
        r = _stuck_after_failed_finalize(make_recording, days=-1)
        pipeline.run_stage(str(r.id), len(STAGES))
        r.refresh_from_db()
        assert r.processing_latency_ms == 0


class TestStuckAfterAFailedFinalize:
    """Every stage done, finalize rolled back, the bus gave up."""

    def test_replaying_the_parked_event_finalizes_once(
        self, make_recording, two_stages, int4_columns
    ):
        r = _stuck_after_failed_finalize(make_recording)
        pipeline.run_stage(str(r.id), len(STAGES))  # the parked recording.stage
        pipeline.run_stage(str(r.id), len(STAGES))  # replayed twice

        r.refresh_from_db()
        assert r.status == RecordingStatus.COMPLETED
        assert fakes.STAGE_TRACE == []  # no stage re-ran
        completed = _outbox(events.ACTION_COMPLETED)
        assert len(completed) == 1
        assert completed[0]["run_id"] == "00000000-0000-4000-8000-0000000000aa"
        assert _outbox(events.ACTION_STAGE_COMPLETED) == []

    def test_the_watchdog_re_drive_finalizes_it(self, make_recording, two_stages, int4_columns):
        """``recordings_reconcile`` re-emits the stage it was ON — the last
        one, already completed. That used to be dropped as a duplicate, five
        times, and then the recording was failed as ``reconcile_exhausted``."""
        from stapel_recordings.management.commands.recordings_reconcile import Command

        r = _stuck_after_failed_finalize(make_recording)
        Recording.objects.filter(pk=r.pk).update(updated_at=timezone.now() - timedelta(days=1))

        assert Command().reconcile_once() == 1
        stage_events = _outbox(events.ACTION_STAGE)
        assert [e["stage_index"] for e in stage_events] == [len(STAGES) - 1]
        pipeline.run_stage(str(r.id), stage_events[0]["stage_index"])

        r.refresh_from_db()
        assert r.status == RecordingStatus.COMPLETED
        assert fakes.STAGE_TRACE == []
        assert len(_outbox(events.ACTION_COMPLETED)) == 1
        assert _outbox(events.ACTION_FAILED) == []

    def test_an_errored_one_finalizes_through_retry(
        self, make_recording, two_stages, int4_columns, drain
    ):
        """The same recording after the watchdog failed it: the documented
        resume (``retry_recording``) finishes it."""
        r = _stuck_after_failed_finalize(make_recording)
        Recording.objects.filter(pk=r.pk).update(status=RecordingStatus.ERROR)

        assert pipeline.retry_recording(str(r.id)) is True
        drain()

        r.refresh_from_db()
        assert r.status == RecordingStatus.COMPLETED
        assert fakes.STAGE_TRACE == []
        assert 0 <= r.processing_latency_ms < 60_000
        assert len(_outbox(events.ACTION_COMPLETED)) == 1

    def test_retry_still_refuses_a_recording_that_has_not_failed(
        self, make_recording, two_stages
    ):
        r = _stuck_after_failed_finalize(make_recording)
        assert pipeline.retry_recording(str(r.id)) is False


class TestExactlyOnceAcrossFailedAttempts:
    def test_failed_finalize_attempts_emit_nothing_and_the_success_emits_once(
        self, make_recording, two_stages, monkeypatch
    ):
        """Four deliveries whose finalize save fails (as the bus retried in
        production), then one that succeeds."""
        r = _stuck_after_failed_finalize(make_recording)
        real_save = models.Model.save

        def failing_save(self, *args, **kwargs):
            if isinstance(self, Recording) and "processing_latency_ms" in (kwargs.get("update_fields") or ()):
                raise DataError("integer out of range")
            return real_save(self, *args, **kwargs)

        monkeypatch.setattr(models.Model, "save", failing_save)
        for _ in range(4):
            with pytest.raises(DataError):
                pipeline.run_stage(str(r.id), len(STAGES))
        r.refresh_from_db()
        assert r.status == STUCK_STATUS
        assert _outbox(events.ACTION_COMPLETED) == []
        assert r.processing_latency_ms is None

        monkeypatch.setattr(models.Model, "save", real_save)
        pipeline.run_stage(str(r.id), len(STAGES))
        pipeline.run_stage(str(r.id), len(STAGES))
        r.refresh_from_db()
        assert r.status == RecordingStatus.COMPLETED
        assert len(_outbox(events.ACTION_COMPLETED)) == 1
