"""The convert stage names its temp copy of the upload for what it is.

ffprobe scores a container partly by file name: a ``.bin`` name makes its
text-art demuxer outscore some valid MP3s (a large ID3v2.3 tag) and the
recording ends in ``ffprobe_failed``. The name must come from the bytes, or
from the allowlisted extension of the storage key, and never from anything
that could change the path.

The real-ffmpeg tests build their fixtures here. The misdetection itself
depends on the ffmpeg build (current builds read the same bytes as MP3 under
``.bin``), so the end-to-end gate puts a stand-in ``ffprobe`` on the path
that refuses any ``.bin`` file the way the text-art demuxer does and
delegates everything else to the real binary.
"""
import os
import shutil
import stat
import subprocess
import uuid

import pytest

from stapel_recordings import stages
from stapel_recordings.models import Recording, RecordingStatus
from stapel_recordings.normalize import ffmpeg_normalize, source_temp_name

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

_ID3_MP3 = b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00"
_FTYP = b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00"


@pytest.mark.parametrize(
    "key, head, expected",
    [
        ("p/r/audio.mp3", b"", "raw.mp3"),
        ("p/r/audio.M4A", b"", "raw.m4a"),
        ("p/r/audio.mp3", _ID3_MP3, "raw.mp3"),
        ("p/r/audio.wav", _ID3_MP3, "raw.wav"),
        ("p/r/audio", b"", "raw"),
        ("p/r/audio.xyz", b"", "raw"),
        ("p/r/audio.bin", b"", "raw"),
        ("p/r/audio.mp3", _FTYP, "raw.mp4"),
        ("p/r/audio.mp3", b"OggS\x00\x02", "raw.ogg"),
        ("p/r/audio.m4a", b"fLaC\x00", "raw.flac"),
        ("p/r/audio.mp3", b"\x1a\x45\xdf\xa3\x01", "raw.webm"),
        ("p/r/audio.mp3", b"RIFF\x00\x00\x00\x00WAVEfmt ", "raw.wav"),
        ("p/r/audio.mp3", b"RIFF\x00\x00\x00\x00AVI LIST", "raw.mp3"),
        ("p/r/audio.mp3", b"FORM\x00\x00\x00\x00AIFF", "raw.aiff"),
        ("p/r/audio.wav", b"#!AMR\n", "raw.amr"),
        ("", b"", "raw"),
        (None, b"", "raw"),
    ],
)
def test_the_name_comes_from_the_bytes_then_the_allowlisted_key(key, head, expected):
    assert source_temp_name(key, head) == expected


@pytest.mark.parametrize(
    "key",
    [
        "p/r/audio.mp3/../../etc/passwd",
        "p/r/../../x.mp3;rm -rf ~",
        "p/r/a.mp3 -f lavfi",
        "p/r/a.mp3\x00.sh",
        "p/r/a.$(id)",
        "p/r/.mp3",
        "p/r/a.mp3\n",
        "..\\..\\a.mp3",
        "p/r/a.verylongext",
        "p/r/a.mp3/",
    ],
)
def test_a_hostile_key_never_reaches_the_path(key):
    name = source_temp_name(key, b"")
    assert name in ("raw", "raw.mp3")
    assert os.path.basename(name) == name


def test_an_extension_outside_the_setting_is_not_used(settings):
    settings.STAPEL_RECORDINGS = {"UPLOAD_EXTENSION_ALLOWLIST": ["flac"]}
    assert source_temp_name("p/r/audio.mp3", b"") == "raw"
    assert source_temp_name("p/r/audio.flac", b"") == "raw.flac"


def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True, timeout=60)


@pytest.fixture(scope="module")
def id3v23_mp3(tmp_path_factory):
    path = tmp_path_factory.mktemp("src") / "tagged.mp3"
    _ffmpeg(
        "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
        "-id3v2_version", "3", "-metadata", "title=t", "-c:a", "libmp3lame", str(path),
    )
    assert path.read_bytes()[:4] == b"ID3\x03"
    return path


@pytest.fixture(scope="module")
def mp4_named_mp3(tmp_path_factory):
    path = tmp_path_factory.mktemp("src") / "actually-mp4.mp3"
    _ffmpeg(
        "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
        "-c:a", "aac", "-f", "mp4", str(path),
    )
    assert path.read_bytes()[4:8] == b"ftyp"
    return path


@pytest.fixture
def bintext_ffprobe(tmp_path, settings):
    """An ffprobe that fails a ``.bin`` file like the text-art demuxer does."""
    real = shutil.which("ffprobe")
    shim = tmp_path / "ffprobe-shim"
    shim.write_text(
        "#!/bin/sh\n"
        'for last; do :; done\n'
        'case "$last" in *.bin)\n'
        '  echo "[bin] Picture size 1280x664576 is invalid" >&2; exit 1;;\n'
        "esac\n"
        f'exec "{real}" "$@"\n'
    )
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
    return str(shim)


def _convert(monkeypatch, settings, source, key, ffprobe):
    seen = []

    class _Storage:
        def download_to_file(self, k, path):
            shutil.copyfile(source, path)

        def upload_from_file(self, k, path, content_type=None):
            pass

        def delete_object(self, k):
            pass

    def normalizer(src, dst):
        seen.append(os.path.basename(src))
        return ffmpeg_normalize(src, dst)

    monkeypatch.setattr(stages, "get_storage", lambda: _Storage())
    settings.STAPEL_RECORDINGS = {
        "NORMALIZER": normalizer,
        "FFPROBE_BIN": ffprobe,
    }
    recording = Recording.objects.create(
        id=uuid.uuid4(), workspace_id=uuid.uuid4(), title="t",
        file_storage_key=key, status=RecordingStatus.QUEUED,
    )
    stages.get_stage("convert").run(recording, {})
    recording.refresh_from_db()
    return recording, seen


@pytest.mark.django_db
def test_an_id3v23_mp3_converts_when_ffprobe_dislikes_bin(
    monkeypatch, settings, id3v23_mp3, bintext_ffprobe
):
    recording, seen = _convert(
        monkeypatch, settings, id3v23_mp3, "p/r/audio.mp3", bintext_ffprobe
    )
    assert seen == ["raw.mp3"]
    assert recording.normalized_storage_key
    assert recording.duration_seconds == pytest.approx(3, abs=0.3)


@pytest.mark.django_db
def test_an_mp4_named_mp3_still_converts(
    monkeypatch, settings, mp4_named_mp3, bintext_ffprobe
):
    recording, seen = _convert(
        monkeypatch, settings, mp4_named_mp3, "p/r/audio.mp3", bintext_ffprobe
    )
    assert seen == ["raw.mp4"]
    assert recording.duration_seconds == pytest.approx(3, abs=0.3)


@pytest.mark.django_db
def test_a_key_without_a_usable_extension_converts_extensionless(
    monkeypatch, settings, id3v23_mp3, bintext_ffprobe
):
    recording, seen = _convert(
        monkeypatch, settings, id3v23_mp3, "p/r/audio.weird", bintext_ffprobe
    )
    assert seen == ["raw"]
    assert recording.normalized_storage_key


@pytest.mark.parametrize("name", ["tagged.mp3", "plain"])
def test_real_ffprobe_reads_the_generated_file_under_the_chosen_name(
    tmp_path, id3v23_mp3, name
):
    from stapel_recordings.normalize import probe_summary

    target = tmp_path / source_temp_name(f"k/{name}", id3v23_mp3.read_bytes()[:16])
    shutil.copyfile(id3v23_mp3, target)
    summary = probe_summary(str(target))
    assert summary and summary["format_name"] == "mp3"
