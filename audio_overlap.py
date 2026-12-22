"""Fix narration overlaps without moving any line away from its TCR IN.

Lines are handled in start-time order. For each line:

1. Overlap: the line would still be playing when the next line's TCR IN arrives.
   No overlap -> main track, unchanged.
2. The speed that fixes it = the line's length / the time until the next TCR IN.
3. Below MAX_FIX_SPEED (1.3x): the line is sped up with FFmpeg (pitch preserved) and
   stays on the main track.
4. Otherwise the line is kept unchanged and placed on an overlap track, at its TCR IN:
   overlap track 1 if it is free at that moment, else overlap track 2, else a new
   overlap track (only when three or more lines collide at once).

Every line starts at its TCR IN. No line is ever pushed later. Lines on different tracks
may play at the same time; that is left to manual QC editing.

Overlap tracks are created only when a line is placed on one, and always in order (1, then
2, ...), so the tracks used are 0..N with no gaps. audio_builder.write_track_files writes
exactly those: a script with no overlaps gives the main track alone.

Memory: only the WAV header of each clip is read to get its length (no audio is decoded),
and a clip may be WAV bytes or a path to a WAV file on disk. A sped-up clip given as a
path is written to disk next to it, so audio does not have to be held in memory.
"""

import math
import os
import struct
import subprocess
from pathlib import Path
from typing import NamedTuple

from audio_speed import apply_tempo

MAX_FIX_SPEED = 1.3   # a line is only sped up when the fix needs less than this
MAIN_TRACK = 0        # track 0 = main; 1, 2, ... = overlap tracks
_UNKNOWN_SIZE = 0xFFFFFFFF   # FFmpeg leaves this in the header when writing WAV to a pipe


class Placement(NamedTuple):
    """Where one line goes: its clip (bytes or path), start in ms, track and fix speed."""
    row: dict
    clip: object
    start_ms: int
    track: int
    speed: float


def track_name(track):
    return "main track" if track == MAIN_TRACK else f"overlap track {track}"


# ---------------------------------------------------------------- WAV header reading

def wav_format(clip):
    """Return (frames, frame_rate, bytes_per_frame, data_offset) from the WAV header only.

    ``clip`` is WAV bytes or a path. No audio is decoded. Handles headers whose size fields
    are 0xFFFFFFFF (FFmpeg writing to a pipe): the data then runs to the end of the file.
    """
    if isinstance(clip, (bytes, bytearray, memoryview)):
        data = memoryview(clip)
        total = len(data)

        def read(offset, size):
            return bytes(data[offset:offset + size])
    else:
        total = os.path.getsize(clip)
        handle = open(clip, "rb")

        def read(offset, size):
            handle.seek(offset)
            return handle.read(size)

    try:
        if read(0, 4) != b"RIFF" or read(8, 4) != b"WAVE":
            raise ValueError("Not a WAV file")
        offset, rate, block_align = 12, None, None
        while offset + 8 <= total:
            chunk_id = read(offset, 4)
            size = struct.unpack("<I", read(offset + 4, 4))[0]
            body = offset + 8
            if chunk_id == b"fmt ":
                _, _channels, rate, _, block_align = struct.unpack("<HHIIH", read(body, 14))
            elif chunk_id == b"data":
                if rate is None or not block_align:
                    raise ValueError("WAV data chunk comes before its format chunk")
                available = total - body
                data_bytes = available if size == _UNKNOWN_SIZE or size > available else size
                return data_bytes // block_align, rate, block_align, body
            if size == _UNKNOWN_SIZE:
                break
            offset = body + size + (size & 1)   # chunks are padded to an even length
        raise ValueError("WAV file has no audio data")
    finally:
        if not isinstance(clip, (bytes, bytearray, memoryview)):
            handle.close()


def clip_duration_ms(clip):
    """Length of a WAV clip (bytes or path) in milliseconds, from its header."""
    frames, rate, _, _ = wav_format(clip)
    return round(frames * 1000 / rate)


# ---------------------------------------------------------------- speeding a line up

def _tempo(clip, speed):
    """Speed a clip up with pitch preserved. Bytes in -> bytes out; path in -> path out."""
    if isinstance(clip, (bytes, bytearray, memoryview)):
        return apply_tempo(bytes(clip), speed)
    source = Path(clip)
    target = source.with_name(f"{source.stem}.fit.wav")
    try:
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
             "-i", str(source), "-af", f"atempo={speed}",
             "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le", str(target)],
            capture_output=True, check=True, timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Audio speed adjustment timed out") from exc
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError("FFmpeg could not adjust the dialogue speed") from exc
    return str(target)


def fit_to_window(clip, window_ms):
    """Speed the clip up so it ends within ``window_ms``; returns (clip, speed) or None.

    atempo can leave a clip a few ms long, so the speed is re-measured and raised (up to
    three tries), always staying below MAX_FIX_SPEED. Only one attempt is kept at a time.
    """
    length_ms = clip_duration_ms(clip)
    speed = length_ms / window_ms if window_ms > 0 else math.inf
    for _ in range(3):
        if speed >= MAX_FIX_SPEED:
            return None
        fitted = _tempo(clip, speed)
        fitted_ms = clip_duration_ms(fitted)
        if fitted_ms <= window_ms:
            return fitted, speed
        speed *= (fitted_ms + 1) / window_ms
    return None


# ---------------------------------------------------------------- placing every line

def _free_overlap_track(overlap_ends, start_ms):
    """First overlap track whose last line has ended by ``start_ms``; adds one if none."""
    for index, end_ms in enumerate(overlap_ends):
        if end_ms <= start_ms:
            return index + 1
    overlap_ends.append(0)
    return len(overlap_ends)


def fix_overlaps(ad_rows, audio_clips, progress_callback=print):
    """Apply the rule above. Rows must be sorted by start time.

    Returns one Placement per row, in the same order. Each start_ms is the row's TCR IN.
    """
    if len(ad_rows) != len(audio_clips):
        raise ValueError("Every row needs exactly one audio clip")
    if any(a["start_ms"] > b["start_ms"] for a, b in zip(ad_rows, ad_rows[1:])):
        raise ValueError("Rows must be sorted by start time before fixing overlaps")

    placements = []
    overlap_ends = []   # end time (ms) of the last line on overlap track 1, 2, ...
    for i, (row, clip) in enumerate(zip(ad_rows, audio_clips)):
        start_ms = row["start_ms"]
        length_ms = clip_duration_ms(clip)
        track, speed = MAIN_TRACK, 1.0

        if i + 1 < len(ad_rows):
            window_ms = ad_rows[i + 1]["start_ms"] - start_ms
            if length_ms > window_ms:
                needed = length_ms / window_ms if window_ms > 0 else math.inf
                fitted = None
                if needed < MAX_FIX_SPEED:
                    try:
                        fitted = fit_to_window(clip, window_ms)
                    except RuntimeError as exc:   # FFmpeg missing or failed
                        progress_callback(f"Row {row['row_number']}: speed-up unavailable ({exc}).")
                if fitted:
                    clip, speed = fitted
                    progress_callback(
                        f"Row {row['row_number']} sped up {speed:.2f}x to end before the "
                        f"next line (main track, pitch preserved)."
                    )
                else:
                    track = _free_overlap_track(overlap_ends, start_ms)
                    overlap_ends[track - 1] = start_ms + length_ms
                    reason = (f"would need {needed:.2f}x" if math.isfinite(needed)
                              else "starts at the same time as the next line")
                    progress_callback(
                        f"Row {row['row_number']} -> {track_name(track)} at its start "
                        f"timecode, unchanged ({reason})."
                    )

        placements.append(Placement(row, clip, start_ms, track, speed))

    if not overlap_ends:
        progress_callback(f"No overlaps: all {len(placements)} rows fit on the main track.")
    else:
        counts = [sum(1 for p in placements if p.track == t) for t in range(len(overlap_ends) + 1)]
        progress_callback("Tracks: " + " · ".join(
            f"{track_name(t).capitalize()}: {n} rows" for t, n in enumerate(counts)))
    return placements
