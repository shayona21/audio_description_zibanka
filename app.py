# app.py
# Flask web UI for the Audio Description tool
# Upload CSV/Excel → a ZIP of time-aligned WAV tracks: main + overlap tracks
# (overlaps fixed, see audio_overlap.py; tracks written by audio_builder.py)

import os
import re
import shutil
import time
import uuid
import threading
from pathlib import Path
from flask import Flask, render_template, request, jsonify, send_file
from dotenv import load_dotenv

from excel_parser import SUPPORTED_EXTENSIONS, detect_file_type, parse_file
from tts_client import (
    DEFAULT_LANGUAGE, DEFAULT_PROVIDER, DEFAULT_VOICE, DEFAULT_GOOGLE_VOICE,
    GOOGLE_VOICES, LANGUAGES_BY_PROVIDER, PROVIDERS, text_to_speech, write_pcm_wav,
    validate_language, validate_provider,
    validate_provider_api_key, validate_voice,
)
from audio_builder import write_track_files
from audio_overlap import MAX_FIX_SPEED, fix_overlaps
from audio_speed import adjust_audio_speed, check_speed_support
import audio_speed
from drive_upload import upload_to_drive

load_dotenv()

app = Flask(__name__)
from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
# ── Folders ──────────────────────────────────────────────────────────────────
BASE_DIR   = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
OUTPUT_DIR = BASE_DIR / "output"
UPLOAD_DIR.mkdir(exist_ok=True)
OUTPUT_DIR.mkdir(exist_ok=True)

# ── Job state tracker ─────────────────────────────────────────────────────────
# Stores progress for each running job so the browser can poll it
jobs = {}

# ── Guardrails: cleanup, disk space, concurrency ─────────────────────────────
# Finished and failed jobs (and uploaded scripts) are deleted after this long.
# 15 hours: jobs are often started at night and downloaded the next morning.
RUN_MAX_AGE_SECONDS = 15 * 60 * 60
CLEANUP_INTERVAL_SECONDS = 60 * 60
# Refuse to start a job the disk can't hold, rather than fail at the end after every
# TTS request has been paid for. Never start below MIN_FREE_BYTES.
MIN_FREE_BYTES = 2 * 1024 ** 3
GB = 1024 ** 3
BYTES_PER_MS = 48            # 24 kHz, mono, 16-bit WAV
SAFETY_MARGIN = 1.25
# At most this many jobs generate and build at once; others wait their turn.
MAX_CONCURRENT_JOBS = 2
job_slots = threading.BoundedSemaphore(MAX_CONCURRENT_JOBS)


class JobStopped(Exception):
    """The user pressed Stop; the job ends after the line it is on."""


def check_stop(job_id):
    if jobs[job_id].get("stop_requested"):
        raise JobStopped()


def estimate_job_bytes(duration_ms):
    """Peak disk a job needs: clips (at most the episode length), one loose track while
    it is written, and the ZIP (at most two uncompressed tracks), plus a margin."""
    return int(4 * duration_ms * BYTES_PER_MS * SAFETY_MARGIN)


def check_free_space(duration_ms=0):
    """Raise a clear error if the disk can't hold this job."""
    needed = max(estimate_job_bytes(duration_ms), MIN_FREE_BYTES)
    free = shutil.disk_usage(OUTPUT_DIR).free
    if free < needed:
        raise RuntimeError(
            f"Not enough server storage for this script: it needs about {needed / GB:.1f} GB "
            f"and {free / GB:.1f} GB is free. Please try again later or ask an admin to "
            "free up space."
        )


def _newest_mtime(path):
    """Newest modification time of a file, or of a folder and everything in it."""
    newest = path.stat().st_mtime
    if path.is_dir():
        for child in path.rglob("*"):
            try:
                newest = max(newest, child.stat().st_mtime)
            except FileNotFoundError:
                pass
    return newest


def remove_old_files(now=None):
    """Delete job folders, old-style output files and uploads older than RUN_MAX_AGE_SECONDS.

    Jobs that are still running or queued are never touched.
    """
    now = time.time() if now is None else now
    active = {job_id for job_id, job in list(jobs.items())
              if job.get("status") in ("running", "queued")}
    for folder in (OUTPUT_DIR, UPLOAD_DIR):
        for path in list(folder.iterdir()):
            job_id = path.name.split("_")[0].split(".")[0]
            if job_id in active:
                continue
            try:
                if now - _newest_mtime(path) <= RUN_MAX_AGE_SECONDS:
                    continue
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    path.unlink(missing_ok=True)
            except FileNotFoundError:
                continue
            if folder == OUTPUT_DIR and job_id in jobs:
                jobs.pop(job_id, None)   # its download is gone; forget the job too


def start_cleanup_thread():
    """Run the cleanup now and then every CLEANUP_INTERVAL_SECONDS, in the background."""
    def loop():
        while True:
            try:
                remove_old_files()
            except Exception as exc:   # never let cleanup take the app down
                print(f"[cleanup] {exc}")
            time.sleep(CLEANUP_INTERVAL_SECONDS)

    threading.Thread(target=loop, name="ad-cleanup", daemon=True).start()


if os.environ.get("AD_DISABLE_CLEANUP") != "1":
    start_cleanup_thread()


# ── Routes ───────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template(
        "index.html",
        providers=PROVIDERS,
        default_provider=DEFAULT_PROVIDER,
        default_voice=DEFAULT_VOICE,
        default_google_voice=DEFAULT_GOOGLE_VOICE,
        google_voices=GOOGLE_VOICES,
        languages=LANGUAGES_BY_PROVIDER[DEFAULT_PROVIDER],
        languages_by_provider=LANGUAGES_BY_PROVIDER,
        default_language=DEFAULT_LANGUAGE,
        max_speed_rate=audio_speed.MAX_SPEED_RATE,
        max_fix_speed=MAX_FIX_SPEED,
    )


@app.route("/upload", methods=["POST"])
def upload():
    """
    Receive an uploaded CSV or Excel file, process it in a background thread,
    and return a job_id the browser can use to poll progress.
    """

    if "file" not in request.files:
        return jsonify({"error": "No file uploaded"}), 400

    file = request.files["file"]
    requested_name = request.form.get("output_name", "").strip()
    try:
        selected_provider = validate_provider(
            request.form.get("provider", DEFAULT_PROVIDER).strip()
        )
        selected_voice = validate_voice(
            request.form.get("voice", "").strip(), selected_provider
        )
        selected_language = validate_language(
            request.form.get("language", DEFAULT_LANGUAGE).strip(),
            selected_provider,
        )
        validate_provider_api_key(selected_provider)
        speed = check_speed_support(request.form.get("speed", "1.00"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 503

    upload_extension = Path(file.filename or "").suffix.lower()
    if upload_extension not in SUPPORTED_EXTENSIONS:
        return jsonify({
            "error": "Please upload a CSV or Excel file (.csv, .xlsx, .xls, or .xlsm)"
        }), 400

    # Keep the user's name readable while removing characters that are unsafe
    # or invalid in filenames across common operating systems.
    if requested_name.lower().endswith((".wav", ".zip")):
        requested_name = requested_name.rsplit(".", 1)[0].strip()
    output_stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", requested_name).strip(" .")
    output_stem = output_stem[:120].rstrip(" .")

    if not output_stem:
        return jsonify({"error": "Please enter an output file name"}), 400

    download_name = f"{output_stem}.zip"

    # Refuse at once if the disk is already nearly full (the job re-checks with the
    # script's real length before any TTS request).
    try:
        check_free_space()
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 507

    # Save the uploaded file with a unique name
    job_id   = uuid.uuid4().hex[:8]
    upload_path = UPLOAD_DIR / f"{job_id}{upload_extension}"
    file.save(upload_path)

    # Initialize job state
    jobs[job_id] = {
        "status":   "running",
        "progress": [],
        "total":    0,
        "current":  0,
        "output":   None,
        "download_name": download_name,
        "output_stem": output_stem,
        "provider": selected_provider,
        "voice": selected_voice,
        "language": selected_language,
        "speed": speed,
        "error":    None,
        "stop_requested": False,
        "drive_link": None,
    }

    # Start processing in a background thread so the browser doesn't time out
    thread = threading.Thread(
        target=process_job,
        args=(job_id, str(upload_path), selected_voice, speed),
        kwargs={"language": selected_language, "provider": selected_provider},
        daemon=True
    )
    thread.start()

    return jsonify({"job_id": job_id, "download_name": download_name})


@app.route("/status/<job_id>")
def status(job_id):
    """
    Return the current status of a job.
    The browser polls this every 2 seconds to update the progress log.
    """

    if job_id not in jobs:
        return jsonify({"error": "Job not found"}), 404

    return jsonify(jobs[job_id])


@app.route("/stop/<job_id>", methods=["POST"])
def stop(job_id):
    """
    Stop a running or queued job. The job checks this flag before every TTS
    request and between build steps, so it ends within one line.
    """

    if job_id not in jobs:
        return jsonify({"error": "Job not found"}), 404
    if jobs[job_id]["status"] not in ("running", "queued"):
        return jsonify({"error": "This job is not running"}), 409
    if not jobs[job_id].get("stop_requested"):
        jobs[job_id]["stop_requested"] = True
        log(job_id, "Stop requested. Stopping after the current line...")
    return jsonify({"ok": True})


@app.route("/download/<job_id>")
def download(job_id):
    """
    Download the finished ZIP of tracks.
    """

    if job_id not in jobs:
        return jsonify({"error": "Job not found"}), 404

    output_path = jobs[job_id].get("output")

    if not output_path or not os.path.exists(output_path):
        return jsonify({"error": "Output file not ready"}), 404

    return send_file(
        output_path,
        as_attachment=True,
        download_name=jobs[job_id]["download_name"],
        mimetype="application/zip",
    )


# ── Background processing ─────────────────────────────────────────────────────

def process_job(job_id, upload_path, voice=None, speed=1.0,
                language=DEFAULT_LANGUAGE, provider=DEFAULT_PROVIDER):
    """
    Full pipeline: parse CSV/Excel → TTS (clips on disk) → place lines on tracks
    → write tracks → ZIP
    Runs in a background thread. Updates jobs[job_id] as it goes.
    """

    def report(message):
        """Send a processing message to both the browser job log and terminal."""
        log(job_id, message)

    job_dir = OUTPUT_DIR / job_id   # this job's clips, tracks and final download
    slot_held = False
    try:
        provider = validate_provider(provider)
        voice = validate_voice(voice, provider)
        language = validate_language(language, provider)
        validate_provider_api_key(provider)
        log(job_id, f"Narration language: {language}")
        log(job_id, f"TTS provider: {PROVIDERS[provider]}")
        speed = check_speed_support(speed)
        log(job_id, f"Speed dial: {speed:.2f}x (pitch preserved)")
        # Step 1: Detect and parse the uploaded tabular file.
        file_type = detect_file_type(upload_path)
        log(job_id, f"Parsing {file_type.upper()} file...")
        rows = parse_file(upload_path, progress_callback=report)
        # The client's file is used as given; only the order is sorted here, by
        # start timecode (rows with the same start keep their order in the file).
        rows = sorted(rows, key=lambda row: row["start_ms"])
        jobs[job_id]["total"] = len(rows)
        log(job_id, f"Found {len(rows)} AD rows.")
        Path(upload_path).unlink(missing_ok=True)   # the rows are read; the copy isn't needed
        duration_ms = max(row["end_ms"] for row in rows) + 5000

        # Wait for a free slot: at most MAX_CONCURRENT_JOBS jobs build at once.
        check_stop(job_id)
        if not job_slots.acquire(blocking=False):
            jobs[job_id]["status"] = "queued"
            log(job_id, "Queued, waiting for a free slot (other jobs are running)...")
            # Wake up every few seconds so a queued job can also be stopped.
            while not job_slots.acquire(timeout=3):
                check_stop(job_id)
            slot_held = True
            check_stop(job_id)
            jobs[job_id]["status"] = "running"
            log(job_id, "Slot free, starting.")
        slot_held = True

        # Check the disk before any TTS request is paid for.
        check_free_space(duration_ms)

        # Step 2: Convert each row to speech. Each clip is written to disk as soon
        # as it arrives (output/<job_id>/clips/0001.wav, ...), so memory holds only
        # file paths, never the audio of the whole script.
        job_dir.mkdir(parents=True, exist_ok=True)
        clips_dir = job_dir / "clips"
        clips_dir.mkdir(exist_ok=True)
        log(job_id, f"Converting rows to speech via {PROVIDERS[provider]} (voice: {voice})...")
        clip_paths = []
        for i, row in enumerate(rows):
            check_stop(job_id)   # before every paid TTS request
            jobs[job_id]["current"] = i + 1
            log(job_id, f"Row {i + 1}/{len(rows)}: {row['text'][:50]}...")

            pcm_bytes = text_to_speech(
                row["text"], voice=voice, language=language, provider=provider
            )
            clip_path = write_pcm_wav(pcm_bytes, clips_dir / f"{i + 1:04d}.wav")
            del pcm_bytes   # release this clip's audio before requesting the next one
            clip_paths.append(adjust_audio_speed(clip_path, speed))

        check_stop(job_id)
        # Step 3: Fix overlaps (speed up below MAX_FIX_SPEED, else move the line,
        # unchanged, to an overlap track). Every line keeps its start timecode.
        placements = fix_overlaps(rows, clip_paths, progress_callback=report)

        check_stop(job_id)
        # Step 4: Write each track that holds a line (main only, if nothing overlapped)
        # to disk as a stream and package them in a ZIP.
        # Tracks keep a 5 s buffer after the last end timecode (duration_ms, above)
        # and are extended if needed so no speech is cut off.
        output_path = write_track_files(
            placements, duration_ms, job_dir, progress_callback=report,
            name_prefix=jobs[job_id].get("output_stem", ""),
        )

        # Step 5: Copy the ZIP to Google Drive (skipped if Drive is not configured).
        # A failed upload is logged; the ZIP stays downloadable here either way.
        drive_link = upload_to_drive(
            output_path, tool="AD Tool",
            file_name=jobs[job_id]["download_name"], log=report,
        )
        jobs[job_id]["drive_link"] = drive_link

        # Mark job as done
        jobs[job_id]["status"] = "done"
        jobs[job_id]["output"] = str(output_path)
        log(job_id, "Complete! Your audio description tracks are ready.")

    except JobStopped:
        # Same clean-up as a failed job: nothing from a stopped job is kept.
        shutil.rmtree(job_dir, ignore_errors=True)
        jobs[job_id]["status"] = "stopped"
        log(job_id, "Stopped. Nothing was kept from this job.")

    except Exception as e:
        # A failed job keeps nothing on disk: its clips and partial tracks are removed.
        shutil.rmtree(job_dir, ignore_errors=True)
        jobs[job_id]["status"] = "error"
        jobs[job_id]["error"]  = str(e)
        log(job_id, f"Error: {e}")

    finally:
        Path(upload_path).unlink(missing_ok=True)   # never keep the uploaded script
        if slot_held:
            job_slots.release()


def log(job_id, message):
    """
    Append a message to the job's progress log.
    """
    jobs[job_id]["progress"].append(message)
    print(f"[{job_id}] {message}")


# ── Run ───────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5070, debug=False, threaded=True)
