"""``convert`` gives up the uploaded file only after the row that names the
extracted audio is committed. Stores as in :mod:`.test_keep_upload`."""
import shutil
import subprocess
from types import SimpleNamespace
from unittest import mock

import pytest
from django.db import transaction
from django.test import override_settings

from stapel_recordings import events, media, normalize, pipeline, stages
from stapel_recordings import storage as storage_module
from stapel_recordings.models import Recording, RecordingStatus
from stapel_recordings.stages import ConvertStage, StageNeedsPayment
from stapel_recordings.storage import get_storage
from stapel_recordings.tests import fakes
from stapel_recordings.tests.test_keep_upload import StoreError, store  # noqa: F401

pytestmark = pytest.mark.django_db

SOURCE = b"\x1a\x45\xdf\xa3 the whole meeting"
AUDIO = b"OggS the extracted audio"
SECONDS = 60.0


def extract(src, dst):
    with open(src, "rb") as fh:
        assert fh.read() == SOURCE
    with open(dst, "wb") as fh:
        fh.write(AUDIO)
    return SECONDS


def _probe(*, duration=SECONDS, streams=("audio",), format_name="matroska,webm"):
    return {
        "format_name": format_name, "duration": duration, "bit_rate": None,
        "streams": [{"codec_type": kind} for kind in streams],
    }


@pytest.fixture
def probed(monkeypatch):
    answer = {"probe": _probe()}
    monkeypatch.setattr(normalize, "probe_summary", lambda path: answer["probe"])
    return answer


@pytest.fixture
def converting(store, probed):  # noqa: F811
    with override_settings(STAPEL_RECORDINGS={
        **store.common, "NORMALIZER": f"{__name__}.extract", "PIPELINE": ["convert", "record"],
    }):
        storage_module.reset_storage_cache()
        yield store


@pytest.fixture
def uploaded(converting, make_recording):
    recording = make_recording(status=RecordingStatus.QUEUED)
    recording.file_storage_key = f"recordings/{recording.pk}/audio.webm"
    recording.save(update_fields=["file_storage_key"])
    get_storage().put_bytes(recording.file_storage_key, SOURCE)
    return recording


def _deliver(recording, index):
    """One delivery of ``recording.stage``; a crash is what it looks like to
    the database: the transaction is gone."""
    try:
        pipeline.run_stage(str(recording.pk), index)
    except Crash:
        pass
    return Recording.objects.get(pk=recording.pk)


class Crash(BaseException):
    """The process died: nothing in the pipeline may catch it."""


def _assert_nothing_lost(row, source_key):
    """The row names something that exists and can be played or converted."""
    if row.normalized_storage_key:
        assert get_storage().get_bytes(row.normalized_storage_key) == AUDIO
        assert media.media_storage_key(row) == row.normalized_storage_key
    else:
        assert row.file_storage_key == source_key
        assert get_storage().get_bytes(source_key) == SOURCE


def _assert_done(row, source_key):
    assert row.status == RecordingStatus.COMPLETED
    assert get_storage().get_bytes(row.normalized_storage_key) == AUDIO
    assert row.file_storage_key is None
    assert get_storage().head_object(source_key) == (False, None)
    assert stages.SOURCE_PURGE_KEY not in row.workflow_state


def _finish(recording):
    for index in (0, 1, 2):
        row = _deliver(recording, index)
    return row


def test_the_source_outlives_the_commit_and_goes_at_the_next_delivery(uploaded):
    key = uploaded.file_storage_key
    row = _deliver(uploaded, 0)
    assert row.normalized_storage_key
    assert row.file_storage_key == key
    assert get_storage().get_bytes(key) == SOURCE
    row = _deliver(uploaded, 1)
    assert row.file_storage_key is None
    assert get_storage().head_object(key) == (False, None)
    _assert_done(_deliver(uploaded, 2), key)


def _crash(*args, **kwargs):
    raise Crash


@pytest.mark.parametrize("error", [Crash, RuntimeError])
@pytest.mark.parametrize("where", [
    (stages, "_file_content_hash"),
    (ConvertStage, "keep_source"),
    (ConvertStage, "_purge_source"),
    (pipeline, "_mark_completed"),
    (events, "emit_stage_completed"),
    (events, "emit_stage"),
], ids=lambda w: w[1])
def test_convert_failing_after_the_upload_of_the_audio(uploaded, where, error):
    key = uploaded.file_storage_key
    with mock.patch.object(*where, side_effect=error):
        try:
            row = _deliver(uploaded, 0)
        except RuntimeError:
            row = Recording.objects.get(pk=uploaded.pk)
    _assert_nothing_lost(row, key)
    assert get_storage().get_bytes(key) == SOURCE
    _assert_done(_finish(uploaded), key)


def test_a_commit_that_fails_leaves_the_source(uploaded):
    """The last moment there is: every statement ran, COMMIT did not."""
    key = uploaded.file_storage_key

    class Lost(transaction.Atomic):
        def __exit__(self, exc_type, exc, tb):
            super().__exit__(Crash, Crash(), None)
            raise Crash

    lost = SimpleNamespace(atomic=lambda: Lost(None, True, False))
    with mock.patch.object(pipeline, "transaction", lost):
        row = _deliver(uploaded, 0)
    assert row.normalized_storage_key is None
    _assert_nothing_lost(row, key)
    _assert_done(_finish(uploaded), key)


def test_a_crash_after_the_delete_is_repeated(uploaded):
    key = uploaded.file_storage_key
    _deliver(uploaded, 0)
    with mock.patch.object(events, "emit_stage_completed", _crash):
        row = _deliver(uploaded, 1)
    assert get_storage().head_object(key) == (False, None)
    _assert_nothing_lost(row, key)
    _deliver(uploaded, 1)
    _assert_done(_deliver(uploaded, 2), key)


def test_a_delete_the_store_refuses_is_repeated(uploaded):
    key = uploaded.file_storage_key
    _deliver(uploaded, 0)
    down = StoreError("ServiceUnavailable", 503)
    with mock.patch.object(type(get_storage()), "delete_object", side_effect=down):
        row = _deliver(uploaded, 1)
    assert row.status == RecordingStatus.QUEUED
    assert row.workflow_state["last_error"]["reason"] == "source_purge_failed"
    assert row.file_storage_key == key
    _assert_nothing_lost(row, key)
    # The index the watchdog re-drives must not be a completed stage's.
    index = row.workflow_state["pipeline"]["stage_index"]
    assert index == 1
    _deliver(uploaded, index)
    _assert_done(_deliver(uploaded, 2), key)


def test_convert_as_the_only_stage(converting, uploaded):
    key = uploaded.file_storage_key
    with override_settings(STAPEL_RECORDINGS={
        **converting.common, "NORMALIZER": f"{__name__}.extract", "PIPELINE": ["convert"],
    }):
        _deliver(uploaded, 0)
        down = StoreError("ServiceUnavailable", 503)
        with mock.patch.object(type(get_storage()), "delete_object", side_effect=down):
            row = _deliver(uploaded, 1)
        assert row.status == RecordingStatus.QUEUED
        _assert_done(_deliver(uploaded, 1), key)


def test_the_source_stays_for_a_conversion_that_is_about_to_run_again(uploaded):
    key = uploaded.file_storage_key
    _deliver(uploaded, 0)
    assert pipeline.invalidate_from(str(uploaded.pk), "convert")
    row = _deliver(uploaded, 0)  # needs the source, and has it
    assert row.workflow_state.get("last_error") is None
    _assert_nothing_lost(row, key)
    _deliver(uploaded, 1)
    _assert_done(_deliver(uploaded, 2), key)


def _wrapped_convert(recording, ctx):
    return ConvertStage().run(recording, ctx)


@pytest.mark.parametrize("name,handler", [
    ("convert", _wrapped_convert), ("transcode", ConvertStage),
], ids=["a function named convert", "the class under another name"])
def test_a_repeated_conversion_is_recognised_however_it_is_wired(
    converting, uploaded, name, handler
):
    key = uploaded.file_storage_key
    with override_settings(STAPEL_RECORDINGS={
        **converting.common, "NORMALIZER": f"{__name__}.extract",
        "PIPELINE": [name, "record"], "STAGES": {**converting.common["STAGES"], name: handler},
    }), mock.patch.object(normalize, "audio_only_ingest_active", lambda: True):
        assert stages.SOURCE_PURGE_KEY in _deliver(uploaded, 0).workflow_state
        assert pipeline.invalidate_from(str(uploaded.pk), name)
        _deliver(uploaded, 0)
        assert get_storage().get_bytes(key) == SOURCE


def test_a_row_that_points_elsewhere_by_now_loses_nothing(uploaded):
    key = uploaded.file_storage_key
    _deliver(uploaded, 0)
    other = f"{key}.other"
    get_storage().put_bytes(other, SOURCE)
    Recording.objects.filter(pk=uploaded.pk).update(file_storage_key=other)
    stages.purge_converted_source(Recording.objects.get(pk=uploaded.pk))
    row = Recording.objects.get(pk=uploaded.pk)
    assert row.file_storage_key == other
    assert get_storage().get_bytes(other) == SOURCE
    assert get_storage().get_bytes(key) == SOURCE


@pytest.mark.parametrize("wrong", ["none", "same"])
def test_a_marked_source_without_a_separate_audio_object_stays(uploaded, wrong):
    key = uploaded.file_storage_key
    Recording.objects.filter(pk=uploaded.pk).update(
        workflow_state={stages.SOURCE_PURGE_KEY: key},
        normalized_storage_key=None if wrong == "none" else key,
    )
    stages.purge_converted_source(Recording.objects.get(pk=uploaded.pk))
    assert get_storage().get_bytes(key) == SOURCE


# ── host subclasses ──────────────────────────────────────────────────────

CALLS = []


class HostConvertStage(ConvertStage):
    """Wraps ``run`` and answers the hooks, the way host stages do."""

    keep = False
    park = False

    def probe_source(self, recording, path):
        CALLS.append("probe")
        return _probe()

    def keep_source(self, recording, ctx):
        CALLS.append("keep")
        assert recording.normalized_storage_key  # after the conversion
        recording.metadata = {**(recording.metadata or {}), "seen": True}
        recording.save(update_fields=["metadata", "updated_at"])
        recording.workflow_state = {**recording.workflow_state, "host": "note"}
        return self.keep

    def run(self, recording, ctx):
        CALLS.append("before")
        ctx = super().run(recording, ctx)
        CALLS.append("after")
        assert recording.normalized_storage_key
        if self.park:
            raise StageNeedsPayment("host_says_pay")
        return ctx


@pytest.fixture
def host(converting, uploaded, monkeypatch):
    CALLS.clear()
    for name in ("keep", "park"):
        monkeypatch.setattr(HostConvertStage, name, False)
    with override_settings(STAPEL_RECORDINGS={
        **converting.common, "NORMALIZER": f"{__name__}.extract",
        "PIPELINE": ["convert", "record"],
        "STAGES": {**converting.common["STAGES"], "convert": HostConvertStage},
    }):
        yield uploaded


def test_the_hooks_of_a_subclass_keep_their_order(host):
    key = host.file_storage_key
    row = _deliver(host, 0)
    assert CALLS == ["before", "probe", "keep", "after"]
    assert row.workflow_state["host"] == "note"
    _deliver(host, 1)
    _assert_done(_deliver(host, 2), key)
    assert CALLS == ["before", "probe", "keep", "after"]


def test_a_subclass_that_keeps_the_source_keeps_it(host, monkeypatch):
    monkeypatch.setattr(HostConvertStage, "keep", True)
    key = host.file_storage_key
    row = _finish(host)
    assert row.status == RecordingStatus.COMPLETED
    assert row.file_storage_key == key
    assert get_storage().get_bytes(key) == SOURCE


def test_a_subclass_that_parks_after_the_conversion(host, monkeypatch):
    """The conversion is saved, the stage is not complete; the second pass may
    decide otherwise and has the source to decide about."""
    key = host.file_storage_key
    monkeypatch.setattr(HostConvertStage, "park", True)
    row = _deliver(host, 0)
    assert row.status == RecordingStatus.NEEDS_PAYMENT
    assert get_storage().get_bytes(key) == SOURCE
    monkeypatch.setattr(HostConvertStage, "park", False)
    monkeypatch.setattr(HostConvertStage, "keep", True)
    assert pipeline.resume_after_payment(str(host.pk))
    row = _finish(host)
    assert row.status == RecordingStatus.COMPLETED
    assert row.file_storage_key == key
    assert get_storage().get_bytes(key) == SOURCE


# ── the audio does not hold everything the source does ───────────────────


@pytest.mark.parametrize("probe,why", [
    (_probe(duration=SECONDS + 2.1), "converted_audio_shorter"),
    (_probe(duration=2 * SECONDS), "converted_audio_shorter"),
    *[(_probe(duration=2 * SECONDS, format_name=name), "converted_audio_shorter")
      for name in ("mov,mp4,m4a,3gp,3g2,mj2", "ogg", "flac", "aiff")],
    (_probe(streams=("audio", "video", "audio")), "several_audio_tracks"),
    (_probe(streams=("audio", "audio"), format_name="mp3"), "several_audio_tracks"),
    (_probe(duration=None, streams=("audio", "audio")), "several_audio_tracks"),
])
def test_a_source_that_holds_more_audio_stays(uploaded, probed, probe, why):
    probed["probe"] = probe
    key = uploaded.file_storage_key
    row = _finish(uploaded)
    assert row.status == RecordingStatus.COMPLETED
    assert row.workflow_state[stages.SOURCE_KEPT_KEY] == why
    assert row.file_storage_key == key
    assert get_storage().get_bytes(key) == SOURCE
    assert get_storage().get_bytes(row.normalized_storage_key) == AUDIO


def _measure_nothing(src, dst):
    extract(src, dst)


def test_a_normalizer_that_does_not_say_how_much_it_wrote_is_not_compared(converting, uploaded):
    key = uploaded.file_storage_key
    with override_settings(STAPEL_RECORDINGS={
        **converting.common, "NORMALIZER": f"{__name__}._measure_nothing",
        "PIPELINE": ["convert", "record"],
    }):
        _assert_done(_finish(uploaded), key)


@pytest.mark.parametrize("probe", [
    _probe(duration=SECONDS + 1.9),
    _probe(duration=SECONDS - 10),
    # ffprobe's own guess, or it may be one:
    *[_probe(duration=2 * SECONDS, format_name=name)
      for name in ("mp3", "aac", "amr", "wav", "asf", "mpegts", "", None)],
    {"duration": 2 * SECONDS, "streams": [{"codec_type": "audio"}]},
    _probe(streams=("video", "audio")),
    _probe(duration=None),
    _probe(streams=()),
    None,
])
def test_a_source_with_no_difference_measured_goes(uploaded, probed, probe):
    probed["probe"] = probe
    _assert_done(_finish(uploaded), uploaded.file_storage_key)


def test_a_probe_that_fails_does_not_borrow_the_last_one(uploaded, probed):
    uploaded.metadata = {"probe": _probe(duration=2 * SECONDS)}
    uploaded.save(update_fields=["metadata"])
    probed["probe"] = None
    _assert_done(_finish(uploaded), uploaded.file_storage_key)


def test_a_later_whole_conversion_lets_the_source_go(uploaded, probed):
    key = uploaded.file_storage_key
    probed["probe"] = _probe(duration=2 * SECONDS)
    _finish(uploaded)
    probed["probe"] = _probe()
    assert pipeline.invalidate_from(str(uploaded.pk), "convert")
    assert pipeline.reprocess_recording(str(uploaded.pk))
    row = _finish(uploaded)
    assert stages.SOURCE_KEPT_KEY not in row.workflow_state
    _assert_done(row, key)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
@pytest.mark.parametrize("what,why", [
    ("whole", None),
    ("cut", "converted_audio_shorter"),
    ("two_tracks", "several_audio_tracks"),
    ("live", None),
    ("adts", None),
    ("vbr", None),
])
def test_real_files(store, make_recording, tmp_path, what, why):  # noqa: F811
    def ffmpeg(*args):
        subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)

    tone = ["-f", "lavfi", "-i", "sine=frequency=440:duration=12"]
    # Silence first: a guess from the first frames comes out far too long.
    quiet_then_loud = [
        "-f", "lavfi", "-i", "anullsrc=r=16000:d=8", "-f", "lavfi", "-i", "anoisesrc=r=16000:d=8",
        "-filter_complex", "concat=n=2:v=0:a=1",
    ]
    path = tmp_path / {
        "whole": "a.flac", "cut": "a.flac", "adts": "a.aac", "vbr": "a.mp3",
    }.get(what, "a.mka")
    if what == "two_tracks":
        ffmpeg(*tone, *tone, "-map", "0", "-map", "1", "-c:a", "libopus", str(path))
    elif what == "live":
        ffmpeg(*tone, "-c:a", "libopus", "-live", "1", "-f", "matroska", str(path))
    elif what == "adts":
        ffmpeg(*quiet_then_loud, "-c:a", "aac", "-b:a", "48k", str(path))
    elif what == "vbr":
        ffmpeg(*quiet_then_loud, "-c:a", "libmp3lame", "-q:a", "4", "-write_xing", "0", str(path))
    else:
        ffmpeg(*tone, "-c:a", "flac", str(path))
    data = path.read_bytes()
    if what == "cut":
        data = data[:len(data) // 2]
    key = f"recordings/{what}/{path.name}"
    recording = make_recording(file_storage_key=key)
    with override_settings(STAPEL_RECORDINGS={
        **store.common, "PIPELINE": ["convert", "record"],
        "NORMALIZER": "stapel_recordings.normalize.ffmpeg_normalize",
    }):
        storage_module.reset_storage_cache()
        get_storage().put_bytes(key, data)
        row = _deliver(recording, 0)
        assert row.normalized_storage_key, row.workflow_state
        assert get_storage().get_bytes(key) == data  # until the commit is certain
        if what == "live":
            assert row.metadata["probe"]["duration"] is None
        if what in ("adts", "vbr"):  # the guess this is about
            assert row.metadata["probe"]["duration"] > row.duration_seconds + 2.1
        row = _finish(recording)
        assert row.status == RecordingStatus.COMPLETED, row.workflow_state
        assert row.workflow_state.get(stages.SOURCE_KEPT_KEY) == why
        assert get_storage().head_object(key)[0] is (why is not None)


def test_the_fake_store_is_not_what_is_tested(converting, uploaded):
    """A guard for the fixture: the source really is in the chosen store."""
    in_memory = uploaded.file_storage_key in fakes._STORE
    assert in_memory == (converting.settings["STORAGE"].endswith("FakeStorage"))
