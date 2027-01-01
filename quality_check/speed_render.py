"""The speed tool: one piece of a track re-timed (0.5x to 2.0x) with its pitch kept, by FFmpeg.

A render is always made from the original audio, never from an earlier render, so changing a
piece's speed twice is one re-timing, not two:

* a whole dubbed line is made from its take (what ElevenLabs returned), at the line's own speed
  times the new one, so it sounds as if it had been generated at that speed;
* anything else (part of a line, an AD or uploaded track) is made from the stretch of the track as
  it was built.

The result is mono 16-bit at the track's rate with any exactly-silent samples at either end
dropped (FFmpeg pads a little), so it fits where the measured audio was.
"""

import io
import subprocess
import wave

MIN_SPEED = 0.5
MAX_SPEED = 2.0
ATEMPO_RANGE = (0.5, 2.0)      # each FFmpeg atempo stage; a wider change is a chain of stages


class SpeedError(RuntimeError):
    """FFmpeg could not re-time the audio."""


def validate(value):
    try:
        speed = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"Speed must be a number from {MIN_SPEED:.1f}x to {MAX_SPEED:.1f}x") from None
    if not MIN_SPEED <= speed <= MAX_SPEED or speed != speed:
        raise ValueError(f"Speed must be a number from {MIN_SPEED:.1f}x to {MAX_SPEED:.1f}x")
    return round(speed, 3)


def atempo_chain(speed):
    """``atempo`` stages whose product is ``speed``, each within what one stage accepts."""
    low, high = ATEMPO_RANGE
    stages = []
    while speed > high:
        stages.append(high)
        speed /= high
    while speed < low:
        stages.append(low)
        speed /= low
    stages.append(speed)
    return ",".join(f"atempo={s:.6f}" for s in stages)


def wav_bytes(frames, rate):
    """Native 16-bit mono samples as a WAV file in memory."""
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(frames)
    return out.getvalue()


def retime(wav, speed, rate):
    """WAV bytes (any rate or layout FFmpeg reads) at ``speed``, as mono 16-bit samples at ``rate``
    (raw, little-endian), with exactly-silent samples trimmed from both ends."""
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", "pipe:0",
             "-af", atempo_chain(speed), "-ac", "1", "-ar", str(rate), "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1"],
            input=wav, capture_output=True, check=True, timeout=300)
    except FileNotFoundError:
        raise SpeedError("FFmpeg is not installed on the server, so the speed can't be changed.") from None
    except subprocess.TimeoutExpired:
        raise SpeedError("Changing the speed took too long.") from None
    except subprocess.CalledProcessError as exc:
        reason = (exc.stderr or b"").decode(errors="replace").strip().splitlines()[-1:] or ["unknown error"]
        raise SpeedError(f"FFmpeg could not change the speed ({reason[0]}).") from None
    data = result.stdout
    data = data[:len(data) // 2 * 2]
    # Trim whole silent samples (pairs of zero bytes) from both ends. A sample's low byte can be
    # zero when its high byte isn't, so the stripped lengths are rounded to whole samples.
    start = (len(data) - len(data.lstrip(b"\0"))) // 2 * 2
    end = -(-len(data.rstrip(b"\0")) // 2) * 2
    if end <= start:
        raise SpeedError("There is no sound left in this piece after changing its speed.")
    return data[start:end]


def write_render(samples, rate, target):
    """Store raw little-endian samples as the render's WAV; returns its length in samples."""
    temp = target.with_name(target.name + ".partial")
    with wave.open(str(temp), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(samples)
    temp.replace(target)
    return len(samples) // 2
