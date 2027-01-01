"""The edit model on the server (snippets.py), the speed renders (speed_render.py) and loudness
(loudness.py), plus the Normalize endpoints.

Run from the repository root: python -m unittest discover -s quality_check/tests -t . -v
"""

from array import array
import io
import math
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import wave

from quality_check import loudness, snippets as editing, speed_render
from quality_check.tests import edit_helpers as edits

RATE = 24000
S = RATE // 1000


def write_wav(path, samples, rate=RATE):
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(array("h", samples).tobytes())


def read_wav(path):
    with wave.open(path if isinstance(path, io.BytesIO) else str(path), "rb") as wav:
        data = array("h")
        data.frombytes(wav.readframes(wav.getnframes()))
    return data


def tone(n, amplitude=9000, period=80):
    return [int(amplitude * math.sin(2 * math.pi * i / period)) or 1 for i in range(n)]


def snippet(sid, start, end, at=None, row=None, src="track", fade_in=False, fade_out=False):
    return {"id": sid, "src": src, "start": start, "end": end, "at": start if at is None else at,
            "fade_in": fade_in, "fade_out": fade_out, "row": row}


class Folder(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        (self.dir / "tracks").mkdir()
        (self.dir / "renders").mkdir()


class RenderingTests(Folder):
    def test_unedited_track_renders_bit_identical(self):
        samples = [0] * RATE + tone(RATE // 2) + [0] * (RATE // 3) + tone(RATE) + [0] * 777
        path = self.dir / "tracks" / "0.wav"
        write_wav(path, samples)
        lines = [{"row": 2, "audio_start_ms": 1000, "audio_end_ms": 1500},
                 {"row": 3, "audio_start_ms": 1833, "audio_end_ms": 2833}]
        found, rows = editing.initial_track(path, lines, editing.DUB_PAD_MS)
        self.assertEqual([s["row"] for s in found], [2, 3])
        self.assertEqual(rows["2"], [RATE, RATE + RATE // 2])
        out = self.dir / "out.wav"
        editing.write_track(path, found, self.dir / "renders", out, len(samples), RATE)
        self.assertEqual(list(read_wav(out)), samples)

    def test_fades_match_web_audio_ramps(self):
        """A cut fades with gain n / F in and (L - n) / F out: the line linearRampToValueAtTime draws."""
        path = self.dir / "tracks" / "0.wav"
        write_wav(path, [10000] * 1000)
        fade = editing._fade_frames(RATE)
        self.assertEqual(fade, 5 * S)
        pieces = [snippet("a", 0, 500, fade_out=True), snippet("b", 500, 1000, fade_in=True)]
        out = self.dir / "out.wav"
        editing.write_track(path, pieces, self.dir / "renders", out, 1000, RATE)
        data = read_wav(out)
        self.assertEqual(data[0], 10000)                               # not a cut: untouched
        self.assertEqual(data[499], round(10000 * 1 / fade))           # last sample before the cut
        self.assertEqual(data[500], 0)                                 # first sample after it
        self.assertEqual(data[500 + 60], round(10000 * 60 / fade))
        self.assertEqual(data[999], 10000)

    def test_short_piece_with_both_fades_takes_the_lower_gain(self):
        path = self.dir / "tracks" / "0.wav"
        write_wav(path, [10000] * 200)
        out = self.dir / "out.wav"
        editing.write_track(path, [snippet("a", 50, 100, fade_in=True, fade_out=True)], self.dir / "renders",
                            out, 200, RATE)
        data = read_wav(out)
        fade = editing._fade_frames(RATE)
        for n in range(50):
            self.assertEqual(data[50 + n], round(10000 * min(n / fade, (50 - n) / fade)))

    def test_moves_and_renders_across_chunk_edges(self):
        rate = 1000      # 10 s chunks are 10000 samples: pieces straddle them
        samples = tone(30000, period=50)
        path = self.dir / "tracks" / "0.wav"
        write_wav(path, samples, rate)
        write_wav(self.dir / "renders" / "vaaaaaaaaaaaa.wav", [5] * 3000, rate)
        pieces = [snippet("a", 9000, 12000, at=18500), snippet("r", 0, 3000, at=1, src="vaaaaaaaaaaaa")]
        out = self.dir / "out.wav"
        editing.write_track(path, pieces, self.dir / "renders", out, 30000, rate, gain_db=0.0)
        data = read_wav(out)
        self.assertEqual(list(data[18500:21500]), samples[9000:12000])
        self.assertEqual(list(data[1:3001]), [5] * 3000)
        self.assertEqual(data[0], 0)
        self.assertEqual(max(abs(v) for v in data[3001:18500]), 0)

    def test_gain_and_mix_clip_like_a_desk(self):
        a, b = self.dir / "tracks" / "0.wav", self.dir / "tracks" / "1.wav"
        write_wav(a, [20000] * 100)
        write_wav(b, [20000] * 100)
        out = self.dir / "mix.wav"
        editing.mix([(a, [snippet("x", 0, 100)], self.dir / "renders"), (b, [snippet("y", 0, 50)], self.dir / "renders")],
                    out, 120, RATE, gain_db=-6.0)
        data = read_wav(out)
        half = int(20000 * 10 ** (-6 / 20))
        self.assertEqual(len(data), 120)
        self.assertEqual(data[10], min(32767, 2 * half))
        self.assertEqual(data[70], half)
        self.assertEqual(data[110], 0)


class EdgeTests(Folder):
    def test_touching_lines_are_split_where_the_next_begins(self):
        path = self.dir / "tracks" / "0.wav"
        write_wav(path, [0] * 1000 + tone(1000) + tone(1000) + [0] * 1000)
        lines = [{"row": 2, "audio_start_ms": 1000 // S, "audio_end_ms": 2000 // S},
                 {"row": 3, "audio_start_ms": 2000 // S, "audio_end_ms": 3000 // S}]
        _found, rows = editing.initial_track(path, lines, editing.DUB_PAD_MS)
        self.assertEqual(rows["2"][1], rows["3"][0])                   # no sample lost, none shared

    def test_a_noisy_track_is_measured_above_its_floor(self):
        import random
        rng = random.Random(1)
        noise = [rng.randint(-30, 30) or 1 for _ in range(4 * RATE)]
        data = noise[:RATE] + tone(RATE) + noise[:2 * RATE]
        path = self.dir / "tracks" / "0.wav"
        write_wav(path, data)
        found, _rows = editing.initial_track(path, [], editing.AUDIO_PAD_MS)
        self.assertEqual(len(found), 1)
        self.assertLessEqual(abs(found[0]["start"] - RATE), 3)
        self.assertLessEqual(abs(found[0]["end"] - 2 * RATE), 3)


class PlacementTests(unittest.TestCase):
    def test_drop_position(self):
        others = [snippet("a", 0, 100, at=100), snippet("b", 0, 100, at=300)]
        piece = snippet("m", 0, 100, at=0)
        self.assertEqual(editing.drop_position(others, piece, 200, 1000), 200)      # fits exactly
        self.assertEqual(editing.drop_position(others, piece, 150, 1000), 200)      # nearest room
        self.assertEqual(editing.drop_position(others, piece, 330, 1000), 400)
        self.assertEqual(editing.drop_position(others, snippet("m", 0, 150), 180, 600), 400)  # only after b fits
        self.assertIsNone(editing.drop_position(others, snippet("m", 0, 150), 180, 540))      # nowhere: no drop
        self.assertEqual(editing.drop_position(others, piece, 950, 1000), 900)      # held inside the limit

    def test_row_placements(self):
        renders = {"vr": {"track": 0, "base_start": 1000, "base_end": 2000, "speed": 2.0, "frames": 500}}
        edit = {"rows": {"0": {"2": [1000, 2000], "3": [3000, 4000], "4": [5000, 6000], "5": [7000, 7000]}},
                "tracks": {"0": [snippet("a", 0, 500, at=900, row=2, src="vr"),
                                 snippet("b", 3000, 3500, at=3200, row=3, fade_out=True),
                                 snippet("c", 3600, 4000, at=3800, row=3, fade_in=True)]}}
        p = editing.row_placements(edit, renders)
        self.assertEqual((p["2"]["shift"], p["2"]["speed"], p["2"]["cut"]), (-100, 2.0, False))
        self.assertEqual((p["3"]["start"], p["3"]["end"], p["3"]["pieces"], p["3"]["cut"]), (3200, 4200, 2, True))
        self.assertTrue(p["4"]["deleted"])
        self.assertTrue(p["5"]["silent"])

    def test_reconcile_after_a_re_dub(self):
        """Row 3 is re-dubbed longer, which pushes row 4 later in the rebuilt track. Row 2 had been
        moved by the reviewer; row 4 was cut in two; row 3 had been moved 500 samples earlier."""
        old = {"version": 1, "base": "old", "rate": RATE, "gain_db": -3.0,
               "rows": {"0": {"2": [100, 600], "3": [1000, 1500], "4": [1600, 2000]}},
               "frames": {"0": 3000},
               "tracks": {"0": [snippet("a", 100, 600, at=2500, row=2),
                                snippet("b", 1000, 1500, at=500 + 100 * 0 + 0, row=3),
                                snippet("c", 1600, 1800, row=4, fade_out=True),
                                snippet("d", 1800, 2000, row=4, fade_in=True)]}}
        old["tracks"]["0"][1]["at"] = 500          # row 3 moved 500 samples earlier (from 1000)
        old["tracks"]["0"][0]["at"] = 2500         # row 2 moved late
        fresh = {"base": "new", "rows": {"0": {"2": [100, 600], "3": [1000, 1800], "4": [1900, 2300]}},
                 "frames": {"0": 3200},
                 "tracks": {"0": [snippet("t0", 100, 600, row=2), snippet("t1", 1000, 1800, row=3),
                                  snippet("t2", 1900, 2300, row=4)]}}
        edit, dropped, homeless = editing.reconcile(old, fresh, {}, regenerated_row=3)
        self.assertEqual((edit["base"], edit["gain_db"], edit["frames"]["0"]), ("new", -3.0, 3200))
        by_row = {}
        for s in edit["tracks"]["0"]:
            by_row.setdefault(s["row"], []).append(s)
        self.assertEqual([(s["start"], s["at"]) for s in by_row[2]], [(100, 2500)])     # kept where moved
        self.assertEqual([(s["start"], s["end"], s["at"]) for s in by_row[3]], [(1000, 1800, 500)])
        self.assertEqual([(s["start"], s["end"], s["at"]) for s in sorted(by_row[4], key=lambda s: s["at"])],
                         [(1900, 2100, 1900), (2100, 2300, 2100)])                       # followed its audio
        self.assertEqual((dropped, homeless), (set(), []))
        self.assertEqual(len({s["id"] for s in edit["tracks"]["0"]}), 4)

    def test_reconcile_moves_a_followed_piece_off_one_the_reviewer_placed(self):
        old = {"version": 1, "base": "old", "rate": RATE, "gain_db": 0.0,
               "rows": {"0": {"2": [0, 100], "3": [200, 300]}}, "frames": {"0": 1000},
               "tracks": {"0": [snippet("a", 0, 100, row=2, at=350), snippet("b", 200, 300, row=3)]}}
        fresh = {"base": "new", "rows": {"0": {"2": [0, 160], "3": [300, 400]}}, "frames": {"0": 1000},
                 "tracks": {"0": [snippet("t0", 0, 160, row=2), snippet("t1", 300, 400, row=3)]}}
        edit, _dropped, _homeless = editing.reconcile(old, fresh, {}, regenerated_row=2)
        spans = sorted((s["at"], s["at"] + edits.length(s)) for s in edit["tracks"]["0"])
        for (a0, a1), (b0, _b1) in zip(spans, spans[1:]):
            self.assertLessEqual(a1, b0)

    def test_validate_keeps_the_server_side_fields(self):
        current = {"version": 1, "base": "b", "rate": RATE, "gain_db": 0.0, "rows": {"0": {"2": [0, 100]}},
                   "frames": {"0": 1000}, "tracks": {"0": [snippet("a", 0, 100, row=2)]}}
        page = dict(current, rows={"0": {}}, frames={"0": 5}, rate=1, gain_db=-2.5,
                    tracks={"0": [dict(snippet("a", 0, 100, row=2, at=50), extra="x")]})
        clean = editing.validate(page, current, {}, 2000)
        self.assertEqual((clean["rows"], clean["frames"], clean["rate"], clean["gain_db"]),
                         (current["rows"], current["frames"], RATE, -2.5))
        self.assertNotIn("extra", clean["tracks"]["0"][0])
        renders = {"vr": {"track": 1, "frames": 10}}
        with self.assertRaises(editing.EditError):     # a render of another track
            editing.validate(dict(current, tracks={"0": [snippet("r", 0, 10, src="vr", at=500)]}), current,
                             renders, 2000)


@unittest.skipUnless(shutil.which("ffmpeg"), "needs FFmpeg")
class SpeedAndLoudnessTests(Folder):
    def test_speed_keeps_length_in_proportion(self):
        wav = speed_render.wav_bytes(array("h", tone(RATE * 2)).tobytes(), RATE)
        for speed in (0.5, 0.8, 1.25, 2.0):
            samples = speed_render.retime(wav, speed, RATE)
            self.assertAlmostEqual(len(samples) / 2, RATE * 2 / speed, delta=RATE * 0.02, msg=speed)
            self.assertNotEqual(samples[:2], b"\0\0")
            self.assertNotEqual(samples[-2:], b"\0\0")
        with self.assertRaises(ValueError):
            speed_render.validate(2.5)
        self.assertEqual(speed_render.validate("1.2345"), 1.234)
        with self.assertRaises(speed_render.SpeedError):
            speed_render.retime(speed_render.wav_bytes(bytes(2000), RATE), 1.5, RATE)

    def test_loudness_and_the_suggested_adjustment(self):
        loud_path, quiet_path = self.dir / "loud.wav", self.dir / "quiet.wav"
        write_wav(loud_path, tone(RATE * 4, amplitude=30000, period=55))
        write_wav(quiet_path, tone(RATE * 4, amplitude=3000, period=55))
        loud = loudness.measure(loud_path, "the dubbed tracks")
        quiet = loudness.measure(quiet_path, "the video's sound")
        self.assertAlmostEqual(loud["lufs"] - quiet["lufs"], 20.0, delta=0.3)
        gain, held = loudness.suggest_gain(quiet["lufs"], loud["lufs"], loud["peak_db"])
        self.assertAlmostEqual(gain, -20.0, delta=0.3)
        self.assertFalse(held)
        gain, held = loudness.suggest_gain(loud["lufs"], quiet["lufs"], quiet["peak_db"])   # a boost...
        self.assertTrue(held)                                          # ...held under -1 dBTP
        self.assertLessEqual(quiet["peak_db"] + gain, loudness.PEAK_CEILING_DB + 0.05)
        silent = self.dir / "silent.wav"
        write_wav(silent, [0] * RATE)
        with self.assertRaisesRegex(loudness.LoudnessError, "silent"):
            loudness.measure(silent, "the video's sound")
        (self.dir / "junk.mp4").write_bytes(b"\0" * 64)
        with self.assertRaisesRegex(loudness.LoudnessError, "couldn't be measured|no audio"):
            loudness.measure(self.dir / "junk.mp4", "the video's sound")


@unittest.skipUnless(shutil.which("ffmpeg"), "needs FFmpeg")
class NormalizeEndpointTests(unittest.TestCase):
    def setUp(self):
        from quality_check.tests.test_cuts_stem import Base
        self.base = Base("setUp")
        self.base.setUp()
        self.addCleanup(self.base.tmp.cleanup)
        self.client = self.base.client

    def video(self, volume):
        path = Path(self.base.tmp.name) / f"episode-{volume}.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                        f"sine=frequency=300:duration=12:sample_rate=48000", "-af", f"volume={volume}dB",
                        "-c:a", "aac", "-b:a", "128k", str(path)], check=True)
        return path

    def poll(self, sid):
        import time
        deadline = time.time() + 60
        while time.time() < deadline:
            result = self.client.get(f"/session/{sid}/normalize").get_json()["loudness"]
            if result and result["status"] != "measuring":
                return result
            time.sleep(0.1)
        self.fail("measuring did not finish")

    def test_normalize_matches_the_tracks_to_the_video(self):
        sid = self.base.ad_session()
        self.assertEqual(self.client.post(f"/session/{sid}/normalize").status_code, 409)   # no video yet
        with open(self.video(-20), "rb") as handle:
            self.client.post(f"/session/{sid}/video", data={"video": (handle, "ep.mp4")},
                             content_type="multipart/form-data")
        response = self.client.post(f"/session/{sid}/normalize")
        self.assertEqual(response.status_code, 202)
        result = self.poll(sid)
        self.assertEqual((result["status"], result["reference"]), ("done", "video"), result)
        self.assertLess(result["gain_db"], -5)                         # the AD tracks are far louder
        expected = result["reference_lufs"] - result["dub_lufs"]
        self.assertAlmostEqual(result["gain_db"], expected, delta=0.1)
        info = self.client.get(f"/session/{sid}").get_json()
        self.assertEqual(info["loudness"]["gain_db"], result["gain_db"])
        self.assertIn("loudness", __import__("json").loads((self.base.runtime / sid / "session.json").read_text())["video"])
        # The page applies it to the edit; the download follows.
        edit = dict(info["edit"], gain_db=result["gain_db"])
        self.assertEqual(edits.save(self.client, sid, edit).status_code, 200)
        data = read_wav(io.BytesIO(self.client.get(f"/session/{sid}/audio.wav").data))
        self.assertLess(max(abs(v) for v in data), 9000 * 10 ** (result["gain_db"] / 20) * 2.05)

    def test_a_video_with_no_sound_says_so(self):
        sid = self.base.ad_session()
        path = Path(self.base.tmp.name) / "mute.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                        "anullsrc=r=48000:cl=mono", "-t", "3", "-c:a", "aac", str(path)], check=True)
        with open(path, "rb") as handle:
            self.client.post(f"/session/{sid}/video", data={"video": (handle, "ep.mp4")},
                             content_type="multipart/form-data")
        self.client.post(f"/session/{sid}/normalize")
        result = self.poll(sid)
        self.assertEqual(result["status"], "error")
        self.assertIn("silent", result["error"])


if __name__ == "__main__":
    unittest.main()
