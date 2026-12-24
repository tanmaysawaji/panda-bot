"""audio.py: probe, length check, transcode, store, packet loading and playback.

Clips are generated with ffmpeg's lavfi sources, so these tests need ffmpeg and
ffprobe on PATH; without them the ffmpeg-dependent tests skip.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import struct
import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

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
    BACKFILL_INTERVAL_S,
    LENGTH_SLOPE_DB,
    VOLUME_RULE,
    WEIGHTS,
    backfill_loop,
    backfill_variants,
    check_length,
    cut_db,
    ensure_variants,
    import_sound,
    load_packets,
    measure,
    probe,
    prune_variants,
    render_variant,
    sound_path,
    sweep_imports,
    transcode,
    variant_path,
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
    assert sorted(p.name for p in sounds_dir.glob("*.ogg")) == [
        "1.board.v1.ogg",
        "1.entrance.v1.ogg",
        "1.ogg",
    ]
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
    assert (sound.id, "board") not in cache
    assert cache.get(sound.id, "board") != ()
    assert (sound.id, "board") in cache
    assert cache.get(sound.id, "board") is cache.get(sound.id, "board")
    cache.evict(sound.id)
    assert (sound.id, "board") not in cache
    cache.evict(sound.id)

    source = PacketSource(packets)
    assert source.is_opus()
    played = []
    while chunk := source.read():
        played.append(chunk)
    assert tuple(played) == packets
    assert source.read() == b""


def test_cache_missing_file_raises(sounds_dir: Path) -> None:
    with pytest.raises(FileNotFoundError):
        PacketCache(sounds_dir).get(1, "board")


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


# --- volume by length -------------------------------------------------------


@pytest.mark.parametrize(
    ("length_s", "kind", "expected"),
    [
        (1.0, "board", 0.0),
        (1.0, "entrance", 0.0),
        (0.5, "board", 0.0),
        (0.5, "entrance", 0.0),
        (0.0, "entrance", 0.0),
        (2.0, "board", 3.16),
        (2.0, "entrance", 4.52),
        (5.0, "board", 7.34),
        (5.0, "entrance", 10.48),
    ],
)
def test_cut_db_reference_values(length_s: float, kind: str, expected: float) -> None:
    assert cut_db(length_s, kind) == pytest.approx(expected, abs=0.005)  # type: ignore[arg-type]


def test_variant_path_names_the_rule(sounds_dir: Path) -> None:
    assert variant_path(sounds_dir, 7, "board") == sounds_dir / "7.board.v1.ogg"
    assert variant_path(sounds_dir, 7, "entrance") == sounds_dir / "7.entrance.v1.ogg"
    assert sound_path(sounds_dir, 7) == sounds_dir / "7.ogg"


def _tone(d: Path, name: str, seconds: float) -> Path:
    """A master the way import stores it: Ogg Opus, 48 kHz stereo."""
    path = d / name
    _ffmpeg(
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", str(seconds),
        "-ac", "2", "-c:a", "libopus", "-b:a", "128k", "-f", "ogg", str(path),
    )  # fmt: skip
    return path


def _mean_volume_db(path: Path) -> float:
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True, text=True, check=True, timeout=60,
    )  # fmt: skip
    match = re.search(r"mean_volume: (-?[\d.]+) dB", result.stderr)
    assert match
    return float(match.group(1))


def _played_length_s(path: Path) -> float:
    return len(load_packets(path)) * 0.02


@pytest.fixture
def masters(sounds_dir: Path) -> dict[str, Path]:
    """Masters stored as ids 1 (5 s), 2 (2 s) and 3 (0.8 s)."""
    made = {}
    for sound_id, seconds in ((1, 5), (2, 2), (3, 0.8)):
        made[str(sound_id)] = _tone(sounds_dir, f"{sound_id}.ogg", seconds)
    return made


@needs_ffmpeg
@pytest.mark.parametrize("sound_id", [1, 2])
async def test_copies_are_quieter_by_the_rule(
    masters: dict[str, Path], sounds_dir: Path, sound_id: int
) -> None:
    master = masters[str(sound_id)]
    length_s = _played_length_s(master)
    await ensure_variants(sounds_dir, sound_id)
    for kind in ("board", "entrance"):
        copy = variant_path(sounds_dir, sound_id, kind)  # type: ignore[arg-type]
        drop = _mean_volume_db(master) - _mean_volume_db(copy)
        assert drop == pytest.approx(cut_db(length_s, kind), abs=0.7)  # type: ignore[arg-type]
        assert _played_length_s(copy) == pytest.approx(length_s, abs=0.1)
    assert _played_length_s(variant_path(sounds_dir, sound_id, "board")) > 0


@needs_ffmpeg
async def test_short_clip_copies_are_byte_identical_to_the_master(
    masters: dict[str, Path], sounds_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_ffmpeg(*args: str):
        raise AssertionError("a copy under 0.5 dB must not run ffmpeg")

    monkeypatch.setattr(audio, "_run", no_ffmpeg)
    await ensure_variants(sounds_dir, 3)
    for kind in ("board", "entrance"):
        assert variant_path(sounds_dir, 3, kind).read_bytes() == masters["3"].read_bytes()  # type: ignore[arg-type]


@needs_ffmpeg
async def test_a_tiny_cut_is_copied_not_re_encoded(
    masters: dict[str, Path], sounds_dir: Path
) -> None:
    dst = sounds_dir / "copy.ogg"
    await render_variant(masters["2"], dst, -0.4)
    assert dst.read_bytes() == masters["2"].read_bytes()
    await render_variant(masters["2"], dst, -0.6)
    assert dst.read_bytes() != masters["2"].read_bytes()


@needs_ffmpeg
async def test_the_master_is_never_rewritten(
    masters: dict[str, Path], sounds_dir: Path
) -> None:
    before = {i: (m.read_bytes(), m.stat().st_ino, m.stat().st_mtime_ns) for i, m in masters.items()}
    for sound_id in (1, 2, 3):
        await ensure_variants(sounds_dir, sound_id)
    await backfill_variants(_FakeDb(sounds_dir, [1, 2, 3]), sounds_dir, PacketCache(sounds_dir))  # type: ignore[arg-type]
    after = {i: (m.read_bytes(), m.stat().st_ino, m.stat().st_mtime_ns) for i, m in masters.items()}
    assert after == before


@needs_ffmpeg
async def test_ensure_variants_renders_only_what_is_missing(
    masters: dict[str, Path], sounds_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await ensure_variants(sounds_dir, 2)
    calls: list[tuple[str, ...]] = []
    real_run = audio._run

    async def counting(*args: str):
        calls.append(args)
        return await real_run(*args)

    monkeypatch.setattr(audio, "_run", counting)
    await ensure_variants(sounds_dir, 2)
    assert calls == []
    variant_path(sounds_dir, 2, "entrance").unlink()
    board_before = variant_path(sounds_dir, 2, "board").stat().st_mtime_ns
    await ensure_variants(sounds_dir, 2)
    assert len(calls) == 1
    assert variant_path(sounds_dir, 2, "entrance").exists()
    assert variant_path(sounds_dir, 2, "board").stat().st_mtime_ns == board_before
    assert _no_leftovers(sounds_dir) == []


@needs_ffmpeg
async def test_ensure_variants_twice_at_once(masters: dict[str, Path], sounds_dir: Path) -> None:
    await asyncio.gather(ensure_variants(sounds_dir, 2), ensure_variants(sounds_dir, 2))
    assert load_packets(variant_path(sounds_dir, 2, "board"))
    assert _no_leftovers(sounds_dir) == []


async def test_ensure_variants_without_a_master_raises(sounds_dir: Path) -> None:
    with pytest.raises(OSError):
        await ensure_variants(sounds_dir, 9)


@needs_ffmpeg
async def test_render_failure_leaves_no_copy_or_temp(
    masters: dict[str, Path], sounds_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing(*args: str):
        return 1, b"", b"boom"

    monkeypatch.setattr(audio, "_run", failing)
    with pytest.raises(TranscodeError):
        await ensure_variants(sounds_dir, 2)
    assert not variant_path(sounds_dir, 2, "board").exists()
    assert _no_leftovers(sounds_dir) == []


@needs_ffmpeg
async def test_an_output_with_no_audio_is_an_error(
    masters: dict[str, Path], sounds_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def writes_nothing(*args: str):
        Path(args[-1]).write_bytes(b"")
        return 0, b"", b""

    monkeypatch.setattr(audio, "_run", writes_nothing)
    with pytest.raises(TranscodeError):
        await render_variant(masters["1"], sounds_dir / "x.ogg", -5.0)
    assert not (sounds_dir / "x.ogg").exists()


def _touch(sounds_dir: Path, *names: str) -> None:
    for name in names:
        (sounds_dir / name).write_bytes(b"x")


def _names(sounds_dir: Path) -> list[str]:
    return sorted(p.name for p in sounds_dir.iterdir())


def test_prune_deletes_old_rule_and_dead_copies_only(sounds_dir: Path) -> None:
    _touch(
        sounds_dir,
        "1.ogg", "1.board.v1.ogg", "1.entrance.v1.ogg",      # live, current
        "1.board.v0.ogg", "1.entrance.v0.ogg",               # old rule
        "2.ogg", "2.board.v1.ogg", "2.entrance.v1.ogg",      # removed (below the max)
        "3.ogg", "3.board.v1.ogg",                           # live
        "4.board.v1.ogg", "4.entrance.v1.ogg",               # imported meanwhile
        "notes.txt", "1.board.v0.ogg.bak", "x1.entrance.v0.ogg", "2.board.v1.ogg.bak", "1.loud.v1.ogg", "1.board..ogg",
    )  # fmt: skip
    (sounds_dir / f"{IMPORT_DIR_PREFIX}abc").mkdir()
    (sounds_dir / f"{IMPORT_DIR_PREFIX}abc" / "2.board.v0.ogg").write_bytes(b"x")
    assert prune_variants(sounds_dir, {1, 3}) == 4
    assert _names(sounds_dir) == sorted(
        [
            "1.ogg", "1.board.v1.ogg", "1.entrance.v1.ogg",
            "2.ogg", "3.ogg", "3.board.v1.ogg",
            "4.board.v1.ogg", "4.entrance.v1.ogg",
            "notes.txt", "1.board.v0.ogg.bak", "x1.entrance.v0.ogg", "2.board.v1.ogg.bak", "1.loud.v1.ogg", "1.board..ogg",
            f"{IMPORT_DIR_PREFIX}abc",
        ]
    )  # fmt: skip
    assert (sounds_dir / f"{IMPORT_DIR_PREFIX}abc" / "2.board.v0.ogg").exists()


def test_prune_with_no_live_sounds_only_removes_old_rule_copies(sounds_dir: Path) -> None:
    _touch(sounds_dir, "5.board.v1.ogg", "5.entrance.v0.ogg", "5.ogg")
    assert prune_variants(sounds_dir, set()) == 1
    assert _names(sounds_dir) == ["5.board.v1.ogg", "5.ogg"]


def test_prune_never_touches_a_master(sounds_dir: Path) -> None:
    _touch(sounds_dir, "1.ogg", "2.ogg", "10.ogg")
    assert prune_variants(sounds_dir, {10}) == 0
    assert _names(sounds_dir) == ["1.ogg", "10.ogg", "2.ogg"]


def test_cache_keys_by_kind_and_evict_drops_both(sounds_dir: Path) -> None:
    (sounds_dir / "1.ogg").write_bytes(b"")
    cache = PacketCache(sounds_dir)
    loads: list[Path] = []

    def fake_load(path: Path) -> tuple[bytes, ...]:
        loads.append(path)
        return (path.name.encode(),)

    audio_load = audio.load_packets
    audio.load_packets = fake_load  # type: ignore[assignment]
    try:
        assert cache.get(1, "board") == (b"1.board.v1.ogg",)
        assert cache.get(1, "entrance") == (b"1.entrance.v1.ogg",)
        assert cache.get(1, "board") is cache.get(1, "board")
        assert len(loads) == 2
        assert (1, "board") in cache and (1, "entrance") in cache
        cache.evict(1)
        assert (1, "board") not in cache and (1, "entrance") not in cache
    finally:
        audio.load_packets = audio_load  # type: ignore[assignment]


@needs_ffmpeg
def test_cache_falls_back_to_the_master_without_caching_it(
    masters: dict[str, Path], sounds_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cache = PacketCache(sounds_dir)
    master_packets = load_packets(masters["2"])
    with caplog.at_level(logging.WARNING, logger="panda.audio"):
        assert cache.get(2, "board") == master_packets
    assert "master" in caplog.text
    assert (2, "board") not in cache

    asyncio.run(ensure_variants(sounds_dir, 2))
    copy = cache.get(2, "board")
    assert copy == load_packets(variant_path(sounds_dir, 2, "board"))
    assert copy != master_packets
    assert (2, "board") in cache


@needs_ffmpeg
async def test_import_creates_both_copies(
    clips: dict[str, Path], db: Database, sounds_dir: Path
) -> None:
    sound = await _import(clips["five"], db, sounds_dir)
    for kind in ("board", "entrance"):
        assert load_packets(variant_path(sounds_dir, sound.id, kind))  # type: ignore[arg-type]
    assert _no_leftovers(sounds_dir) == []


@needs_ffmpeg
async def test_import_survives_a_failed_render(
    clips: dict[str, Path],
    db: Database,
    sounds_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def failing(*args: str) -> None:
        raise TranscodeError("boom")

    monkeypatch.setattr(audio, "ensure_variants", failing)
    with caplog.at_level(logging.ERROR, logger="panda.audio"):
        sound = await _import(clips["five"], db, sounds_dir)
    assert db.get_sound(sound.id) is not None
    assert load_packets(sound_path(sounds_dir, sound.id))
    assert not variant_path(sounds_dir, sound.id, "board").exists()
    assert "could not render" in caplog.text


class _FakeDb:
    """Just the two listings the backfill uses."""

    def __init__(self, sounds_dir: Path, ids: list[int]) -> None:
        self._ids = ids

    def list_active(self) -> list:
        return [SimpleNamespace(id=i) for i in self._ids[::2]]

    def list_inactive(self) -> list:
        return [SimpleNamespace(id=i) for i in self._ids[1::2]]


class _SpyCache(PacketCache):
    def __init__(self, sounds_dir: Path) -> None:
        super().__init__(sounds_dir)
        self.evicted: list[int] = []

    def evict(self, sound_id: int) -> None:
        self.evicted.append(sound_id)
        super().evict(sound_id)


@needs_ffmpeg
async def test_backfill_renders_survives_a_bad_sound_prunes_and_evicts(
    masters: dict[str, Path],
    sounds_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Id 4 has no master, so its render fails; id 2 was removed.
    (sounds_dir / "1.board.v0.ogg").write_bytes(b"old")
    (sounds_dir / "2.board.v1.ogg").write_bytes(b"gone")
    (sounds_dir / "2.entrance.v1.ogg").write_bytes(b"gone")
    db = _FakeDb(sounds_dir, [4, 1, 3])  # listed out of order on purpose
    cache = _SpyCache(sounds_dir)
    with caplog.at_level(logging.INFO, logger="panda.audio"):
        await backfill_variants(db, sounds_dir, cache)  # type: ignore[arg-type]
    assert cache.evicted == [1, 3]
    for sound_id in (1, 3):
        for kind in ("board", "entrance"):
            assert variant_path(sounds_dir, sound_id, kind).exists()  # type: ignore[arg-type]
    assert not (sounds_dir / "1.board.v0.ogg").exists()
    assert not (sounds_dir / "2.board.v1.ogg").exists()
    assert (sounds_dir / "2.ogg").exists()
    assert "could not render the playback copies for sound 4" in caplog.text
    assert "2 sound(s) ready, 1 failed, 3 old file(s) pruned" in caplog.text


def test_the_volume_rule_is_pinned() -> None:
    assert (VOLUME_RULE, LENGTH_SLOPE_DB, WEIGHTS) == (
        "v1", 15.0, {"board": 0.7, "entrance": 1.0},
    ), "the volume numbers changed: bump VOLUME_RULE so every copy is re-rendered"


@needs_ffmpeg
@pytest.mark.parametrize("fail", ["replace", "write"])
async def test_rendering_is_atomic(
    masters: dict[str, Path],
    sounds_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    fail: str,
) -> None:
    dst = sounds_dir / "copy.ogg"
    if fail == "replace":

        def boom(*_: object) -> None:
            raise OSError("disk")

        monkeypatch.setattr(audio.os, "replace", boom)
    else:
        real_run = audio._run

        async def die_mid_write(*args: str):
            result = await real_run(*args)
            # ffmpeg's output exists in full; whatever follows must not reach dst.
            raise OSError("disk")

        monkeypatch.setattr(audio, "_run", die_mid_write)
    with pytest.raises(OSError):
        await render_variant(masters["1"], dst, -3.0)
    assert not dst.exists()
    assert _no_leftovers(sounds_dir) == []
    assert not [p for p in sounds_dir.iterdir() if p.name.startswith(IMPORT_DIR_PREFIX)]


@needs_ffmpeg
async def test_a_render_never_targets_the_destination_directly(
    masters: dict[str, Path], sounds_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dst = sounds_dir / "copy.ogg"
    real_run = audio._run

    async def watching(*args: str):
        assert str(dst) not in args, "ffmpeg must write to a temp file"
        return await real_run(*args)

    monkeypatch.setattr(audio, "_run", watching)
    await render_variant(masters["1"], dst, -3.0)
    assert dst.exists()


def test_the_cache_falls_back_to_the_master_only_when_the_copy_is_missing(
    masters: dict[str, Path], sounds_dir: Path
) -> None:
    cache = PacketCache(sounds_dir)
    assert cache.get(2, "board") == load_packets(masters["2"])
    assert (2, "board") not in cache
    # A copy that exists but isn't Ogg is a real fault, not a missing copy.
    variant_path(sounds_dir, 2, "board").write_bytes(b"not an ogg file at all")
    with pytest.raises(Exception) as info:
        cache.get(2, "board")
    assert not isinstance(info.value, FileNotFoundError)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read any file")
def test_the_cache_does_not_hide_an_unreadable_copy(
    masters: dict[str, Path], sounds_dir: Path
) -> None:
    copy = variant_path(sounds_dir, 2, "board")
    copy.write_bytes(masters["2"].read_bytes())
    copy.chmod(0)
    with pytest.raises(PermissionError):
        PacketCache(sounds_dir).get(2, "board")


def _real_db(db: Database, ids_active: int, ids_inactive: int) -> list[int]:
    made = []
    for n in range(ids_active + ids_inactive):
        made.append(db.add_sound(name=f"s{n}", emoji="🐸", duration_ms=1000, added_by=1))
    for sound_id in made[:ids_active]:
        db.activate(sound_id, "memes")
    return made


@needs_ffmpeg
async def test_backfill_against_a_real_database(
    db: Database, sounds_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ids = _real_db(db, 2, 2)
    assert len(db.list_active()) == 2 and len(db.list_inactive()) == 2
    for sound_id, seconds in zip(ids, (2, 3, 1, 4)):
        _tone(sounds_dir, f"{sound_id}.ogg", seconds)
    with caplog.at_level(logging.INFO, logger="panda.audio"):
        await backfill_variants(db, sounds_dir, PacketCache(sounds_dir))
    for sound_id in ids:
        for kind in ("board", "entrance"):
            assert load_packets(variant_path(sounds_dir, sound_id, kind))  # type: ignore[arg-type]
    assert "4 sound(s) ready, 0 failed, 0 old file(s) pruned" in caplog.text


@needs_ffmpeg
async def test_a_sound_removed_while_rendering_leaves_no_copy(
    masters: dict[str, Path], sounds_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_run = audio._run

    async def remove_during_render(*args: str):
        result = await real_run(*args)
        masters["1"].unlink(missing_ok=True)
        return result

    monkeypatch.setattr(audio, "_run", remove_during_render)
    # The first render finishes after the removal; the second finds no master and fails.
    with pytest.raises(TranscodeError):
        await ensure_variants(sounds_dir, 1)
    assert not variant_path(sounds_dir, 1, "board").exists()
    assert not variant_path(sounds_dir, 1, "entrance").exists()
    assert not masters["1"].exists()
    assert prune_variants(sounds_dir, [1]) == 0  # nothing left to keep or prune


@needs_ffmpeg
async def test_render_unlinks_only_the_copy(
    masters: dict[str, Path], sounds_dir: Path
) -> None:
    other = sounds_dir / "2.ogg"
    before = other.read_bytes()
    await render_variant(masters["1"], sounds_dir / "x.ogg", -3.0)
    assert other.read_bytes() == before
    assert masters["1"].exists()


def test_ensure_variants_reports_whether_it_rendered(
    masters: dict[str, Path], sounds_dir: Path
) -> None:
    async def go() -> list[bool]:
        return [await ensure_variants(sounds_dir, 3), await ensure_variants(sounds_dir, 3)]

    assert asyncio.run(go()) == [True, False]


@needs_ffmpeg
async def test_backfill_loop_repeats_hourly_and_stays_quiet_when_idle(
    masters: dict[str, Path], sounds_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cache = _SpyCache(sounds_dir)
    db = _FakeDb(sounds_dir, [1, 2, 3])
    sleeps: list[float] = []
    stop = asyncio.CancelledError

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 1:
            cache.evicted.clear()
            caplog.clear()
        if len(sleeps) == 3:
            raise stop

    with caplog.at_level(logging.INFO, logger="panda.audio"):
        with pytest.raises(stop):
            await backfill_loop(db, sounds_dir, cache, sleep)  # type: ignore[arg-type]
    assert sleeps == [BACKFILL_INTERVAL_S] * 3
    assert BACKFILL_INTERVAL_S == 3600
    # Passes two and three had nothing to do: nothing evicted, nothing logged.
    assert cache.evicted == []
    assert caplog.text == ""


@needs_ffmpeg
async def test_a_later_pass_logs_and_evicts_when_it_renders(
    masters: dict[str, Path], sounds_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cache = _SpyCache(sounds_dir)
    db = _FakeDb(sounds_dir, [1, 2, 3])
    calls = 0

    async def sleep(seconds: float) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            cache.evicted.clear()
            caplog.clear()
            variant_path(sounds_dir, 2, "board").unlink()
        else:
            raise asyncio.CancelledError

    with caplog.at_level(logging.INFO, logger="panda.audio"):
        with pytest.raises(asyncio.CancelledError):
            await backfill_loop(db, sounds_dir, cache, sleep)  # type: ignore[arg-type]
    assert cache.evicted == [2]
    assert "3 sound(s) ready" in caplog.text


async def test_the_loop_survives_a_failing_pass(
    sounds_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    passes = 0

    async def flaky(*args: object, **kwargs: object) -> None:
        nonlocal passes
        passes += 1
        if passes == 1:
            raise RuntimeError("boom")

    async def sleep(seconds: float) -> None:
        if passes >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(audio, "backfill_variants", flaky)
    with caplog.at_level(logging.ERROR, logger="panda.audio"):
        with pytest.raises(asyncio.CancelledError):
            await backfill_loop(None, sounds_dir, None, sleep)  # type: ignore[arg-type]
    assert passes == 2
    assert "backfill pass failed" in caplog.text
