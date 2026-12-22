# audio_builder.py
# Writes the audio-description tracks to disk and packages them in one ZIP.
#
# Each track (main, overlap 1, overlap 2, ...) is a WAV file that starts at 00:00 and is
# the same length as every other track, so they line up when placed in an editor.
#
# Only tracks that hold at least one line are written. A script with no overlaps gives a
# ZIP with just the main track; overlap tracks appear only when lines were placed on them.
#
# Memory: no track is ever built in memory. Lines on one track never overlap (see
# audio_overlap.py), so a track is just silence, line, silence, line, ... written from
# start to end in small blocks. Memory use stays the same whatever the episode length.

import shutil
import wave
import zipfile
from pathlib import Path

from audio_overlap import MAIN_TRACK, wav_format

SAMPLE_RATE = 24000
SAMPLE_WIDTH = 2        # 16-bit
CHANNELS = 1            # mono
BLOCK_BYTES = 64 * 1024 # audio is copied and silence written in blocks of this size
_SILENCE = bytes(BLOCK_BYTES)


def track_filename(track, prefix=""):
    """main.wav, overlap_1.wav, ... with an optional name prefix (e.g. the episode name)."""
    name = "main" if track == MAIN_TRACK else f"overlap_{track}"
    return f"{prefix}_{name}.wav" if prefix else f"{name}.wav"


def ms_to_frames(ms):
    return round(ms * SAMPLE_RATE / 1000)


def clip_frames(clip):
    """Number of audio frames in a clip (bytes or path), from its header; checks its format."""
    frames, rate, block_align, _ = wav_format(clip)
    if rate != SAMPLE_RATE or block_align != SAMPLE_WIDTH * CHANNELS:
        raise ValueError(
            f"Clip is {rate} Hz with {block_align} bytes per frame; "
            f"expected {SAMPLE_RATE} Hz mono 16-bit"
        )
    return frames


def _write_silence(out, frames):
    remaining = frames * SAMPLE_WIDTH * CHANNELS
    while remaining > 0:
        size = min(remaining, BLOCK_BYTES)
        out.writeframesraw(_SILENCE[:size])
        remaining -= size


def _copy_clip(out, clip):
    """Copy a clip's audio into the open track, one block at a time; returns its frames."""
    frames, _, block_align, offset = wav_format(clip)
    remaining = frames * block_align
    if isinstance(clip, (bytes, bytearray, memoryview)):
        data = memoryview(clip)
        position = offset
        while remaining > 0:
            size = min(remaining, BLOCK_BYTES)
            out.writeframesraw(data[position:position + size])
            position += size
            remaining -= size
    else:
        with open(clip, "rb") as source:
            source.seek(offset)
            while remaining > 0:
                block = source.read(min(remaining, BLOCK_BYTES))
                if not block:
                    break
                out.writeframesraw(block)
                remaining -= len(block)
    return frames


def write_track(path, placements, total_frames):
    """Write one track: each line at its start time, silence everywhere else.

    ``placements`` are this track's lines (they never overlap each other). The track is
    exactly ``total_frames`` long.
    """
    with wave.open(str(path), "wb") as out:
        out.setnchannels(CHANNELS)
        out.setsampwidth(SAMPLE_WIDTH)
        out.setframerate(SAMPLE_RATE)
        cursor = 0
        for placement in sorted(placements, key=lambda p: p.start_ms):
            # Rounding milliseconds to frames can put a line a frame before the end of
            # the previous one; it then starts right after it (well under 1 ms later).
            start = max(ms_to_frames(placement.start_ms), cursor)
            _write_silence(out, start - cursor)
            cursor = start + _copy_clip(out, placement.clip)
        _write_silence(out, total_frames - cursor)


def tracks_to_write(placements):
    """The track numbers to write: exactly the tracks that hold at least one line, in order.

    Raises ValueError if there are no lines, or if the used tracks are not 0, 1, 2, ... with
    no gap. fix_overlaps always fills tracks in that order, so a gap means a bug upstream;
    failing here stops a silent or misnumbered track from reaching the client.
    """
    if not placements:
        raise ValueError("No lines to write: the script has no narration rows")
    used = sorted({p.track for p in placements})
    if used != list(range(len(used))):
        raise ValueError(f"Tracks must be numbered 0, 1, 2, ... with no gaps; got {used}")
    return used


def write_track_files(placements, duration_ms, job_dir, progress_callback=print,
                      name_prefix="", zip_name="audio_description.zip"):
    """Write each track that holds a line, package them in a ZIP, delete the loose files;
    return the ZIP path.

    No overlaps -> only the main track. Overlap tracks 1, 2, ... are written only when lines
    were placed on them; a silent track is never written. All tracks have the same length:
    ``duration_ms``, or longer if a line ends after it, so no speech is cut off.
    """
    job_dir = Path(job_dir)
    tracks = tracks_to_write(placements)
    tracks_dir = job_dir / "tracks"
    tracks_dir.mkdir(parents=True, exist_ok=True)

    track_count = len(tracks)
    end_frames = [ms_to_frames(p.start_ms) + clip_frames(p.clip) for p in placements]
    total_frames = max([ms_to_frames(duration_ms)] + end_frames)
    minutes = total_frames / SAMPLE_RATE / 60
    noun = "track" if track_count == 1 else "tracks"
    each = "" if track_count == 1 else " each"
    progress_callback(f"Writing {track_count} {noun}, {minutes:.1f} minutes{each}...")

    zip_path = job_dir / zip_name
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for track in tracks:
            lines = [p for p in placements if p.track == track]
            name = track_filename(track, name_prefix)
            path = tracks_dir / name
            write_track(path, lines, total_frames)
            progress_callback(f"Wrote {name} ({len(lines)} lines).")
            archive.write(path, arcname=name)   # read from disk in chunks, compressed
            path.unlink()                       # keep at most one loose track on disk

    shutil.rmtree(tracks_dir, ignore_errors=True)
    shutil.rmtree(job_dir / "clips", ignore_errors=True)
    progress_callback(f"Packaged {track_count} {noun} in {zip_name}.")
    return zip_path
