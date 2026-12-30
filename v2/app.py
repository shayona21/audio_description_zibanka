"""Independent local Flask app. Run from the repository: python -m v2.app."""

import io
import json
import os
from pathlib import Path
import re
import shutil
import threading
import time
import uuid

from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request, send_file
from openpyxl import Workbook

from .excel_parser import SUPPORTED_FPS, TEMPLATE_HEADERS, parse_excel
from .audio_speed import check_ffmpeg
from .exporter import safe_component
from .drive_upload import upload_to_drive
from .pipeline import RunStopped, run_pipeline
from .rewrite import GeminiRewriter
from .tts_client import ElevenLabsClient


RUN_RECORD = "run.json"
JOB_ID = re.compile(r"[0-9a-f]{32}")

RUN_MAX_AGE_SECONDS = 15 * 60 * 60     # runs started at night are downloaded the next morning
CLEANUP_INTERVAL_SECONDS = 60 * 60

MIN_FREE_BYTES = 2 * 1024 ** 3
GB = 1024 ** 3
BYTES_PER_MS = 48            # 24 kHz, mono, 16-bit WAV
SIZE_SAFETY = 1.25           # lines can run past TCR OUT, so tracks can end later than the script


def estimate_run_bytes(rows):
    """Peak disk use of one run. Tracks are streamed into the ZIP one at a time (pipeline.py), so the
    peak is: every line clip (uncompressed, in the work folder: pass 1, the pass 1.5 working copy and
    pass 2), one full-length track being built, and the ZIP. In the ZIP, a track's silence compresses
    to almost nothing, so the ZIP is counted as its speech only, uncompressed: both passes' lines plus
    the same speech in both passes' tracks."""
    episode_end = {}
    for row in rows:
        episode_end[row.episode] = max(episode_end.get(row.episode, 0), row.end_ms)
    lines_ms = sum(row.end_ms - row.start_ms for row in rows)
    work_files = 3 * lines_ms                 # pass 1, pass 1.5 working copy and pass 2 line clips
    one_track = max(episode_end.values(), default=0)
    archive = 2 * 2 * lines_ms                # lines + their speech in tracks, both passes
    return int((work_files + one_track + archive) * BYTES_PER_MS * SIZE_SAFETY)


def remove_old_runs(runtime, jobs, max_age=RUN_MAX_AGE_SECONDS):
    """Delete run folders older than ``max_age`` that are not running. Returns how many were removed."""
    if not runtime.is_dir():
        return 0
    cutoff = time.time() - max_age
    removed = 0
    for folder in runtime.iterdir():
        if not (folder.is_dir() and JOB_ID.fullmatch(folder.name)):
            continue
        if jobs.get(folder.name, {}).get("status") == "running":
            continue
        try:
            newest = max([folder.stat().st_mtime] + [f.stat().st_mtime for f in folder.iterdir()])
        except OSError:
            continue
        if newest < cutoff:
            shutil.rmtree(folder, ignore_errors=True)
            jobs.pop(folder.name, None)
            removed += 1
    return removed


def start_cleanup_thread(cleanup, interval=CLEANUP_INTERVAL_SECONDS):
    """Run ``cleanup`` now and then every ``interval`` seconds, so old files go even when nobody uploads."""
    def loop():
        while True:
            try:
                cleanup()
            except Exception as exc:  # never let cleanup take the app down
                print(f"Cleanup failed: {exc}", flush=True)
            time.sleep(interval)
    threading.Thread(target=loop, name="runtime-cleanup", daemon=True).start()


def write_run_record(job_dir, record):
    temp = job_dir / (RUN_RECORD + ".partial")
    temp.write_text(json.dumps(record, indent=1), encoding="utf-8")
    temp.replace(job_dir / RUN_RECORD)


def create_app(config=None):
    load_dotenv(Path(__file__).with_name(".env"))
    app = Flask(__name__)
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
    app.config.update(MAX_CONTENT_LENGTH=20 * 1024 * 1024,
                      RUNTIME_DIR=Path(__file__).with_name("runtime"))
    if config:
        app.config.update(config)
    runtime = Path(app.config["RUNTIME_DIR"])
    jobs = {}
    app.extensions["ad_v2_jobs"] = jobs

    def cleanup():
        removed = remove_old_runs(runtime, jobs)
        if removed:
            print(f"Removed {removed} run folder(s) older than {RUN_MAX_AGE_SECONDS // 3600} hours", flush=True)

    if not app.config.get("TESTING"):
        start_cleanup_thread(cleanup)

    @app.get("/")
    def index():
        return render_template("index.html", frame_rates=SUPPORTED_FPS)

    @app.get("/template")
    def template():
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Dubbed dialogue"
        sheet.append(TEMPLATE_HEADERS)
        sheet.freeze_panes = "A2"
        for column in "ABCDEFGH":
            sheet.column_dimensions[column].width = 24 if column != "G" else 60
        buffer = io.BytesIO()
        workbook.save(buffer)
        workbook.close()
        buffer.seek(0)
        return send_file(buffer, as_attachment=True, download_name="AD_v2_template.xlsx",
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    @app.errorhandler(413)
    def too_large(_error):
        return jsonify(error="Workbook is too large; maximum upload size is 20 MB"), 413

    @app.post("/upload")
    def upload():
        file = request.files.get("file")
        if file is None or Path(file.filename or "").suffix.lower() != ".xlsx":
            return jsonify(error="Please upload an .xlsx workbook"), 400
        try:
            fps = int(request.form.get("fps", "25"))
            if fps not in SUPPORTED_FPS:
                raise ValueError("Unsupported frame rate")
            check_ffmpeg()  # pass 2 fits every line to its slot with FFmpeg
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except RuntimeError as exc:
            return jsonify(error=str(exc)), 503
        output_name = request.form.get("output_name", "AD_v2_output").strip()
        if output_name.lower().endswith(".zip"):
            output_name = output_name[:-4].strip()
        if not output_name:
            return jsonify(error="Please enter an output file name"), 400
        download_name = safe_component(output_name) + ".zip"
        cleanup()
        job_id = uuid.uuid4().hex
        job_dir = runtime / job_id
        job_dir.mkdir(parents=True)
        upload_path = job_dir / "input.xlsx"
        file.save(upload_path)
        sheet_name = request.form.get("sheet", "").strip() or None
        try:
            rows = parse_excel(upload_path, fps=fps, sheet_name=sheet_name)
        except Exception as exc:
            upload_path.unlink(missing_ok=True)
            job_dir.rmdir()
            return jsonify(error=f"Workbook validation failed: {exc}"), 400
        free = shutil.disk_usage(runtime).free
        needed = max(app.config.get("MIN_FREE_BYTES", MIN_FREE_BYTES), estimate_run_bytes(rows))
        if free < needed:
            upload_path.unlink(missing_ok=True)
            job_dir.rmdir()
            return jsonify(error=f"Not enough server storage for this script: it needs about "
                                 f"{needed / GB:.1f} GB and {free / GB:.1f} GB is free. Split the script "
                                 "into smaller files (e.g. one episode each) or ask an admin to free space."), 507
        try:
            synthesize = app.config.get("SYNTHESIZE")
            if synthesize is None:
                synthesize = ElevenLabsClient()
            rewrite = app.config.get("REWRITE")
            if rewrite is None:
                rewrite = GeminiRewriter()   # pass 1.5; a missing GEMINI_API_KEY is reported before any request
        except ValueError as exc:
            upload_path.unlink(missing_ok=True)
            job_dir.rmdir()
            return jsonify(error=str(exc)), 503
        jobs[job_id] = {"status": "running", "progress": [], "error": None,
                        "rows": len(rows), "tracks": len({row.group for row in rows}),
                        "percent": 0, "phase": "Generating audio",
                        "download_name": download_name, "stop_requested": False, "drive_link": None}
        # Run details on disk, so the Dubbing Quality Check can list and import finished runs.
        record = {"download_name": download_name, "created": time.time(), "fps": fps,
                  "sheet": sheet_name, "rows": len(rows), "status": "running"}
        write_run_record(job_dir, record)

        def process():
            try:
                summary = run_pipeline(upload_path, job_dir / "AD_v2_output.zip",
                                       fps=fps, sheet_name=sheet_name, synthesize=synthesize, rewrite=rewrite,
                                       progress=jobs[job_id]["progress"].append,
                                       progress_state=lambda state: jobs[job_id].update(state),
                                       should_stop=lambda: jobs[job_id]["stop_requested"])
                jobs[job_id].update({key: summary[key] for key in (
                                        "flagged_rows", "fitted_rows", "rewritten_rows", "manual_review_rows", "skipped_rows",
                                        "overrun_rows", "success_percent", "success")})
                # Copy the ZIP to Google Drive (skipped if Drive is not configured; a failed upload
                # is logged and the ZIP stays downloadable here).
                jobs[job_id].update(phase="Uploading to Google Drive")
                jobs[job_id]["drive_link"] = upload_to_drive(
                    job_dir / "AD_v2_output.zip", tool="Dubbing Tool", file_name=download_name,
                    log=jobs[job_id]["progress"].append)
                jobs[job_id].update(status="done", percent=100, phase="Complete")
                write_run_record(job_dir, dict(record, status="done", finished=time.time(),
                                               episodes=sorted({row.episode for row in rows})))
            except RunStopped:
                # Nothing from a stopped run is kept (the work folder and partial ZIP are already gone).
                (job_dir / "input.xlsx").unlink(missing_ok=True)
                jobs[job_id]["progress"].append("Stopped. Nothing was kept from this run.")
                jobs[job_id].update(status="stopped", phase="Stopped")
                write_run_record(job_dir, dict(record, status="stopped"))
            except Exception as exc:
                jobs[job_id].update(error=str(exc), status="error")
                write_run_record(job_dir, dict(record, status="error", error=str(exc)))

        threading.Thread(target=process, daemon=True).start()
        return jsonify(job_id=job_id, download_name=download_name), 202

    @app.get("/status/<job_id>")
    def status(job_id):
        if job_id not in jobs:
            return jsonify(error="Job not found"), 404
        return jsonify(jobs[job_id])

    @app.post("/stop/<job_id>")
    def stop(job_id):
        if job_id not in jobs:
            return jsonify(error="Job not found"), 404
        if jobs[job_id]["status"] != "running":
            return jsonify(error="This job is not running"), 409
        if not jobs[job_id]["stop_requested"]:
            jobs[job_id]["stop_requested"] = True
            jobs[job_id]["progress"].append("Stop requested. Stopping after the current line...")
        return jsonify(ok=True)

    @app.get("/download/<job_id>")
    def download(job_id):
        if job_id not in jobs:
            return jsonify(error="Job not found"), 404
        if jobs[job_id]["status"] != "done":
            return jsonify(error="Output is not ready"), 409
        return send_file((runtime / job_id / "AD_v2_output.zip").resolve(),
                         as_attachment=True, download_name=jobs[job_id]["download_name"],
                         mimetype="application/zip")

    return app


if __name__ == "__main__":
    app = create_app()
    app.run(host="127.0.0.1", port=int(os.environ.get("AD_V2_PORT", "5071")),
            debug=False, threaded=True)
