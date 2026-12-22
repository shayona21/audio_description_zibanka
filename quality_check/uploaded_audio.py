"""Review the ZIP the AD tool delivered: its main and overlap tracks. Nothing is generated, so lines
can't be edited or re-timed. (A Dubbing Tool ZIP is imported by ``importing.py`` instead, with editing.)

Each audio file in the ZIP becomes one lane. FFmpeg converts it to 24 kHz mono 16-bit WAV (the rate the dub
tracks already use), so MP3, M4A and WAVs at any rate all play the same way in the browser.

A script is optional. With one, its lines show in the script panel and as subtitles, and each line is
put on the lane where its audio actually is: the track with the most sound between its TCR IN and
TCR OUT. Where the line's audio starts and ends is measured on that track from the waveform, so a
line that runs past TCR OUT is flagged as in the other modes, and a line with no sound in any track
is flagged as missing. Two script layouts are read:

* AD version 2's workbook (headers EP NO, TCR IN, TCR OUT, CHARACTERS, VOICE ID, TARGET DIALOGUE);
* the AD tool's script: TCR IN, TCR OUT and the narration in the first three columns, .xlsx or .csv,
  with or without a header row.
"""

from array import array
import csv
from datetime import datetime, time, timedelta
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import wave
import zipfile

from openpyxl import load_workbook

from v2.excel_parser import REQUIRED_HEADERS, cell_text, parse_excel
from v2.excel_parser import timecode_to_ms as v2_timecode_to_ms
from v2.exporter import format_tcr
from v2.models import DialogueRow

from .dubbing import PEAKS_PER_SECOND
from .episode import summarize_episode

AUDIO_TYPES = (".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg")
SCRIPT_TYPES = (".xlsx", ".csv")
MAX_TRACKS = 8
REVIEW_RATE = 24000             # the dub tracks' rate; halves browser memory against 48 kHz
AD_NARRATION = "AD"             # the character of an AD script's lines until they are put on a track

BIN_MS = 1000 // PEAKS_PER_SECOND
LOUD = 6                        # peak (0..255) above which a 10 ms bin counts as sound: about -33 dBFS
LEAD_MS = 60                    # sound may start this much before TCR IN (rounding, a breath)
GAP_MS = 500                    # a line's audio ends at the first silence this long
MAX_RUN_MS = 30_000             # never measure a line's audio beyond this past its TCR OUT
OVERRUN_TOLERANCE_MS = 120      # three frames: less is not reported as running past TCR OUT


MAX_UNPACKED_BYTES = 8 * 1024 ** 3   # a ZIP that unpacks to more is refused (three 106-minute tracks: ~0.9 GB)

WRONG_ZIP_FOR_AD = "This is a Dubbing Tool ZIP, not an AD tool ZIP. Use Upload Dubbing zip instead."
WRONG_ZIP_FOR_DUB = ("This is an AD tool ZIP (main and overlap tracks), not a Dubbing Tool ZIP. "
                     "Use Upload AD zip instead.")


class AudioError(RuntimeError):
    """An uploaded file could not be used. The message names the file."""


def is_audio_member(name):
    """An audio file in a ZIP, not a folder, a macOS resource fork or a hidden file."""
    base = name.rsplit("/", 1)[-1]
    return (not name.endswith("/") and not name.startswith("__MACOSX/") and not base.startswith(".")
            and Path(base).suffix.lower() in AUDIO_TYPES)


def zip_kind(names):
    """What made a ZIP, from its file names: "dub" (Dubbing Tool: a report and line clips), "ad" (the AD
    tool: ``*_main.wav`` / ``*_overlap_N.wav``), "audio" (other audio files) or "" (no audio)."""
    if any(n.rsplit("/", 1)[-1] == "processing_report.csv" or n.split("/", 1)[0] in ("pass1", "pass2", "lines")
           for n in names):
        return "dub"
    audio = [n for n in names if is_audio_member(n)]
    if any(_ad_track(Path(n.rsplit("/", 1)[-1]).stem) for n in audio):
        return "ad"
    return "audio" if audio else ""


def ad_zip_tracks(zip_path):
    """The AD ZIP's audio files in lane order: ``[(member name, label, unpacked bytes)]``."""
    try:
        with zipfile.ZipFile(zip_path) as archive:
            infos = archive.infolist()
    except (zipfile.BadZipFile, OSError):
        raise AudioError("This file is not a ZIP that can be opened. Upload the ZIP the AD tool delivered, "
                         "as it was downloaded.") from None
    names = [info.filename for info in infos]
    kind = zip_kind(names)
    if kind == "dub":
        raise AudioError(WRONG_ZIP_FOR_AD)
    if not kind:
        raise AudioError("There are no audio files in this ZIP. Upload the ZIP the AD tool delivered: it holds "
                         "a main track, plus overlap tracks if any lines overlapped (.wav).")
    audio = [info for info in infos if is_audio_member(info.filename)]
    if len(audio) > MAX_TRACKS:
        raise AudioError(f"This ZIP holds {len(audio)} audio files; at most {MAX_TRACKS} can be reviewed together.")
    if sum(info.file_size for info in audio) > MAX_UNPACKED_BYTES:
        raise AudioError("This ZIP unpacks to more than 8 GB of audio, which is too large to review here.")
    bases = [info.filename.rsplit("/", 1)[-1] for info in audio]
    order = track_order(bases)
    audio, bases = [audio[i] for i in order], [bases[i] for i in order]
    return [(info.filename, label, info.file_size) for info, label in zip(audio, track_labels(bases))]


def extract_member(zip_path, member, target):
    """Copy one file out of the ZIP, a megabyte at a time."""
    try:
        with zipfile.ZipFile(zip_path) as archive, archive.open(member) as source, open(target, "wb") as out:
            shutil.copyfileobj(source, out, 1024 * 1024)
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, RuntimeError) as exc:
        Path(target).unlink(missing_ok=True)
        raise AudioError(f"{member.rsplit('/', 1)[-1]} couldn't be unpacked from the ZIP ({exc}).") from None


# ------------------------------------------------------------------ track names and order

_AD_TRACK = re.compile(r"(?:^|[_\- ])(main|overlap[_\- ]?(\d+))$", re.IGNORECASE)


def _ad_track(stem):
    """``(0, 0)`` for the AD tool's main track, ``(1, n)`` for overlap track n, else None."""
    match = _AD_TRACK.search(stem)
    if not match:
        return None
    return (0, 0) if match.group(1).lower() == "main" else (1, int(match.group(2)))


def track_order(names):
    """Indices of ``names`` in lane order: the AD tool's main track, then its overlap tracks by number,
    then every other file in the order it was added."""
    def key(i):
        kind = _ad_track(Path(names[i]).stem)
        return kind + (i,) if kind else (2, 0, i)
    return sorted(range(len(names)), key=key)


def track_labels(names):
    """Short lane names: the part of each file name that differs from the others.

    ``Show_EP7_main.wav`` and ``Show_EP7_overlap_1.wav`` become "Main" and "Overlap 1" (and a ZIP with
    no overlaps, ``Show_EP7_main.wav`` alone, still gives "Main");
    ``ep1_kuhu.wav`` and ``ep1_ravi.wav`` become "Kuhu" and "Ravi". A single file keeps its name.
    """
    stems = [Path(name).stem for name in names]
    prefix = os.path.commonprefix(stems) if len(stems) > 1 else ""
    cut = max(prefix.rfind(c) for c in "_- .") + 1 if prefix else 0   # cut at a word boundary
    labels = []
    for stem in stems:
        kind = _ad_track(stem)
        if kind:   # the AD tool's tracks are named by role, even when the ZIP holds main alone
            labels.append("Main" if kind == (0, 0) else f"Overlap {kind[1]}")
            continue
        label = " ".join(stem[cut:].replace("_", " ").split()) or stem
        if label.lower() == label:
            label = label[:1].upper() + label[1:]
        labels.append(label)
    seen = {}
    for i, label in enumerate(labels):          # two files with one name stay apart
        seen[label] = seen.get(label, 0) + 1
        if seen[label] > 1:
            labels[i] = f"{label} ({seen[label]})"
    return labels


def common_title(names):
    """The name the files share (``Show_EP7``), for the review's heading; '' if none."""
    stems = [Path(name).stem for name in names]
    if len(stems) == 1:
        kind = _AD_TRACK.search(stems[0])
        return stems[0][:kind.start()] if kind else stems[0]
    prefix = os.path.commonprefix(stems)
    return prefix.rstrip("_- .") if len(prefix.rstrip("_- .")) >= 3 else ""


# ------------------------------------------------------------------ conversion and waveform

def convert_track(source, target, name):
    """Any audio file FFmpeg can read -> 24 kHz mono 16-bit WAV at ``target``.

    Channels are mixed down so a stereo dub plays everything it holds in one lane.
    """
    if shutil.which("ffmpeg") is None:
        raise AudioError("FFmpeg is not installed on the server, so uploaded audio can't be read.")
    temp = Path(target).with_suffix(".partial.wav")
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(source),
               "-vn", "-map_metadata", "-1", "-ac", "1", "-ar", str(REVIEW_RATE), "-c:a", "pcm_s16le",
               str(temp)]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0 or not temp.is_file():
        temp.unlink(missing_ok=True)
        reason = (result.stderr.strip().splitlines() or ["unknown error"])[-1]
        raise AudioError(f"{name}: this file couldn't be read as audio ({reason}).")
    with wave.open(str(temp), "rb") as wav:
        frames = wav.getnframes()
    if frames == 0:
        temp.unlink(missing_ok=True)
        raise AudioError(f"{name}: this file has no audio in it.")
    temp.replace(target)


def stream_peaks(path, chunk_seconds=60):
    """Absolute peak per 10 ms, 0..255, read a minute at a time so an hour-long track never sits in
    memory (``dubbing.peaks_for`` reads the whole track, which is fine for short dubs)."""
    out = bytearray()
    with wave.open(str(path), "rb") as wav:
        if wav.getsampwidth() != 2 or wav.getnchannels() != 1:
            raise ValueError("expected mono 16-bit PCM")
        size = max(1, wav.getframerate() // PEAKS_PER_SECOND)
        frames_per_chunk = size * PEAKS_PER_SECOND * chunk_seconds
        while True:
            data = wav.readframes(frames_per_chunk)
            if not data:
                break
            samples = array("h")
            samples.frombytes(data)
            if sys.byteorder == "big":
                samples.byteswap()
            for start in range(0, len(samples), size):
                chunk = samples[start:start + size]
                out.append(min(255, max(max(chunk), -min(chunk)) * 255 // 32767))
    return list(out)


# ------------------------------------------------------------------ the script (optional)

def _timecode(value, fps):
    """A timecode cell as ms: ``HH:MM:SS:FF`` text or the time types Excel may hand back instead."""
    if isinstance(value, datetime):
        value = value.time()
    if isinstance(value, timedelta):
        return round(value.total_seconds() * 1000)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 1:
        return round(value * 24 * 3600 * 1000)       # Excel's fraction of a day
    if isinstance(value, time):
        return v2_timecode_to_ms(value, fps)
    return v2_timecode_to_ms(str(value).strip(), fps)


def _sheet_rows(path, sheet_name):
    if Path(path).suffix.lower() == ".csv":
        # utf-8-sig drops the byte-order mark Excel adds when it saves a CSV.
        with open(path, "r", encoding="utf-8-sig", newline="") as handle:
            yield from enumerate(csv.reader(handle), start=1)
        return
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        if sheet_name and sheet_name not in book.sheetnames:
            raise ValueError(f"Worksheet {sheet_name!r} was not found")
        sheet = book[sheet_name] if sheet_name else book.worksheets[0]
        yield from enumerate(sheet.iter_rows(values_only=True), start=1)
    finally:
        book.close()


def _is_v2_workbook(path, sheet_name):
    if Path(path).suffix.lower() != ".xlsx":
        return False
    for _number, values in _sheet_rows(path, sheet_name):
        headers = {" ".join(cell_text(v).upper().split()) for v in values or ()}
        return all(name in headers for name in REQUIRED_HEADERS)
    return False


def _ad_rows(path, fps, sheet_name):
    """The AD tool's layout: TCR IN, TCR OUT and the narration in the first three columns. Rows before
    the first timed line (titles, a header row) are skipped; after it, a bad row is an error."""
    rows, errors = [], []
    for number, values in _sheet_rows(path, sheet_name):
        values = list(values or ()) + [None, None, None]
        start, end, text = values[0], values[1], cell_text(values[2])
        if not text or not cell_text(start) or not cell_text(end):
            continue
        try:
            start_ms, end_ms = _timecode(start, fps), _timecode(end, fps)
            if end_ms < start_ms:
                raise ValueError("TCR OUT is before TCR IN")
        except (TypeError, ValueError) as exc:
            if rows:
                errors.append(f"Row {number}: {exc}")
            continue
        rows.append(DialogueRow(number, "", AD_NARRATION, start_ms, end_ms, text, ""))
    if errors:
        raise ValueError("\n".join(errors[:20]))
    if not rows:
        raise ValueError("No timed lines found. Use AD version 2's workbook (EP NO, TCR IN, TCR OUT, CHARACTERS, "
                         "VOICE ID, TARGET DIALOGUE), or the AD tool's script: TCR IN, TCR OUT and the narration in "
                         "the first three columns.")
    return rows


def read_script(path, fps, sheet_name=None):
    """``(rows, kind)``: kind is "dub" for AD version 2's workbook, "ad" for the AD tool's script.
    Raises ValueError with a message for the reviewer."""
    try:
        if _is_v2_workbook(path, sheet_name):
            return parse_excel(path, fps=fps, sheet_name=sheet_name), "dub"
        return _ad_rows(path, fps, sheet_name), "ad"
    except ValueError:
        raise
    except (OSError, UnicodeDecodeError, csv.Error):
        raise ValueError("This file couldn't be read. Save the script from Excel as .xlsx (or as UTF-8 .csv) "
                         "and try again.") from None
    except Exception:
        raise ValueError("This file couldn't be read as an Excel workbook. Open it in Excel, save it as .xlsx "
                         "and try again.") from None


def script_summary(rows, kind, fps):
    """The upload screen's summary of a script (one episode). An AD script has no EP NO."""
    if kind == "ad":
        rows = [DialogueRow(r.row_number, "AD", r.character, r.start_ms, r.end_ms, r.text, r.voice_id) for r in rows]
    summary = summarize_episode(rows, fps)
    summary["kind"] = kind
    return summary


# ------------------------------------------------------------------ the review

def _loud(peaks, start_bin, end_bin):
    return sum(1 for value in peaks[max(0, start_bin):max(0, end_bin)] if value > LOUD)


def _measure(peaks, row, limit_ms):
    """Where the line's sound is on its track: ``(audio_start_ms, audio_end_ms)``."""
    first = max(0, (row.start_ms - LEAD_MS) // BIN_MS)
    last = max(first + 1, -(-row.end_ms // BIN_MS))
    start = next((b for b in range(first, min(last, len(peaks))) if peaks[b] > LOUD), None)
    if start is None:
        return row.start_ms, row.end_ms
    stop = min(len(peaks), limit_ms // BIN_MS, (row.end_ms + MAX_RUN_MS) // BIN_MS)
    end, quiet = start, 0
    for b in range(start, stop):
        if peaks[b] > LOUD:
            end, quiet = b, 0
        else:
            quiet += 1
            if quiet * BIN_MS >= GAP_MS and b >= last:
                break
    return start * BIN_MS, (end + 1) * BIN_MS


def build_review(folder, labels, rows, kind, fps, report=lambda **_: None):
    """The audio section for converted tracks ``folder/tracks/<i>.wav`` (one per label, in lane order),
    with the script's ``rows`` (possibly none) put on the lanes their audio is on."""
    folder = Path(folder)
    peaks, durations, rate = {}, [], REVIEW_RATE
    for i, _label in enumerate(labels):
        report(phase="measuring", current=f"Reading the waveform of {labels[i]}")
        path = folder / "tracks" / f"{i}.wav"
        with wave.open(str(path), "rb") as wav:
            rate = wav.getframerate()
            durations.append(wav.getnframes() * 1000 // rate)
        peaks[i] = stream_peaks(path)
    temp = folder / "peaks.partial"
    temp.write_text(json.dumps({"per_second": PEAKS_PER_SECOND, "tracks": {str(i): p for i, p in peaks.items()}}),
                    encoding="utf-8")
    temp.replace(folder / "peaks.json")

    # Each line goes on the track with the most sound in its slot; a character's own track wins a tie.
    by_name = {label.lower(): i for i, label in enumerate(labels)}
    placed = []
    for row in sorted(rows, key=lambda r: (r.start_ms, r.row_number)):
        first, last = row.start_ms // BIN_MS, max(row.start_ms // BIN_MS + 1, -(-row.end_ms // BIN_MS))
        scores = [_loud(peaks[i], first, last) for i in range(len(labels))]
        own = by_name.get(row.character.lower())
        best = max(range(len(labels)), key=lambda i: (scores[i], i == own, -i))
        silent = scores[best] == 0
        if silent:
            best = own if own is not None else 0
        placed.append((row, best, silent))

    lines = []
    for n, (row, track, silent) in enumerate(placed):
        # The line's sound stops before the next line on the same track begins.
        later = [r.start_ms for r, t, _s in placed[n + 1:] if t == track and r.start_ms > row.start_ms]
        limit = min(later, default=durations[track])
        start_ms, end_ms = (row.start_ms, row.end_ms) if silent else _measure(peaks[track], row, limit)
        overrun = max(0, end_ms - row.end_ms)
        lines.append({
            "row": row.row_number,
            "character": labels[track] if kind == "ad" else row.character,
            "char_index": track,
            "text": row.text,
            "tcr_in": format_tcr(row.start_ms, fps),
            "tcr_out": format_tcr(row.end_ms, fps),
            "start_ms": row.start_ms,
            "end_ms": row.end_ms,
            "audio_start_ms": start_ms,
            "audio_end_ms": end_ms,
            "delay_ms": 0,
            "overrun_ms": overrun if overrun > OVERRUN_TOLERANCE_MS else 0,
            "silent": silent,
        })

    tracks = [{"index": i, "character": label, "voice_id": "", "duration_ms": durations[i],
               "lines": sum(1 for line in lines if line["char_index"] == i)} for i, label in enumerate(labels)]
    over = sum(1 for line in lines if line["overrun_ms"])
    silent = sum(1 for line in lines if line["silent"])
    warnings = []
    if over:
        warnings.append(f"{over} line runs past its TCR OUT." if over == 1 else f"{over} lines run past their TCR OUT.")
    if silent:
        warnings.append(f"{silent} line{'s have' if silent != 1 else ' has'} no sound in any track between "
                        "TCR IN and TCR OUT: check the audio is there.")
    if len(set(durations)) > 1 and max(durations) - min(durations) > 1000:
        warnings.append("The audio files are not all the same length. Check they belong to the same episode.")
    return {
        "sample_rate": rate,
        "duration_ms": max(durations + [line["end_ms"] for line in lines]),
        "tracks": tracks,
        "lines": lines,
        "warnings": warnings,
        "overrun_lines": over,
        "late_lines": 0,
        "silent_lines": silent,
    }


def audio_summary(title, labels, lines, fps):
    """The session summary for uploaded audio: one "character" per track, plus the script's lines."""
    cues = [[line["start_ms"], line["end_ms"], line["char_index"]] for line in lines]
    first = min((line["start_ms"] for line in lines), default=0)
    last = max((line["end_ms"] for line in lines), default=0)
    return {
        "episode": title,
        "fps": fps,
        "lines": len(lines),
        "characters": [{"name": label, "voice_id": "", "lines": sum(1 for c in cues if c[2] == i)}
                       for i, label in enumerate(labels)],
        "first_start_ms": first,
        "first_start_tcr": format_tcr(first, fps),
        "last_end_ms": last,
        "last_end_tcr": format_tcr(last, fps),
        "cues": cues,
    }
