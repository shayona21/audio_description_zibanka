"""Pieces cut out with the scissor tool, applied to the audio that leaves the review.

The page keeps the edit as two lists, saved with the session:

* ``points``: where a line's audio was split, ``{"track": i, "ms": t}``;
* ``deleted``: the pieces removed, ``{"track": i, "start_ms": a, "end_ms": b}``.

Nothing is cut from the tracks on disk: the review plays them with the deleted pieces silenced, and
the audio is silenced the same way only when it is downloaded (one mixed WAV) or exported (the
character tracks). So a cut can always be undone, and regenerating a line never fights a cut.

Each deleted piece fades out and back in over 5 ms, so its edges never click.
"""

from pathlib import Path
import sys
import warnings
import wave

with warnings.catch_warnings():          # deprecated in 3.12, gone in 3.13 (pip install audioop-lts)
    warnings.simplefilter("ignore", DeprecationWarning)
    import audioop

FADE_MS = 5
CHUNK_SECONDS = 10
MAX_ENTRIES = 5000


class CutError(ValueError):
    """The page sent cuts that don't fit the session."""


def normalize(payload, track_count, duration_ms):
    """Validated, sorted cuts from the page: ``{"points": [...], "deleted": [...]}``."""
    payload = payload if isinstance(payload, dict) else {}
    points, deleted = payload.get("points") or [], payload.get("deleted") or []
    if not isinstance(points, list) or not isinstance(deleted, list):
        raise CutError("Cuts must be lists.")
    if len(points) > MAX_ENTRIES or len(deleted) > MAX_ENTRIES:
        raise CutError(f"At most {MAX_ENTRIES} cuts per episode.")
    limit = duration_ms + 60_000

    def track_of(item):
        track = item.get("track") if isinstance(item, dict) else None
        if not isinstance(track, int) or isinstance(track, bool) or not 0 <= track < track_count:
            raise CutError("A cut names a track that is not in this episode.")
        return track

    def ms_of(value):
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value <= limit:
            raise CutError("A cut is outside the episode.")
        return int(round(value))

    clean_points = sorted({(track_of(p), ms_of(p.get("ms"))) for p in points})
    clean_deleted = []
    for item in deleted:
        track, start, end = track_of(item), ms_of(item.get("start_ms")), ms_of(item.get("end_ms"))
        if end <= start:
            raise CutError("A deleted piece must end after it starts.")
        clean_deleted.append((track, start, end))
    return {"points": [{"track": t, "ms": ms} for t, ms in clean_points],
            "deleted": [{"track": t, "start_ms": a, "end_ms": b} for t, a, b in sorted(set(clean_deleted))]}


def empty():
    return {"points": [], "deleted": []}


def deleted_ranges(cuts, track):
    """The track's deleted pieces in ms, sorted and merged where they touch."""
    ranges = sorted((d["start_ms"], d["end_ms"]) for d in (cuts or empty())["deleted"] if d["track"] == track)
    merged = []
    for start, end in ranges:
        if merged and start <= merged[-1][1] + 2 * FADE_MS:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [tuple(r) for r in merged]


def prune(cuts, tracks, spans):
    """Drop cuts on ``tracks`` that touch any of ``spans`` (ms): after a line there is re-dubbed or
    re-timed, its audio is new and old cuts would land in the wrong place."""
    if not cuts:
        return empty()
    hit = lambda track, a, b: track in tracks and any(a <= s1 and b >= s0 for s0, s1 in spans)
    return {"points": [p for p in cuts["points"] if not hit(p["track"], p["ms"], p["ms"])],
            "deleted": [d for d in cuts["deleted"] if not hit(d["track"], d["start_ms"], d["end_ms"])]}


def _silence(data, first_frame, ranges, rate):
    """Silence ``ranges`` (ms) in one chunk of mono 16-bit samples starting at ``first_frame``."""
    if not ranges:
        return data
    out = bytearray(data)
    count = len(data) // 2
    last_frame = first_frame + count
    fade = max(1, rate * FADE_MS // 1000)
    step = max(1, fade // 10)
    for start_ms, end_ms in ranges:
        a, b = start_ms * rate // 1000, end_ms * rate // 1000
        if b + fade <= first_frame or a - fade >= last_frame:
            continue
        z0, z1 = max(a, first_frame), min(b, last_frame)
        if z1 > z0:
            out[(z0 - first_frame) * 2:(z1 - first_frame) * 2] = bytes((z1 - z0) * 2)
        # Fade out just before the piece and back in just after it, in short constant-gain steps.
        for s, e, gain in ((a - fade, a, lambda f: (a - f) / fade), (b, b + fade, lambda f: (f - b) / fade)):
            f = max(s, first_frame)
            while f < min(e, last_frame):
                g = min(e, last_frame, f + step)
                lo, hi = (f - first_frame) * 2, (g - first_frame) * 2
                out[lo:hi] = audioop.mul(bytes(out[lo:hi]), 2, min(1.0, max(0.0, gain((f + g) / 2))))
                f = g
    return bytes(out)


def _open(path):
    wav = wave.open(str(path), "rb")
    if wav.getnchannels() != 1 or wav.getsampwidth() != 2:
        wav.close()
        raise ValueError(f"{Path(path).name}: expected mono 16-bit PCM")
    return wav


def _frames(wav, count):
    data = wav.readframes(count)
    if sys.byteorder == "big":           # WAV is little-endian; audioop works in native order
        data = audioop.byteswap(data, 2)
    return data


def _write(out, data):
    out.writeframes(audioop.byteswap(data, 2) if sys.byteorder == "big" else data)


def write_track(source, target, ranges):
    """Copy a track with ``ranges`` (ms) silenced; a plain copy when there are none."""
    with _open(source) as wav, wave.open(str(target), "wb") as out:
        rate = wav.getframerate()
        out.setparams(wav.getparams())
        position = 0
        while True:
            data = _frames(wav, rate * CHUNK_SECONDS)
            if not data:
                break
            _write(out, _silence(data, position, ranges, rate))
            position += len(data) // 2


def mix(sources, target, ranges_by_track):
    """Mix the tracks (``{index: path}``, same rate) into one mono 16-bit WAV, each with its deleted
    pieces silenced. Samples are added with clipping, as a desk would."""
    wavs = {index: _open(path) for index, path in sources.items()}
    try:
        rates = {wav.getframerate() for wav in wavs.values()}
        if len(rates) != 1:
            raise ValueError("The tracks have different sample rates.")
        rate = rates.pop()
        length = max(wav.getnframes() for wav in wavs.values())
        with wave.open(str(target), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(rate)
            position = 0
            while position < length:
                count = min(rate * CHUNK_SECONDS, length - position)
                total = bytes(count * 2)
                for index, wav in wavs.items():
                    data = _frames(wav, count)
                    data += bytes(count * 2 - len(data))         # a shorter track ends in silence
                    total = audioop.add(total, _silence(data, position, ranges_by_track.get(index, []), rate), 2)
                _write(out, total)
                position += count
    finally:
        for wav in wavs.values():
            wav.close()
