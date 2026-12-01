# main.py
# Command-line version of the AD pipeline (the website uses app.py):
# 1. Parse the CSV/Excel script
# 2. Convert each row to speech via the selected TTS provider (each clip saved to disk)
# 3. Place each line at its start timecode: main track, or an overlap track
# 4. Write the tracks and package them in a ZIP

import shutil
import tempfile
import time
from pathlib import Path

from dotenv import load_dotenv

from audio_builder import write_track_files
from audio_overlap import fix_overlaps
from audio_speed import adjust_audio_speed, check_speed_support
from excel_parser import parse_file
from tts_client import (
    DEFAULT_LANGUAGE, DEFAULT_PROVIDER, text_to_speech, validate_language,
    validate_provider, write_pcm_wav,
)

load_dotenv()


def run(excel_path, output_path="output_AD.zip", speed=1.0,
        language=DEFAULT_LANGUAGE, provider=DEFAULT_PROVIDER):
    """Full pipeline: Excel/CSV → ZIP of time-aligned WAV tracks."""
    provider = validate_provider(provider)
    language = validate_language(language, provider)
    speed = check_speed_support(speed)

    print("Step 1: Parsing CSV or Excel AD...")
    rows = sorted(parse_file(excel_path), key=lambda row: row["start_ms"])
    duration_ms = max(row["end_ms"] for row in rows) + 5000   # 5 s buffer at the end
    print(f"Episode duration: {duration_ms / 1000 / 60:.1f} minutes")

    with tempfile.TemporaryDirectory(prefix="ad-") as work:
        job_dir = Path(work)
        clips_dir = job_dir / "clips"
        clips_dir.mkdir()

        print(f"\nStep 2: Converting {len(rows)} rows to speech...")
        clip_paths = []
        for i, row in enumerate(rows):
            print(f"  Row {row['row_number']} ({i + 1}/{len(rows)}): {row['text'][:40]}...")
            pcm_bytes = text_to_speech(row["text"], language=language, provider=provider)
            clip_path = write_pcm_wav(pcm_bytes, clips_dir / f"{i + 1:04d}.wav")
            del pcm_bytes
            clip_paths.append(adjust_audio_speed(clip_path, speed))
            time.sleep(0.1)

        print("\nStep 3: Placing lines on tracks...")
        placements = fix_overlaps(rows, clip_paths)

        print("\nStep 4: Writing tracks...")
        stem = Path(output_path).stem
        zip_path = write_track_files(placements, duration_ms, job_dir, name_prefix=stem)
        shutil.move(str(zip_path), output_path)

    print(f"\nComplete! Output saved to {output_path}")


if __name__ == "__main__":
    run("raktanchal_s3_ep7_ad.csv")
