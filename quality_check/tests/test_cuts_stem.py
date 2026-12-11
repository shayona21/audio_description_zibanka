"""Scissor cuts (saved, mixed into one WAV, applied in the export) and the original vocal stem
(uploaded, or picked from Google Drive).

Run from the repository root: python -m unittest discover -s quality_check/tests -t . -v
"""

import io
import json
import os
from array import array
from pathlib import Path
import tempfile
import time
import unittest
import wave
import zipfile

from quality_check import cuts as cutting
from quality_check.tests.helpers import ONE_EPISODE, dub_zip
from quality_check.tests.test_audio_upload import AD_SCRIPT, MAIN, OVERLAP, track_wav
from quality_check.tests.test_upload import make_client

RATE = 24000


def samples(path_or_bytes):
    source = io.BytesIO(path_or_bytes) if isinstance(path_or_bytes, bytes) else str(path_or_bytes)
    with wave.open(source, "rb") as wav:
        data = array("h")
        data.frombytes(wav.readframes(wav.getnframes()))
        return data, wav.getframerate()


def loud(data, rate, start_ms, end_ms):
    """Peak sample in a window."""
    window = data[start_ms * rate // 1000:end_ms * rate // 1000]
    return max((abs(v) for v in window), default=0)


class FakeDrive:
    """Stands in for DriveClient: two stems in the folder."""

    def __init__(self, body):
        self.body = body
        self.files = [{"id": "stemAAAAAAAAAAAA", "name": "Raktanchal_EP7_vocals.wav", "size": len(body),
                       "modified": "2026-12-11T10:00:00Z"},
                      {"id": "musicBBBBBBBBBBB", "name": "Raktanchal_EP7_no_vocals.wav", "size": len(body),
                       "modified": "2026-12-11T09:00:00Z"}]

    def list_audio(self):
        return self.files

    def describe(self, file_id):
        found = next((f for f in self.files if f["id"] == file_id), None)
        if found is None:
            from quality_check.stem import DriveError
            raise DriveError("The stems folder was not found.")
        return {"id": file_id, "name": found["name"], "mimeType": "audio/wav", "size": str(found["size"])}

    def download(self, file_id, target, progress=lambda done, total: None):
        Path(target).write_bytes(self.body)
        progress(len(self.body), len(self.body))
        return self.describe(file_id)["name"]


class Base(unittest.TestCase):
    drive = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runtime = Path(self.tmp.name) / "runtime"
        self.v2_runtime = Path(self.tmp.name) / "v2_runtime"
        self.client = make_client(self.runtime, v2_runtime=self.v2_runtime)
        if self.drive is not None:
            from quality_check.app import create_app
            from quality_check.tests.test_upload import fake_voice
            self.client = create_app({"RUNTIME_DIR": self.runtime, "TESTING": True, "SYNTHESIZE": fake_voice,
                                      "V2_RUNTIME_DIR": self.v2_runtime, "AD_OUTPUT_DIR": Path(self.tmp.name) / "ad",
                                      "DRIVE_CLIENT": self.drive}).test_client()

    def wait(self, sid, done=lambda r: r["status"] not in ("dubbing", "uploading"), timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:
            record = self.client.get(f"/session/{sid}").get_json()
            if done(record):
                return record
            time.sleep(0.05)
        self.fail("timed out")

    def ad_session(self, script=True):
        """An AD zip session (main + overlap 1), reviewed and ready."""
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("Raktanchal_EP7_main.wav", track_wav(12000, MAIN))
            z.writestr("Raktanchal_EP7_overlap_1.wav", track_wav(12000, OVERLAP))
        body = archive.getvalue()
        data = {"source": "audio", "fps": "25", "zip_name": "Raktanchal_EP7_AD.zip", "zip_size": str(len(body))}
        if script:
            data["script"] = (io.BytesIO(AD_SCRIPT.encode()), "ad.csv")
        record = self.client.post("/sessions", data=data, content_type="multipart/form-data").get_json()
        sid = record["session_id"]
        self.client.post(f"/session/{sid}/audio", data={"zip": (io.BytesIO(body), "ad.zip")},
                         content_type="multipart/form-data")
        record = self.wait(sid)
        self.assertEqual(record["status"], "dubbed", record.get("error"))
        return sid

    def save_cuts(self, sid, cuts):
        return self.client.post(f"/session/{sid}/cuts", json=cuts)


class CutTests(Base):
    def test_cuts_are_validated_and_saved(self):
        sid = self.ad_session()
        self.assertEqual(self.client.get(f"/session/{sid}").get_json()["cuts"], {"points": [], "deleted": []})
        cuts = {"points": [{"track": 0, "ms": 2000}, {"track": 0, "ms": 1500}],
                "deleted": [{"track": 0, "start_ms": 1500, "end_ms": 2000.4}]}
        response = self.save_cuts(sid, cuts)
        self.assertEqual(response.status_code, 200, response.get_json())
        saved = self.client.get(f"/session/{sid}").get_json()["cuts"]
        self.assertEqual(saved["points"], [{"track": 0, "ms": 1500}, {"track": 0, "ms": 2000}])
        self.assertEqual(saved["deleted"], [{"track": 0, "start_ms": 1500, "end_ms": 2000}])
        for bad, text in ((
                {"points": [{"track": 5, "ms": 10}]}, "not in this episode"),
                ({"deleted": [{"track": 0, "start_ms": 900, "end_ms": 800}]}, "end after"),
                ({"points": [{"track": 0, "ms": -5}]}, "outside"),
                ({"points": "x"}, "lists")):
            response = self.save_cuts(sid, bad)
            self.assertEqual(response.status_code, 400)
            self.assertIn(text, response.get_json()["error"])

    def test_one_file_download_mixes_tracks_and_silences_deleted_pieces(self):
        sid = self.ad_session()
        whole, rate = samples(self.client.get(f"/session/{sid}/audio.wav").data)
        self.assertEqual((rate, len(whole)), (RATE, 12 * RATE))
        self.assertGreater(loud(whole, rate, 1200, 1800), 8000)        # main's first line
        self.assertGreater(loud(whole, rate, 6600, 7400), 8000)        # main and overlap together
        self.assertEqual(loud(whole, rate, 3500, 4500), 0)             # nothing there

        # Split main's first line at 1.5 s and 2.0 s and delete the middle piece.
        self.save_cuts(sid, {"points": [{"track": 0, "ms": 1500}, {"track": 0, "ms": 2000}],
                             "deleted": [{"track": 0, "start_ms": 1500, "end_ms": 2000}]})
        response = self.client.get(f"/session/{sid}/audio.wav")
        self.assertEqual(response.headers["Content-Disposition"], "attachment; filename=Raktanchal_EP7_qc.wav")
        cut, rate = samples(response.data)
        self.assertEqual(loud(cut, rate, 1510, 1990), 0)               # silenced
        self.assertGreater(loud(cut, rate, 1200, 1490), 8000)          # before the piece
        self.assertGreater(loud(cut, rate, 2010, 2700), 8000)          # after it
        self.assertLess(loud(cut, rate, 1497, 1500), 9000 * 0.8)       # fades out, no click
        self.assertEqual(cut[RATE * 7], whole[RATE * 7])               # the rest untouched

    def test_stem_is_never_in_the_download(self):
        sid = self.ad_session(script=False)
        before = self.client.get(f"/session/{sid}/audio.wav").data
        stem = track_wav(12000, [(3000, 5000)])
        self.client.post(f"/session/{sid}/stem", data={"stem": (io.BytesIO(stem), "ep7_vocals.wav")},
                         content_type="multipart/form-data")
        self.wait(sid, lambda r: r["stem"]["status"] == "ready")
        self.assertEqual(self.client.get(f"/session/{sid}/audio.wav").data, before)

    def test_silence_helper_handles_chunk_edges(self):
        rate = 1000
        data = array("h", [1000] * 100).tobytes()
        # A piece 40..60 ms seen from a chunk that starts at frame 50: only its second half is in it.
        out = array("h")
        out.frombytes(cutting._silence(data, 50, [(40, 60)], rate))
        self.assertEqual(list(out[:10]), [0] * 10)
        self.assertEqual(out[20], 1000)
        self.assertEqual(cutting.deleted_ranges({"points": [], "deleted": [
            {"track": 0, "start_ms": 100, "end_ms": 200}, {"track": 0, "start_ms": 205, "end_ms": 300},
            {"track": 1, "start_ms": 0, "end_ms": 50}]}, 0), [(100, 300)])
        cuts = {"points": [{"track": 0, "ms": 150}, {"track": 1, "ms": 150}],
                "deleted": [{"track": 0, "start_ms": 100, "end_ms": 200}, {"track": 0, "start_ms": 900, "end_ms": 950}]}
        self.assertEqual(cutting.prune(cuts, {0}, [(120, 400)]),
                         {"points": [{"track": 1, "ms": 150}], "deleted": [{"track": 0, "start_ms": 900, "end_ms": 950}]})


class DubbingCutTests(Base):
    def server_run(self):
        run_id = os.urandom(16).hex()
        folder = self.v2_runtime / run_id
        folder.mkdir(parents=True)
        (folder / "AD_v2_output.zip").write_bytes(dub_zip(self.tmp.name, ONE_EPISODE, name=f"{run_id}.zip"))
        (folder / "run.json").write_text(json.dumps({"download_name": "Show.zip", "created": 1, "finished": 2,
                                                     "fps": 25, "rows": 5, "status": "done", "episodes": ["1"]}))
        return run_id

    def test_export_tracks_carry_the_cuts_and_line_changes_drop_them(self):
        response = self.client.post("/sessions", data={"source": "v2", "run": self.server_run(), "episode": "1"},
                                    content_type="multipart/form-data")
        sid = response.get_json()["session_id"]
        record = self.wait(sid)
        self.assertEqual(record["status"], "dubbed", record.get("error"))
        self.client.post(f"/session/{sid}/video", data={"video": (io.BytesIO(b"\0" * 64), "ep.mp4")},
                         content_type="multipart/form-data")
        first, second = sorted(record["audio"]["lines"], key=lambda l: l["start_ms"])[:2]
        a = first["audio_start_ms"] + 100
        b = min(first["audio_end_ms"], a + 300)
        self.save_cuts(sid, {"points": [{"track": first["char_index"], "ms": a}],
                             "deleted": [{"track": first["char_index"], "start_ms": a, "end_ms": b},
                                         {"track": second["char_index"], "start_ms": second["audio_start_ms"],
                                          "end_ms": second["audio_start_ms"] + 50}]})

        archive = zipfile.ZipFile(io.BytesIO(self.client.get(f"/session/{sid}/export").data))
        tracks = [n for n in archive.namelist() if n.endswith(f"_{first['character'].lower()}.wav")
                  and "lines/" not in n]
        self.assertEqual(len(tracks), 1, archive.namelist())
        track_name = tracks[0]
        data, rate = samples(archive.read(track_name))
        self.assertEqual(loud(data, rate, a + 10, b - 10), 0)
        original, _ = samples(self.runtime / sid / "tracks" / f"{first['char_index']}.wav")
        self.assertGreater(loud(original, rate, a + 10, b - 10), 0)     # the track on disk is untouched

        # Re-timing the first line drops the cuts on its audio, and keeps the second line's.
        response = self.client.post(f"/session/{sid}/lines/{first['row']}/speed", json={"speed": 1.1})
        self.assertEqual(response.status_code, 200, response.get_json())
        cuts = response.get_json()["cuts"]
        self.assertFalse(any(d["start_ms"] == a for d in cuts["deleted"]))      # the changed line's cut is gone
        self.assertEqual(cuts["points"], [])
        if second["char_index"] not in response.get_json()["changed_tracks"]:
            self.assertEqual([d["track"] for d in cuts["deleted"]], [second["char_index"]])   # others stay


class StemTests(Base):
    def test_upload_convert_play_and_remove(self):
        sid = self.ad_session(script=False)
        stereo = io.BytesIO()
        with wave.open(stereo, "wb") as wav:                      # 44.1 kHz stereo, as stems usually are
            wav.setnchannels(2)
            wav.setsampwidth(2)
            wav.setframerate(44100)
            wav.writeframes(array("h", [6000, -6000] * 44100 * 3).tobytes())
        response = self.client.post(f"/session/{sid}/stem", data={"stem": (io.BytesIO(stereo.getvalue()), "ep7_vocals.wav")},
                                    content_type="multipart/form-data")
        self.assertEqual(response.status_code, 201, response.get_json())
        self.assertIn(response.get_json()["stem"]["status"], ("converting", "ready"))
        record = self.wait(sid, lambda r: r["stem"]["status"] != "converting")
        stem = record["stem"]
        self.assertEqual((stem["status"], stem["name"], stem["duration_ms"]), ("ready", "ep7_vocals.wav", 3000))
        with wave.open(io.BytesIO(self.client.get(stem["url"]).data)) as wav:
            self.assertEqual((wav.getnchannels(), wav.getframerate()), (1, RATE))
        peaks = self.client.get(stem["peaks_url"]).get_json()
        self.assertEqual((peaks["per_second"], len(peaks["peaks"])), (100, 300))
        self.assertFalse(list((self.runtime / sid).glob("stem-upload*")))      # the original goes

        self.assertIsNone(self.client.delete(f"/session/{sid}/stem").get_json()["stem"])
        self.assertEqual(self.client.get(f"/session/{sid}/stem.wav").status_code, 404)

    def test_bad_stems_say_why(self):
        sid = self.ad_session(script=False)
        post = lambda body, name: self.client.post(f"/session/{sid}/stem", data={"stem": (io.BytesIO(body), name)},
                                                   content_type="multipart/form-data")
        self.assertIn("not an audio file", post(b"x", "notes.txt").get_json()["error"])
        self.assertEqual(post(b"RIFF not audio", "vocals.wav").status_code, 201)
        record = self.wait(sid, lambda r: r["stem"]["status"] != "converting")
        self.assertEqual(record["stem"]["status"], "error")
        self.assertIn("vocals.wav", record["stem"]["error"])
        drive = self.client.post(f"/session/{sid}/stem", json={"drive_id": "stemAAAAAAAAAAAA"})
        self.assertEqual(drive.status_code, 503)                                     # Drive not set up
        self.assertEqual(self.client.get("/stems").get_json(), {"configured": False, "files": []})

    def test_restart_mid_conversion_is_reported(self):
        sid = self.ad_session(script=False)
        path = self.runtime / sid / "session.json"
        record = json.loads(path.read_text())
        record["stem"] = {"name": "v.wav", "size": "1 MB", "source": "upload", "status": "converting", "error": None}
        path.write_text(json.dumps(record))
        stem = self.client.get(f"/session/{sid}").get_json()["stem"]
        self.assertEqual(stem["status"], "error")
        self.assertIn("server restarted", stem["error"])


class DriveStemTests(Base):
    drive = FakeDrive(track_wav(5000, [(1000, 2000)]))

    def test_list_and_pick_from_drive(self):
        listed = self.client.get("/stems").get_json()
        self.assertTrue(listed["configured"])
        self.assertEqual([f["name"] for f in listed["files"]], ["Raktanchal_EP7_vocals.wav", "Raktanchal_EP7_no_vocals.wav"])
        sid = self.ad_session(script=False)
        response = self.client.post(f"/session/{sid}/stem", json={"drive_id": "stemAAAAAAAAAAAA"})
        self.assertEqual(response.status_code, 201, response.get_json())
        self.assertEqual(response.get_json()["stem"]["source"], "drive")
        record = self.wait(sid, lambda r: r["stem"]["status"] not in ("fetching", "converting"))
        self.assertEqual((record["stem"]["status"], record["stem"]["duration_ms"]), ("ready", 5000))
        self.assertFalse((self.runtime / sid / "stem-download").exists())
        missing = self.client.post(f"/session/{sid}/stem", json={"drive_id": "nothereXXXXXXXXX"})
        self.assertEqual(missing.status_code, 502)
        self.assertEqual(self.client.post(f"/session/{sid}/stem", json={"drive_id": "../x"}).status_code, 400)


if __name__ == "__main__":
    unittest.main()
