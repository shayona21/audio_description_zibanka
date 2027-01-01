"""The edit (pieces cut, deleted, moved; saved, mixed into one WAV, applied in the export), sessions
saved with the old scissor cuts, and the original vocal stem (uploaded, or picked from Google Drive).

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

from quality_check import snippets as editing
from quality_check.tests import edit_helpers as edits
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

    def edit(self, sid):
        return self.client.get(f"/session/{sid}").get_json()["edit"]

    def save(self, sid, edit):
        return edits.save(self.client, sid, edit)


S = RATE // 1000      # samples per ms


class EditTests(Base):
    def test_every_line_is_one_piece_found_to_the_sample(self):
        sid = self.ad_session()
        edit = self.edit(sid)
        self.assertEqual((edit["version"], edit["rate"], edit["gain_db"]), (1, RATE, 0.0))
        main = [(s["start"], s["end"], s["at"], s["row"]) for s in edits.pieces(edit, 0)]
        self.assertEqual(main, [(1000 * S, 2800 * S, 1000 * S, 1), (5000 * S, 7500 * S, 5000 * S, 2)])
        self.assertEqual(edit["rows"]["0"]["4"], [10000 * S, 10000 * S])   # no sound: no piece, slot free
        self.assertEqual(edit["frames"], {"0": 12 * RATE, "1": 12 * RATE})
        self.assertNotIn("cuts", self.client.get(f"/session/{sid}").get_json())

    def test_edits_are_validated(self):
        sid = self.ad_session()
        edit = self.edit(sid)
        self.assertEqual(self.save(sid, edit).status_code, 200)
        first = edits.pieces(edit, 0)[0]
        second = edits.pieces(edit, 0)[1]
        bad = []
        bad.append((edits.move(edit, 0, first["id"], second["at"] + 10), "same time"))
        bad.append((edits.move(edit, 0, first["id"], -1), "outside"))
        twin = edits.split(edit, 0, 1500 * S)
        twin["tracks"]["0"][1]["id"] = twin["tracks"]["0"][0]["id"]
        bad.append((twin, "same id"))
        reuse = __import__("copy").deepcopy(edit)
        reuse["tracks"]["0"].append(dict(first, id="again", at=9000 * S))
        bad.append((reuse, "used twice"))
        big = __import__("copy").deepcopy(edit)
        big["tracks"]["0"][0]["end"] = 13 * RATE
        bad.append((big, "outside"))
        half = __import__("copy").deepcopy(edit)
        half["tracks"]["0"][0]["at"] = 1.5
        bad.append((half, "whole"))
        louder = dict(edit, gain_db=30)
        bad.append((louder, "loudness"))
        missing = dict(edit, tracks={"0": edit["tracks"]["0"]})
        bad.append((missing, "track"))
        far = edits.move(edit, 0, first["id"], 12 * RATE + 61 * RATE)
        bad.append((far, "outside"))
        for payload, text in bad:
            response = self.save(sid, payload)
            self.assertEqual(response.status_code, 400, (text, response.get_json()))
            self.assertIn(text, response.get_json()["error"].lower(), text)
        self.assertEqual(self.save(sid, "nonsense").status_code, 400)
        # A stale page (its base is from before a rebuild) is told so and handed the latest edit.
        response = self.save(sid, dict(edit, base="000000000000"))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["edit"]["base"], edit["base"])

    def test_one_file_download_plays_the_edit(self):
        sid = self.ad_session()
        whole, rate = samples(self.client.get(f"/session/{sid}/audio.wav").data)
        self.assertEqual((rate, len(whole)), (RATE, 12 * RATE))
        self.assertGreater(loud(whole, rate, 1200, 1800), 8000)        # main's first line
        self.assertGreater(loud(whole, rate, 6600, 7400), 8000)        # main and overlap together
        self.assertEqual(loud(whole, rate, 3500, 4500), 0)             # nothing there

        # Unedited, the download is the tracks mixed, sample for sample.
        main, _ = samples(self.runtime / sid / "tracks" / "0.wav")
        over, _ = samples(self.runtime / sid / "tracks" / "1.wav")
        self.assertEqual(list(whole), [max(-32768, min(32767, a + b)) for a, b in zip(main, over)])

        # Cut main's first line at 1.5 s and 2.0 s and delete the middle piece: it is gone, not quiet.
        edit = edits.split(edits.split(self.edit(sid), 0, 1500 * S), 0, 2000 * S)
        edit = edits.delete(edit, 0, 1750 * S)
        self.assertEqual(self.save(sid, edit).status_code, 200)
        response = self.client.get(f"/session/{sid}/audio.wav")
        self.assertEqual(response.headers["Content-Disposition"], "attachment; filename=Raktanchal_EP7_qc.wav")
        cut, rate = samples(response.data)
        self.assertEqual(loud(cut, rate, 1500, 2000), 0)               # nothing left, not even a sample
        self.assertGreater(loud(cut, rate, 1200, 1490), 8000)          # before the piece
        self.assertGreater(loud(cut, rate, 2010, 2700), 8000)          # after it
        self.assertLess(loud(cut, rate, 1499, 1500), 9000 * 0.3)       # fades out, no click
        self.assertLess(loud(cut, rate, 2000, 2000 + 1), 9000 * 0.3)   # and back in
        self.assertEqual(cut[RATE * 7], whole[RATE * 7])               # the rest untouched

        # Move the piece after the cut to 9 s: it plays there, and where it was is silent.
        piece = edits.piece_at(self.edit(sid), 0, 2400 * S)
        self.assertEqual(self.save(sid, edits.move(self.edit(sid), 0, piece["id"], 9000 * S)).status_code, 200)
        moved, rate = samples(self.client.get(f"/session/{sid}/audio.wav").data)
        self.assertEqual(loud(moved, rate, 2000, 4900), 0)
        fade = editing.FADE_MS * S                                     # it fades in where it was cut
        self.assertEqual(list(moved[9000 * S + fade:9000 * S + 800 * S]), list(main[2000 * S + fade:2800 * S]))
        self.assertEqual(moved[9000 * S], 0)
        self.assertEqual(len(moved), 12 * RATE)

    def test_gain_applies_to_the_download(self):
        sid = self.ad_session(script=False)
        edit = dict(self.edit(sid), gain_db=-6.0)
        self.assertEqual(self.save(sid, edit).status_code, 200)
        quiet, rate = samples(self.client.get(f"/session/{sid}/audio.wav").data)
        self.assertAlmostEqual(loud(quiet, rate, 1200, 1800), 9000 * 10 ** (-6 / 20), delta=2)

    def test_stem_is_never_in_the_download(self):
        sid = self.ad_session(script=False)
        before = self.client.get(f"/session/{sid}/audio.wav").data
        stem = track_wav(12000, [(3000, 5000)])
        self.client.post(f"/session/{sid}/stem", data={"stem": (io.BytesIO(stem), "ep7_vocals.wav")},
                         content_type="multipart/form-data")
        self.wait(sid, lambda r: r["stem"]["status"] == "ready")
        self.assertEqual(self.client.get(f"/session/{sid}/audio.wav").data, before)

    def test_sessions_saved_with_scissor_cuts_keep_them(self):
        sid = self.ad_session()
        path = self.runtime / sid / "session.json"
        record = json.loads(path.read_text())
        record.pop("edit")
        record.pop("renders")
        record["cuts"] = {"points": [{"track": 0, "ms": 1500}, {"track": 0, "ms": 2000}],
                          "deleted": [{"track": 0, "start_ms": 1500, "end_ms": 2000}]}
        path.write_text(json.dumps(record))
        info = self.client.get(f"/session/{sid}").get_json()
        self.assertNotIn("cuts", info)
        main = [(s["at"], s["at"] + edits.length(s), s["fade_in"], s["fade_out"]) for s in edits.pieces(info["edit"], 0)]
        self.assertEqual(main, [(1000 * S, 1500 * S, False, True), (2000 * S, 2800 * S, True, False),
                                (5000 * S, 7500 * S, False, False)])
        self.assertNotIn("cuts", json.loads(path.read_text()))


class DubbingEditTests(Base):
    def server_run(self):
        run_id = os.urandom(16).hex()
        folder = self.v2_runtime / run_id
        folder.mkdir(parents=True)
        (folder / "AD_v2_output.zip").write_bytes(dub_zip(self.tmp.name, ONE_EPISODE, name=f"{run_id}.zip"))
        (folder / "run.json").write_text(json.dumps({"download_name": "Show.zip", "created": 1, "finished": 2,
                                                     "fps": 25, "rows": 5, "status": "done", "episodes": ["1"]}))
        return run_id

    def imported(self):
        response = self.client.post("/sessions", data={"source": "v2", "run": self.server_run(), "episode": "1"},
                                    content_type="multipart/form-data")
        sid = response.get_json()["session_id"]
        record = self.wait(sid)
        self.assertEqual(record["status"], "dubbed", record.get("error"))
        return sid, record

    def report(self, archive):
        import csv
        reader = csv.DictReader(io.StringIO(archive.read("processing_report.csv").decode("utf-8-sig")))
        return {int(r["excel_row"]): r for r in reader}

    def test_unedited_export_is_the_tracks_as_built(self):
        sid, record = self.imported()
        archive = zipfile.ZipFile(io.BytesIO(self.client.get(f"/session/{sid}/export").data))
        for track in record["audio"]["tracks"]:
            exported, _ = samples(archive.read(f"ep1_{track['character'].lower()}.wav"))
            built, _ = samples(self.runtime / sid / "tracks" / f"{track['index']}.wav")
            self.assertEqual(exported, built, track["character"])
        timeline = archive.read("ep1_timeline.csv").decode("utf-8-sig")
        lines = {l["row"]: l for l in record["audio"]["lines"]}
        from v2.exporter import format_timestamp
        for row, line in lines.items():
            self.assertIn(format_timestamp(line["audio_start_ms"]), timeline)
        changes = archive.read("qc_changes.csv").decode("utf-8-sig")
        self.assertNotIn("reviewer", changes)                 # only AD Tool V2's own rewrites are listed
        self.assertEqual(self.report(archive)[2]["note"], "")

    def test_export_follows_cut_moved_and_deleted_lines(self):
        from openpyxl import load_workbook
        sid, record = self.imported()
        lines = {l["row"]: l for l in record["audio"]["lines"]}
        edit = self.edit(sid)
        # Row 2 (KUHU): moved 2 s later. Row 5 (KUHU): deleted. Row 3 (AMRITA): its middle cut out.
        key, (piece2,) = edits.line_pieces(edit, 2)
        edit = edits.move(edit, key, piece2["id"], piece2["at"] + 2 * RATE)
        edit = edits.delete_line(edit, 5)
        key3, (piece3,) = edits.line_pieces(edit, 3)
        a = piece3["at"] + 200 * S
        b = a + 300 * S
        edit = edits.delete(edits.split(edits.split(edit, key3, a), key3, b), key3, a + 10)
        self.assertEqual(self.save(sid, edit).status_code, 200)

        archive = zipfile.ZipFile(io.BytesIO(self.client.get(f"/session/{sid}/export").data))
        amrita, rate = samples(archive.read("ep1_amrita.wav"))
        self.assertEqual(loud(amrita, rate, a // S, b // S), 0)
        original, _ = samples(self.runtime / sid / "tracks" / "1.wav")
        self.assertGreater(loud(original, rate, a // S, b // S), 0)       # the track on disk is untouched
        kuhu, _ = samples(archive.read("ep1_kuhu.wav"))
        kuhu_built, _ = samples(self.runtime / sid / "tracks" / "0.wav")
        start2 = piece2["at"]
        self.assertEqual(list(kuhu[start2 + 2 * RATE:start2 + 2 * RATE + edits.length(piece2)]),
                         list(kuhu_built[piece2["start"]:piece2["end"]]))

        report = self.report(archive)
        from v2.exporter import format_tcr
        self.assertEqual(report[5]["status"], "DELETED")
        self.assertEqual((report[5]["adjusted_start_TCR"], report[5]["pass2_audio_duration_ms"]), ("", "0"))
        self.assertEqual(report[2]["start_TCR"], format_tcr(12880 + 2000, 25))       # 00:00:12:22, moved 2 s
        self.assertEqual(report[2]["adjusted_start_TCR"], format_tcr(lines[2]["audio_start_ms"] + 2000, 25))
        self.assertIn("moved +2.00 s", report[2]["note"])
        self.assertIn("audio cut", report[3]["note"])
        self.assertEqual(int(report[3]["pass2_audio_duration_ms"]),
                         (piece3["end"] - piece3["start"] - 300 * S) // S)
        timeline = archive.read("ep1_timeline.csv").decode("utf-8-sig")
        self.assertNotIn(ONE_EPISODE[3][6], timeline)                            # the deleted line

        sheet = load_workbook(io.BytesIO(archive.read("Show_ep1_qc.xlsx"))).active
        self.assertEqual(sheet.cell(row=2, column=3).value, format_tcr(12880 + 2000, 25))   # TCR IN moved
        self.assertEqual(sheet.cell(row=2, column=4).value, format_tcr(14360 + 2000, 25))   # TCR OUT moved
        self.assertIn("was TCR IN 00:00:12:22", sheet.cell(row=2, column=7).comment.text)
        self.assertIn("Deleted", sheet.cell(row=5, column=7).comment.text)
        self.assertIn("cut", sheet.cell(row=3, column=7).comment.text)
        changes = archive.read("qc_changes.csv").decode("utf-8-sig")
        self.assertIn("moved", changes)
        self.assertIn("deleted", changes)

    def test_re_dubbing_keeps_other_lines_edits(self):
        sid, record = self.imported()
        edit = self.edit(sid)
        key, (piece2,) = edits.line_pieces(edit, 2)
        edit = edits.move(edit, key, piece2["id"], piece2["at"] + RATE)
        edit = edits.delete_line(edit, 5)
        self.assertEqual(self.save(sid, edit).status_code, 200)
        response = self.client.post(f"/session/{sid}/lines/4", json={"text": "Much shorter."})
        self.assertEqual(response.status_code, 200, response.get_json())
        after = response.get_json()["edit"]
        self.assertNotEqual(after["base"], edit["base"])
        _key, (moved,) = edits.line_pieces(after, 2)
        self.assertEqual(moved["at"], piece2["at"] + RATE)
        self.assertEqual(edits.line_pieces(after, 5)[1], [])                # still deleted
        self.assertEqual(len(edits.line_pieces(after, 4)[1]), 1)             # the new take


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
