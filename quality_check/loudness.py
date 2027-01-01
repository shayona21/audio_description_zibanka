"""Normalize: how much to turn the dubbed (or AD) tracks up or down so they sit at the loudness of
the episode's own sound.

Loudness is integrated loudness in LUFS (ITU-R BS.1770, as broadcast and streaming measure it),
from FFmpeg's ``ebur128`` filter, which also reports the true peak. The reference is the original
vocal stem when the review has one (dialogue against dialogue, the closest match), else the
video's soundtrack. One adjustment is applied to every track, so the characters keep their balance,
and it is held back if it would push the loudest moment past ``PEAK_CEILING_DB``.
"""

import re
import subprocess

PEAK_CEILING_DB = -1.0          # true-peak ceiling after the adjustment (dBTP), the usual delivery limit
SILENT_LUFS = -69.0             # ebur128 reports -70 LUFS for silence
MAX_CUT_DB, MAX_BOOST_DB = -40.0, 24.0
INTEGRATED = re.compile(r"I:\s+(-?[\d.]+|-inf)\s+LUFS")
PEAK = re.compile(r"Peak:\s+(-?[\d.]+|-inf)\s+dBFS")


class LoudnessError(RuntimeError):
    """The audio could not be measured, or there is nothing to measure."""


def measure(path, what):
    """``{"lufs": ..., "peak_db": ...}`` of the first audio stream in ``path``. ``what`` names it in
    messages ("the video's sound", "the dubbed tracks")."""
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostats", "-nostdin", "-i", str(path), "-map", "0:a:0",
             "-af", "ebur128=peak=true", "-f", "null", "-"],
            capture_output=True, text=True, timeout=1800)
    except FileNotFoundError:
        raise LoudnessError("FFmpeg is not installed on the server, so loudness can't be measured.") from None
    except subprocess.TimeoutExpired:
        raise LoudnessError(f"Measuring {what} took too long.") from None
    log = result.stderr
    summary = log[log.rfind("Summary:"):] if "Summary:" in log else ""
    found, peak = INTEGRATED.search(summary), PEAK.search(summary)
    if result.returncode != 0 or not found:
        if "matches no streams" in log or "does not contain any stream" in log:
            raise LoudnessError(f"{what[0].upper() + what[1:]} has no audio to measure.")
        raise LoudnessError(f"{what[0].upper() + what[1:]} couldn't be measured.")
    number = lambda text: float("-inf") if text == "-inf" else float(text)
    lufs = number(found.group(1))
    if lufs <= SILENT_LUFS:
        raise LoudnessError(f"{what[0].upper() + what[1:]} is silent, so there is nothing to match.")
    return {"lufs": lufs, "peak_db": number(peak.group(1)) if peak else None}


def suggest_gain(reference_lufs, dub_lufs, dub_peak_db):
    """``(gain_db, held_back)``: the change that brings the dub to the reference's loudness, lowered
    if needed so the dub's true peak stays at or under the ceiling."""
    gain = reference_lufs - dub_lufs
    held = False
    if dub_peak_db is not None and dub_peak_db != float("-inf") and dub_peak_db + gain > PEAK_CEILING_DB:
        gain = PEAK_CEILING_DB - dub_peak_db
        held = True
    gain = max(MAX_CUT_DB, min(MAX_BOOST_DB, gain))
    return round(gain, 1), held
