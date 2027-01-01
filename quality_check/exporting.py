"""Block 6: package the reviewed episode in the same layout AD version 2 delivers.

The ZIP holds:
  ep<ep>_<character>.wav         one per character, as edited in the review: pieces cut, moved and
                                 re-timed, and the loudness adjustment (see snippets.py)
  ep<ep>_timeline.csv            V2's combined timeline, with each line where it plays after the edits
  processing_report.csv          V2's report, same columns. pass1_ is V2's first take (imported runs)
                                 or the take generated here; pass1_5_ is the line's take; pass2_ is the
                                 audio as reviewed. start/end_TCR follow a line the reviewer moved;
                                 adjusted_*_TCR is where its audio plays; a deleted line is DELETED
  <script>_qc.xlsx               the workbook with every change written in: edited TARGET DIALOGUE, new
                                 TCR IN / TCR OUT for moved lines, and a note on each changed line
  qc_changes.csv                 one row per changed line: Gemini's rewrites in AD Tool V2 and the
                                 reviewer's text, speed, move, cut and delete changes

File names and CSV formats come from ``v2.exporter`` so downstream steps can treat this ZIP like
an AD version 2 output.
"""

from pathlib import Path
import tempfile

from openpyxl import load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import PatternFill

from v2.audio_speed import Measurement, format_sig, measure
from v2.exporter import (episode_tag, export_archive, format_tcr, safe_component, timeline_names, track_names,
                         write_csv, write_report, write_timeline)

from . import snippets as editing
from .dubbing import clip_path, take_path

CHANGED_FILL = PatternFill("solid", fgColor="FFF2CC")  # Excel's pale yellow "changed" convention
DELETED_FILL = PatternFill("solid", fgColor="F4CCCC")  # and its pale red, for a line taken out
CHANGE_FIELDS = ("excel_row", "character", "start_TCR", "changed_by", "script_dialogue", "reviewed_dialogue",
                 "line_speed", "new_start_TCR", "new_end_TCR", "edit")


class Placed:
    """A line where it plays after the edits, in the shape ``v2.exporter.write_timeline`` reads.
    ``delay_ms`` is measured from the line's own TCR IN, which moves with the line when the reviewer
    moves it: what remains is the delay V2's collision rule gave it."""

    def __init__(self, row, start_ms, end_ms, slot_start_ms):
        self.row, self.start_ms, self.end_ms = row, start_ms, end_ms
        self.delay_ms = max(0, start_ms - slot_start_ms)


def headers_of(sheet):
    return [" ".join(str(c.value or "").upper().split()) for c in sheet[1]]


def edited_workbook(source, target, sheet_name, edits, changes, fps):
    """Copy the workbook, writing the review into it: edited text into TARGET DIALOGUE, new TCR IN and
    TCR OUT for moved lines, and a note on every changed line. Nothing else is touched. Without a
    worksheet name (an imported run), the first worksheet with a TARGET DIALOGUE header is used."""
    book = load_workbook(source)  # full mode: keeps formatting, other sheets and columns as they are
    try:
        if sheet_name:
            sheet = book[sheet_name]
        else:
            sheet = next((s for s in book.worksheets if "TARGET DIALOGUE" in headers_of(s)), book.worksheets[0])
        headers = headers_of(sheet)
        column = headers.index("TARGET DIALOGUE") + 1
        tcr_columns = [headers.index(name) + 1 for name in ("TCR IN", "TCR OUT") if name in headers]
        for row_key in sorted(set(edits) | set(changes), key=int):
            cell = sheet.cell(row=int(row_key), column=column)
            change = changes.get(row_key, {})
            notes = []
            if row_key in edits:
                cell.value = edits[row_key]["text"]
                if edits[row_key].get("by") == "gemini":
                    notes.append("Rewritten by Gemini in AD Tool V2 to fit its slot.")
                notes.append(f"Script wording: {edits[row_key]['original']}")
            if change.get("deleted"):
                notes.append("Deleted in quality check: this line's audio is not in the export.")
            if change.get("shift_ms"):
                notes.append(f"Moved {change['shift_ms'] / 1000:+.2f} s in quality check (was TCR IN "
                             f"{format_tcr(change['old_in'], fps)}, TCR OUT {format_tcr(change['old_out'], fps)}).")
                for tcr_column, value in zip(tcr_columns, (change["new_in"], change["new_out"])):
                    tcr = sheet.cell(row=int(row_key), column=tcr_column)
                    tcr.value = format_tcr(value, fps)
                    tcr.fill = CHANGED_FILL
            if change.get("speed") is not None:
                relative = (f"{change['piece_speed']:.2f}x of its fitted {change['fit']:.2f}x"
                            if change.get("piece_speed", 1.0) != 1.0 else f"fitted speed was {change['fit']:.2f}x")
                notes.append(f"Line speed set to {change['speed']:.2f}x in quality check ({relative}).")
            if change.get("cut"):
                notes.append("Part of this line's audio was cut in quality check.")
            cell.fill = DELETED_FILL if change.get("deleted") else CHANGED_FILL
            cell.comment = Comment("\n".join(notes), "Dubbing Quality Check", width=340, height=120)
        book.save(target)
    finally:
        book.close()


def review_changes(record, rows):
    """What the review did to each line, from the edit: ``{row: change}`` for every changed line and
    ``{row: placement}`` (see ``snippets.row_placements``) for every line, both in ms."""
    edit, renders = record["edit"], record.get("renders") or {}
    rate = edit["rate"]
    to_ms = lambda frames: frames * 1000 // rate
    speeds = record.get("line_speeds") or {}          # set with the old line speed control
    fits = {key: take["fit_speed"] for key, take in (record.get("takes") or {}).items()}
    placements = editing.row_placements(edit, renders)
    built = {str(line["row"]): line for line in record["audio"]["lines"]}
    changes, where = {}, {}
    for row in rows:
        key = str(row.row_number)
        p = placements.get(key)
        if p is None:
            continue
        fit = fits.get(key, 1.0)
        line_speed = speeds.get(key, fit)
        if p.get("silent"):       # no sound to edit: where the track was built to have it
            line = built.get(key, {"audio_start_ms": row.start_ms, "audio_end_ms": row.start_ms})
            where[key] = {"deleted": False, "start_ms": line["audio_start_ms"], "end_ms": line["audio_end_ms"],
                          "edited": False, "audio_ms": 0, "shift_ms": 0, "speed": line_speed}
            continue
        if p["deleted"]:
            where[key] = {"deleted": True}
            changes[key] = {"deleted": True, "fit": fit}
            continue
        shift_ms = round(p["shift"] * 1000 / rate)
        speed = line_speed * p["speed"]
        edited = p["cut"] or p["speed"] != 1.0
        if edited or key not in built:     # where its audio now plays
            start_ms, end_ms = to_ms(p["start"]), -(-p["end"] * 1000 // rate)
        else:                              # as placed when the track was built, moved with the line
            start_ms = built[key]["audio_start_ms"] + shift_ms
            end_ms = built[key]["audio_end_ms"] + shift_ms
        where[key] = {"deleted": False, "start_ms": start_ms, "end_ms": end_ms, "edited": edited,
                      "audio_ms": to_ms(p["audio"]), "shift_ms": shift_ms, "speed": speed}
        change = {}
        if shift_ms:
            change.update(shift_ms=shift_ms, old_in=row.start_ms, old_out=row.end_ms,
                          new_in=row.start_ms + shift_ms, new_out=row.end_ms + shift_ms)
        if key in speeds or p["speed"] != 1.0:
            change.update(speed=speed, piece_speed=p["speed"])
        if p["cut"]:
            change["cut"] = True
        if change:
            changes[key] = dict(change, fit=fit)
    return changes, where


def build_export(folder, record, rows, out_path):
    """Write the delivery ZIP for a reviewed session to ``out_path``."""
    folder = Path(folder)
    fps = record["fps"]
    edits = record.get("edits") or {}
    edit = record["edit"]
    episode = record["summary"]["episode"]
    index = {c["name"]: i for i, c in enumerate(record["summary"]["characters"])}
    changes, where = review_changes(record, rows)
    names = track_names({row.group for row in rows})
    frames = max([*edit["frames"].values(), editing.timeline_end(edit)])

    with tempfile.TemporaryDirectory(dir=folder) as work:
        work = Path(work)
        files = []
        for (ep, character), name in sorted(names.items()):
            target = work / name
            key = str(index[character])
            editing.write_track(folder / "tracks" / f"{key}.wav", edit["tracks"][key], folder / "renders", target,
                                frames, edit["rate"], edit.get("gain_db", 0.0))
            files.append(target)

        slot = lambda row: (row.start_ms + where[str(row.row_number)].get("shift_ms", 0),
                            row.end_ms + where[str(row.row_number)].get("shift_ms", 0))
        kept = [row for row in rows if not where.get(str(row.row_number), {"deleted": True})["deleted"]]
        timeline = work / timeline_names({episode})[episode]
        write_timeline(timeline, [Placed(row, where[str(row.row_number)]["start_ms"],
                                         where[str(row.row_number)]["end_ms"], slot(row)[0]) for row in kept])
        files.append(timeline)

        records = []
        takes = record.get("takes") or {}
        for row in rows:
            key = str(row.row_number)
            if key not in where:
                continue
            placed = where[key]
            tcr_duration = row.end_ms - row.start_ms
            start, end = slot(row) if not placed["deleted"] else (row.start_ms, row.end_ms)
            info = takes.get(key) or {}
            take = take_path(folder, row.row_number)
            line = measure((take if take.is_file() else clip_path(folder, row.row_number)).read_bytes(), tcr_duration)
            if placed["deleted"]:
                played = Measurement(tcr_duration, 0)
            elif placed["edited"]:
                played = Measurement(tcr_duration, placed["audio_ms"])
            else:
                played = measure(clip_path(folder, row.row_number).read_bytes(), tcr_duration)
            measured_take = {f"pass1_5_{k}": v for k, v in fields(line).items()}
            pass1 = info.get("pass1") or fields(line)   # generated here: the take is the first take
            change = changes.get(key, {})
            reviewed = "speed" in change
            kept_status = info.get("status") if info.get("status") in ("MANUAL_REVIEW", "SKIPPED_REWRITE") else None
            status = ("DELETED" if placed["deleted"]
                      else kept_status if kept_status and not reviewed
                      else "OK" if played.within_target else "TCR_OUT_OVERRUN")
            notes = [] if reviewed or placed["deleted"] else [info.get("note", "")]
            if placed["deleted"]:
                notes.append("deleted in quality check")
            if change.get("shift_ms"):
                notes.append(f"moved {change['shift_ms'] / 1000:+.2f} s in quality check")
            if change.get("cut"):
                notes.append("audio cut in quality check")
            original = edits[key]["original"] if key in edits else row.text
            records.append(dict(excel_row=row.row_number, episode=row.episode, character=row.character,
                                voice_id=row.voice_id, start_TCR=format_tcr(start, fps),
                                end_TCR=format_tcr(end, fps), fps=fps, start_ms=start,
                                end_ms=end, tcr_duration_ms=tcr_duration, original_dialogue=original,
                                final_dialogue=row.text, rewritten="yes" if row.text != original else "no",
                                rewrite_attempts=info.get("rewrite_attempts", 0),
                                leading_trim_ms=info.get("leading_trim_ms", ""),
                                **{f"pass1_{k}": v for k, v in pass1.items()}, **measured_take,
                                pass2_speed="" if placed["deleted"] else format_sig(placed["speed"]),
                                pass2_audio_duration_ms=played.audio_duration_ms, pass2_overrun_ms=played.overrun_ms,
                                pass2_percent_overrun=format_sig(played.percent_overrun),
                                within_target="yes" if played.within_target and not placed["deleted"] else "no",
                                status=status, note="; ".join(n for n in notes if n), track=names[row.group],
                                adjusted_start_TCR="" if placed["deleted"] else format_tcr(placed["start_ms"], fps),
                                adjusted_end_TCR="" if placed["deleted"] else format_tcr(placed["end_ms"], fps)))
        report = work / "processing_report.csv"
        write_report(report, sorted(records, key=lambda r: r["excel_row"]))
        files.append(report)

        stem = safe_component(Path(record["script"]["name"]).stem) or "script"
        workbook = work / f"{stem}_qc.xlsx"
        if (folder / "script.xlsx").is_file():
            edited_workbook(folder / "script.xlsx", workbook, record.get("sheet"), edits, changes, fps)
            files.append(workbook)

        by_row = {row.row_number: row for row in rows}
        change_rows = []
        for key in sorted(set(edits) | set(changes), key=int):
            row = by_row[int(key)]
            change = changes.get(key, {})
            by, what = [], []
            if key in edits:
                by.append("Gemini (AD Tool V2)" if edits[key].get("by") == "gemini" else "reviewer")
                what.append("text")
            for flag, label in (("deleted", "deleted"), ("shift_ms", "moved"), ("speed", "speed"), ("cut", "cut")):
                if change.get(flag) is not None and change.get(flag) is not False and change.get(flag) != 0:
                    what.append(label)
            if len(what) > (1 if key in edits else 0):
                by.append("reviewer (" + ", ".join(w for w in what if w != "text") + ")")
            new_in, new_out = (change["new_in"], change["new_out"]) if change.get("shift_ms") else (row.start_ms, row.end_ms)
            change_rows.append({"excel_row": row.row_number, "character": row.character,
                                "start_TCR": format_tcr(row.start_ms, fps), "changed_by": ", ".join(by),
                                "script_dialogue": edits[key]["original"] if key in edits else row.text,
                                "reviewed_dialogue": row.text,
                                "line_speed": f"{change['speed']:.2f}x" if change.get("speed") is not None else "",
                                "new_start_TCR": "" if change.get("deleted") else format_tcr(new_in, fps),
                                "new_end_TCR": "" if change.get("deleted") else format_tcr(new_out, fps),
                                "edit": ", ".join(what)})
        change_file = work / "qc_changes.csv"
        write_csv(change_file, change_rows, CHANGE_FIELDS)
        files.append(change_file)

        out_path = Path(out_path)
        export_archive(out_path, files)
    return {"name": f"{episode_tag(episode)}_qc.zip", "changes": len(change_rows),
            "tracks": len(names), "workbook": workbook.name}


def fields(measurement):
    """A measurement as report values (speeds and percentages to 8 significant figures)."""
    return {"audio_duration_ms": measurement.audio_duration_ms, "overrun_ms": measurement.overrun_ms,
            "percent_overrun": format_sig(measurement.percent_overrun),
            "desired_speed": format_sig(measurement.desired_speed)}
