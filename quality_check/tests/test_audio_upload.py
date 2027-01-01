"""Upload AD zip: the AD tool's ZIP (main and overlap tracks), with an optional script.

Run from the repository root: python -m unittest discover -s quality_check/tests -t . -v
"""

import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import time
import unittest
import wave
import zipfile

from quality_check.tests.helpers import ONE_EPISODE, workbook_bytes
from quality_check.tests.test_upload import make_client
from quality_check.uploaded_audio import common_title, track_labels, track_order, zip_kind

RATE = 24000


def track_wav(length_ms, sounds, rate=RATE, channels=1):
    """A WAV of silence with a 300 Hz tone in each ``(start_ms, end_ms)``, like an AD track."""
    frames = bytearray(length_ms * rate // 1000 * 2 * channels)
    for start, end in sounds:
        for i in range(start * rate // 1000, end * rate // 1000):
            value = struct.pack("<h", 9000 if (i * 300 * 2 // rate) % 2 else -9000)
            for c in range(channels):
                offset = (i * channels + c) * 2
                frames[offset:offset + 2] = value
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(bytes(frames))
    return out.getvalue()


# An AD script as the AD tool reads it: TCR IN, TCR OUT, narration; no header, no episode.
AD_SCRIPT = (
    "00:00:01:00,00:00:03:00,Rain falls on the city.\n"        # main, fits
    "00:00:05:00,00:00:06:00,Saraswati stands on the roof.\n"  # main, runs 1.5 s past TCR OUT
    "00:00:06:12,00:00:08:00,A car arrives.\n"                 # overlap 1 (main is still busy)
    "00:00:10:00,00:00:11:00,She turns away.\n"                # no audio anywhere
)
MAIN = [(1000, 2800), (5000, 7500)]
OVERLAP = [(6480, 7900)]


class AudioUploadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runtime = Path(self.tmp.name) / "runtime"
        self.client = make_client(self.runtime)

    @staticmethod
    def zip_of(files, name="Raktanchal_EP7_AD.zip"):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for member, body in files:
                archive.writestr(member, body)
        return name, out.getvalue()

    def start(self, files, script=None, script_name="ep7_ad.csv", zip_name="Raktanchal_EP7_AD.zip", **form):
        """Make the session; ``files`` are the ZIP's members (or a ready ``(name, bytes)`` ZIP)."""
        self.archive = files if isinstance(files, tuple) else self.zip_of(files, zip_name)
        data = {"source": "audio", "fps": "25", "zip_name": self.archive[0], "zip_size": str(len(self.archive[1])),
                **form}
        if script is not None:
            data["script"] = (io.BytesIO(script), script_name)
        return self.client.post("/sessions", data=data, content_type="multipart/form-data")

    def upload_all(self, record, _files=None):
        name, body = self.archive
        response = self.client.post(f"/session/{record['session_id']}/audio",
                                    data={"zip": (io.BytesIO(body), name)}, content_type="multipart/form-data")
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()

    def wait(self, sid, timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:
            record = self.client.get(f"/session/{sid}").get_json()
            if record["status"] not in ("dubbing", "uploading"):
                return record
            time.sleep(0.05)
        self.fail("the audio was not read in time")

    def ad_files(self):
        # Added overlap first on purpose: the lanes still put the main track first.
        return [("Raktanchal_EP7_overlap_1.wav", track_wav(12000, OVERLAP)),
                ("Raktanchal_EP7_main.wav", track_wav(12000, MAIN))]

    def test_ad_tool_tracks_with_its_script(self):
        files = self.ad_files()
        response = self.start(files, AD_SCRIPT.encode())
        self.assertEqual(response.status_code, 201, response.get_json())
        record = response.get_json()
        self.assertEqual((record["status"], record["zip"]["name"]), ("uploading", "Raktanchal_EP7_AD.zip"))
        record = self.wait(self.upload_all(record, files)["session_id"])
        self.assertEqual(record["status"], "dubbed", record.get("error"))
        self.assertEqual([f["label"] for f in record["files"]], ["Main", "Overlap 1"])
        self.assertEqual(record["title"], "Raktanchal_EP7")

        audio = record["audio"]
        self.assertEqual([t["character"] for t in audio["tracks"]], ["Main", "Overlap 1"])
        self.assertEqual([t["duration_ms"] for t in audio["tracks"]], [12000, 12000])
        lines = {line["row"]: line for line in audio["lines"]}
        self.assertEqual({r: (l["character"], l["char_index"]) for r, l in lines.items()},
                         {1: ("Main", 0), 2: ("Main", 0), 3: ("Overlap 1", 1), 4: ("Main", 0)})
        self.assertAlmostEqual(lines[1]["audio_start_ms"], 1000, delta=20)
        self.assertAlmostEqual(lines[1]["audio_end_ms"], 2800, delta=20)
        self.assertEqual(lines[1]["overrun_ms"], 0)
        self.assertAlmostEqual(lines[2]["overrun_ms"], 1500, delta=20)          # 7.5 s against TCR OUT 6.0 s
        self.assertAlmostEqual(lines[3]["audio_start_ms"], 6480, delta=20)
        self.assertTrue(lines[4]["silent"])
        self.assertFalse(lines[1]["silent"])
        warnings = " ".join(audio["warnings"])
        self.assertIn("1 line runs past its TCR OUT", warnings)
        self.assertIn("1 line has no sound", warnings)
        self.assertEqual(record["summary"]["lines"], 4)
        self.assertEqual([c["name"] for c in record["summary"]["characters"]], ["Main", "Overlap 1"])

        folder = self.runtime / record["session_id"]
        self.assertFalse((folder / "uploads").exists())        # the ZIP goes once its tracks are converted
        peaks = self.client.get(f"/session/{record['session_id']}/peaks.json").get_json()
        self.assertEqual(set(peaks["tracks"]), {"0", "1"})
        self.assertEqual(len(peaks["tracks"]["0"]), 1200)
        track = self.client.get(f"/session/{record['session_id']}/tracks/1.wav")
        self.assertEqual(track.status_code, 200)

        # Nothing can be changed or exported: the audio was made elsewhere.
        sid = record["session_id"]
        response = self.client.post(f"/session/{sid}/lines/1", json={"text": "Changed"})
        self.assertEqual(response.status_code, 409)
        self.assertIn("AD tool's tracks", response.get_json()["error"])
        self.assertEqual(self.client.get(f"/session/{sid}/export").status_code, 409)
        # Its pieces can still be edited: found to the sample, re-timed from the track itself.
        edit = self.client.get(f"/session/{sid}").get_json()["edit"]
        self.assertEqual(edit["rows"]["0"]["1"], [1000 * RATE // 1000, 2800 * RATE // 1000])
        self.assertEqual(edit["rows"]["0"]["2"], [5000 * RATE // 1000, 7500 * RATE // 1000])
        self.assertEqual(edit["rows"]["1"]["3"], [6480 * RATE // 1000, 7900 * RATE // 1000])
        response = self.client.post(f"/session/{sid}/renders", json={"track": 0, "row": 1, "speed": 1.25,
                                                                   "start": 24000, "end": 67200})
        self.assertEqual(response.status_code, 201, response.get_json())
        self.assertEqual(response.get_json()["render"]["source"], "track")

    def test_audio_without_a_script(self):
        files = [("audio/dub_mix.wav", track_wav(4000, [(500, 1500)])), ("__MACOSX/audio/._dub_mix.wav", b"x"),
                 ("readme.txt", b"hello")]
        record = self.wait(self.upload_all(self.start(files).get_json(), files)["session_id"])
        self.assertEqual(record["status"], "dubbed", record.get("error"))
        self.assertEqual((record["audio"]["lines"], record["script"], record["title"]), ([], None, "dub_mix"))
        self.assertEqual(record["audio"]["tracks"][0]["character"], "Dub mix")

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs FFmpeg")
    def test_stereo_mp3_and_other_rates_are_converted(self):
        wav = Path(self.tmp.name) / "stereo.wav"
        wav.write_bytes(track_wav(3000, [(1000, 2000)], rate=48000, channels=2))
        mp3 = Path(self.tmp.name) / "ep3_ravi.mp3"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(wav), str(mp3)], check=True)
        files = [("ep3_ravi.mp3", mp3.read_bytes()), ("ep3_kuhu.wav", wav.read_bytes())]
        record = self.wait(self.upload_all(self.start(files).get_json(), files)["session_id"])
        self.assertEqual(record["status"], "dubbed", record.get("error"))
        self.assertEqual([t["character"] for t in record["audio"]["tracks"]], ["Ravi", "Kuhu"])
        for i in (0, 1):
            with wave.open(str(self.runtime / record["session_id"] / "tracks" / f"{i}.wav")) as out:
                self.assertEqual((out.getnchannels(), out.getframerate(), out.getsampwidth()), (1, RATE, 2))

    def test_dubbing_workbook_puts_lines_on_their_characters_tracks(self):
        rows = [["1", 1, "00:00:01:00", "00:00:02:00", "KUHU", "voiceA", "Hello."],
                ["1", 2, "00:00:03:00", "00:00:04:00", "RAVI", "voiceB", "Hi."]]
        files = [("ep1_kuhu.wav", track_wav(5000, [(1000, 1900)])),
                 ("ep1_ravi.wav", track_wav(5000, [(3000, 3800)]))]
        response = self.start(files, workbook_bytes(rows), script_name="Show_EP1.xlsx")
        self.assertEqual(response.status_code, 201, response.get_json())
        self.assertEqual(response.get_json()["title"], "Episode 1")
        record = self.wait(self.upload_all(response.get_json(), files)["session_id"])
        lines = {line["row"]: line for line in record["audio"]["lines"]}
        self.assertEqual({r: (l["character"], l["char_index"]) for r, l in lines.items()},
                         {2: ("KUHU", 0), 3: ("RAVI", 1)})

    def test_bad_zips_are_refused_with_a_reason(self):
        self.assertIn("(.zip)", self.start(("tracks.rar", b"x")).get_json()["error"])
        self.assertIn("empty", self.start(("ad.zip", b"")).get_json()["error"])
        self.assertIn("larger than", self.client.post("/sessions", data={
            "source": "audio", "zip_name": "ad.zip", "zip_size": str(2 * 1024 ** 3)}).get_json()["error"])
        bad_script = self.start(self.ad_files(), b"no timecodes here", script_name="x.csv")
        self.assertEqual(bad_script.status_code, 400)
        self.assertIn("No timed lines", bad_script.get_json()["error"])
        self.assertFalse(self.runtime.exists() and any(self.runtime.iterdir()))   # nothing kept

        def fails_with(files, text):
            record = self.wait(self.upload_all(self.start(files).get_json())["session_id"])
            self.assertEqual(record["status"], "error")
            self.assertIn(text, record["error"])
        # A Dubbing Tool ZIP in the AD button, a ZIP with no audio, too many tracks, not a ZIP at all.
        fails_with([("processing_report.csv", "excel_row\n"), ("pass1/lines/a.wav", b"RIFF")], "Use Upload Dubbing zip")
        fails_with([("notes.txt", b"x")], "no audio files")
        fails_with([(f"t{i}.wav", b"RIFF") for i in range(9)], "at most 8")
        fails_with(("ad.zip", b"PK this is not a zip"), "not a ZIP")

    def test_unreadable_audio_reports_the_file_and_retry_works_after(self):
        files = [("main.wav", b"RIFF this is not audio at all")]
        record = self.wait(self.upload_all(self.start(files).get_json(), files)["session_id"])
        self.assertEqual(record["status"], "error")
        self.assertIn("main.wav", record["error"])
        # Retrying converts again (the ZIP is kept until conversion succeeds).
        sid = record["session_id"]
        self.zip_of([("main.wav", track_wav(1000, [(0, 500)]))])
        (self.runtime / sid / "uploads" / "upload.zip").write_bytes(self.zip_of([("main.wav", track_wav(1000, [(0, 500)]))])[1])
        self.assertEqual(self.client.post(f"/session/{sid}/retry").status_code, 200)
        self.assertEqual(self.wait(sid)["status"], "dubbed")

    def test_the_zip_is_checked_against_the_session(self):
        record = self.start(self.ad_files()).get_json()
        sid = record["session_id"]
        wrong = self.client.post(f"/session/{sid}/audio", data={"zip": (io.BytesIO(b"x"), "main.wav")},
                                 content_type="multipart/form-data")
        self.assertEqual(wrong.status_code, 400)
        self.assertEqual(self.client.post(f"/session/{sid}/retry").status_code, 409)   # still uploading
        self.assertEqual(self.client.get(f"/session/{sid}").get_json()["status"], "uploading")
        self.upload_all(record)
        again = self.client.post(f"/session/{sid}/audio", data={"zip": (io.BytesIO(self.archive[1]), "a.zip")},
                                 content_type="multipart/form-data")
        self.assertEqual(again.status_code, 409)
        self.assertEqual(self.wait(sid)["status"], "dubbed")

    def test_check_script_reads_both_layouts(self):
        check = lambda body, name: self.client.post(
            "/check-script", data={"source": "audio", "fps": "25", "script": (io.BytesIO(body), name)},
            content_type="multipart/form-data")
        summary = check(AD_SCRIPT.encode(), "ad.csv").get_json()["summary"]
        self.assertEqual((summary["kind"], summary["lines"], summary["last_end_tcr"]), ("ad", 4, "00:00:11:00"))
        with_header = ("TCR IN,TCR OUT,AD\n" + AD_SCRIPT).encode()
        self.assertEqual(check(with_header, "ad.csv").get_json()["summary"]["lines"], 4)
        summary = check(workbook_bytes(ONE_EPISODE), "dub.xlsx").get_json()["summary"]
        self.assertEqual((summary["kind"], summary["episode"], summary["lines"]), ("dub", "1", 5))
        bad = ("00:00:01:00,00:00:02:00,ok\n00:00:03:00,00:00:02:00,backwards\n").encode()
        self.assertIn("Row 2", check(bad, "ad.csv").get_json()["error"])


class ServerADRunTests(unittest.TestCase):
    """AD tool ZIPs left on the server (its output/<job>/audio_description.zip): listed, reviewed in place."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runtime = Path(self.tmp.name) / "runtime"
        self.ad_output = Path(self.tmp.name) / "ad_output"
        self.client = make_client(self.runtime, ad_output=self.ad_output)

    def ad_job(self, job_id, files, mtime=None, running=False):
        folder = self.ad_output / job_id
        folder.mkdir(parents=True)
        with zipfile.ZipFile(folder / "audio_description.zip", "w") as archive:
            for member, body in files:
                archive.writestr(member, body)
        if running:
            (folder / "clips").mkdir()
        if mtime:
            os.utime(folder / "audio_description.zip", (mtime, mtime))
        return job_id

    def test_listed_with_dubbing_runs_and_reviewed_without_upload(self):
        files = [("Raktanchal_EP7_main.wav", track_wav(12000, MAIN)),
                 ("Raktanchal_EP7_overlap_1.wav", track_wav(12000, OVERLAP))]
        self.ad_job("a1b2c3d4", files, mtime=2_000_000_000)
        self.ad_job("0f0f0f0f", [("Old_main.wav", track_wav(1000, []))], mtime=1_000_000_000)
        self.ad_job("deadbeef", files, running=True)                 # still writing: not listed
        (self.ad_output / "notes").mkdir()
        runs = self.client.get("/recent").get_json()["runs"]
        self.assertEqual([(r["kind"], r["id"], r["name"]) for r in runs],
                         [("ad", "a1b2c3d4", "Raktanchal_EP7"), ("ad", "0f0f0f0f", "Old")])
        details = self.client.get("/ad-runs/a1b2c3d4").get_json()
        self.assertEqual([t["label"] for t in details["tracks"]], ["Main", "Overlap 1"])
        self.assertEqual(self.client.get("/ad-runs/deadbeef").status_code, 404)
        self.assertEqual(self.client.get("/ad-runs/../x").status_code, 404)

        response = self.client.post("/sessions", data={"source": "audio", "fps": "25", "ad_run": "a1b2c3d4",
                                                       "script": (io.BytesIO(AD_SCRIPT.encode()), "ad.csv")},
                                    content_type="multipart/form-data")
        self.assertEqual(response.status_code, 201, response.get_json())
        self.assertEqual(response.get_json()["status"], "dubbing")              # no upload step
        sid = response.get_json()["session_id"]
        deadline = time.time() + 30
        while self.client.get(f"/session/{sid}").get_json()["status"] == "dubbing" and time.time() < deadline:
            time.sleep(0.05)
        record = self.client.get(f"/session/{sid}").get_json()
        self.assertEqual(record["status"], "dubbed", record.get("error"))
        self.assertEqual((record["zip"]["name"], record["audio"]["overrun_lines"]), ("Raktanchal_EP7.zip", 1))
        self.assertTrue((self.ad_output / "a1b2c3d4" / "audio_description.zip").is_file())   # the AD tool's copy stays


class NamingTests(unittest.TestCase):
    def test_zip_kind(self):
        self.assertEqual(zip_kind(["Show_main.wav", "Show_overlap_1.wav"]), "ad")
        self.assertEqual(zip_kind(["processing_report.csv", "pass2/lines/x.wav", "script.xlsx"]), "dub")
        self.assertEqual(zip_kind(["x/mix.mp3", "__MACOSX/x/._mix.mp3"]), "audio")
        self.assertEqual(zip_kind(["notes.txt", "__MACOSX/._a.wav"]), "")

    def test_labels_and_order(self):
        names = ["Show_EP7_overlap_2.wav", "Show_EP7_main.wav", "Show_EP7_overlap_1.wav"]
        self.assertEqual(track_order(names), [1, 2, 0])
        self.assertEqual(track_labels([names[i] for i in [1, 2, 0]]), ["Main", "Overlap 1", "Overlap 2"])
        self.assertEqual(track_labels(["ep1_kuhu.wav", "ep1_ravi.wav"]), ["Kuhu", "Ravi"])
        # An AD ZIP with no overlaps holds the main track alone; it is still labelled by role.
        self.assertEqual(track_labels(["Show_EP7_main.wav"]), ["Main"])
        self.assertEqual(common_title(["Show_EP7_main.wav"]), "Show_EP7")
        self.assertEqual(track_labels(["mix.wav", "mix.mp3"]), ["Mix", "Mix (2)"])
        self.assertEqual(common_title(["Show_EP7_main.wav"]), "Show_EP7")
        self.assertEqual(common_title(["a.wav", "b.wav"]), "")


if __name__ == "__main__":
    unittest.main()
