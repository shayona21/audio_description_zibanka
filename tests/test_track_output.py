"""Which tracks the AD tool's ZIP holds.

The rule: a track is written only if at least one line is on it. A script with no overlaps
gives main.wav alone; overlap_1.wav, overlap_2.wav, ... appear only when lines were placed
on them. No written track is ever silent, and every track has the same length.

Run from the repo root:  python -m unittest discover -s tests -t .
Uses only the standard library; the speed-up test also needs FFmpeg on the PATH.
"""

import array
import shutil
import tempfile
import unittest
import wave
import zipfile
from pathlib import Path

from audio_builder import SAMPLE_RATE, tracks_to_write, write_track_files
from audio_overlap import MAX_FIX_SPEED, Placement, fix_overlaps


def make_clip(folder, name, length_ms):
    """A mono 16-bit 24 kHz WAV of a constant non-zero level, ``length_ms`` long."""
    path = Path(folder) / f"{name}.wav"
    frames = round(length_ms * SAMPLE_RATE / 1000)
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(SAMPLE_RATE)
        out.writeframes(array.array("h", [3000]) * frames)
    return str(path)


def row(number, start_ms, end_ms):
    return {"row_number": number, "start_ms": start_ms, "end_ms": end_ms,
            "duration_ms": end_ms - start_ms, "text": f"line {number}"}


class TrackOutputTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.log = []

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def build(self, lines):
        """lines: [(start_ms, clip_length_ms)] in start order -> (ZIP member names, ZIP path)."""
        rows = [row(i + 1, start, start + 1000) for i, (start, _) in enumerate(lines)]
        clips = [make_clip(self.dir, f"{i:04d}", length) for i, (_, length) in enumerate(lines)]
        placements = fix_overlaps(rows, clips, progress_callback=self.log.append)
        duration_ms = max(r["end_ms"] for r in rows) + 5000
        zip_path = write_track_files(placements, duration_ms, self.dir / "job",
                                     progress_callback=self.log.append, name_prefix="EP7")
        with zipfile.ZipFile(zip_path) as archive:
            return sorted(archive.namelist()), zip_path

    def assert_tracks_valid(self, zip_path):
        """Every track holds audio (none is silent) and all tracks are the same length."""
        lengths = set()
        with zipfile.ZipFile(zip_path) as archive:
            for name in archive.namelist():
                with archive.open(name) as member, wave.open(member) as track:
                    samples = array.array("h", track.readframes(track.getnframes()))
                    lengths.add(track.getnframes())
                self.assertTrue(any(samples), f"{name} is silent; silent tracks must not be written")
        self.assertEqual(len(lengths), 1, "all tracks must be the same length")

    def test_no_overlaps_gives_main_track_only(self):
        names, zip_path = self.build([(0, 800), (2000, 800), (4000, 800)])
        self.assertEqual(names, ["EP7_main.wav"])
        self.assert_tracks_valid(zip_path)
        self.assertIn("No overlaps: all 3 rows fit on the main track.", self.log)
        self.assertIn("Writing 1 track, 0.2 minutes...", self.log)

    def test_single_line_gives_main_track_only(self):
        names, _ = self.build([(0, 5000)])   # the last line never overlaps anything
        self.assertEqual(names, ["EP7_main.wav"])

    def test_one_overlap_adds_overlap_track_1(self):
        # Line 1 runs 3000 ms into a 1000 ms gap: needs 3x, over the limit -> overlap track 1.
        names, zip_path = self.build([(0, 3000), (1000, 500), (4000, 500)])
        self.assertEqual(names, ["EP7_main.wav", "EP7_overlap_1.wav"])
        self.assert_tracks_valid(zip_path)

    def test_three_lines_colliding_add_overlap_tracks_1_and_2(self):
        names, zip_path = self.build([(0, 5000), (1000, 5000), (2000, 500)])
        self.assertEqual(names, ["EP7_main.wav", "EP7_overlap_1.wav", "EP7_overlap_2.wav"])
        self.assert_tracks_valid(zip_path)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is needed to speed a line up")
    def test_line_fixed_by_speed_up_stays_on_main_track_only(self):
        # 1100 ms into a 1000 ms gap needs 1.1x, under the limit: sped up, no overlap track.
        self.assertLess(1.1, MAX_FIX_SPEED)
        names, zip_path = self.build([(0, 1100), (1000, 500)])
        self.assertEqual(names, ["EP7_main.wav"])
        self.assert_tracks_valid(zip_path)

    def test_tracks_to_write_lists_only_used_tracks(self):
        placement = lambda track: Placement({}, None, 0, track, 1.0)
        self.assertEqual(tracks_to_write([placement(0), placement(0)]), [0])
        self.assertEqual(tracks_to_write([placement(0), placement(1), placement(1)]), [0, 1])

    def test_tracks_to_write_refuses_gaps_and_empty_scripts(self):
        placement = lambda track: Placement({}, None, 0, track, 1.0)
        with self.assertRaises(ValueError):
            tracks_to_write([placement(0), placement(2)])   # overlap 1 would be silent
        with self.assertRaises(ValueError):
            tracks_to_write([placement(1)])                 # main would be silent
        with self.assertRaises(ValueError):
            tracks_to_write([])


if __name__ == "__main__":
    unittest.main()
