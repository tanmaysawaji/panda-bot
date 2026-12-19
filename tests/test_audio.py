"""audio.py: probe, length check, transcode, store, packet loading and playback.

Clips are generated with ffmpeg's lavfi sources, so these tests need ffmpeg and
ffprobe on PATH; without them the ffmpeg-dependent tests skip.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import struct
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from panda import audio
from panda.audio import (
    IMPORT_DIR_PREFIX,
    PacketCache,
    PacketSource,
    SilentClip,
    TooLong,
    TranscodeError,
    UnreadableAudio,
    check_length,
    import_sound,
    load_packets,
    measure,
    probe,
    sound_path,
    sweep_imports,
    transcode,
)
from panda.db import Database
from panda.validate import NameTaken

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg and ffprobe are not installed (apt install ffmpeg)",
)


def _ffmpeg(*args: str) -> None:
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True, timeout=60
    )


def _forge_mka_duration(src: Path, dst: Path, claimed_ms: float) -> None:
    """Rewrite a Matroska file's Segment Duration so its header lies.

    ffmpeg writes Duration as element 0x4489 with an 8-byte float payload,
    in TimecodeScale units (1 ms by default).
    """
    data = bytearray(src.read_bytes())
    at = data.find(b"\x44\x89\x88")
    assert at != -1, "no Duration element found"
    data[at + 3 : at + 11] = struct.pack(">d", claimed_ms)
    dst.write_bytes(data)


@pytest.fixture(scope="module")
def clips(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is not installed")
    d = tmp_path_factory.mktemp("clips")
    sine = "sine=frequency=440:sample_rate=44100"
    _ffmpeg("-f", "lavfi", "-i", sine, "-t", "2", str(d / "two.wav"))
    _ffmpeg("-f", "lavfi", "-i", sine, "-t", "6", str(d / "six.mp3"))
    _ffmpeg("-f", "lavfi", "-i", sine, "-t", "5", str(d / "five.ogg"))
    _ffmpeg("-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", "2", str(d / "silent.wav"))
    _ffmpeg(
        "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono:d=1",
        "-f", "lavfi", "-i", f"{sine}:duration=1",
        "-filter_complex", "[0][1]concat=n=2:v=0:a=1",
        str(d / "lead_silence.wav"),
    )  # fmt: skip
    _ffmpeg(
        "-f", "lavfi", "-i", "color=c=red:s=16x16", "-frames:v", "1", str(d / "image.png")
    )
    (d / "notes.txt").write_text("definitely not audio\n" * 50)
    for seconds in (30, 70):
        honest = d / f"honest{seconds}.mka"
        _ffmpeg("-f", "lavfi", "-i", sine, "-t", str(seconds), "-c:a", "libopus", str(honest))
        _forge_mka_duration(honest, d / f"liar{seconds}.mka", 2000.0)
    return {p.stem: p for p in d.iterdir()}


@pytest.fixture
def db() -> Iterator[Database]:
    database = Database(":memory:")
    yield database
    database.close()


@pytest.fixture
def sounds_dir(tmp_path: Path) -> Path:
    d = tmp_path / "sounds"
    d.mkdir()
    return d


async def _import(clip: Path, db: Database, sounds_dir: Path, name: str = "beep"):
    return await import_sound(
        clip.read_bytes(),
        db=db,
        sounds_dir=sounds_dir,
        name=name,
        emoji="🐸",
        added_by=42,
    )


def _no_leftovers(sounds_dir: Path) -> list[str]:
    return sorted(p.name for p in sounds_dir.iterdir() if not p.name.endswith(".ogg"))


def _probe_codec(path: Path) -> dict:
    out = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=codec_name,sample_rate,channels:format=format_name",
            "-of", "json", str(path),
        ],
        check=True, capture_output=True, timeout=30,
    ).stdout  # fmt: skip
    return json.loads(out)


def test_length_limit_tolerance() -> None:
    check_length(5.0)
    check_length(5.05)
    with pytest.raises(TooLong) as exc:
        check_length(5.06)
    assert str(exc.value) == "That clip is 5.1 seconds. Sounds can be at most 5 seconds."


@needs_ffmpeg
async def test_two_second_clip_is_stored_as_ogg_opus(
    clips: dict[str, Path], db: Database, sounds_dir: Path
) -> None:
    sound = await _import(clips["two"], db, sounds_dir)
    assert db.get_sound(sound.id) == sound
    assert not sound.active
    assert sound.duration_ms == pytest.approx(2000, abs=50)

    stored = sound_path(sounds_dir, sound.id)
    assert stored.is_file()
    info = _probe_codec(stored)
    assert info["format"]["format_name"] == "ogg"
    (stream,) = info["streams"]
    assert stream["codec_name"] == "opus"
    assert stream["channels"] == 2
    assert stream["sample_rate"] == "48000"
    assert _no_leftovers(sounds_dir) == []


@needs_ffmpeg
async def test_five_second_clip_passes(
    clips: dict[str, Path], db: Database, sounds_dir: Path
) -> None:
    sound = await _import(clips["five"], db, sounds_dir)
    assert sound_path(sounds_dir, sound.id).is_file()


@needs_ffmpeg
async def test_six_second_clip_rejected_with_duration(
    clips: dict[str, Path], db: Database, sounds_dir: Path
) -> None:
    with pytest.raises(TooLong) as exc:
        await _import(clips["six"], db, sounds_dir)
    assert exc.value.duration_s == pytest.approx(6.0, abs=0.1)
    assert str(exc.value) == "That clip is 6.0 seconds. Sounds can be at most 5 seconds."
    assert db.search("") == []
    assert list(sounds_dir.iterdir()) == []


@needs_ffmpeg
@pytest.mark.parametrize("clip", ["notes", "image"])
async def test_unusable_files_rejected(
    clip: str, clips: dict[str, Path], db: Database, sounds_dir: Path
) -> None:
    with pytest.raises(UnreadableAudio) as exc:
        await _import(clips[clip], db, sounds_dir)
    assert str(exc.value) == "I couldn't read that as audio. Try an mp3, wav, ogg or m4a."
    assert db.search("") == []
    assert list(sounds_dir.iterdir()) == []


@needs_ffmpeg
async def test_empty_upload_rejected(db: Database, sounds_dir: Path) -> None:
    with pytest.raises(UnreadableAudio):
        await import_sound(
            b"", db=db, sounds_dir=sounds_dir, name="x", emoji="🐸", added_by=1
        )


@needs_ffmpeg
async def test_clips_are_normalized_to_the_target_loudness(
    clips: dict[str, Path], db: Database, sounds_dir: Path
) -> None:
    sound = await _import(clips["five"], db, sounds_dir)
    out = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(sound_path(sounds_dir, sound.id)),
         "-af", "ebur128", "-f", "null", "-"],
        capture_output=True, text=True, check=True,
    ).stderr  # fmt: skip
    summary = out[out.rindex("Integrated loudness:"):]
    lufs = float(summary.split("I:")[1].split("LUFS")[0])
    assert lufs == pytest.approx(audio.LOUDNESS_LUFS, abs=1.5)


@needs_ffmpeg
async def test_leading_silence_trimmed(
    clips: dict[str, Path], db: Database, sounds_dir: Path
) -> None:
    sound = await _import(clips["lead_silence"], db, sounds_dir)
    # duration_ms is the probed input; the stored clip has the silence cut.
    assert sound.duration_ms == pytest.approx(2000, abs=50)
    packets = load_packets(sound_path(sounds_dir, sound.id))
    assert 40 <= len(packets) <= 65  # about 1 s of 20 ms frames


@needs_ffmpeg
async def test_name_taken_leaves_nothing_behind(
    clips: dict[str, Path], db: Database, sounds_dir: Path
) -> None:
    await _import(clips["two"], db, sounds_dir, name="Beep")
    with pytest.raises(NameTaken) as exc:
        await _import(clips["two"], db, sounds_dir, name="BEEP")
    assert exc.value.existing_name == "Beep"
    assert len(db.search("")) == 1
    assert len(list(sounds_dir.glob("*.ogg"))) == 1
    assert _no_leftovers(sounds_dir) == []


@needs_ffmpeg
async def test_failed_move_deletes_the_row(
    clips: dict[str, Path],
    db: Database,
    sounds_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken_replace(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(audio.os, "replace", broken_replace)
    with pytest.raises(OSError, match="disk full"):
        await _import(clips["two"], db, sounds_dir)
    assert db.search("") == []
    assert list(sounds_dir.iterdir()) == []


@needs_ffmpeg
async def test_packet_loading_and_playback(
    clips: dict[str, Path], db: Database, sounds_dir: Path
) -> None:
    sound = await _import(clips["two"], db, sounds_dir)
    packets = load_packets(sound_path(sounds_dir, sound.id))
    assert 80 <= len(packets) <= 110  # about 2 s of 20 ms frames
    assert all(packets)
    assert not any(p.startswith((b"OpusHead", b"OpusTags")) for p in packets)

    cache = PacketCache(sounds_dir)
    assert sound.id not in cache
    assert cache.get(sound.id) == packets
    assert sound.id in cache
    assert cache.get(sound.id) is cache.get(sound.id)
    cache.evict(sound.id)
    assert sound.id not in cache
    cache.evict(sound.id)

    source = PacketSource(cache.get(sound.id))
    assert source.is_opus()
    played = []
    while chunk := source.read():
        played.append(chunk)
    assert tuple(played) == packets
    assert source.read() == b""


def test_cache_missing_file_raises(sounds_dir: Path) -> None:
    with pytest.raises(FileNotFoundError):
        PacketCache(sounds_dir).get(1)


async def test_subprocess_timeout_kills(monkeypatch: pytest.MonkeyPatch) -> None:
    if shutil.which("sleep") is None:
        pytest.skip("no sleep binary")
    spawned: list[asyncio.subprocess.Process] = []
    real_exec = asyncio.create_subprocess_exec

    async def spy(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        proc = await real_exec(*args, **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(audio.asyncio, "create_subprocess_exec", spy)
    monkeypatch.setattr(audio, "SUBPROCESS_TIMEOUT_S", 0.2)
    with pytest.raises(TimeoutError):
        await audio._run("sleep", "30")

    (proc,) = spawned
    # Killed and reaped: a return code exists and the pid no longer does.
    assert proc.returncode is not None
    with pytest.raises(ProcessLookupError):
        os.kill(proc.pid, 0)


async def test_probe_timeout_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def slow(*args: str) -> tuple[int, bytes, bytes]:
        raise TimeoutError

    monkeypatch.setattr(audio, "_run", slow)
    with pytest.raises(UnreadableAudio):
        await audio.probe(tmp_path / "x")


@needs_ffmpeg
async def test_forged_header_rejected_with_true_length(
    clips: dict[str, Path], db: Database, sounds_dir: Path
) -> None:
    assert await probe(clips["liar30"]) == pytest.approx(2.0)
    with pytest.raises(TooLong) as exc:
        await _import(clips["liar30"], db, sounds_dir)
    assert exc.value.duration_s == pytest.approx(30.0, abs=0.1)
    assert str(exc.value) == "That clip is 30.0 seconds. Sounds can be at most 5 seconds."
    assert db.search("") == []
    assert list(sounds_dir.iterdir()) == []


@needs_ffmpeg
async def test_measure_is_capped(clips: dict[str, Path]) -> None:
    assert await measure(clips["liar70"]) == pytest.approx(60.0, abs=0.1)


@needs_ffmpeg
async def test_honest_header_rejects_before_decoding(
    clips: dict[str, Path],
    db: Database,
    sounds_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def must_not_decode(path: Path) -> float:
        raise AssertionError("measure() ran for a clip the header already rejects")

    monkeypatch.setattr(audio, "measure", must_not_decode)
    with pytest.raises(TooLong) as exc:
        await _import(clips["honest70"], db, sounds_dir)
    assert exc.value.duration_s == pytest.approx(70.0, abs=0.1)


@needs_ffmpeg
async def test_transcode_is_capped(clips: dict[str, Path], tmp_path: Path) -> None:
    out = tmp_path / "out.ogg"
    await transcode(clips["six"], out)
    assert len(load_packets(out)) <= 5.1 / 0.02 + 2


@needs_ffmpeg
async def test_silent_clip_rejected(
    clips: dict[str, Path], db: Database, sounds_dir: Path
) -> None:
    with pytest.raises(SilentClip) as exc:
        await _import(clips["silent"], db, sounds_dir)
    assert str(exc.value) == "That clip is silent, so there's nothing to play."
    assert db.search("") == []
    assert list(sounds_dir.iterdir()) == []


@needs_ffmpeg
async def test_transcode_failure_after_good_probe(
    clips: dict[str, Path],
    db: Database,
    sounds_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audio, "_FILTERS", "no_such_filter")
    with pytest.raises(TranscodeError, match="ffmpeg exited"):
        await _import(clips["two"], db, sounds_dir)
    assert db.search("") == []
    assert list(sounds_dir.iterdir()) == []


@needs_ffmpeg
async def test_stored_duration_is_decoded_length(
    clips: dict[str, Path], db: Database, sounds_dir: Path
) -> None:
    sound = await _import(clips["two"], db, sounds_dir)
    assert sound.duration_ms == round(await measure(clips["two"]) * 1000)


async def test_missing_ffmpeg_raises_file_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(audio, "FFPROBE", "panda-no-such-binary")
    with pytest.raises(FileNotFoundError):
        await probe(tmp_path / "x")


def test_sweep_imports(sounds_dir: Path) -> None:
    (sounds_dir / f"{IMPORT_DIR_PREFIX}abc").mkdir()
    (sounds_dir / f"{IMPORT_DIR_PREFIX}abc" / "upload").write_bytes(b"x")
    (sounds_dir / f"{IMPORT_DIR_PREFIX}def").mkdir()
    (sounds_dir / "1.ogg").write_bytes(b"keep")
    assert sweep_imports(sounds_dir) == 2
    assert [p.name for p in sounds_dir.iterdir()] == ["1.ogg"]
    assert sweep_imports(sounds_dir) == 0
