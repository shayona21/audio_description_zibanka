"""Dubbing Quality Check for one episode. Run from the repository root:

    python -m quality_check.app

Flow (one reviewer, one episode per session). The audio comes from one of three sources:
generated here with ElevenLabs (as AD version 2 does), taken from an AD version 2 run (on this
server, or its ZIP uploaded: "Upload Dubbing zip"), or the AD tool's ZIP ("Upload AD zip").
  POST /check-script              validate the script instantly; nothing is stored
  GET  /recent                    recent output on this server: Dubbing Tool runs and AD tool ZIPs
  GET  /v2-runs/<run>             a Dubbing Tool run's episodes (summaries), to pick one
  GET  /ad-runs/<run>             an AD tool ZIP's tracks
  POST /v2-runs                   upload a Dubbing Tool ZIP; answers like GET /v2-runs/<run>
  POST /sessions                  run + episode, or the AD ZIP's name and size (or its run on this
                                  server), and an optional script -> session; built in the background
  POST /session/<id>/audio        the AD tool's ZIP; unpacking and converting start when it arrives
  POST /session/<id>/video        the video uploads while the episode is being dubbed
  GET  /session/<id>              record plus live dubbing progress (polled by the page)
  POST /session/<id>/retry        after an error, resume (generated: from the failed line)
  POST /session/<id>/lines/<row>  edit a line's text and re-dub it; only changed tracks are rebuilt
  GET  /session/<id>/export       download the reviewed episode (AD version 2 layout + edited Excel)
  GET  /session/<id>/video | tracks/<n>.wav | peaks.json    media for the review screen
  POST /session/<id>/edit         the edit: every track's snippets (cut, moved, re-timed) and the
                                  loudness adjustment; the page sends it all (see snippets.py)
  POST /session/<id>/renders      one piece re-timed (0.5x to 2.0x) -> a render the edit can use
  GET  /session/<id>/renders/<r>.wav
  POST /session/<id>/normalize    measure the tracks against the video (or vocal stem); GET: the result
  GET  /session/<id>/audio.wav    every track as edited, mixed into one WAV
  GET  /stems                     vocal stems in the shared Google Drive folder (if set up)
  POST /session/<id>/stem         the original vocal stem, uploaded (or {"drive_id"} from Drive)
  GET  /session/<id>/stem.wav | stem_peaks.json; DELETE /session/<id>/stem
  DELETE /session/<id>            stop dubbing and remove the session
"""

from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
import uuid
import zipfile

from dotenv import dotenv_values
from flask import Flask, abort, jsonify, render_template, request, send_file

from v2.app import start_cleanup_thread   # same hourly cleanup loop as AD version 2
from v2.audio_speed import check_ffmpeg
from v2.excel_parser import SUPPORTED_FPS, parse_excel
from v2.exporter import episode_tag
from v2.models import DialogueRow
from v2.tts_client import ElevenLabsClient

from . import loudness
from . import snippets as editing
from . import speed_render
from .dubbing import (DubCancelled, DubError, assemble, clip_lengths, dub_episode, import_clips, peaks_for,
                      regenerate_line, take_path)
from .episode import summarize_episode
from .exporting import build_export
from .importing import RunError, V2Run
from .stem import FILE_ID, DriveError, convert_stem, drive_from_env, is_audio
from .uploaded_audio import (AUDIO_TYPES, SCRIPT_TYPES, WRONG_ZIP_FOR_DUB, AudioError, ad_zip_tracks, audio_summary,
                             build_review, common_title, convert_track, extract_member, read_script,
                             script_summary, zip_kind)

MB = 1024 * 1024
MAX_SCRIPT_BYTES = 20 * MB
MAX_VIDEO_BYTES = 500 * MB
MAX_ZIP_BYTES = 1024 * MB       # an AD or Dubbing Tool ZIP; a 106-minute AD episode's ZIP is about 300 MB
MAX_STEM_BYTES = 3 * 1024 * MB  # a vocal stem: 106 minutes of 44.1 kHz stereo 32-bit float WAV is about 2.2 GB
FREE_SPACE_MARGIN = 2 * 1024 * MB  # left free on the server after an AD ZIP is unpacked and converted
VIDEO_TYPES = {".mp4": "video/mp4", ".m4v": "video/mp4",
               ".webm": "video/webm", ".mov": "video/quicktime"}
SESSION_MAX_AGE_SECONDS = 15 * 60 * 60   # matches the Dubbing Tool: work started at night is used next morning
SESSION_ID = re.compile(r"[0-9a-f]{32}")
AD_RUN_ID = re.compile(r"[0-9a-f]{8}")       # an AD tool job id: its folder in the AD tool's output/
AD_OUTPUT = "audio_description.zip"          # the AD tool's ZIP in each job folder
RUN_ID = re.compile(r"(up-)?[0-9a-f]{32}")  # an AD version 2 job id, or "up-" + an uploaded ZIP's id
ROWS_FILE = "rows.json"                     # an imported run's (or uploaded audio's script) rows
V2_OUTPUT = "AD_v2_output.zip"              # V2 writes each run's ZIP under this name in its job folder
MAX_LISTED_RUNS = 30
MAX_LINE_CHARS = 1500
MAX_RENDERS = 500                           # re-timed pieces kept per session
RENDER_ID = re.compile(r"v[0-9a-f]{12}")
HERE = Path(__file__).resolve().parent


class UploadError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def human_size(size):
    return f"{size / MB:.1f} MB" if size >= MB else f"{size / 1024:.1f} KB"


def create_app(config=None):
    # One ElevenLabs key for both tools: our own .env first, then AD version 2's. Empty values
    # (an untouched .env.example) must not hide the other file's key, so merge by hand.
    for env_file in (HERE / ".env", HERE.parent / "v2" / ".env"):
        for key, value in dotenv_values(env_file).items():
            if value and not os.environ.get(key):
                os.environ[key] = value
    app = Flask(__name__)
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
    app.config.update(MAX_CONTENT_LENGTH=max(MAX_VIDEO_BYTES, MAX_ZIP_BYTES, MAX_STEM_BYTES) + 5 * MB,
                      RUNTIME_DIR=HERE / "runtime",
                      # AD version 2's job folders; set AD_V2_RUNTIME_DIR if V2 runs from another checkout.
                      V2_RUNTIME_DIR=Path(os.environ.get("AD_V2_RUNTIME_DIR") or HERE.parent / "v2" / "runtime"),
                      # The AD tool's job folders. On zibanka-server it runs from its own checkout
                      # (text_to_audio), next to this one; set AD_TOOL_OUTPUT_DIR if it lives elsewhere.
                      AD_OUTPUT_DIR=Path(os.environ.get("AD_TOOL_OUTPUT_DIR") or next(
                          (path for path in (HERE.parent / "output", HERE.parent.parent / "text_to_audio" / "output")
                           if path.is_dir()), HERE.parent / "output")),
                      SYNTHESIZE=None,
                      # Google Drive for vocal stems: from .env (see stem.py); tests pass their own.
                      DRIVE_CLIENT="env")
    if config:
        app.config.update(config)
    drive = drive_from_env(os.environ) if app.config["DRIVE_CLIENT"] == "env" else app.config["DRIVE_CLIENT"]
    runtime = Path(app.config["RUNTIME_DIR"])
    uploads = runtime / "uploads"     # Dubbing Tool ZIPs uploaded for import, kept 15 hours
    v2_runtime = Path(app.config["V2_RUNTIME_DIR"])
    ad_output = Path(app.config["AD_OUTPUT_DIR"])
    jobs = {}                 # session id -> live dubbing state (in memory, polled by the page)
    lock = threading.Lock()   # guards session.json read-modify-write and `jobs`
    line_locks = {}           # session id -> Lock: one regeneration at a time per session
    app.extensions["qc_jobs"] = jobs

    # ------------------------------------------------------------------ session storage
    def session_dir(session_id):
        if not SESSION_ID.fullmatch(session_id or ""):
            abort(404)
        path = runtime / session_id
        if not (path / "session.json").is_file():
            abort(404)
        return path

    def load_record(session_id):
        return json.loads((session_dir(session_id) / "session.json").read_text(encoding="utf-8"))

    def save_record(record):
        path = runtime / record["session_id"] / "session.json"
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(record, indent=1), encoding="utf-8")
        temp.replace(path)  # atomic: readers never see half a file

    def update_record(session_id, **changes):
        with lock:
            record = load_record(session_id)
            record.update(changes)
            save_record(record)
            return record

    # ------------------------------------------------------------------ the edit (snippets.py)
    def pad_for(record):
        """How far past a line's reported audio its real edges are looked for: dubbed lines are
        placed exactly; uploaded audio's lines were measured from 10 ms peaks."""
        return editing.AUDIO_PAD_MS if record.get("source") == "audio" else editing.DUB_PAD_MS

    def fresh_edit(session_id, record, audio, tracks=None):
        return editing.initial_edit(runtime / session_id, audio, pad_for(record), tracks=tracks)

    def ensure_edit(session_id):
        """The record, with its edit built if it has none yet: sessions made before snippets (their
        scissor cuts carried over) or whose build finished without one."""
        record = load_record(session_id)
        if record.get("edit") or not record.get("audio") or record.get("status") != "dubbed":
            return record
        edit = fresh_edit(session_id, record, record["audio"])
        edit = editing.migrate_cuts(edit, record.get("cuts"), edit["rate"])
        with lock:
            record = load_record(session_id)
            if not record.get("edit"):          # another request may have built it meanwhile
                record.update(edit=edit, renders=record.get("renders") or {})
                record.pop("cuts", None)
                save_record(record)
        return record

    def timeline_limit(record):
        """The last sample a piece may reach: the longest track (or the episode) plus some slack,
        so a line slowed down at the very end still fits."""
        edit = record["edit"]
        rate = edit["rate"]
        longest = max([*edit["frames"].values(), record["audio"]["duration_ms"] * rate // 1000])
        return longest + editing.TIMELINE_SLACK_S * rate

    def public_render(session_id, rid, info):
        return {key: info[key] for key in ("track", "base_start", "base_end", "speed", "frames", "source")} | {
            "url": f"/session/{session_id}/renders/{rid}.wav"}

    def public(record):
        """The record plus live job progress and the URLs the page needs."""
        sid = record["session_id"]
        out = dict(record)
        job = jobs.get(sid)
        if record["status"] == "dubbing" and job is None:
            # The server restarted mid-run; finished clips are on disk, so a retry resumes.
            out["status"] = "error"
            out["error"] = "Dubbing stopped because the server restarted. Retry to continue from where it stopped."
        if job:
            out["progress"] = {k: job[k] for k in ("phase", "done", "total", "current")}
        out["video_url"] = f"/session/{sid}/video" if record.get("video") else None
        out.pop("cuts", None)        # the old scissor format: turned into the edit when the session opens
        out["renders"] = {rid: public_render(sid, rid, info) for rid, info in (record.get("renders") or {}).items()}
        if record.get("edit") and record.get("audio"):
            out["edit_limit"] = timeline_limit(record)
        measuring = jobs.get(f"{sid}:loudness")
        out["loudness"] = ({"status": "measuring", "phase": measuring.get("phase", "")} if measuring
                           else record.get("loudness"))
        stem = record.get("stem")
        if stem:
            stem = dict(stem)
            stem_job = jobs.get(f"{sid}:stem")
            if stem["status"] in ("fetching", "converting") and stem_job is None:
                stem.update(status="error", error="Preparing the vocal stem stopped because the server restarted. "
                                                  "Add it again.")
            if stem_job:
                stem["progress"] = {k: stem_job[k] for k in ("phase", "done", "total")}
            if stem["status"] == "ready":
                stem.update(url=f"/session/{sid}/stem.wav?v={stem.get('version', 0)}",
                            peaks_url=f"/session/{sid}/stem_peaks.json?v={stem.get('version', 0)}")
        out["stem"] = stem
        out["ready"] = record["status"] == "dubbed" and bool(record.get("video"))
        if record.get("audio"):
            edits = record.get("edits") or {}
            out["peaks_url"] = f"/session/{sid}/peaks.json"
            lines = []
            for line in record["audio"]["lines"]:
                key = str(line["row"])
                take = take_info(record, key)
                lines.append(dict(line, edited=key in edits, original=edits.get(key, {}).get("original"),
                                  edited_by=edits.get(key, {}).get("by", "reviewer") if key in edits else None,
                                  status=take.get("status") or "", note=take.get("note") or "",
                                  silent=bool(line.get("silent")),
                                  fit_speed=take["fit_speed"], needed_speed=take["needed_speed"],
                                  line_speed=line_speed_of(record, key),
                                  speed_set=key in (record.get("line_speeds") or {})))
            flagged = sum(line["status"] == "MANUAL_REVIEW" for line in lines)
            skipped = sum(line["status"] == "SKIPPED_REWRITE" for line in lines)
            rewritten = sum(line["edited_by"] == "gemini" for line in lines)
            warnings = list(record["audio"]["warnings"])
            if flagged:
                warnings.append(f"{flagged} line{'s need' if flagged != 1 else ' needs'} manual review: "
                                "even the speed limits do not fit them to their slot.")
            if skipped:
                warnings.append(f"{skipped} short line{'s' if skipped != 1 else ''} (one or two words) "
                                f"{'were' if skipped != 1 else 'was'} not rewritten (SKIPPED_REWRITE) and "
                                f"{'play' if skipped != 1 else 'plays'} at 1.0x: edit the words here if needed.")
            if rewritten:
                warnings.append(f"{rewritten} line{'s were' if rewritten != 1 else ' was'} rewritten by Gemini "
                                "in AD Tool V2 to fit its slot; the script's wording is shown beside each.")
            out["audio"] = dict(
                record["audio"], lines=lines, warnings=warnings,
                tracks=[dict(t, url=f"/session/{sid}/tracks/{t['index']}.wav") for t in record["audio"]["tracks"]])
        return out

    def remove_old_sessions():
        if not runtime.is_dir():
            return
        cutoff = time.time() - SESSION_MAX_AGE_SECONDS
        for path in runtime.iterdir():
            if path.is_dir() and SESSION_ID.fullmatch(path.name) and path.stat().st_mtime < cutoff \
                    and path.name not in jobs:
                shutil.rmtree(path, ignore_errors=True)
        if uploads.is_dir():
            for path in uploads.iterdir():
                if path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)

    if not app.config.get("TESTING"):
        start_cleanup_thread(remove_old_sessions)

    # ------------------------------------------------------------------ request helpers
    def read_settings(values=None):
        values = request.form if values is None else values
        try:
            fps = int(values.get("fps", "25"))
        except ValueError:
            fps = 0
        if fps not in SUPPORTED_FPS:
            raise UploadError(f"Frame rate must be one of {', '.join(map(str, SUPPORTED_FPS))}.")
        return fps, values.get("sheet", "").strip() or None

    def require_script():
        upload = request.files.get("script")
        if upload is None or Path(upload.filename or "").suffix.lower() != ".xlsx":
            raise UploadError("Choose the episode's Excel script (.xlsx).")
        return upload

    def save_limited(upload, path, limit, label):
        upload.save(path)
        size = path.stat().st_size
        if size > limit:
            raise UploadError(f"The {label} is larger than {limit // MB} MB.", 413)
        if size == 0:
            raise UploadError(f"The {label} file is empty.")
        return size

    def parse_script(path, fps, sheet_name, episode=None):
        """Rows and summary of one episode. ``episode`` picks it from a several-episode workbook
        (an AD version 2 run); without it the workbook must hold exactly one episode."""
        try:
            rows = parse_excel(path, fps=fps, sheet_name=sheet_name)
            if episode is not None:
                rows = [row for row in rows if row.episode == episode]
            return rows, summarize_episode(rows, fps)
        except ValueError as exc:  # WorkbookValidationError and EpisodeError
            raise UploadError(str(exc)) from None
        except Exception:
            raise UploadError("This file couldn't be read as an Excel workbook. Open it in Excel, "
                              "save it as .xlsx and try again.") from None

    def synthesizer():
        """The ElevenLabs client from V2 (or a test double). Fails early if the key is missing."""
        if app.config["SYNTHESIZE"] is not None:
            return app.config["SYNTHESIZE"]
        try:
            return ElevenLabsClient()
        except ValueError:
            raise UploadError("The ElevenLabs API key is not set. Add ELEVENLABS_API_KEY to "
                              "quality_check/.env (or v2/.env) and restart the app.", 503) from None

    @app.errorhandler(UploadError)
    def upload_error(exc):
        return jsonify(error=str(exc)), exc.status

    @app.errorhandler(413)
    def too_large(_error):
        return jsonify(error=f"Upload is too large. Limits: script {MAX_SCRIPT_BYTES // MB} MB, "
                             f"video {MAX_VIDEO_BYTES // MB} MB, ZIP {MAX_ZIP_BYTES // MB} MB."), 413

    # ------------------------------------------------------------------ AD version 2 runs
    def run_zip(run_id):
        """``(zip path, details)`` for a finished V2 run on this server or an uploaded Dubbing Tool ZIP."""
        if not RUN_ID.fullmatch(run_id or ""):
            raise UploadError("Choose an AD Tool V2 run.", 404)
        if run_id.startswith("up-"):
            path = uploads / f"{run_id[3:]}.zip"
            try:
                details = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                details = None
        else:
            path = v2_runtime / run_id / V2_OUTPUT
            details = read_run_record(v2_runtime / run_id)
            if details is not None and details.get("status") != "done":
                details = None
        if details is None or not path.is_file():
            raise UploadError("This AD Tool V2 run is no longer available. Choose another run, or download its "
                              "ZIP and use Upload Dubbing zip.", 404)
        return path, details

    def read_run_record(folder):
        try:
            return json.loads((folder / "run.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def open_run(run_id):
        """The run, read from its report: it carries its own frame rate and timings."""
        path, details = run_zip(run_id)
        try:
            return V2Run(path), details
        except RunError as exc:
            raise UploadError(str(exc)) from None

    def describe_run(run_id):
        run, details = open_run(run_id)
        with run:
            try:
                episodes = [summarize_episode(run.episode_rows(ep), run.fps) for ep in run.episodes()]
            except ValueError as exc:
                raise UploadError(str(exc)) from None
        return {"id": run_id, "name": details.get("download_name") or details.get("name"),
                "fps": run.fps, "episodes": episodes}

    # ------------------------------------------------------------------ line speeds
    def take_info(record, key):
        """Speeds of a line's take (sessions from before pass 2: a take at 1.00x that fits)."""
        return (record.get("takes") or {}).get(key) or {"fit_speed": 1.0, "needed_speed": 1.0}

    def line_speed_of(record, key):
        """The speed the line plays at: the reviewer's choice, else pass 2's fit."""
        return (record.get("line_speeds") or {}).get(key, take_info(record, key)["fit_speed"])

    @contextmanager
    def line_change(session_id):
        """One line change at a time per session, and only once the episode is dubbed."""
        with lock:
            session_lock = line_locks.setdefault(session_id, threading.Lock())
        if not session_lock.acquire(blocking=False):
            raise UploadError("Another line is being updated. Wait for it to finish.", 409)
        try:
            record = load_record(session_id)
            if record.get("source") == "audio":
                raise UploadError("This review plays the AD tool's tracks, so its lines can't be edited, "
                                  "re-timed or exported here. Fix them in the AD tool.", 409)
            if record["status"] != "dubbed":
                raise UploadError("The episode must finish dubbing before lines can be changed.", 409)
            yield record
        finally:
            session_lock.release()

    def episode_rows(record):
        """Script rows with the text edits applied (the Excel itself is never changed). An imported
        run's rows were taken from its report and saved with the session."""
        folder = runtime / record["session_id"]
        if (folder / ROWS_FILE).is_file():
            rows = [DialogueRow(**row) for row in json.loads((folder / ROWS_FILE).read_text(encoding="utf-8"))]
            summary = summarize_episode(rows, record["fps"])
        else:
            rows, summary = parse_script(folder / "script.xlsx", record["fps"], record["sheet"], record.get("episode"))
        edits = record.get("edits") or {}
        rows = [replace(row, text=edits[str(row.row_number)]["text"]) if str(row.row_number) in edits else row
                for row in rows]
        return rows, summary

    # ------------------------------------------------------------------ dubbing job
    def start_dubbing(session_id):
        """Generated: dub (or resume) every line. Imported: the clips are in place; build the tracks.
        Uploaded audio: convert every file, then measure where the script's lines are."""
        record = load_record(session_id)
        if record.get("source") == "audio":
            return start_audio_build(session_id, record)
        folder = runtime / session_id
        rows, summary = episode_rows(record)
        imported = record.get("source") == "v2"
        synthesize = None if imported else synthesizer()
        job = {"phase": "building" if imported else "dubbing", "done": len(rows) if imported else 0,
               "total": len(rows), "current": "", "cancel": False}
        jobs[session_id] = job

        def run():
            try:
                if imported:
                    audio, takes = assemble(folder, rows, summary, record["fps"], clip_lengths(folder, rows)), None
                else:
                    audio, takes = dub_episode(folder, rows, summary, record["fps"], synthesize,
                                               report=lambda **state: job.update(state),
                                               cancelled=lambda: job["cancel"])
                    takes = {str(row): info for row, info in takes.items()}
                job.update(phase="building", current="Finding each line's audio")
                changes = dict(status="dubbed", audio=audio, error=None, failed_row=None,
                               edit=fresh_edit(session_id, record, audio), renders={})
                if takes is not None:
                    changes["takes"] = takes
                update_record(session_id, **changes)
                job.update(phase="done", done=len(rows))
            except DubCancelled:
                pass
            except DubError as exc:
                if folder.exists():
                    update_record(session_id, status="error", error=str(exc), failed_row=exc.row)
                job.update(phase="error")
            except Exception as exc:  # disk full, corrupt audio...: report, never crash silently
                if folder.exists():
                    update_record(session_id, status="error", error=f"Dubbing failed: {exc}", failed_row=None)
                job.update(phase="error")

        job["thread"] = threading.Thread(target=run, name=f"dub-{session_id[:8]}", daemon=True)
        job["thread"].start()

    def start_audio_build(session_id, record):
        """Unpack the AD ZIP one file at a time, convert each to 24 kHz mono, then find the script's lines."""
        folder = runtime / session_id
        archive = folder / "uploads" / "upload.zip"
        job = {"phase": "extracting", "done": 0, "total": 0, "current": "Opening the ZIP", "cancel": False}
        jobs[session_id] = job

        def run():
            try:
                tracks = ad_zip_tracks(archive)
                sizes = [size for _member, _label, size in tracks]
                if shutil.disk_usage(folder).free < sum(sizes) + max(sizes) + FREE_SPACE_MARGIN:
                    raise AudioError("Not enough free space on the server to unpack this ZIP. Delete old sessions "
                                     "or free some space, then try again.")
                files = [{"name": member.rsplit("/", 1)[-1], "label": label, "size_text": human_size(size)}
                         for member, label, size in tracks]
                update_record(session_id, files=files)
                (folder / "tracks").mkdir(exist_ok=True)
                job.update(phase="converting", total=len(tracks))
                for i, (member, _label, _size) in enumerate(tracks):
                    if job["cancel"]:
                        return
                    job.update(done=i, current=f"Unpacking and converting {files[i]['name']}")
                    target = folder / "tracks" / f"{i}.wav"
                    if target.is_file():            # a retry keeps the files already converted
                        continue
                    loose = folder / "uploads" / f"{i}{Path(member).suffix.lower()}"
                    extract_member(archive, member, loose)
                    try:
                        convert_track(loose, target, files[i]["name"])
                    finally:
                        loose.unlink(missing_ok=True)   # one unpacked file on disk at a time
                job.update(phase="measuring", done=len(tracks), current="Reading the waveforms")
                rows = ([DialogueRow(**row) for row in json.loads((folder / ROWS_FILE).read_text(encoding="utf-8"))]
                        if (folder / ROWS_FILE).is_file() else [])
                labels = [item["label"] for item in files]
                title = record["title"] or common_title([item["name"] for item in files]) or "AD tracks"
                audio = build_review(folder, labels, rows, record.get("script_kind") or "ad", record["fps"],
                                     report=lambda **state: job.update(state))
                summary = audio_summary(title, labels, audio["lines"], record["fps"])
                job.update(current="Finding each piece of audio")
                edit = fresh_edit(session_id, record, audio)
                shutil.rmtree(folder / "uploads", ignore_errors=True)   # the converted tracks are kept
                update_record(session_id, status="dubbed", audio=audio, summary=summary, title=title, error=None,
                              edit=edit, renders={})
                job.update(phase="done")
            except Exception as exc:  # a bad ZIP, unreadable audio, disk full...: report, never crash silently
                if folder.exists():
                    message = str(exc) if isinstance(exc, AudioError) else f"Reading the ZIP failed: {exc}"
                    update_record(session_id, status="error", error=message, failed_row=None)
                job.update(phase="error")

        job["thread"] = threading.Thread(target=run, name=f"audio-{session_id[:8]}", daemon=True)
        job["thread"].start()

    # ------------------------------------------------------------------ pages and endpoints
    @app.get("/")
    def index():
        return render_template("index.html", frame_rates=SUPPORTED_FPS, min_speed=speed_render.MIN_SPEED,
                               max_speed=speed_render.MAX_SPEED, has_ffmpeg=shutil.which("ffmpeg") is not None,
                               max_video_mb=MAX_VIDEO_BYTES // MB, max_script_mb=MAX_SCRIPT_BYTES // MB,
                               max_zip_mb=MAX_ZIP_BYTES // MB, max_stem_mb=MAX_STEM_BYTES // MB,
                               audio_types=AUDIO_TYPES, drive_ready=drive is not None)

    @app.post("/check-script")
    def check_script():
        if request.form.get("source") == "audio":
            script = require_audio_script()
            fps, sheet_name = read_settings()
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / f"script{Path(script.filename).suffix.lower()}"
                save_limited(script, path, MAX_SCRIPT_BYTES, "script")
                return jsonify(summary=parse_audio_script(path, fps, sheet_name)[2])
        script = require_script()
        fps, sheet_name = read_settings()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "script.xlsx"
            save_limited(script, path, MAX_SCRIPT_BYTES, "script")
            _rows, summary = parse_script(path, fps, sheet_name)
        return jsonify(summary=summary)

    def ad_run(run_id):
        """``(zip path, tracks)`` for a finished AD tool job on this server."""
        if not AD_RUN_ID.fullmatch(run_id or ""):
            raise UploadError("Choose an AD tool run.", 404)
        folder = ad_output / run_id
        path = folder / AD_OUTPUT
        # While a job runs, its ZIP is being written and its clips/ and tracks/ folders exist.
        if not path.is_file() or (folder / "clips").exists() or (folder / "tracks").exists():
            raise UploadError("This AD tool run is no longer on the server. Upload its ZIP instead.", 404)
        try:
            return path, ad_zip_tracks(path)
        except AudioError as exc:
            raise UploadError(str(exc)) from None

    def ad_run_name(tracks):
        return common_title([member.rsplit("/", 1)[-1] for member, _label, _size in tracks]) or "AD tracks"

    @app.get("/recent")
    def recent_runs():
        """Finished output on this server, newest first: Dubbing Tool runs and AD tool ZIPs."""
        runs = []
        if v2_runtime.is_dir():
            for folder in v2_runtime.iterdir():
                details = read_run_record(folder) if SESSION_ID.fullmatch(folder.name) else None
                if details and details.get("status") == "done" and (folder / V2_OUTPUT).is_file():
                    runs.append({"kind": "dub", "id": folder.name, "name": details.get("download_name") or V2_OUTPUT,
                                 "finished": details.get("finished") or details.get("created") or 0,
                                 "episodes": details.get("episodes") or []})
        if ad_output.is_dir():
            for folder in ad_output.iterdir():
                if not AD_RUN_ID.fullmatch(folder.name):
                    continue
                try:
                    path, tracks = ad_run(folder.name)
                except UploadError:
                    continue
                runs.append({"kind": "ad", "id": folder.name, "name": ad_run_name(tracks),
                             "finished": path.stat().st_mtime, "tracks": len(tracks)})
        runs.sort(key=lambda run: run["finished"], reverse=True)
        return jsonify(runs=runs[:MAX_LISTED_RUNS])

    @app.get("/ad-runs/<run_id>")
    def ad_run_details(run_id):
        path, tracks = ad_run(run_id)
        return jsonify(id=run_id, name=ad_run_name(tracks), size=human_size(path.stat().st_size),
                       tracks=[{"name": member.rsplit("/", 1)[-1], "label": label, "size": size}
                               for member, label, size in tracks])

    @app.get("/v2-runs/<run_id>")
    def run_details(run_id):
        return jsonify(describe_run(run_id))

    # ------------------------------------------------------------------ uploaded audio
    def require_audio_script():
        upload = request.files.get("script")
        if upload is None or Path(upload.filename or "").suffix.lower() not in SCRIPT_TYPES:
            raise UploadError("The script must be an Excel workbook (.xlsx) or a .csv file.")
        return upload

    def parse_audio_script(path, fps, sheet_name):
        """``(rows, kind, summary)`` of the optional script that goes with uploaded audio."""
        try:
            rows, kind = read_script(path, fps, sheet_name)
            return rows, kind, script_summary(rows, kind, fps)
        except ValueError as exc:  # WorkbookValidationError, EpisodeError and read errors
            raise UploadError(str(exc)) from None

    def create_audio_session():
        """The AD tool's ZIP (and maybe its script): the session is made first, then the ZIP uploads
        while the video does, and unpacking starts when it arrives."""
        server_zip = None
        if request.form.get("ad_run"):          # a ZIP the AD tool left on this server: nothing to upload
            server_zip, tracks = ad_run(request.form["ad_run"])
            name, size = f"{ad_run_name(tracks)}.zip", server_zip.stat().st_size
        else:
            name = Path(request.form.get("zip_name") or "").name
            try:
                size = int(request.form.get("zip_size") or 0)
            except ValueError:
                size = 0
        if Path(name).suffix.lower() != ".zip":
            raise UploadError("Choose the ZIP the AD tool delivered (.zip).")
        if size <= 0:
            raise UploadError(f"{name} is empty.")
        if size > MAX_ZIP_BYTES:
            raise UploadError(f"{name} is larger than {MAX_ZIP_BYTES // MB} MB.")
        try:
            check_ffmpeg()  # every track is converted with it
        except RuntimeError as exc:
            raise UploadError(str(exc), 503) from None
        fps, sheet_name = read_settings()
        script = request.files.get("script")
        if script is not None and not script.filename:
            script = None
        if script is not None:
            script = require_audio_script()

        remove_old_sessions()
        runtime.mkdir(parents=True, exist_ok=True)
        # The ZIP, then its tracks unpacked (WAV hardly compresses): checked again once its contents are known.
        if shutil.disk_usage(runtime).free < 3 * size + FREE_SPACE_MARGIN:
            raise UploadError("Not enough free space on the server for this ZIP. Delete old sessions or free "
                              "some space, then try again.", 507)
        session_id = uuid.uuid4().hex
        folder = runtime / session_id
        folder.mkdir(parents=True)
        try:
            kind, script_info, rows = None, None, []
            if script is not None:
                path = folder / f"script{Path(script.filename).suffix.lower()}"
                script_size = save_limited(script, path, MAX_SCRIPT_BYTES, "script")
                rows, kind, _summary = parse_audio_script(path, fps, sheet_name)
                (folder / ROWS_FILE).write_text(json.dumps([row.__dict__ for row in rows]), encoding="utf-8")
                script_info = {"name": script.filename, "size": human_size(script_size)}
            episodes = {row.episode for row in rows if row.episode}
            # Without an episode number, the title comes from the track names once the ZIP is open.
            title = f"Episode {episodes.pop()}" if len(episodes) == 1 else ""
            record = {"session_id": session_id, "status": "uploading", "created": time.time(), "source": "audio",
                      "title": title, "fps": fps, "sheet": sheet_name, "script": script_info, "script_kind": kind,
                      "zip": {"name": name, "size": size, "size_text": human_size(size)}, "files": [],
                      "summary": audio_summary(title or Path(name).stem, [], [], fps),
                      "audio": None, "video": None, "error": None, "failed_row": None,
                      "takes": {}, "edits": {}, "line_speeds": {}}
            (folder / "uploads").mkdir()
            if server_zip is not None:
                # A hard link when both apps share a disk (instant, no space), else a copy.
                try:
                    os.link(server_zip, folder / "uploads" / "upload.zip")
                except OSError:
                    shutil.copyfile(server_zip, folder / "uploads" / "upload.zip")
                record.update(status="dubbing", zip={**record["zip"], "server": True})
            save_record(record)
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        if server_zip is not None:
            start_dubbing(session_id)
        return jsonify(public(record)), 201

    @app.post("/session/<session_id>/audio")
    def attach_audio(session_id):
        """The AD tool's ZIP. When it has arrived, unpacking and conversion start."""
        folder = session_dir(session_id)
        record = load_record(session_id)
        if record.get("source") != "audio":
            abort(404)
        if record["status"] != "uploading":
            raise UploadError("The ZIP for this review has already been received.", 409)
        upload = request.files.get("zip")
        if upload is None or Path(upload.filename or "").suffix.lower() != ".zip":
            raise UploadError("Choose the ZIP the AD tool delivered (.zip).")
        temp = folder / "uploads" / "upload.zip.partial"
        try:
            save_limited(upload, temp, MAX_ZIP_BYTES, "ZIP")
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
        temp.replace(folder / "uploads" / "upload.zip")
        with lock:
            record = load_record(session_id)
            started = record["status"] == "uploading"
            if started:
                record["status"] = "dubbing"
                save_record(record)
        if started:
            start_dubbing(session_id)
        return jsonify(public(record)), 201

    @app.post("/v2-runs")
    def upload_run():
        """Upload a Dubbing Tool ZIP (a run made elsewhere, or no longer on the server); kept 15 hours."""
        upload = request.files.get("dub")
        if upload is None or Path(upload.filename or "").suffix.lower() != ".zip":
            raise UploadError("Choose the ZIP the Dubbing Tool delivered (.zip).")
        remove_old_sessions()
        uploads.mkdir(parents=True, exist_ok=True)
        token = uuid.uuid4().hex
        path = uploads / f"{token}.zip"
        try:
            size = save_limited(upload, path, MAX_ZIP_BYTES, "ZIP")
            try:
                with zipfile.ZipFile(path) as archive:
                    kind = zip_kind(archive.namelist())
            except zipfile.BadZipFile:
                raise UploadError("This file is not a ZIP that can be opened. Upload the ZIP the Dubbing Tool "
                                  "delivered, as it was downloaded.") from None
            if kind == "ad":
                raise UploadError(WRONG_ZIP_FOR_DUB)
            path.with_suffix(".json").write_text(json.dumps({"name": Path(upload.filename).name,
                                                             "size": human_size(size)}), encoding="utf-8")
            info = describe_run(f"up-{token}")
        except BaseException:
            path.unlink(missing_ok=True)
            path.with_suffix(".json").unlink(missing_ok=True)
            raise
        return jsonify(info), 201

    @app.post("/sessions")
    def create_session():
        if request.form.get("source") == "v2":
            return create_import_session()
        if request.form.get("source") == "audio":
            return create_audio_session()
        script = require_script()
        fps, sheet_name = read_settings()
        try:
            check_ffmpeg()  # pass 2 fits every line to its slot
        except RuntimeError as exc:
            raise UploadError(str(exc), 503) from None
        synthesizer()  # refuse before storing anything if the key is missing

        remove_old_sessions()
        session_id = uuid.uuid4().hex
        folder = runtime / session_id
        folder.mkdir(parents=True)
        try:
            size = save_limited(script, folder / "script.xlsx", MAX_SCRIPT_BYTES, "script")
            _rows, summary = parse_script(folder / "script.xlsx", fps, sheet_name)
            record = {"session_id": session_id, "status": "dubbing", "created": time.time(), "source": "generate",
                      "fps": fps, "sheet": sheet_name,
                      "script": {"name": script.filename, "size": human_size(size)},
                      "summary": summary, "audio": None, "video": None, "error": None, "failed_row": None,
                      "takes": {}, "edits": {}, "line_speeds": {}}
            save_record(record)
            start_dubbing(session_id)
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        return jsonify(public(record)), 201

    def create_import_session():
        """One episode of an AD version 2 run: its takes and speeds come from the run, no ElevenLabs."""
        run_id, episode = request.form.get("run", ""), request.form.get("episode", "")
        run, details = open_run(run_id)
        remove_old_sessions()
        session_id = uuid.uuid4().hex
        folder = runtime / session_id
        with run:
            try:
                rows = run.episode_rows(episode)
                summary = summarize_episode(rows, run.fps)
                clips, takes, edits = run.clips(rows), run.takes(rows), run.rewrites(rows)
            except ValueError as exc:  # RunError and EpisodeError
                raise UploadError(str(exc)) from None
            folder.mkdir(parents=True)
            try:
                (folder / ROWS_FILE).write_text(json.dumps([row.__dict__ for row in rows]), encoding="utf-8")
                run.save_script(folder / "script.xlsx")
                # Placement and tracks use the dialogue spoken: Gemini's rewrites are applied as edits.
                spoken = [replace(row, text=edits[str(row.row_number)]["text"]) if str(row.row_number) in edits
                          else row for row in rows]
                import_clips(folder, spoken, clips, takes, run.fps)
                name = details.get("download_name") or details.get("name") or V2_OUTPUT
                record = {"session_id": session_id, "status": "dubbing", "created": time.time(), "source": "v2",
                          "run": {"id": run_id, "name": name}, "episode": episode,
                          "fps": run.fps, "sheet": None,
                          "script": {"name": f"{Path(name).stem}_{episode_tag(episode)}.xlsx",
                                     "size": human_size(len(run.script or b""))},
                          "summary": summary, "audio": None, "video": None, "error": None, "failed_row": None,
                          "takes": {str(row): info for row, info in takes.items()}, "edits": edits, "line_speeds": {}}
                save_record(record)
                start_dubbing(session_id)
            except DubError as exc:
                shutil.rmtree(folder, ignore_errors=True)
                raise UploadError(str(exc), 503) from None
            except BaseException:
                shutil.rmtree(folder, ignore_errors=True)
                raise
        return jsonify(public(record)), 201

    @app.get("/session/<session_id>")
    def session_info(session_id):
        session_dir(session_id)
        ensure_edit(session_id)
        with lock:
            record = load_record(session_id)
        return jsonify(public(record))

    @app.post("/session/<session_id>/retry")
    def retry(session_id):
        session_dir(session_id)
        job = jobs.get(session_id)
        if job and job["thread"].is_alive():
            raise UploadError("This episode is still being dubbed.", 409)
        current = load_record(session_id)
        if current.get("source") == "audio" and current["status"] == "uploading":
            raise UploadError("The ZIP has not been uploaded yet.", 409)
        record = update_record(session_id, status="dubbing", error=None, failed_row=None)
        start_dubbing(session_id)
        return jsonify(public(record))

    @app.post("/session/<session_id>/lines/<int:row_number>")
    def regenerate(session_id, row_number):
        """Re-dub one line with new (or the same) text; the review keeps going with the result."""
        session_dir(session_id)
        body = request.get_json(silent=True) or {}
        text = " ".join(str(body.get("text", "")).split())  # one line of dialogue, no stray newlines
        if not text:
            raise UploadError("The line can't be empty.")
        if len(text) > MAX_LINE_CHARS:
            raise UploadError(f"The line is longer than {MAX_LINE_CHARS} characters.")
        ensure_edit(session_id)
        with line_change(session_id) as record:
            rows, summary = episode_rows(record)
            original = next((row for row in rows if row.row_number == row_number), None)
            if original is None:
                abort(404)
            edits = dict(record.get("edits") or {})
            first_text = edits.get(str(row_number), {}).get("original", original.text)
            rows = [replace(row, text=text) if row.row_number == row_number else row for row in rows]
            try:
                check_ffmpeg()  # the new take is fitted to its slot
                audio, changed, moved, take = regenerate_line(runtime / session_id, rows, summary, record["fps"],
                                                              synthesizer(), row_number, record["audio"])
            except RuntimeError as exc:  # DubError (ElevenLabs or the fit) or FFmpeg missing
                raise UploadError(str(exc), 502 if isinstance(exc, DubError) else 503) from None
            if text == first_text:
                edits.pop(str(row_number), None)  # back to the script's own wording
            else:
                edits[str(row_number)] = {"text": text, "original": first_text}
            speeds = dict(record.get("line_speeds") or {})
            speeds.pop(str(row_number), None)  # a new take plays at its own fit speed
            takes = dict(record.get("takes") or {}, **{str(row_number): take})
            # Pieces on the rebuilt tracks are found again in the new audio (outside the lock: it
            # reads the tracks), then merged with the latest saved edit, so nothing saved while the
            # line was being dubbed is lost.
            fresh = fresh_edit(session_id, record, audio, tracks=set(changed))
            with lock:
                latest = load_record(session_id)
                renders = {rid: dict(info) for rid, info in (latest.get("renders") or {}).items()}
                edit, dropped, homeless = editing.reconcile(latest["edit"], fresh, renders, row_number)
                for rid in dropped:
                    renders.pop(rid, None)
                    (runtime / session_id / "renders" / f"{rid}.wav").unlink(missing_ok=True)
                latest.update(audio=audio, edits=edits, line_speeds=speeds, takes=takes, edit=edit, renders=renders)
                save_record(latest)
                record = latest
        return jsonify(dict(public(record), changed_tracks=changed, moved=moved, row=row_number, homeless=homeless))

    @app.get("/session/<session_id>/export")
    def export(session_id):
        """Package the episode as reviewed. Waits for no one: refuses while a line is being changed."""
        folder = session_dir(session_id)
        ensure_edit(session_id)
        with line_change(session_id) as record:
            rows, _summary = episode_rows(record)
            info = build_export(folder, record, rows, folder / "export.zip")
        return send_file(folder / "export.zip", mimetype="application/zip", as_attachment=True,
                         download_name=info["name"], max_age=0)

    @app.post("/session/<session_id>/video")
    def attach_video(session_id):
        folder = session_dir(session_id)
        video = request.files.get("video")
        if video is None or not video.filename:
            raise UploadError("Choose the episode's video.")
        ext = Path(video.filename).suffix.lower()
        if ext not in VIDEO_TYPES:
            raise UploadError("The video must be .mp4, .m4v, .webm or .mov (MP4 with H.264 is recommended).")
        temp = folder / f"video-upload{ext}"
        try:
            size = save_limited(video, temp, MAX_VIDEO_BYTES, "video")
        except UploadError:
            temp.unlink(missing_ok=True)
            raise
        for old in folder.glob("video.*"):
            old.unlink()
        temp.replace(folder / f"video{ext}")
        record = update_record(session_id, video={"name": video.filename, "size": human_size(size),
                                                  "file": f"video{ext}", "mimetype": VIDEO_TYPES[ext]})
        return jsonify(public(record)), 201

    @app.delete("/session/<session_id>")
    def delete_session(session_id):
        folder = session_dir(session_id)
        job = jobs.pop(session_id, None)
        if job:
            job["cancel"] = True  # the worker stops before its next ElevenLabs request
        shutil.rmtree(folder, ignore_errors=True)
        return "", 204

    @app.get("/session/<session_id>/video")
    def session_video(session_id):
        folder = session_dir(session_id)
        video = load_record(session_id).get("video")
        if not video:
            abort(404)
        # conditional=True answers HTTP Range requests, so seeking never re-downloads the file.
        return send_file(folder / video["file"], mimetype=video["mimetype"], conditional=True, max_age=0)

    @app.get("/session/<session_id>/tracks/<int:index>.wav")
    def session_track(session_id, index):
        path = session_dir(session_id) / "tracks" / f"{index}.wav"
        if not path.is_file():
            abort(404)
        response = send_file(path, mimetype="audio/wav", conditional=True, max_age=0)
        response.headers["Cache-Control"] = "no-cache"  # tracks are rebuilt after line edits
        return response

    # ------------------------------------------------------------------ the edit and the one-file download
    def edited_record(session_id):
        record = ensure_edit(session_id)
        if not record.get("edit"):
            raise UploadError("The audio is not ready yet.", 409)
        return record

    @app.post("/session/<session_id>/edit")
    def save_edit(session_id):
        session_dir(session_id)
        edited_record(session_id)
        body = request.get_json(silent=True)
        with lock:
            record = load_record(session_id)
            try:
                clean = editing.validate(body, record["edit"], record.get("renders") or {}, timeline_limit(record))
            except editing.StaleEdit as exc:
                return jsonify(error=str(exc), stale=True, edit=record["edit"],
                               renders={rid: public_render(session_id, rid, info)
                                        for rid, info in (record.get("renders") or {}).items()}), 409
            except editing.EditError as exc:
                raise UploadError(str(exc)) from None
            record["edit"] = clean
            save_record(record)
        return jsonify(edit=clean)

    @app.post("/session/<session_id>/renders")
    def make_render(session_id):
        """Re-time one piece: ``{"track", "start", "end", "speed", "row"}``, where start and end are
        the stretch of the track as built (samples). The edit is changed by the page afterwards."""
        folder = session_dir(session_id)
        record = edited_record(session_id)
        body = request.get_json(silent=True) or {}
        edit = record["edit"]
        key = str(body.get("track"))
        if key not in edit["tracks"]:
            raise UploadError("Choose a piece on one of this episode's tracks.")
        start, end = body.get("start"), body.get("end")
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (start, end)) \
                or not 0 <= start < end <= edit["frames"][key]:
            raise UploadError("That piece is outside its track.")
        try:
            speed = speed_render.validate(body.get("speed"))
        except ValueError as exc:
            raise UploadError(f"{exc}.") from None
        if speed == 1.0:
            raise UploadError("1.0x is the audio as it is: nothing to change.")
        if len(record.get("renders") or {}) >= MAX_RENDERS:
            raise UploadError("This episode has had too many speed changes. Export it and start a new review "
                              "to change more.", 409)
        row = body.get("row")
        if row is not None and (not isinstance(row, int) or isinstance(row, bool) or str(row) not in edit["rows"][key]):
            row = None
        rate = edit["rate"]
        take = take_path(folder, row) if row is not None else None
        # A whole dubbed line is re-timed from its take (what ElevenLabs returned), so it sounds as if
        # it had been generated at the new speed; anything else from the track as built.
        if take is not None and record.get("source") != "audio" and take.is_file() \
                and edit["rows"][key][str(row)] == [start, end]:
            source, wav = "take", take.read_bytes()
            effective = (record.get("line_speeds") or {}).get(str(row), take_info(record, str(row))["fit_speed"]) * speed
        else:
            with editing.open_wav(folder / "tracks" / f"{key}.wav") as track:
                samples = editing.read_frames(track, start, end - start)
            source, wav, effective = "track", speed_render.wav_bytes(editing.little_endian(samples), rate), speed
        try:
            samples = speed_render.retime(wav, effective, rate)
        except speed_render.SpeedError as exc:
            raise UploadError(str(exc), 503 if "not installed" in str(exc) else 422) from None
        rid = f"v{uuid.uuid4().hex[:12]}"
        (folder / "renders").mkdir(exist_ok=True)
        frames = speed_render.write_render(samples, rate, folder / "renders" / f"{rid}.wav")
        info = {"track": int(key), "base_start": start, "base_end": end, "speed": speed, "frames": frames,
                "source": source, "row": row}
        with lock:
            latest = load_record(session_id)
            latest.setdefault("renders", {})[rid] = info
            save_record(latest)
        return jsonify(id=rid, render=public_render(session_id, rid, info),
                       peaks=peaks_for(folder / "renders" / f"{rid}.wav")), 201

    @app.get("/session/<session_id>/renders/<render_id>.wav")
    def render_audio(session_id, render_id):
        folder = session_dir(session_id)
        if not RENDER_ID.fullmatch(render_id) or not (folder / "renders" / f"{render_id}.wav").is_file():
            abort(404)
        return send_file(folder / "renders" / f"{render_id}.wav", mimetype="audio/wav", conditional=True,
                         max_age=3600)   # a render never changes: its id is new for new audio

    def mix_edited(folder, record, target, gain_db):
        edit = record["edit"]
        sources = [(folder / "tracks" / f"{key}.wav", snippets, folder / "renders")
                   for key, snippets in edit["tracks"].items()]
        frames = max([*edit["frames"].values(), editing.timeline_end(edit)])
        editing.mix(sources, target, frames, edit["rate"], gain_db)

    @app.post("/session/<session_id>/normalize")
    def start_normalize(session_id):
        """Measure the tracks as edited against the video's sound (or the vocal stem) in the background;
        the page polls GET for the adjustment and applies it to the edit (so it can be undone)."""
        folder = session_dir(session_id)
        record = edited_record(session_id)
        if not record.get("video"):
            raise UploadError("Add the episode's video first: its sound is what the tracks are matched to.", 409)
        key = f"{session_id}:loudness"
        with lock:
            if key in jobs:
                return jsonify(loudness=public(load_record(session_id))["loudness"]), 202
            job = {"phase": "Measuring"}
            jobs[key] = job
        stem = record.get("stem") or {}
        use_stem = stem.get("status") == "ready" and (folder / "stem.wav").is_file()
        kind = "AD tracks" if record.get("source") == "audio" else "dubbed tracks"

        def finish(result):
            try:
                with lock:
                    latest = load_record(session_id)
                    latest["loudness"] = result
                    save_record(latest)
            except Exception:    # the session was deleted meanwhile
                pass

        def run():
            try:
                if use_stem:
                    job["phase"] = "Measuring the vocal stem"
                    reference = stem.get("loudness") or loudness.measure(folder / "stem.wav", "the vocal stem")
                else:
                    job["phase"] = "Measuring the video's sound"
                    reference = (record["video"].get("loudness")
                                 or loudness.measure(folder / record["video"]["file"], "the video's sound"))
                with lock:       # remember it: the reference doesn't change until a new file replaces it
                    latest = load_record(session_id)
                    holder = latest.get("stem") if use_stem else latest.get("video")
                    measured = stem if use_stem else record["video"]
                    if holder is not None and all(holder.get(k) == measured.get(k)
                                                  for k in ("name", "size", "version", "file")):
                        holder["loudness"] = reference
                        save_record(latest)
                job["phase"] = f"Measuring the {kind}"
                edit = load_record(session_id)["edit"]
                temp = folder / "loudness.partial.wav"
                try:
                    mix_edited(folder, {"edit": edit}, temp, 0.0)
                    dub = loudness.measure(temp, f"the {kind}")
                finally:
                    temp.unlink(missing_ok=True)
                gain, held = loudness.suggest_gain(reference["lufs"], dub["lufs"], dub["peak_db"])
                finish({"status": "done", "reference": "stem" if use_stem else "video",
                        "reference_lufs": reference["lufs"], "dub_lufs": dub["lufs"], "dub_peak_db": dub["peak_db"],
                        "gain_db": gain, "held_back": held, "base": edit["base"], "measured": time.time()})
            except loudness.LoudnessError as exc:
                finish({"status": "error", "error": str(exc)})
            except Exception as exc:   # disk full, unreadable audio: say so, never fail silently
                finish({"status": "error", "error": f"Measuring the loudness failed: {exc}"})
            finally:
                jobs.pop(key, None)

        threading.Thread(target=run, name=f"loud-{session_id[:8]}", daemon=True).start()
        return jsonify(loudness={"status": "measuring", "phase": job["phase"]}), 202

    @app.get("/session/<session_id>/normalize")
    def normalize_status(session_id):
        session_dir(session_id)
        with lock:
            return jsonify(loudness=public(load_record(session_id))["loudness"])

    @app.get("/session/<session_id>/audio.wav")
    def download_audio(session_id):
        """Every track (not the vocal stem) as edited, mixed into one WAV, with the loudness adjustment."""
        folder = session_dir(session_id)
        edited_record(session_id)
        with lock:
            session_lock = line_locks.setdefault(session_id, threading.Lock())
        if not session_lock.acquire(blocking=False):   # a track may be half rebuilt
            raise UploadError("A line is being updated. Download again when it has finished.", 409)
        try:
            record = load_record(session_id)
            temp = folder / "download.partial.wav"
            mix_edited(folder, record, temp, record["edit"].get("gain_db", 0.0))
            temp.replace(folder / "download.wav")
        finally:
            session_lock.release()
        title = record.get("title") or f"Episode {record['summary']['episode']}"
        name = re.sub(r"[^\w.-]+", "_", title).strip("_") or "audio"
        return send_file(folder / "download.wav", mimetype="audio/wav", as_attachment=True,
                         download_name=f"{name}_qc.wav", max_age=0)

    # ------------------------------------------------------------------ the original vocal stem
    def start_stem(session_id, source=None, drive_id=None):
        """Convert an uploaded stem, or fetch one from Drive first, in the background."""
        key = f"{session_id}:stem"
        job = {"phase": "fetching" if drive_id else "converting", "done": 0, "total": 0}
        jobs[key] = job
        folder = runtime / session_id

        def finish(**changes):
            try:
                with lock:
                    record = load_record(session_id)
                    record["stem"] = dict(record.get("stem") or {}, **changes)
                    save_record(record)
            except Exception:   # the session was deleted meanwhile
                pass

        def run():
            nonlocal source
            try:
                if drive_id:
                    source = folder / "stem-download"
                    drive.download(drive_id, source, progress=lambda done, total: job.update(done=done, total=total))
                    job.update(phase="converting")
                name = (load_record(session_id).get("stem") or {}).get("name", "vocal stem")
                duration = convert_stem(source, folder, name)
                finish(status="ready", duration_ms=duration, error=None, version=int(time.time()))
            except Exception as exc:  # unreadable audio, Drive refused, disk full: say so on the lane
                message = str(exc) if isinstance(exc, (AudioError, DriveError)) else f"Preparing the stem failed: {exc}"
                finish(status="error", error=message)
            finally:
                if source is not None:
                    Path(source).unlink(missing_ok=True)
                jobs.pop(key, None)

        threading.Thread(target=run, name=f"stem-{session_id[:8]}", daemon=True).start()

    def begin_stem(session_id, name, size, source):
        """Mark a new stem as being prepared; refuses while another one still is."""
        with lock:
            record = load_record(session_id)
            if f"{session_id}:stem" in jobs:
                raise UploadError("A vocal stem is still being prepared for this episode.", 409)
            for old in ("stem.wav", "stem_peaks.json"):
                (runtime / session_id / old).unlink(missing_ok=True)
            record["stem"] = {"name": name, "size": human_size(size) if size else "", "source": source,
                              "status": "fetching" if source == "drive" else "converting", "error": None}
            save_record(record)
            return record

    @app.get("/stems")
    def list_stems():
        """Vocal stems in the shared Drive folder, newest first, or why there are none."""
        if drive is None:
            return jsonify(configured=False, files=[])
        try:
            return jsonify(configured=True, files=drive.list_audio())
        except DriveError as exc:
            return jsonify(configured=True, files=[], error=str(exc))

    @app.post("/session/<session_id>/stem")
    def attach_stem(session_id):
        folder = session_dir(session_id)
        body = request.get_json(silent=True) if request.is_json else None
        if body is not None:                      # from Google Drive
            file_id = str(body.get("drive_id") or "")
            if drive is None:
                raise UploadError("Google Drive is not set up on this server.", 503)
            if not FILE_ID.fullmatch(file_id):
                raise UploadError("Choose a stem from the Drive list.")
            try:
                info = drive.describe(file_id)
            except DriveError as exc:
                raise UploadError(str(exc), 502) from None
            if not is_audio(info.get("name", ""), info.get("mimeType")):
                raise UploadError(f"{info.get('name')} is not an audio file.")
            size = int(info.get("size") or 0)
            if size > MAX_STEM_BYTES:
                raise UploadError(f"{info['name']} is larger than {MAX_STEM_BYTES // MB} MB.")
            if shutil.disk_usage(folder).free < 3 * size + FREE_SPACE_MARGIN:
                raise UploadError("Not enough free space on the server for this stem.", 507)
            record = begin_stem(session_id, info["name"], size, "drive")
            start_stem(session_id, drive_id=file_id)
            return jsonify(public(record)), 201

        upload = request.files.get("stem")
        if upload is None or not upload.filename:
            raise UploadError("Choose the vocal stem's audio file.")
        name = Path(upload.filename).name
        if not is_audio(name):
            raise UploadError(f"{name} is not an audio file. Use WAV, FLAC, MP3, M4A, AAC or OGG.")
        if shutil.disk_usage(folder).free < 3 * (request.content_length or 0) + FREE_SPACE_MARGIN:
            raise UploadError("Not enough free space on the server for this stem.", 507)
        if f"{session_id}:stem" in jobs:
            raise UploadError("A vocal stem is still being prepared for this episode.", 409)
        temp = folder / f"stem-upload{Path(name).suffix.lower()}"
        try:
            size = save_limited(upload, temp, MAX_STEM_BYTES, "vocal stem")
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
        record = begin_stem(session_id, name, size, "upload")
        start_stem(session_id, source=temp)
        return jsonify(public(record)), 201

    @app.delete("/session/<session_id>/stem")
    def remove_stem(session_id):
        folder = session_dir(session_id)
        if f"{session_id}:stem" in jobs:
            raise UploadError("The vocal stem is still being prepared. Remove it when it is ready.", 409)
        with lock:
            record = load_record(session_id)
            record["stem"] = None
            save_record(record)
        for old in ("stem.wav", "stem_peaks.json"):
            (folder / old).unlink(missing_ok=True)
        return jsonify(public(record))

    @app.get("/session/<session_id>/stem.wav")
    def stem_audio(session_id):
        path = session_dir(session_id) / "stem.wav"
        if not path.is_file():
            abort(404)
        return send_file(path, mimetype="audio/wav", conditional=True, max_age=0)

    @app.get("/session/<session_id>/stem_peaks.json")
    def stem_peaks(session_id):
        path = session_dir(session_id) / "stem_peaks.json"
        if not path.is_file():
            abort(404)
        return send_file(path, mimetype="application/json", max_age=0)

    @app.get("/session/<session_id>/peaks.json")
    def session_peaks(session_id):
        path = session_dir(session_id) / "peaks.json"
        if not path.is_file():
            abort(404)
        response = send_file(path, mimetype="application/json", max_age=0)
        response.headers["Cache-Control"] = "no-cache"
        return response

    return app


if __name__ == "__main__":
    app = create_app()
    app.run(host="127.0.0.1", port=int(os.environ.get("QUALITY_CHECK_PORT", "5072")),
            debug=False, threaded=True)
