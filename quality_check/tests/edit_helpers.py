"""Edits made the way the review page makes them (static/edit_model.js), for the server tests: split a
piece, delete one, move one, re-time one. Every helper takes the edit from the server and returns a
new one; ``save`` sends it."""

import copy
import uuid

FADE_MS = 5


def fresh_id():
    return "p" + uuid.uuid4().hex[:10]


def length(s):
    return s["end"] - s["start"]


def pieces(edit, track):
    return sorted(edit["tracks"][str(track)], key=lambda s: s["at"])


def piece_at(edit, track, sample):
    """The piece playing at ``sample`` on a track (timeline position)."""
    return next(s for s in pieces(edit, track) if s["at"] <= sample < s["at"] + length(s))


def line_pieces(edit, row):
    key = next(k for k, rows in edit["rows"].items() if str(row) in rows)
    return key, [s for s in pieces(edit, key) if s["row"] == row]


def split(edit, track, sample):
    """Cut the piece under ``sample`` in two, fading both sides of the cut."""
    edit = copy.deepcopy(edit)
    snippets = edit["tracks"][str(track)]
    s = piece_at(edit, track, sample)
    offset = sample - s["at"]
    left = dict(s, end=s["start"] + offset, fade_out=True)
    right = dict(s, id=fresh_id(), start=s["start"] + offset, at=sample, fade_in=True)
    snippets[snippets.index(s)] = left
    snippets.append(right)
    return edit


def delete(edit, track, sample):
    edit = copy.deepcopy(edit)
    s = piece_at(edit, track, sample)
    edit["tracks"][str(track)].remove(s)
    return edit


def delete_line(edit, row):
    edit = copy.deepcopy(edit)
    key, found = line_pieces(edit, row)
    edit["tracks"][key] = [s for s in edit["tracks"][key] if s["row"] != row]
    return edit


def move(edit, track, piece_id, at):
    edit = copy.deepcopy(edit)
    for s in edit["tracks"][str(track)]:
        if s["id"] == piece_id:
            s["at"] = at
    return edit


def use_render(edit, track, piece_id, render_id, render):
    """Replace a piece by its re-timed version, starting where the piece started."""
    edit = copy.deepcopy(edit)
    snippets = edit["tracks"][str(track)]
    s = next(s for s in snippets if s["id"] == piece_id)
    snippets[snippets.index(s)] = dict(s, id=fresh_id(), src=render_id, start=0, end=render["frames"])
    return edit


def save(client, sid, edit):
    return client.post(f"/session/{sid}/edit", json=edit)


def retime_line(client, sid, row, speed):
    """What the Speed tool does to a whole line: render it, then play the render in its place."""
    edit = client.get(f"/session/{sid}").get_json()["edit"]
    key, found = line_pieces(edit, row)
    start, end = edit["rows"][key][str(row)]
    response = client.post(f"/session/{sid}/renders",
                           json={"track": int(key), "start": start, "end": end, "speed": speed, "row": row})
    if response.status_code != 201:
        return response, edit
    body = response.get_json()
    edit = use_render(edit, key, found[0]["id"], body["id"], body["render"])
    return save(client, sid, edit), edit
