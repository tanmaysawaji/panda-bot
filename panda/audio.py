"""Audio: turning an upload into a stored clip, and playing stored clips.

Import runs once per /soundboard add: probe the upload with
ffprobe as a fast reject, measure its true length by decoding it, transcode it
with ffmpeg to Ogg Opus, and store it as `sounds/{id}.ogg`. Every subprocess
goes through `_run`: exec, never a shell, with a hard timeout.

Longer clips play quieter. The stored `{id}.ogg` (the master) is never rewritten;
each sound also gets one pre-rendered copy per kind of play (board click or
entrance), made from the master at a level that depends on its length.

Playback never spawns anything. A copy's Opus packets are read into
memory once and cached by sound id and kind; `PacketSource` hands them to discord.py
as-is (`is_opus()` is True), so a click costs no decoding and no subprocess.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import shutil
import tempfile
from collections.abc import Awaitable, Callable, Collection, Sequence
from pathlib import Path
from typing import Literal

import discord
from discord.oggparse import OggStream

from .db import Database, Sound

log = logging.getLogger(__name__)

MAX_DURATION_S = 5.05
SUBPROCESS_TIMEOUT_S = 30.0
MEASURE_CAP_S = 60
TRANSCODE_CAP_S = 5.1
IMPORT_DIR_PREFIX = ".import-"

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"

# -23 LUFS (the broadcast standard) sits near the level of people talking in a call;
# -16 was noticeably louder than voices.
LOUDNESS_LUFS = -23
_FILTERS = (
    "silenceremove=start_periods=1:start_threshold=-50dB,"
    f"loudnorm=I={LOUDNESS_LUFS}:TP=-1.5:LRA=11"
)


VOLUME_RULE = "v1"  # bump to regenerate every copy
LENGTH_SLOPE_DB = 15.0
WEIGHTS = {"board": 0.7, "entrance": 1.0}
Kind = Literal["board", "entrance"]
KINDS: tuple[Kind, ...] = ("board", "entrance")
FRAME_S = 0.02
# Below this a re-encode would only cost quality, so the master's bytes are copied.
MIN_CUT_DB = 0.5
BACKFILL_INTERVAL_S = 3600
_VARIANT_NAME = re.compile(r"(\d+)\.(board|entrance)\.([A-Za-z0-9_-]+)\.ogg")


def cut_db(length_s: float, kind: Kind) -> float:
    """How many dB quieter a clip of `length_s` seconds plays for `kind`.

    Zero up to one second, so short clips are never boosted.
    """
    return LENGTH_SLOPE_DB * WEIGHTS[kind] * math.log10(max(length_s, 1.0))


class AudioError(Exception):
    """An upload Panda can't use. `str(exc)` is the user-facing message."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class UnreadableAudio(AudioError):
    def __init__(self) -> None:
        super().__init__(
            "I couldn't read that as audio. Try an mp3, wav, ogg or m4a."
        )


class TooLong(AudioError):
    def __init__(self, duration_s: float) -> None:
        super().__init__(
            f"That clip is {duration_s:.1f} seconds. Sounds can be at most 5 seconds."
        )
        self.duration_s = duration_s


class SilentClip(AudioError):
    def __init__(self) -> None:
        super().__init__("That clip is silent, so there's nothing to play.")


class TranscodeError(RuntimeError):
    """ffmpeg failed on an upload it had already decoded.

    Not an `AudioError`: the upload was readable, so this is Panda's problem
    (missing libopus, a broken filter), and the user gets the generic reply.
    """


async def _run(*args: str) -> tuple[int, bytes, bytes]:
    """Run a command, returning (exit code, stdout, stderr).

    Raises `TimeoutError` after `SUBPROCESS_TIMEOUT_S`; the process is killed
    on timeout or cancellation so it can never outlive the caller. Raises
    `FileNotFoundError` if the executable isn't installed.
    """
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), SUBPROCESS_TIMEOUT_S
        )
    except BaseException:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise
    assert proc.returncode is not None
    return proc.returncode, stdout, stderr


def _stderr(raw: bytes) -> str:
    return raw.decode(errors="replace").strip()


async def probe(path: Path) -> float | None:
    """Return the duration the container header claims, in seconds, if any.

    Only a fast reject for honest long files: headers can lie, so the real
    length comes from `measure`. Raises `UnreadableAudio` if ffprobe fails,
    times out, or finds no audio stream.
    """
    try:
        code, stdout, stderr = await _run(
            FFPROBE,
            "-v", "error",
            "-show_entries", "format=duration:stream=codec_type",
            "-of", "json",
            str(path),
        )  # fmt: skip
    except TimeoutError:
        log.warning("ffprobe timed out on %s", path)
        raise UnreadableAudio() from None
    if code != 0:
        log.info("ffprobe rejected upload: %s", _stderr(stderr))
        raise UnreadableAudio()

    try:
        info = json.loads(stdout)
        streams = info.get("streams", [])
        has_audio = any(s.get("codec_type") == "audio" for s in streams)
    except (ValueError, TypeError, AttributeError):
        raise UnreadableAudio() from None
    if not has_audio:
        raise UnreadableAudio()
    try:
        duration = float(info["format"]["duration"])
    except (KeyError, TypeError, ValueError):
        return None
    return duration if duration > 0 else None


async def measure(path: Path) -> float:
    """Return the clip's true length in seconds, by decoding it.

    Decodes the first audio stream to a null sink, reading at most
    `MEASURE_CAP_S` of input, so a clip at the cap reports the capped length.
    Raises `UnreadableAudio` if decoding fails, times out, or yields nothing.
    """
    try:
        code, stdout, stderr = await _run(
            FFMPEG,
            "-nostdin",
            "-v", "error",
            "-nostats",
            "-t", str(MEASURE_CAP_S),
            "-i", str(path),
            "-vn",
            "-map", "0:a:0",
            "-f", "null",
            "-progress", "pipe:1",
            "-",
        )  # fmt: skip
    except TimeoutError:
        log.warning("ffmpeg timed out measuring %s", path)
        raise UnreadableAudio() from None
    if code != 0:
        log.info("ffmpeg could not decode upload: %s", _stderr(stderr))
        raise UnreadableAudio()

    # -progress prints key=value blocks; the final out_time_us is the end of
    # the decoded audio. Early blocks may say N/A.
    out_time_us: int | None = None
    for line in stdout.decode(errors="replace").splitlines():
        key, _, value = line.partition("=")
        if key == "out_time_us":
            try:
                out_time_us = int(value)
            except ValueError:
                continue
    if out_time_us is None or out_time_us <= 0:
        raise UnreadableAudio()
    return out_time_us / 1_000_000


def check_length(duration_s: float) -> None:
    """Raise `TooLong` if the clip is over the limit (5 s plus encoder slack)."""
    if duration_s > MAX_DURATION_S:
        raise TooLong(duration_s)


async def transcode(src: Path, dst: Path) -> None:
    """Transcode `src` to normalized 48 kHz stereo Ogg Opus at `dst`.

    Input is capped at `TRANSCODE_CAP_S` as a second guard on length. Raises
    `SilentClip` if nothing is left once leading silence is trimmed, and
    `TranscodeError` if ffmpeg fails or times out.
    """
    try:
        code, _, stderr = await _run(
            FFMPEG,
            "-nostdin",
            "-v", "error",
            "-y",
            "-t", str(TRANSCODE_CAP_S),
            "-i", str(src),
            "-vn",
            "-map", "0:a:0",
            "-af", _FILTERS,
            "-ar", "48000",
            "-ac", "2",
            "-c:a", "libopus",
            "-b:a", "128k",
            "-f", "ogg",
            str(dst),
        )  # fmt: skip
    except TimeoutError:
        raise TranscodeError(f"ffmpeg timed out transcoding {src}") from None
    if code != 0:
        raise TranscodeError(f"ffmpeg exited {code}: {_stderr(stderr)}")
    if not load_packets(dst):
        raise SilentClip()


def _fsync_file(path: Path) -> None:
    with path.open("rb") as f:
        os.fsync(f.fileno())


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def store(
    db: Database,
    transcoded: Path,
    sounds_dir: Path,
    *,
    name: str,
    emoji: str,
    duration_ms: int,
    added_by: int,
) -> Sound:
    """Insert the row, then move `transcoded` into place as `{id}.ogg`.

    The file is fsynced before the move and the directory after, so a power
    cut can't leave a committed row pointing at an empty or missing clip. If
    the move fails the row is deleted again. Raises `validate.NameTaken` on a
    name collision and `OSError` on a disk failure.
    """
    _fsync_file(transcoded)
    sound_id = db.add_sound(
        name=name, emoji=emoji, duration_ms=duration_ms, added_by=added_by
    )
    try:
        os.replace(transcoded, sound_path(sounds_dir, sound_id))
    except BaseException:
        db.delete_sound(sound_id)
        raise
    _fsync_dir(sounds_dir)
    sound = db.get_sound(sound_id)
    assert sound is not None
    return sound


async def import_sound(
    data: bytes,
    *,
    db: Database,
    sounds_dir: Path,
    name: str,
    emoji: str,
    added_by: int,
) -> Sound:
    """The whole /soundboard add pipeline for an already-downloaded upload.

    `name` and `emoji` must already have been through `validate`. Returns the
    stored (inactive) sound, whose `duration_ms` is the decoded length.

    Raises, with a user-facing `str()`:
      - `UnreadableAudio`: not audio, or ffprobe/ffmpeg could not decode it.
      - `TooLong`: over 5.05 s, by header or by decoding.
      - `SilentClip`: nothing audible after trimming leading silence.
      - `validate.NameTaken`: the name was taken since it was pre-checked.

    Raises, as server problems (log them; the user gets the generic reply):
      - `FileNotFoundError`: ffmpeg or ffprobe is not installed.
      - `TranscodeError`: ffmpeg failed after decoding had succeeded.
      - `OSError`: writing the temp files, fsync, or the final move failed.

    Failing to render the playback copies is logged, not raised.
    """
    # Inside sounds_dir so the final os.replace is a same-filesystem rename,
    # which is atomic: a half-written {id}.ogg can never be seen.
    with tempfile.TemporaryDirectory(dir=sounds_dir, prefix=IMPORT_DIR_PREFIX) as tmp:
        upload = Path(tmp) / "upload"
        upload.write_bytes(data)
        claimed_s = await probe(upload)
        if claimed_s is not None:
            check_length(claimed_s)
        duration_s = await measure(upload)
        check_length(duration_s)
        out = Path(tmp) / "out.ogg"
        await transcode(upload, out)
        sound = store(
            db,
            out,
            sounds_dir,
            name=name,
            emoji=emoji,
            duration_ms=round(duration_s * 1000),
            added_by=added_by,
        )
    # The sound is already stored and plays from the master if this fails; the
    # startup backfill retries it.
    try:
        await ensure_variants(sounds_dir, sound.id)
    except Exception:
        log.exception("could not render the playback copies for sound %d", sound.id)
    return sound


def sweep_imports(sounds_dir: Path) -> int:
    """Delete temp import directories left behind by a crash; return how many.

    Call once at startup, before any import can be running.
    """
    swept = 0
    for leftover in sounds_dir.glob(f"{IMPORT_DIR_PREFIX}*"):
        if leftover.is_dir() and not leftover.is_symlink():
            shutil.rmtree(leftover, ignore_errors=True)
            swept += 1
    if swept:
        log.info("removed %d leftover import dir(s) from %s", swept, sounds_dir)
    return swept


def sound_path(sounds_dir: Path, sound_id: int) -> Path:
    """Where a sound's clip lives on disk."""
    return sounds_dir / f"{sound_id}.ogg"


def variant_path(sounds_dir: Path, sound_id: int, kind: Kind) -> Path:
    """Where a sound's playback copy for `kind` lives on disk."""
    return sounds_dir / f"{sound_id}.{kind}.{VOLUME_RULE}.ogg"


def load_packets(path: Path) -> tuple[bytes, ...]:
    """Read the Opus audio packets from an Ogg Opus file.

    The OpusHead and OpusTags header packets are dropped: they are stream
    metadata, not audio, and must not be sent to Discord as voice frames.
    Raises `OSError` if the file can't be read, `discord.oggparse.OggError` if
    it isn't Ogg.
    """
    with path.open("rb") as f:
        return tuple(
            packet
            for packet in OggStream(f).iter_packets()
            if not packet.startswith((b"OpusHead", b"OpusTags"))
        )


async def render_variant(master: Path, dst: Path, gain_db: float) -> None:
    """Write a copy of `master` at `gain_db` (zero or negative) to `dst`.

    A change of under `MIN_CUT_DB` is a byte-for-byte copy of the master. The
    copy is built in a temp directory under `dst`'s directory and moved into
    place, so `dst` is never half-written. Raises `TranscodeError` if ffmpeg
    fails or produces no audio, and `OSError` on a disk failure.
    """
    sounds_dir = dst.parent
    with tempfile.TemporaryDirectory(dir=sounds_dir, prefix=IMPORT_DIR_PREFIX) as tmp:
        out = Path(tmp) / "out.ogg"
        if -gain_db < MIN_CUT_DB:
            shutil.copyfile(master, out)
        else:
            try:
                code, _, stderr = await _run(
                    FFMPEG,
                    "-nostdin",
                    "-v", "error",
                    "-y",
                    "-i", str(master),
                    "-af", f"volume={gain_db:.2f}dB",
                    "-ar", "48000",
                    "-ac", "2",
                    "-c:a", "libopus",
                    "-b:a", "128k",
                    "-f", "ogg",
                    str(out),
                )  # fmt: skip
            except TimeoutError:
                raise TranscodeError(f"ffmpeg timed out rendering {master}") from None
            if code != 0:
                raise TranscodeError(f"ffmpeg exited {code}: {_stderr(stderr)}")
        if not load_packets(out):
            raise TranscodeError(f"rendering {master} produced no audio")
        _fsync_file(out)
        os.replace(out, dst)
    # The sound may have been removed while ffmpeg ran; don't leave a copy with no master.
    if not master.exists():
        dst.unlink(missing_ok=True)
    _fsync_dir(sounds_dir)


async def ensure_variants(sounds_dir: Path, sound_id: int) -> bool:
    """Render whichever playback copies of a sound are missing for the current rule.

    Returns True if it rendered anything.

    Safe to run twice at once for the same sound: each render has its own temp
    file and the move into place is atomic. Raises `OSError` if the master is
    missing and `TranscodeError` if a render fails.
    """
    master = sound_path(sounds_dir, sound_id)
    length_s = len(load_packets(master)) * FRAME_S
    rendered = False
    for kind in KINDS:
        dst = variant_path(sounds_dir, sound_id, kind)
        if not dst.exists():
            await render_variant(master, dst, -cut_db(length_s, kind))
            rendered = True
    return rendered


def prune_variants(sounds_dir: Path, live_ids: Collection[int]) -> int:
    """Delete stale playback copies; return how many.

    Stale means made under an older rule, or belonging to an id that is not
    live and is no higher than the highest live id. Ids only grow, so a sound
    imported while this runs is never touched. Only files named exactly
    `{id}.{kind}.{rule}.ogg` are considered: masters and everything else stay.
    """
    newest = max(live_ids, default=None)
    pruned = 0
    for path in sounds_dir.iterdir():
        match = _VARIANT_NAME.fullmatch(path.name)
        if match is None or not path.is_file():
            continue
        sound_id = int(match.group(1))
        old_rule = match.group(3) != VOLUME_RULE
        dead = newest is not None and sound_id not in live_ids and sound_id <= newest
        if not (old_rule or dead):
            continue
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        pruned += 1
    return pruned


async def backfill_variants(
    db: Database, sounds_dir: Path, packets: PacketCache, *, always_log: bool = True
) -> None:
    """Give every sound its playback copies, then prune stale ones.

    One sound at a time, in id order. A sound's cached packets are dropped
    only if something was rendered for it, so a master fallback loaded earlier
    isn't kept. A failing sound is logged and skipped. The counts line is
    logged if `always_log` or if the pass rendered, failed or pruned anything.
    """
    sounds = sorted(db.list_active() + db.list_inactive(), key=lambda s: s.id)
    done = rendered = failed = 0
    for sound in sounds:
        try:
            made = await ensure_variants(sounds_dir, sound.id)
        except Exception:
            failed += 1
            log.exception("could not render the playback copies for sound %d", sound.id)
        else:
            done += 1
            if made:
                rendered += 1
                packets.evict(sound.id)
    live = {s.id for s in sounds}
    try:
        pruned = prune_variants(sounds_dir, live)
    except OSError:
        pruned = 0
        log.exception("could not prune old playback copies")
    if always_log or rendered or failed or pruned:
        log.info(
            "playback copies: %d sound(s) ready, %d failed, %d old file(s) pruned",
            done, failed, pruned,
        )  # fmt: skip


async def backfill_loop(
    db: Database,
    sounds_dir: Path,
    packets: PacketCache,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Run `backfill_variants` now and then every `BACKFILL_INTERVAL_S`, until cancelled.

    A pass that raises is logged and the loop carries on. Only the first pass
    always logs its counts.
    """
    first = True
    while True:
        try:
            await backfill_variants(db, sounds_dir, packets, always_log=first)
        except Exception:
            log.exception("playback copy backfill pass failed")
        first = False
        await sleep(BACKFILL_INTERVAL_S)


class PacketCache:
    """Opus packets for stored sounds, loaded on first use and kept in memory.

    A clip is a few tens of kilobytes and the board holds at most 25, so the
    whole working set is a few megabytes. Call `evict` when a sound is
    removed, so its packets don't stay in memory for the life of the process.
    """

    def __init__(self, sounds_dir: Path) -> None:
        self._sounds_dir = sounds_dir
        self._packets: dict[tuple[int, Kind], tuple[bytes, ...]] = {}

    def get(self, sound_id: int, kind: Kind) -> tuple[bytes, ...]:
        """The packets of the sound's playback copy for `kind`.

        Falls back to the master if the copy doesn't exist yet, without caching
        it, so the copy is used as soon as it appears. Raises like
        `load_packets` if nothing can be loaded.
        """
        packets = self._packets.get((sound_id, kind))
        if packets is not None:
            return packets
        try:
            packets = load_packets(variant_path(self._sounds_dir, sound_id, kind))
        except FileNotFoundError:
            log.warning("no %s copy of sound %d yet; playing the master", kind, sound_id)
            return load_packets(sound_path(self._sounds_dir, sound_id))
        self._packets[(sound_id, kind)] = packets
        return packets

    def evict(self, sound_id: int) -> None:
        for kind in KINDS:
            self._packets.pop((sound_id, kind), None)

    def clear(self) -> None:
        self._packets.clear()

    def __contains__(self, key: object) -> bool:
        return key in self._packets


class PacketSource(discord.AudioSource):
    """Plays pre-encoded Opus packets, one 20 ms frame per `read`.

    A new source per play: it holds its own read position, while the packets
    themselves are shared with the cache and never mutated.
    """

    def __init__(self, packets: Sequence[bytes]) -> None:
        self._packets = packets
        self._index = 0

    def read(self) -> bytes:
        if self._index >= len(self._packets):
            return b""
        packet = self._packets[self._index]
        self._index += 1
        return packet

    def is_opus(self) -> bool:
        return True
