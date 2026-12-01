"""Pitch-preserving tempo adjustment for individual ElevenLabs WAV clips."""

import math
import os
import shutil
import subprocess
from pathlib import Path

# Shared upper limit for backend validation and the website speed dial.
MAX_SPEED_RATE = 1.20


def validate_speed(value):
    error_message = f"Speed dial must be a number from 1.00x to {MAX_SPEED_RATE:.2f}x"
    try:
        speed = float(value)
    except (TypeError, ValueError):
        raise ValueError(error_message) from None
    if not math.isfinite(speed) or not 1.0 <= speed <= MAX_SPEED_RATE:
        raise ValueError(error_message)
    return speed


def check_speed_support(speed):
    """Fail before generating speech if the required executable is missing."""
    speed = validate_speed(speed)
    if speed > 1.0 and shutil.which("ffmpeg") is None:
        raise RuntimeError("Speed adjustment requires FFmpeg installed on the server")
    return speed


def adjust_audio_speed(clip, speed=1.0):
    """Return a faster WAV with unchanged pitch; 1.00x is an exact bypass.

    ``clip`` is WAV bytes (bytes are returned) or a path to a WAV file (the file is
    replaced on disk and its path returned, so the audio is never held in memory).
    """
    speed = check_speed_support(speed)
    if speed == 1.0:
        return clip
    if isinstance(clip, (bytes, bytearray)):
        return apply_tempo(bytes(clip), speed)
    return apply_tempo_file(clip, speed)


def apply_tempo_file(path, speed):
    """Speed a WAV file up in place with FFmpeg's atempo (pitch preserved); returns its path."""
    source = Path(path)
    temporary = source.with_name(f"{source.stem}.tempo.wav")
    try:
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
             "-i", str(source), "-af", f"atempo={speed}",
             "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le", str(temporary)],
            capture_output=True, check=True, timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        temporary.unlink(missing_ok=True)
        raise RuntimeError("Audio speed adjustment timed out") from exc
    except (OSError, subprocess.CalledProcessError) as exc:
        temporary.unlink(missing_ok=True)
        raise RuntimeError("FFmpeg could not adjust the dialogue speed") from exc
    os.replace(temporary, source)   # atomic: the clip is never half-written
    return str(source)


def apply_tempo(wav_bytes, speed):
    """Speed a WAV up by ``speed`` with FFmpeg's atempo, pitch preserved.

    No range check here: the speed dial (above) and the overlap fix
    (audio_overlap.py) each check their own limits first.
    """
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
             "-i", "pipe:0", "-af", f"atempo={speed}",
             "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le",
             "-f", "wav", "pipe:1"],
            input=wav_bytes, capture_output=True, check=True, timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Audio speed adjustment timed out") from exc
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError("FFmpeg could not adjust the dialogue speed") from exc
    if not result.stdout:
        raise RuntimeError("FFmpeg returned no audio after speed adjustment")
    return result.stdout
