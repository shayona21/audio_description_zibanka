# Dubbing Quality Check

Review an episode's dub against its picture: every character's track plays in sync with the video,
with mute, solo and volume per character. Independent app: it imports the `v2` modules (Excel
parser, pass 2 fit, timing rule, exporter helpers) and does not change V1.

**Built so far:** Block 1 (upload), Block 2 (dubbing with the AD version 2 engine), Block 3
(multitrack player), Block 4 (live script and subtitles), Block 5 (edit and regenerate a line),
Block 6 (export), the Subtitle Edit-style review (zoomable waveform, scissor, resizable video) and
the original vocal stem lane.

Flow: add the audio and the video, **Review** the audio in sync with the picture, then **Export**.
The upload page has one card for the audio and, below it, the script and the video:

- **Audio**: two coloured buttons, **Upload AD zip** (the AD tool's main and overlap tracks, each in
  its own lane; checking only) and **Upload Dubbing zip** (a Dubbing Tool run, reviewed with
  editing). Below them, **Or check the server for recent output** lists what either tool made on
  this server in the last 15 hours, so nothing has to be downloaded and uploaded again.
- **Script**: optional, for an AD zip (to see its lines). A Dubbing Tool run brings its own, and the
  card says so.
- **Video**: the episode picture.
- **Original vocal stem** (optional): the episode's dialogue from the vocal-separation tool, uploaded
  or picked from Google Drive. It plays as its own lane under the tracks, to check where the AD or
  the dub overlaps the original voices. It can also be added later, from the review.

Generating a dub from a script here (ElevenLabs, as AD version 2 does) is no longer on the page:
the Dubbing Tool does that. The code is still used to regenerate an edited line.

## Setup and launch (from the repository root)

Use Python 3.11 or 3.12, as for `v2`.

```sh
python3.12 -m venv quality_check/.venv
quality_check/.venv/bin/python -m pip install -r quality_check/requirements.txt
cp quality_check/.env.example quality_check/.env
quality_check/.venv/bin/python -m quality_check.app
```

Open http://127.0.0.1:5072. AD version 2 can keep running on 5071.

## What to upload

| Input | Limit | Notes |
| --- | --- | --- |
| AD zip | 1024 MB | The ZIP the AD tool delivered: `<name>_main.wav`, `<name>_overlap_1.wav`, ... (up to 8 audio files). |
| Dubbing zip | 1024 MB | The ZIP the Dubbing Tool delivered (`processing_report.csv`, `pass1/lines/`, `pass2/lines/`, ...). Any number of episodes; pick one. |
| Recent output on this server | - | Dubbing Tool runs from `v2/runtime` and AD tool ZIPs from the AD tool's `output/`, newest first (30 at most). |
| Script (optional, with AD audio) | 20 MB | The AD tool's script (`.xlsx` or `.csv`) or AD version 2's workbook; the first worksheet. Its frame rate (25 fps unless changed) is picked in the script card once it is added. |
| Video | 500 MB | `.mp4` (H.264) plays everywhere; `.mov` often does not. Must start at `00:00:00:00`. |

Where the other tools' output is found: `AD_V2_RUNTIME_DIR` (default: this checkout's `v2/runtime`)
and `AD_TOOL_OUTPUT_DIR` (default: this checkout's `output/` if it exists, else
`../text_to_audio/output`, which is where the AD tool runs on zibanka-server).

FFmpeg must be installed on the server: AD tracks are converted with it, the Speed tool re-times
pieces with it, and Normalize measures loudness with it.

The ElevenLabs key is read from `quality_check/.env`, or from `v2/.env` if this app's own key is empty.

## How the dub is made (Block 2, no longer on the page)

The page no longer offers this: the Dubbing Tool makes the dub. The code stays, because editing
a line regenerates it the same way, and `POST /sessions` with a script still runs it. `dubbing.py` runs AD version 2's pipeline step for step, calling the `v2` modules directly:
`ElevenLabsClient` for each row (VOICE ID and audio tags from the Excel), pass 2 (FFmpeg between
0.80x and 1.20x; nothing for a line within 2% of its slot; `v2/audio_speed.py`), `place_dialogue` for
collisions, `build_track` per character. It does not call Gemini: a line that would need more than
the limits stays at 1.00x and is marked for manual review, for the reviewer to rewrite here. The
character tracks are byte-identical to AD version 2's output for the same script when Gemini is not
used (a test checks this).

- **Every line is kept**: `clips/<excel row>.take.wav` is ElevenLabs' take as delivered and
  `clips/<excel row>.wav` is what plays (the take at its speed), so Block 5 can regenerate one line
  and rebuild only that character's track.
- **The video uploads while the episode is being dubbed**; the review opens when both are done.
- **Resumable.** If ElevenLabs fails on a line, the page shows the row and the provider's reason.
  *Retry from this line* reuses every clip already generated, so no line is paid for twice. A server
  restart mid-dub is reported the same way and resumes the same way.
- Requests are sequential and never retried automatically, as in AD version 2.
- Each session dubs the whole episode once, which uses ElevenLabs credits each time an episode is loaded.

## Dubbing Tool runs (a Dubbing zip, or recent output on this server)

AD Tool V2 (the Dubbing Tool) writes `run.json` next to each run's ZIP in `v2/runtime/<job>/`;
finished runs are in the server's recent list. A run that is no longer on the server (or was made on
another one) is uploaded with **Upload Dubbing zip** instead (kept 15 hours). Either way, after
picking the episode:

- Only these are read from the ZIP: `processing_report.csv`, `pass1/lines/` and `pass2/lines/`
  (`ep<episode>_<character>_row<row>.wav`, the names from `v2.exporter.line_name`). The report gives
  each row's timing in milliseconds, frame rate, character, voice, script wording, the dialogue spoken
  and the pass 2 speed, so the workbook is not parsed and no frame rate or worksheet is asked for.
  Every clip is checked first; a missing one is reported by Excel row before anything is stored.
- A row that was not rewritten takes its pass 1 clip as the take and plays it at the report's pass 2
  speed (the same FFmpeg call AD Tool V2 made, so V2's pass 2 audio exactly). A row Gemini rewrote
  takes its pass 2 clip as the take, at 1.0x: the rewritten take before its speed change is not in the
  ZIP, so moving that line's speed slider changes the delivered clip's speed again. The tracks are
  rebuilt with V2's rule, sample-identical to `pass2/tracks/` (a test checks this).
- Lines Gemini rewrote show as edited lines, with the script's wording beside them. Lines AD Tool V2
  marked `MANUAL_REVIEW` or `SKIPPED_REWRITE` (one or two words, not rewritten) keep their note, and
  the review lists how many there are.
- The ZIP's `script.xlsx` is kept only so the export can write changed lines back into it.
- Runs from an earlier AD Tool V2 (no `pass1/lines/` and `pass2/lines/`, or an older report) are refused with a
  message to run the script again.
- Editing a line's words still makes one ElevenLabs request for that line, fitted like the rest.
## The audio card

Two coloured buttons, one per tool, so a ZIP can't be read as the wrong kind. An AD tool ZIP put in
the old single ZIP upload was read as a Dubbing Tool ZIP and failed.

Before anything is uploaded, the page reads the ZIP's list of files (its central directory, at the
end of the file) and checks it matches the button:

- a Dubbing Tool ZIP has `processing_report.csv` and `pass1/` / `pass2/` line clips;
- an AD tool ZIP has `*_main.wav` and `*_overlap_N.wav` and nothing from the Dubbing Tool.

A ZIP in the wrong button is refused at once with "Use Upload AD zip instead" (or "Upload Dubbing zip").
The server repeats every check, so a ZIP that skips the page is refused the same way.

### Recent output on this server

**Or check the server for recent output** opens a list of what both tools finished on this server,
newest first, tagged AD or Dubbing (`GET /recent`). They keep their output for 15 hours. An AD
tool job is listed once its `audio_description.zip` is complete (its `clips/` and `tracks/`
folders are gone). Picking one needs no upload: a Dubbing Tool run is read in place, and an AD
tool ZIP is hard-linked into the session (copied if the two apps are on different disks), so the
AD tool's own copy is never touched.

### Upload Dubbing zip

The ZIP uploads as soon as it is chosen (`POST /v2-runs`), because its episodes are listed in its
report. The episode is then picked, and the review is the same as for
[a run on this server](#dubbing-tool-runs-a-dubbing-zip-or-recent-output-on-this-server), editing
and export included. The script, frame rate and timings all come from the ZIP, so the script card
says "Comes with the Dubbing Tool run" instead of taking a file.

### Upload AD zip

For the AD tool's output (port 5070). The page lists the tracks it found (main first, then overlap
tracks by number). The ZIP uploads once the review starts, alongside the video
(`POST /session/<id>/audio`). When it arrives, `uploaded_audio.py`:

1. checks the server has room for the unpacked tracks (their total size, plus the largest, plus 2 GB);
2. unpacks one track at a time and converts it with FFmpeg to 24 kHz mono 16-bit WAV, so only one
   unpacked file is on disk at a time;
3. names the lanes from the part of the file names that differs: "Main", "Overlap 1", ...;
4. deletes the ZIP once every track is converted (a retry reuses tracks already converted).

**The script is optional.** It can be the AD tool's script (TCR IN, TCR OUT and the narration in the
first three columns, `.xlsx` or `.csv`, with or without a header row) or AD version 2's workbook.
The first worksheet is read, at the frame rate picked in the script card (25 fps unless changed). With a script:

- Each line goes on the lane with the most sound between its TCR IN and TCR OUT, and the panel
  shows that lane's name ("Main", "Overlap 1") as the speaker.
- Where the line's audio starts and ends is measured on that lane from the waveform. Sound above
  about -33 dBFS counts, and the line ends at the first 0.5 s of silence after TCR OUT or where the
  next line on that lane starts. Audio running more than 3 frames past TCR OUT gets the usual `+1.5 s`
  badge.
- A line with no sound in any lane between TCR IN and TCR OUT gets a red **no audio** badge and is
  counted in the summary.

Without a script, the lanes and player work as usual, but the script panel is empty and there are no
subtitles. AD tracks can be cut, moved, re-timed and normalized like a dub and downloaded as one
WAV; the script lines can't be re-dubbed and there is no export (the server refuses both, 409).

## Script panel and subtitles (Block 4)

- The **Script** tab lists every line: TCR IN, character, text (audio tags in amber), and badges
  for audio past TCR OUT (`+0.6 s`), lines pushed late by the previous line, and edited lines.
- The lines **being heard** are highlighted and the list follows playback (it pauses following for
  a few seconds when you scroll it yourself). The same lines appear as **subtitles** on the picture.
- Click a line to jump to it; the play button (or **P**) auditions just that line with a little
  picture before and after, then stops. **↑ / ↓** move between lines.

## Edit and regenerate (Block 5)

- **Edit** (pencil, double-click, or **Enter**) opens the line inline. Change the words and the
  [audio tags]; tag chips insert the tags this episode already uses plus common ElevenLabs ones.
  **Regenerate line** (or **Ctrl + Enter**) re-dubs that one line. Regenerating with the same words
  gives a fresh take, for a line that was not emoted well.
- The server makes **one** ElevenLabs request (same voice, model and settings as the dub), fits
  the new take to its slot, re-places the episode with V2's rule, and rebuilds **only the tracks that changed**: normally just
  that character's. If the change moves the episode's last audio, every track is rebuilt so they
  keep one length, as in V2.
- The page swaps the new track into the player without reloading, redraws the lanes, says which of
  that character's later lines moved, and plays the new take straight away.
- If ElevenLabs fails, the error shows in the editor and nothing changes (clip and track are
  restored). Old takes are not kept.
- Edits are saved with the session (`edits` in `session.json`, script wording kept as `original`)
  and survive a page reload; the uploaded Excel is never modified. Export (Block 6) writes them out.

## Editing the audio: move, scissor, delete, speed, normalize

The waveform tools start with the edit tools. Hover any of them for its name and what it does.
None of them changes the tracks on disk: the review keeps an **edit** (`snippets.py` on the server,
`static/edit_model.js` in the page), a list of pieces of audio per track, each saying which audio it
plays and where. The page plays the edit, and **Download audio** and **Export episode** render the
same edit, sample for sample (the browser tests check the page against the download).

- **Pieces.** When a review opens, each line's audio is one piece, found to the exact sample in the
  track (not from the line's timings, which are rounded to whole milliseconds), so cutting at an
  edge can never leave a sliver behind. On a lane without a script, each stretch of sound is a piece.
- **Move** (arrow). Click a piece to select it; click it again to pick it up. It turns see-through and
  follows the pointer along its lane, with no button held. Click to drop it. Where another piece is
  in the way it goes to the nearest gap that fits (a green outline shows where, before you click);
  when no gap is long enough it stays in hand and says so. Right-click (or a click outside the lanes)
  puts it back. Near another piece's edge it snaps so the two touch exactly. A moved line's slot
  (TCR IN to OUT) moves with it, with a dashed outline where it was.
- **Scissor.** Click a piece to cut it in two; both sides fade over 5 ms so the cut never clicks.
  Within 8 pixels of an edge (never more than 0.15 s, never less than 20 ms) the cut line snaps to the
  exact start or end and turns pink, and a click there cuts nothing.
- **Delete** (bin), or right-click a piece. The piece is gone from the lanes, the player, the download
  and the export. Right-click also plays a piece, selects it, opens its speed, or removes a cut.
- **Speed.** Type 0.5 to 2.0 and Apply. It changes the selected piece only (or the selected line,
  when its audio is one piece), from where it starts, with the pitch kept (FFmpeg `atempo`). 1.0 is
  the audio as built. A new speed is always made from the original audio, never from an earlier
  speed: a whole dubbed line from its ElevenLabs take at its fit speed times the new one, anything
  else from the track as built. If the new length would run into the next piece the page says how
  much room there is and changes nothing. For a line past its TCR OUT it suggests the speed that fits.
- **Normalize** (circle). Measures the integrated loudness (LUFS, ITU-R BS.1770, FFmpeg `ebur128`)
  of the tracks as edited and of the video's sound (or of the original vocal stem, when one is added:
  dialogue against dialogue), and sets one adjustment for every track, held back so the loudest
  moment stays under −1 dBTP. The dB shows on the button. The vocal stem is never changed.
- **Undo / Redo** (and Ctrl + Z, Ctrl + Shift + Z) cover every cut, delete, move, speed and
  loudness change.
- The edit is saved with the session a moment after each change, and always before a download,
  an export or a re-dub.
- **Re-dubbing a line** keeps every other change. A line that was moved keeps its moved place
  (the new take starts as far from its slot as the old one did); a new speed on it is dropped, as
  the take is new. The undo history starts again after a re-dub.
- Sessions made before this keep their scissor cuts: they become pieces when the review opens.

## Export (Block 6)

**Export episode** (top right of the review) downloads `ep<ep>_qc.zip`, with AD version 2's names
(lowercase, spaces as underscores):

| File | Contents |
| --- | --- |
| `ep<ep>_<character>.wav` | One per character, exactly as heard in the review: pieces cut, moved, deleted and re-timed, and the Normalize adjustment |
| `ep<ep>_timeline.csv` | AD version 2's combined timeline with every line where it now plays; deleted lines are left out |
| `processing_report.csv` | AD version 2's report columns: `pass1_` is V2's first take (imported runs) or the take generated here, `pass1_5_` the line's take, `pass2_speed` and `pass2_` the audio as reviewed. A moved line's `start_TCR` / `end_TCR` move with it; `adjusted_*_TCR` is where its audio plays. A deleted line has status `DELETED`. The note says what the review did (moved, cut, deleted). |
| `<script>_qc.xlsx` | The workbook (uploaded, or the run's `script.xlsx`) with the review written in: edited text in TARGET DIALOGUE (Gemini's rewrites and the reviewer's), new TCR IN and TCR OUT for moved lines. Changed cells are highlighted (deleted lines in red) and carry a note: the script wording, "Rewritten by Gemini", the speed, the move with the old TCRs, a cut or a delete. Nothing else in the workbook changes. |
| `qc_changes.csv` | One row per changed line: Excel row, character, TCR IN, changed by (Gemini or reviewer, and what the reviewer did), script wording, final wording, line speed, new TCR IN and OUT, and the kinds of change (text, moved, speed, cut, deleted) |

The session stays open after exporting, so the reviewer can keep working and export again.

## The review screen

Laid out like Subtitle Edit: the video and the script on top, the transport, then the waveform
across the whole width, filling the rest of the screen.

- **Resizing.** Every part can be resized, and each handle goes back to its default on double-click:
  - between the video and the script: the video's share of the width, 15% to 80% (or focus it and
    use ← / →);
  - under the video and script: how tall that row is; the lanes take the rest (or ↑ / ↓);
  - the bottom edge of any lane's name, or the **Lanes** slider: every lane's height.
  Any video shape plays inside its frame without cropping.
- **Zoom.** The waveform shows from 5 minutes down to 6 seconds across its width: the slider, the
  − / + buttons, the − / + keys, or Ctrl + mouse wheel (around the pointer). **Fit line** (Z) fits
  the selected line. Zoomed in to about 20 seconds or less, the waveform is drawn from the decoded
  samples, not the 10 ms peaks, so it stays sharp down to single frames.
- **Moving around.** While playing, the lanes scroll by themselves with the playhead (kept 3/10 in).
  Shift + wheel, a sideways swipe, or the thin bar above the ruler (the whole episode, with the part
  on screen outlined) moves the view; it follows the playhead again 3 seconds later, or at once on
  Play. **Follow** in the waveform tools turns the scrolling off and on.
- **Saved.** Sizes, zoom, lane height and Follow are kept in this browser for next time.

## Original vocal stem

Optional, for checking the AD (or a dub) against the original dialogue. Add it on the upload page
(**Add vocal stem**, below the script and video) or in the review (**Vocal stem** in the waveform
tools). Either way: upload the file, or pick it from Google Drive.

- Up to 3 GB: WAV, FLAC, MP3, M4A, AAC or OGG. It is converted on the server to 24 kHz mono like
  the other lanes. While that runs, the lane says so; the review is usable meanwhile.
- It plays as the last lane, **Vocal stem**, with mute, solo and volume like the rest. Solo it with
  one AD track to hear exactly where they collide. ✕ removes it.
- It is never in **Download audio** or the export, and the edit tools don't change it.
- **Replace vocal stem** (the same button, once a stem is in) swaps a wrong stem for the right one.

### Overlaps with the original dialogue

As soon as the stem is in, the page finds every place where a track plays over the original
dialogue (`static/overlaps.js`, from the 10 ms waveform peaks the page already has):

- A 10 ms stretch overlaps when the track is louder than about −33 dBFS (as "no audio" uses), the
  stem is louder than the **Stem level** (−30 dBFS to start), measured on the tracks as edited
  (moved, re-timed and deleted pieces included). Overlaps less than 0.2 s apart are joined; overlaps shorter than
  0.15 s are ignored (a breath, the tail of a word).
- Shown as red on the track's lane and on the stem's, red marks in the whole-episode bar, an
  "overlaps 1.0 s" badge on the line, and a count in the header and the waveform tools.
- **O** (or ›) jumps to the next overlap, Shift+O (or ‹) to the previous: the playhead goes just
  before it, the view zooms to it and its line is selected.
- **Stem level**: raise it if music bleeding into the stem shows up as overlaps, lower it if quiet
  dialogue is missed. Kept in the browser with the other view settings.
- It runs again after every edit, undo, line change and stem level change, so moving or deleting
  the colliding piece clears its overlap.
- The stem must start at 00:00:00:00 like the video; a stem from a different edit would mark the
  wrong places.

**Google Drive** (optional). Set in `quality_check/.env` (see `.env.example`):
`GOOGLE_SERVICE_ACCOUNT_FILE` (the service account's JSON key, kept outside the repository) and
`STEM_DRIVE_FOLDER_ID` (the folder the vocal-separation tool writes to: the part of its link after
`/folders/`). Share that folder with the service account's e-mail address as a Viewer. The picker
lists the audio files in that folder and in the folders directly inside it, newest first (40 at
most). Without these settings the Drive list is simply not shown.

## How playback stays in sync (Block 3)

- **The video is the master clock.** Play, pause, seek and buffering all belong to the `<video>`;
  the dub tracks follow it through Web Audio (one `AudioBufferSourceNode` per character, a gain
  per character for mute/solo/volume, and a master gain).
- **Output latency is compensated.** Audio is scheduled ahead by the device's output latency
  (from `AudioContext.getOutputTimestamp`), so what you hear matches the frame on screen, even
  on Bluetooth headphones.
- **Drift is corrected.** Every animation frame compares the audio being heard with the video's
  media clock (`requestVideoFrameCallback`). If the smoothed difference exceeds one frame, the
  sources restart at the right offset behind a 10 ms fade. The transport shows the live offset.
- Tracks are decoded at their own 24 kHz rate, so a 2-minute, 7-character episode needs about
  90 MB of browser memory. Long episodes need more: each 24 kHz lane takes about 345 MB per hour,
  so a 106-minute AD review with two overlap tracks and the vocal stem holds about 2.4 GB in the
  browser. That is a lot for one tab: on a machine with little memory, close other heavy tabs first.
- **Pieces** are played as the edit says: one source per piece, scheduled 8 seconds ahead as the
  playhead moves, from the decoded track or from a re-timed render (no copy of a track is made).
  Normalize is one gain on the dub tracks.

### Shortcuts

| Key | Action |
| --- | --- |
| Space | Play or pause |
| ← / → | Back or forward one frame |
| Shift + ← / → | Back or forward one second |
| ↑ / ↓ | Previous or next line |
| P | Play the selected line |
| Enter | Edit the selected line (Ctrl + Enter regenerates, Esc cancels) |
| 1–9 | Mute that character |
| Shift + 1–9 | Solo that character |
| V | Video's own sound on or off (off by default) |
| S | Subtitles on or off |
| + / − | Zoom the waveform in or out |
| Z | Zoom to the selected line |
| C | Scissor on or off (Esc: off) |
| O / Shift + O | Next or previous overlap with the original dialogue |
| Ctrl + Z / Ctrl + Shift + Z | Undo or redo a cut, delete, move, speed or loudness change |

Click or drag anywhere on the lanes to scrub. Ctrl + wheel zooms, Shift + wheel moves along.
Double-click a volume slider to reset it. The same list is in the review's Summary and help tab.

## Sessions

Each episode gets `quality_check/runtime/<session id>/` holding the script, clips, tracks, peaks and
video (and, for an AD zip, the ZIP until its tracks are converted). Uploaded Dubbing Tool ZIPs are kept
in `quality_check/runtime/uploads/`. Reloading the page reopens the session where it was (dubbing or
review). If it is reloaded while an AD zip is still uploading, cancel and upload it again. *New
episode* and *Cancel* delete the session (and stop dubbing before its next ElevenLabs request);
anything older than 15 hours (sessions, their vocal stems and uploaded ZIPs) is removed automatically. Quality Check only reads
`v2/runtime`; it never changes or removes AD Tool V2's runs.

## Tests

The tests use a fake voice instead of ElevenLabs (no credits used) and compare the result with the
real `v2` pipeline. Like `v2`, they need Python 3.11 or 3.12 for `pydub`.

```sh
quality_check/.venv/bin/python -m unittest discover -s quality_check/tests -t . -v
```

The overlap finder has its own check, run with Node: `node quality_check/tests/test_overlaps.mjs`.

## Two-pass speed test (`tools/two_pass_test.py`)

An experiment, separate from the web app: how well does changing a line's speed make it fit its slot?
Pass 1 dubs every line exactly as AD version 2 does; the script measures the spoken part of each clip
(silence before and after the voice is not counted) and computes speed needed = spoken length /
(TCR OUT - TCR IN). Every line more than 0.10 s off then gets pass 2:

- **FFmpeg (default):** `atempo` on the same pass 1 take, pitch preserved, held between 0.7x and 1.5x.
  No ElevenLabs request, so it is free and keeps the performance. This is AD version 2's pass 2
  (the tool calls `v2/audio_speed.py`), now built into both apps.
- **ElevenLabs (`--compare`, optional):** the line dubbed again with ElevenLabs' `speed` setting, held
  between 0.7x and 1.2x (ElevenLabs' range), in extra columns next to the FFmpeg result. Uses credits.

Each line is measured on its own at its TCR IN. Needs FFmpeg installed.

```sh
python -m quality_check.tools.two_pass_test EP01_script.xlsx
python -m quality_check.tools.two_pass_test EP01_script.xlsx --compare
```

Options: `--rows 2-10,14` to test only some rows, `--out NAME.xlsx`, `--tolerance 0.10`, `--fps`, `--sheet`.
Output goes to `quality_check/tools_outputs/` (ignored by git): `two_pass_results_<date>_<time>.xlsx`
(Summary and Lines sheets; calculated columns are Excel formulas) and a matching `_audio/` folder with every
pass 1 and pass 2 clip for listening. Each run gets its own timestamp, so earlier runs are kept. A request ElevenLabs refuses
is noted on its row and the run continues.
