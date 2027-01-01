"""The review's edit model: every track is a list of snippets, positioned to the sample.

A snippet is one stretch of audio on one track's timeline:

    {"id": "s12", "src": "track", "start": 24000, "end": 48000, "at": 30000,
     "fade_in": False, "fade_out": True, "row": 7}

* ``src`` is where its samples come from: ``"track"`` (the track's own WAV, as built) or a render
  id (the same audio re-timed by the speed tool, see ``speed_render.py``).
* ``start``/``end`` are sample offsets into that source (end exclusive); ``at`` is the sample on
  the timeline where it plays. Its length is always ``end - start``.
* ``fade_in``/``fade_out`` mark edges made by the scissor: those (and only those) fade over
  ``FADE_MS``, because a split cuts through sound. Edges found in the audio itself need no fade,
  so an unedited track renders bit-identical to its WAV and a moved line is an exact copy.
* ``row`` is the script line the audio belongs to (None for sound no line claims).

Nothing on disk is ever changed: deleting removes a snippet from the list, moving changes ``at``,
speed swaps ``src`` for a render. Playback (``static/player.js``), the one-file download and the
export all read this one list, so what is heard is what is delivered.

The edit also carries ``base``: a token of the track files it describes. Rebuilding a track (a line
re-dubbed) changes it, so a save from a page that still shows the old audio is refused instead of
landing the old positions on the new audio.

Snippet edges come from the samples, not from line timings: a line's reported end is its clip
length rounded down to whole milliseconds (up to 23 samples short at 24 kHz), and lanes without
lines used to be read from 10 ms peaks. Those gaps are what left slivers behind after a delete.
"""

from array import array
import bisect
import re
import sys
import uuid
import warnings
import wave

with warnings.catch_warnings():          # deprecated in 3.12, gone in 3.13 (pip install audioop-lts)
    warnings.simplefilter("ignore", DeprecationWarning)
    import audioop

VERSION = 1
FADE_MS = 5                      # fade at edges made by a split, so a cut through sound never clicks
BLOCK_MS = 10                    # envelope resolution; edges are then found to the sample
DUB_PAD_MS = 20                  # a dubbed line's audio is placed exactly: look this far past it
AUDIO_PAD_MS = 120               # uploaded audio's lines were measured from 10 ms peaks: look further
SOUND_GAP_MS = 500               # on a lane without lines, a silence this long separates two snippets
MIN_THRESHOLD = 16               # about -66 dBFS: the quietest sound that counts on a noisy track
DIGITAL_SILENCE_SHARE = 0.02     # a track with this share of exactly-silent blocks was built on silence
MAX_SNIPPETS = 20_000            # per track
TIMELINE_SLACK_S = 60            # a snippet may end this far past the episode (slowed down at the end)
CHUNK_SECONDS = 10
ID = re.compile(r"[A-Za-z0-9_-]{1,40}")


class EditError(ValueError):
    """The page sent an edit that doesn't fit the session."""


class StaleEdit(EditError):
    """The page's edit describes tracks that have since been rebuilt."""


# ---------------------------------------------------------------------------------- reading audio
def open_wav(path):
    wav = wave.open(str(path), "rb")
    if wav.getnchannels() != 1 or wav.getsampwidth() != 2:
        wav.close()
        raise ValueError(f"{path}: expected mono 16-bit PCM")
    return wav


def _native(data):
    """WAV bytes (little-endian) in the byte order audioop and array use."""
    return audioop.byteswap(data, 2) if sys.byteorder == "big" else data


def little_endian(data):
    return audioop.byteswap(data, 2) if sys.byteorder == "big" else data


def track_frames(path):
    with open_wav(path) as wav:
        return wav.getnframes(), wav.getframerate()


def read_frames(wav, start, count):
    """``count`` samples from ``start`` (native order); past the end reads as silence."""
    total = wav.getnframes()
    data = b""
    if start < total and count > 0:
        wav.setpos(max(0, start))
        data = _native(wav.readframes(min(count, total - start)))
    return data + bytes(2 * count - len(data))


def envelope(path):
    """``(rate, block_frames, maxima)``: the loudest absolute sample of every 10 ms block."""
    with open_wav(path) as wav:
        rate = wav.getframerate()
        block = max(1, rate * BLOCK_MS // 1000)
        maxima = array("i")
        while True:
            data = _native(wav.readframes(block * 100 * CHUNK_SECONDS))
            if not data:
                break
            step = block * 2
            for i in range(0, len(data), step):
                maxima.append(audioop.max(data[i:i + step], 2))
    return rate, block, maxima


def threshold(maxima):
    """What counts as sound: any non-zero sample on a track built on digital silence (every dub and
    AD tool track), else a level just above the track's own noise floor."""
    if not maxima:
        return 0
    if sum(1 for m in maxima if m == 0) >= DIGITAL_SILENCE_SHARE * len(maxima):
        return 0
    floor = sorted(maxima)[len(maxima) // 10]
    return max(MIN_THRESHOLD, 2 * floor)


def exact_span(wav, block, maxima, lo, hi, limit):
    """``[start, end)``: from the first to the last sample louder than ``limit`` inside ``[lo, hi)``,
    found to the sample (the 10 ms envelope only says which blocks to read). None if it is silent.
    Bounds are exact: a block shared with a neighbouring line never lends it this line's sound."""
    lo, hi = max(0, lo), min(len(maxima) * block, hi)
    if hi <= lo:
        return None
    start = None
    for b in range(lo // block, -(-hi // block)):
        if maxima[b] <= limit:
            continue
        a0, a1 = max(lo, b * block), min(hi, (b + 1) * block)
        samples = array("h", read_frames(wav, a0, a1 - a0))
        hit = next((i for i, v in enumerate(samples) if abs(v) > limit), None)
        if hit is not None:
            start = a0 + hit
            break
    if start is None:
        return None
    for b in range(-(-hi // block) - 1, start // block - 1, -1):
        if maxima[b] <= limit:
            continue
        a0, a1 = max(start, b * block), min(hi, (b + 1) * block)
        samples = array("h", read_frames(wav, a0, a1 - a0))
        hit = next((i for i in range(len(samples) - 1, -1, -1) if abs(samples[i]) > limit), None)
        if hit is not None:
            return start, a0 + hit + 1
    return start, start + 1


# ---------------------------------------------------------------------------------- initial snippets
def _regions(maxima, limit, lo, hi, gap_blocks):
    """Stretches of loud blocks in ``[lo, hi)``, split where a silence lasts ``gap_blocks``."""
    out, start, last = [], None, None
    for b in range(max(0, lo), min(len(maxima), hi)):
        if maxima[b] <= limit:
            continue
        if start is None:
            start = b
        elif b - last >= gap_blocks:
            out.append((start, last))
            start = b
        last = b
    if start is not None:
        out.append((start, last))
    return out


def initial_track(path, lines, pad_ms):
    """Snippets for one track as it was built: one per line (the line's exact audio), plus one per
    stretch of sound that no line claims. ``lines`` are the session's lines on this track.

    Returns ``(snippets, rows)``: ``rows`` maps each line to the ``[start, end)`` of its audio in the
    track (what "the whole line" is when its speed changes, and how re-dubbing finds it again).
    """
    rate, block, maxima = envelope(path)
    limit = threshold(maxima)
    frames, _rate = track_frames(path)
    ms = lambda value: int(value) * rate // 1000
    pad = ms(pad_ms)
    ordered = sorted(lines, key=lambda line: (line["audio_start_ms"], line["row"]))

    # Each line owns a window around where its audio was placed (or measured); neighbours share
    # the gap between them. A line's snippet is its exact sound within its window.
    windows = []
    for k, line in enumerate(ordered):
        lo, hi = ms(line["audio_start_ms"]) - pad, ms(line["audio_end_ms"]) + pad
        if k:
            previous = ordered[k - 1]
            lo = max(lo, _boundary(ms(previous["audio_end_ms"]), ms(line["audio_start_ms"])))
        if k + 1 < len(ordered):
            following = ordered[k + 1]
            hi = min(hi, _boundary(ms(line["audio_end_ms"]), ms(following["audio_start_ms"])))
        windows.append((max(0, lo), min(frames, max(lo + 1, hi))))

    snippets, rows, claimed = [], {}, []
    with open_wav(path) as wav:
        for line, (lo, hi) in zip(ordered, windows):
            span = exact_span(wav, block, maxima, lo, hi, limit)
            if span is None:
                # A line with no sound has no piece (its slot stays free to drop audio into); its
                # extent is empty, at where its audio would have been.
                at = max(0, min(frames, ms(line["audio_start_ms"])))
                rows[str(line["row"])] = [at, at]
                continue
            rows[str(line["row"])] = list(span)
            claimed.append(span)
            snippets.append(_snippet(span, row=line["row"]))

        # Sound outside every line's window: its own snippets (a whole lane when there is no script).
        gap_blocks = max(1, SOUND_GAP_MS // BLOCK_MS)
        for first, last in _regions(maxima, limit, 0, len(maxima), gap_blocks):
            for piece in _subtract((first * block, (last + 1) * block), claimed):
                span = exact_span(wav, block, maxima, piece[0], piece[1], limit)
                if span is not None:
                    snippets.append(_snippet(span))
    snippets.sort(key=lambda s: s["at"])
    for n, s in enumerate(snippets):
        s["id"] = f"t{n}"
    return snippets, rows


def _boundary(end_of_one, start_of_next):
    """Where one line's window ends and the next one's begins: the middle of the silence between
    them, or the next line's start when they touch or overlap."""
    return (end_of_one + start_of_next) // 2 if start_of_next > end_of_one else start_of_next


def _subtract(span, taken):
    """Parts of ``span`` not inside any of ``taken``."""
    pieces = [span]
    for a, b in taken:
        pieces = [p for s, e in pieces for p in ((s, min(e, a)), (max(s, b), e)) if p[1] > p[0]]
    return pieces


def _snippet(span, row=None, fade_in=False, fade_out=False):
    start, end = span
    return {"id": "", "src": "track", "start": start, "end": end, "at": start,
            "fade_in": fade_in, "fade_out": fade_out, "row": row}


def initial_edit(folder, audio, pad_ms, tracks=None, base=None):
    """The edit for the tracks as built: nothing changed yet. ``tracks`` limits it to some tracks
    (after a rebuild); the others are left out of the result."""
    by_track = {}
    for line in audio["lines"]:
        by_track.setdefault(line["char_index"], []).append(line)
    edit = {"version": VERSION, "base": base or new_base(), "rate": audio["sample_rate"], "gain_db": 0.0,
            "tracks": {}, "rows": {}, "frames": {}}
    for track in audio["tracks"]:
        index = track["index"]
        if tracks is not None and index not in tracks:
            continue
        path = folder / "tracks" / f"{index}.wav"
        snippets, rows = initial_track(path, by_track.get(index, []), pad_ms)
        edit["tracks"][str(index)] = snippets
        edit["rows"][str(index)] = rows
        edit["frames"][str(index)] = track_frames(path)[0]
    return edit


def new_base():
    return uuid.uuid4().hex[:12]


# ---------------------------------------------------------------------------------- lengths and rows
def length(snippet):
    return snippet["end"] - snippet["start"]


def speed_of(snippet, renders):
    return 1.0 if snippet["src"] == "track" else renders[snippet["src"]]["speed"]


def natural_at(snippet, renders):
    """Where this audio would play had it never been moved: its place in the track as built. A
    render keeps the start of the audio it re-timed, and its samples follow on from there."""
    if snippet["src"] == "track":
        return snippet["start"]
    return renders[snippet["src"]]["base_start"] + snippet["start"]


def base_range(snippet, renders):
    """The stretch of the track as built that this piece plays (re-timed, for a render): what a new
    speed is always made from, so speed changes never stack."""
    if snippet["src"] == "track":
        return snippet["start"], snippet["end"]
    render = renders[snippet["src"]]
    a = render["base_start"] + round(snippet["start"] * render["speed"])
    b = render["base_start"] + round(snippet["end"] * render["speed"])
    return max(render["base_start"], a), min(render["base_end"], max(a + 1, b))


def timeline_end(edit):
    return max([0, *(s["at"] + length(s) for snippets in edit["tracks"].values() for s in snippets)])


# ---------------------------------------------------------------------------------- validation
def validate(payload, current, renders, limit_frames):
    """A clean copy of the page's edit, or EditError. ``current`` is the edit on the server: its
    base token, tracks, rows and frame counts are kept from it (the page can't change those)."""
    if not isinstance(payload, dict):
        raise EditError("The edit must be an object.")
    if payload.get("base") != current["base"]:
        raise StaleEdit("The audio changed on the server (a line was re-dubbed), so the latest edits were "
                        "loaded instead.")
    gain = payload.get("gain_db", 0.0)
    if not isinstance(gain, (int, float)) or isinstance(gain, bool) or not -40.0 <= gain <= 24.0:
        raise EditError("The loudness adjustment must be between -40 dB and +24 dB.")
    tracks = payload.get("tracks")
    if not isinstance(tracks, dict) or set(tracks) != set(current["tracks"]):
        raise EditError("The edit must list every track of this episode.")
    clean = {}
    for key, snippets in tracks.items():
        if not isinstance(snippets, list):
            raise EditError("Each track's snippets must be a list.")
        if len(snippets) > MAX_SNIPPETS:
            raise EditError(f"At most {MAX_SNIPPETS} pieces per track.")
        frames = current["frames"][key]
        known_rows = {int(row) for row in current["rows"].get(key, {})}
        out, ids = [], set()
        for item in snippets:
            s = _clean_snippet(item, key, frames, renders, known_rows, limit_frames)
            if s["id"] in ids:
                raise EditError("Two pieces have the same id.")
            ids.add(s["id"])
            out.append(s)
        _check_disjoint(out, key)
        clean[key] = sorted(out, key=lambda s: s["at"])
    return dict(current, tracks=clean, gain_db=float(gain))


def _whole(value, name):
    if not isinstance(value, int) or isinstance(value, bool):
        words = {"at": "position", "start": "start", "end": "end"}
        raise EditError(f"A piece's {words.get(name, name)} must be a whole number of samples.")
    return value


def _clean_snippet(item, key, frames, renders, known_rows, limit_frames):
    if not isinstance(item, dict):
        raise EditError("Each piece must be an object.")
    sid, src = item.get("id"), item.get("src")
    if not isinstance(sid, str) or not ID.fullmatch(sid):
        raise EditError("A piece has no valid id.")
    start, end, at = (_whole(item.get(name), name) for name in ("start", "end", "at"))
    if src == "track":
        source_frames = frames
    elif isinstance(src, str) and src in renders and str(renders[src]["track"]) == key:
        source_frames = renders[src]["frames"]
    else:
        raise EditError("A piece refers to audio that is not on this track.")
    if not 0 <= start < end <= source_frames:
        raise EditError("A piece is outside its audio.")
    if at < 0 or at + (end - start) > limit_frames:
        raise EditError("A piece was placed outside the episode.")
    row = item.get("row")
    if row is not None and (not isinstance(row, int) or isinstance(row, bool) or row not in known_rows):
        raise EditError("A piece names a line that is not on its track.")
    return {"id": sid, "src": src, "start": start, "end": end, "at": at,
            "fade_in": bool(item.get("fade_in")), "fade_out": bool(item.get("fade_out")), "row": row}


def _check_disjoint(snippets, key):
    """Pieces on one track never play over each other, and no audio is used twice."""
    by_at = sorted(snippets, key=lambda s: s["at"])
    for a, b in zip(by_at, by_at[1:]):
        if b["at"] < a["at"] + length(a):
            raise EditError("Two pieces on one track would play at the same time.")
    by_source = {}
    for s in snippets:
        by_source.setdefault(s["src"], []).append((s["start"], s["end"]))
    for spans in by_source.values():
        spans.sort()
        for (a0, a1), (b0, _b1) in zip(spans, spans[1:]):
            if b0 < a1:
                raise EditError("The same audio is used twice on one track.")


# ---------------------------------------------------------------------------------- old sessions
def migrate_cuts(edit, cuts, rate):
    """Sessions saved before snippets kept the scissor's work as split points and deleted ranges
    (ms): apply them to a fresh edit, so nothing a reviewer did is lost."""
    if not cuts:
        return edit
    ms = lambda value: int(value) * rate // 1000
    for key, snippets in edit["tracks"].items():
        points = sorted(ms(p["ms"]) for p in cuts.get("points", []) if str(p["track"]) == key)
        deleted = [(ms(d["start_ms"]), ms(d["end_ms"])) for d in cuts.get("deleted", []) if str(d["track"]) == key]
        pieces = []
        for s in snippets:
            for p in [p for p in points if s["start"] < p < s["end"]]:
                left = dict(s, end=p, fade_out=True)
                s = dict(s, start=p, at=s["at"] + (p - s["start"]), fade_in=True)
                pieces.append(left)
            pieces.append(s)
        kept = [s for s in pieces if not any(a <= (s["at"] + s["at"] + length(s)) // 2 < b for a, b in deleted)]
        for n, s in enumerate(kept):
            s["id"] = f"m{n}"
        edit["tracks"][key] = kept
    return edit


# ---------------------------------------------------------------------------------- after a rebuild
def reconcile(old, fresh, renders, regenerated_row=None):
    """The edit after some tracks were rebuilt (a line re-dubbed). ``fresh`` is ``initial_edit`` for
    the rebuilt tracks only; ``old`` is the edit before. Every other line's pieces follow their audio
    if the rebuild moved it (and stay put if the reviewer had moved them); the re-dubbed line gets its
    new audio as one piece, at the place the reviewer had moved it to. Renders of lines that moved
    are re-anchored in ``renders`` (changed in place); renders of the re-dubbed line are returned as
    no longer needed. Returns ``(edit, dropped render ids, lines that found no room)``.
    """
    edit = dict(old, base=fresh["base"], tracks=dict(old["tracks"]), rows=dict(old["rows"]),
                frames=dict(old["frames"]))
    dropped, homeless = set(), []
    for key, new_snippets in fresh["tracks"].items():
        old_rows, new_rows = old["rows"].get(key, {}), fresh["rows"][key]
        # Rows that moved in the rebuild: their audio is the same samples, placed elsewhere.
        shift = {row: new_rows[row][0] - old_rows[row][0] for row in new_rows if row in old_rows}
        kept, followed = [], set()
        for s in old["tracks"].get(key, []):
            row = str(s["row"]) if s["row"] is not None else None
            if row is None:
                kept.append(dict(s))           # sound no line claims: the rebuild didn't touch it
                continue
            if row == str(regenerated_row) or row not in shift:
                if s["src"] != "track":
                    dropped.add(s["src"])
                continue
            delta = shift[row]
            moved_by_reviewer = s["at"] != natural_at(s, renders)
            if s["src"] == "track":
                s = dict(s, start=s["start"] + delta, end=s["end"] + delta)
            else:
                render = renders[s["src"]]
                if not render.get("_shifted"):
                    render.update(base_start=render["base_start"] + delta, base_end=render["base_end"] + delta,
                                  _shifted=True)
                s = dict(s)
            if not moved_by_reviewer:
                s["at"] += delta
                if delta:
                    followed.add(id(s))
            kept.append(s)
        for render in renders.values():
            render.pop("_shifted", None)
        # A piece that followed its audio may now meet one the reviewer had moved there: it goes to
        # the nearest room instead (the reviewer's placement wins).
        kept.sort(key=lambda s: s["at"])
        for s in [s for s in kept if id(s) in followed]:
            others = [o for o in kept if o is not s]
            if any(o["at"] < s["at"] + length(s) and s["at"] < o["at"] + length(o) for o in others):
                kept.remove(s)
                placed = drop_position([dict(o, id=str(i)) for i, o in enumerate(others)], dict(s, id=None),
                                       s["at"], limit=None)
                if placed is None:
                    homeless.append(s["row"])
                else:
                    kept.append(dict(s, at=placed))

        # The re-dubbed line: its new audio, as far from its natural place as the reviewer moved it.
        if regenerated_row is not None and str(regenerated_row) in new_rows:
            old_pieces = [s for s in old["tracks"].get(key, []) if s["row"] == int(regenerated_row)]
            fresh_piece = next(s for s in new_snippets if s["row"] == int(regenerated_row))
            delta = 0
            if old_pieces:
                first = min(old_pieces, key=lambda s: s["at"])
                delta = first["at"] - natural_at(first, renders)
            piece = dict(fresh_piece, at=fresh_piece["at"] + delta, id=f"r{uuid.uuid4().hex[:10]}")
            placed = drop_position(kept, piece, piece["at"], limit=None)
            if placed is None:
                homeless.append(int(regenerated_row))
            else:
                kept.append(dict(piece, at=placed))
        # Lines the rebuild created on this track (a track rebuilt from scratch) appear whole.
        have = {s["row"] for s in kept if s["row"] is not None}
        for s in new_snippets:
            if s["row"] is not None and s["row"] not in have and str(s["row"]) not in old_rows:
                kept.append(dict(s))
        kept.sort(key=lambda s: s["at"])
        used = set()
        for s in kept:
            if not s["id"] or s["id"] in used:
                s["id"] = f"r{uuid.uuid4().hex[:10]}"
            used.add(s["id"])
        edit["tracks"][key] = kept
        edit["rows"][key] = new_rows
        edit["frames"][key] = fresh["frames"][key]
    return edit, dropped, homeless


def drop_position(others, snippet, desired, limit):
    """Where ``snippet`` (length from its start/end) lands when dropped at ``desired``: there if it
    fits between the ``others``, else the nearest place that does. None if there is no room at all.
    ``limit`` is the last sample of the timeline (None: no limit)."""
    size = length(snippet)
    spans = sorted((s["at"], s["at"] + length(s)) for s in others if s["id"] != snippet["id"])
    gaps, cursor = [], 0
    for a, b in spans:
        if a > cursor:
            gaps.append((cursor, a))
        cursor = max(cursor, b)
    gaps.append((cursor, limit if limit is not None else max(cursor, desired) + size))
    best = None
    for a, b in gaps:
        if b - a < size:
            continue
        place = min(max(desired, a), b - size)
        if best is None or abs(place - desired) < abs(best - desired):
            best = place
    return best


# ---------------------------------------------------------------------------------- rendering
def _fade_frames(rate):
    return max(1, rate * FADE_MS // 1000)


def _apply_fades(data, offset, snippet, rate):
    """Fade the samples of ``data`` (native 16-bit), which start ``offset`` samples into the snippet.
    The gain is n / F over the first F samples (fade in) and (L - n) / F over the last F (fade out),
    the same line Web Audio's linearRampToValueAtTime draws, so playback and file agree."""
    if not (snippet["fade_in"] or snippet["fade_out"]):
        return data
    fade, size = _fade_frames(rate), length(snippet)
    samples = array("h", data)
    count = len(samples)
    touched = set()
    if snippet["fade_in"]:
        touched.update(range(max(0, -offset), min(count, fade - offset)))
    if snippet["fade_out"]:
        touched.update(range(max(0, size - fade - offset), min(count, size - offset)))
    for i in touched:           # each sample once, with the lower of the two gains
        n = offset + i
        gain = min(1.0, n / fade if snippet["fade_in"] else 1.0,
                   (size - n) / fade if snippet["fade_out"] else 1.0)
        samples[i] = int(round(samples[i] * max(0.0, gain)))
    return samples.tobytes()


class TrackRenderer:
    """One track's edited audio, a chunk at a time: ``read(start, count)`` returns native 16-bit
    samples of the timeline. Sources (the track WAV, renders) are opened once."""

    def __init__(self, base_path, snippets, renders_dir, rate):
        self.rate = rate
        self.snippets = sorted(snippets, key=lambda s: s["at"])
        self._ends = [s["at"] + length(s) for s in self.snippets]   # increasing: pieces are apart
        self._files = {}
        self._paths = {"track": base_path}
        for s in self.snippets:
            if s["src"] != "track":
                self._paths[s["src"]] = renders_dir / f"{s['src']}.wav"

    def _source(self, src):
        if src not in self._files:
            self._files[src] = open_wav(self._paths[src])
        return self._files[src]

    def read(self, start, count):
        out = bytearray(2 * count)
        end = start + count
        # Pieces on a track never overlap (validate() makes sure), so each is written in place.
        i = bisect.bisect_left(self._ends, start + 1)
        for s in self.snippets[i:]:
            a, b = s["at"], s["at"] + length(s)
            if a >= end:
                break
            lo, hi = max(a, start), min(b, end)
            data = read_frames(self._source(s["src"]), s["start"] + (lo - a), hi - lo)
            out[2 * (lo - start):2 * (hi - start)] = _apply_fades(data, lo - a, s, self.rate)
        return bytes(out)

    def close(self):
        for wav in self._files.values():
            wav.close()
        self._files.clear()


def gain_factor(gain_db):
    return 10 ** (gain_db / 20)


def _gained(data, factor):
    return data if factor == 1.0 else audioop.mul(data, 2, factor)


def write_track(base_path, snippets, renders_dir, target, frames, rate, gain_db=0.0):
    """Write one track as edited (``frames`` long) to ``target``."""
    renderer = TrackRenderer(base_path, snippets, renders_dir, rate)
    factor = gain_factor(gain_db)
    try:
        with wave.open(str(target), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(rate)
            position = 0
            while position < frames:
                count = min(rate * CHUNK_SECONDS, frames - position)
                out.writeframes(little_endian(_gained(renderer.read(position, count), factor)))
                position += count
    finally:
        renderer.close()


def mix(sources, target, frames, rate, gain_db=0.0):
    """Every track as edited, mixed into one mono 16-bit WAV. ``sources`` is a list of
    ``(base_path, snippets, renders_dir)``. Samples add with clipping, as a desk would."""
    renderers = [TrackRenderer(path, snippets, renders_dir, rate) for path, snippets, renders_dir in sources]
    factor = gain_factor(gain_db)
    try:
        with wave.open(str(target), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(rate)
            position = 0
            while position < frames:
                count = min(rate * CHUNK_SECONDS, frames - position)
                total = bytes(2 * count)
                for renderer in renderers:
                    total = audioop.add(total, _gained(renderer.read(position, count), factor), 2)
                out.writeframes(little_endian(total))
                position += count
    finally:
        for renderer in renderers:
            renderer.close()


# ---------------------------------------------------------------------------------- the script's lines
def row_placements(edit, renders):
    """Where each line's audio plays after the edits: ``{row: {"start", "end", "shift", "speed",
    "pieces"}}`` in samples, or ``{"deleted": True}`` for a line whose audio was all removed.
    ``shift`` is how far the reviewer moved the line (its first piece), ``speed`` the speed of its
    longest piece."""
    out = {}
    for key, rows in edit["rows"].items():
        pieces = {}
        for s in edit["tracks"].get(key, []):
            if s["row"] is not None:
                pieces.setdefault(str(s["row"]), []).append(s)
        for row, extent in rows.items():
            kept = sorted(pieces.get(row, []), key=lambda s: s["at"])
            if not kept and extent[0] == extent[1]:
                out[row] = {"deleted": False, "silent": True, "track": int(key)}
                continue
            if not kept:
                out[row] = {"deleted": True, "track": int(key)}
                continue
            longest = max(kept, key=length)
            out[row] = {"deleted": False, "track": int(key), "start": kept[0]["at"],
                        "end": max(s["at"] + length(s) for s in kept),
                        "shift": kept[0]["at"] - natural_at(kept[0], renders),
                        "speed": speed_of(longest, renders), "pieces": len(kept),
                        "audio": sum(length(s) for s in kept),
                        # only the scissor makes faded edges: a faded piece is part of a cut line
                        "cut": len(kept) > 1 or any(s["fade_in"] or s["fade_out"] for s in kept)}
    return out
