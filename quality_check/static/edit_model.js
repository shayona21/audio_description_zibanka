/*
 * The edit: every track as a list of pieces (snippets) of audio, in samples. The same model as the
 * server's snippets.py, which validates each save and renders the download and the export from it.
 *
 *   piece = { id, src, start, end, at, fade_in, fade_out, row }
 *     src       "track" (the track as built) or a render id (a piece re-timed with the Speed tool)
 *     start/end the stretch of that source the piece plays, [start, end)
 *     at        where on the timeline it starts playing
 *     fade_*    a 5 ms fade at an edge the scissor made, so a cut through sound never clicks
 *     row       the script line (Excel row) it belongs to, or null
 *
 *   edit = { version, base, rate, gain_db, tracks: {key: [piece]}, rows: {key: {row: [start, end]}},
 *            frames: {key: n} }
 *
 * Rules kept by every function here (and checked again by the server): pieces on one track never
 * play at the same time, and no stretch of a source is used twice. Functions never change their
 * arguments: each returns a new edit, so undo is a list of earlier edits.
 *
 * Pure functions only (no DOM): tests/test_edit_model.mjs runs them under Node.
 */

export const FADE_MS = 5;
export const MIN_PIECE_MS = 20;        // a split never leaves a piece shorter than this
export const SNAP_PX = 8;              // the scissor and the move tool snap to an edge this close...
export const MAX_SNAP_MS = 150;        // ...but never further than this, however far out the zoom is

export const length = p => p.end - p.start;
export const endOf = p => p.at + length(p);
const byAt = (a, b) => a.at - b.at;

let counter = 0;
/** A fresh piece id (the server accepts [A-Za-z0-9_-]{1,40}). */
export function newId(prefix = 'p') {
    counter = (counter + 1) % 1e6;
    return `${prefix}${Date.now().toString(36)}${counter.toString(36)}${Math.floor(Math.random() * 1296).toString(36)}`;
}

export function clone(edit) {
    return { ...edit, tracks: Object.fromEntries(Object.entries(edit.tracks).map(([k, list]) => [k, list.map(p => ({ ...p }))])) };
}

export function pieces(edit, key) {
    return [...(edit.tracks[String(key)] || [])].sort(byAt);
}

/** The piece playing at timeline sample `sample` on a track, or null. */
export function pieceAt(edit, key, sample) {
    return (edit.tracks[String(key)] || []).find(p => p.at <= sample && sample < endOf(p)) || null;
}

export function findPiece(edit, key, id) {
    return (edit.tracks[String(key)] || []).find(p => p.id === id) || null;
}

function replaceTrack(edit, key, list) {
    return { ...edit, tracks: { ...edit.tracks, [String(key)]: [...list].sort(byAt) } };
}

/** The speed a piece plays at, against the audio as built (1 for the track itself). */
export function speedOf(piece, renders) {
    return piece.src === 'track' ? 1 : (renders[piece.src] ? renders[piece.src].speed : 1);
}

/** Where this audio would play had it never been moved (same rule as snippets.natural_at). */
export function naturalAt(piece, renders) {
    if (piece.src === 'track') return piece.start;
    const r = renders[piece.src];
    return r ? r.base_start + piece.start : piece.at;
}

/** The stretch of the track as built this piece plays (re-timed, for a render): what a new speed is
 * made from, so speed changes never stack. Same rule as snippets.base_range. */
export function baseRange(piece, renders) {
    if (piece.src === 'track') return [piece.start, piece.end];
    const r = renders[piece.src];
    const a = r.base_start + Math.round(piece.start * r.speed);
    const b = r.base_start + Math.round(piece.end * r.speed);
    return [Math.max(r.base_start, a), Math.min(r.base_end, Math.max(a + 1, b))];
}

export function timelineEnd(edit) {
    let end = 0;
    for (const list of Object.values(edit.tracks)) for (const p of list) end = Math.max(end, endOf(p));
    return end;
}

/** How close (samples) counts as "at the edge" for a view showing `samplesPerPixel`. */
export function snapSamples(samplesPerPixel, rate) {
    return Math.max(Math.round(MIN_PIECE_MS * rate / 1000),
                    Math.min(Math.round(SNAP_PX * samplesPerPixel), Math.round(MAX_SNAP_MS * rate / 1000)));
}

/**
 * Where a scissor click at `sample` cuts. Returns { piece, at, snapped }: `at` is the cut's timeline
 * sample; `snapped` is "start" or "end" when the click was close enough to the piece's edge to go
 * exactly there (nothing to cut: not even a sample is left behind), else null. null when the click
 * is not on a piece. `snap` is from snapSamples().
 */
export function cutPoint(edit, key, sample, snap) {
    const piece = pieceAt(edit, key, sample)
        // Just past an edge still counts as that edge: a click a pixel outside the audio snaps to it.
        || (edit.tracks[String(key)] || []).find(p => sample >= p.at - snap && sample < endOf(p) + snap) || null;
    if (!piece) return null;
    const min = Math.max(1, Math.round(MIN_PIECE_MS * (edit.rate || 24000) / 1000));
    const fromStart = sample - piece.at;
    const fromEnd = endOf(piece) - sample;
    if (fromStart <= Math.max(snap, min) || fromEnd <= Math.max(snap, min)) {
        const side = fromStart <= fromEnd ? 'start' : 'end';
        return { piece, at: side === 'start' ? piece.at : endOf(piece), snapped: side };
    }
    return { piece, at: Math.round(sample), snapped: null };
}

/** Split a piece at timeline sample `at` (strictly inside it). The two halves fade at the cut. */
export function split(edit, key, id, at) {
    const list = edit.tracks[String(key)] || [];
    const piece = list.find(p => p.id === id);
    if (!piece || at <= piece.at || at >= endOf(piece)) return edit;
    const offset = at - piece.at;
    const left = { ...piece, end: piece.start + offset, fade_out: true };
    const right = { ...piece, id: newId(), start: piece.start + offset, at, fade_in: true };
    return replaceTrack(edit, key, [...list.filter(p => p.id !== id), left, right]);
}

export function remove(edit, key, ids) {
    const gone = new Set(ids);
    return replaceTrack(edit, key, (edit.tracks[String(key)] || []).filter(p => !gone.has(p.id)));
}

/** Two pieces the scissor made from one (same source, touching in the source and on the timeline),
 * so the split between them can be taken away again. */
export function canJoin(a, b) {
    return Boolean(a && b) && a.src === b.src && a.end === b.start && endOf(a) === b.at && a.row === b.row;
}

export function join(edit, key, leftId, rightId) {
    const list = edit.tracks[String(key)] || [];
    const a = list.find(p => p.id === leftId);
    const b = list.find(p => p.id === rightId);
    if (!canJoin(a, b)) return edit;
    const merged = { ...a, end: b.end, fade_out: b.fade_out };
    return replaceTrack(edit, key, [...list.filter(p => p.id !== leftId && p.id !== rightId), merged]);
}

/** The free stretches of a track's timeline, ignoring piece `exceptId`: [[from, to)], the last one
 * up to `limit`. */
export function gaps(edit, key, exceptId, limit) {
    const spans = (edit.tracks[String(key)] || []).filter(p => p.id !== exceptId).map(p => [p.at, endOf(p)]).sort((x, y) => x[0] - y[0]);
    const out = [];
    let cursor = 0;
    for (const [a, b] of spans) {
        if (a > cursor) out.push([cursor, a]);
        cursor = Math.max(cursor, b);
    }
    if (limit > cursor) out.push([cursor, limit]);
    return out;
}

/**
 * Where a piece of `size` samples lands when dropped at `desired`: there if it fits, else the
 * nearest place it fits (same rule as snippets.drop_position). null when there is no room at all.
 */
export function dropPosition(edit, key, exceptId, size, desired, limit) {
    let best = null;
    for (const [a, b] of gaps(edit, key, exceptId, limit)) {
        if (b - a < size) continue;
        const place = Math.min(Math.max(desired, a), b - size);
        if (best === null || Math.abs(place - desired) < Math.abs(best - desired)) best = place;
    }
    return best;
}

/** A dragged piece's start pulled onto a neighbour's edge (or the timeline's start) when within
 * `snap` samples of it, so pieces can be butted together exactly. */
export function snapMove(edit, key, id, size, desired, snap) {
    let best = desired;
    let distance = snap + 1;
    const consider = value => {
        const d = Math.abs(value - desired);
        if (d <= snap && d < distance) { best = value; distance = d; }
    };
    consider(0);
    for (const p of edit.tracks[String(key)] || []) {
        if (p.id === id) continue;
        consider(endOf(p));                // our start on their end
        consider(p.at - size);             // our end on their start
    }
    return Math.max(0, best);
}

export function move(edit, key, id, at) {
    const list = edit.tracks[String(key)] || [];
    return replaceTrack(edit, key, list.map(p => (p.id === id ? { ...p, at } : p)));
}

/**
 * Play `render` (frames long) in place of a piece, starting where the piece starts. The cut edges
 * keep their fades. Returns { edit } or { error } when it would run into the next piece or past
 * the end of the timeline.
 */
export function useRender(edit, key, id, renderId, frames, limit) {
    const list = edit.tracks[String(key)] || [];
    const piece = list.find(p => p.id === id);
    if (!piece) return { error: 'That piece is no longer there.' };
    const next = { ...piece, id: newId(), src: renderId, start: 0, end: frames };
    return placeInstead(edit, key, piece, next, limit);
}

/** Back to the audio as built (1.0x) for a re-timed piece: its base range, at the same start. */
export function useTrack(edit, key, id, renders, limit) {
    const list = edit.tracks[String(key)] || [];
    const piece = list.find(p => p.id === id);
    if (!piece || piece.src === 'track') return { edit };
    const [start, end] = baseRange(piece, renders);
    // The same audio may be in use elsewhere on the track (a piece of it kept at 1.0x).
    const clash = list.some(p => p.src === 'track' && p.start < end && start < p.end);
    if (clash) return { error: 'Part of this audio is already on the track at 1.0x.' };
    return placeInstead(edit, key, piece, { ...piece, id: newId(), src: 'track', start, end }, limit);
}

function placeInstead(edit, key, piece, next, limit) {
    const list = edit.tracks[String(key)] || [];
    const others = list.filter(p => p.id !== piece.id);
    const clash = others.find(p => p.at < endOf(next) && next.at < endOf(p));
    if (clash) {
        const room = (clash.at - next.at) / (edit.rate || 24000);
        return { error: `It would run into the next piece: there is ${room.toFixed(2)} s of room and it needs `
                 + `${(length(next) / (edit.rate || 24000)).toFixed(2)} s.`, needs: length(next), room: clash.at - next.at };
    }
    if (endOf(next) > limit) return { error: 'It would run past the end of the episode.' };
    return { edit: replaceTrack(edit, key, [...others, next]) };
}

/** Checks a save will pass (the server checks again): pieces apart, no audio used twice. */
export function problems(edit, renders) {
    for (const [key, list] of Object.entries(edit.tracks)) {
        const sorted = [...list].sort(byAt);
        for (let i = 1; i < sorted.length; i++) {
            if (sorted[i].at < endOf(sorted[i - 1])) return `Two pieces on track ${key} overlap.`;
        }
        const bySrc = new Map();
        for (const p of list) {
            if (p.start < 0 || p.end <= p.start || p.at < 0) return `A piece on track ${key} is out of range.`;
            if (p.src !== 'track' && !renders[p.src]) return `A piece on track ${key} lost its audio.`;
            if (!bySrc.has(p.src)) bySrc.set(p.src, []);
            bySrc.get(p.src).push([p.start, p.end]);
        }
        for (const spans of bySrc.values()) {
            spans.sort((x, y) => x[0] - y[0]);
            for (let i = 1; i < spans.length; i++) if (spans[i][0] < spans[i - 1][1]) return `Audio on track ${key} is used twice.`;
        }
    }
    return '';
}

/**
 * Each line as the edit plays it, in ms: { row: { deleted, silent, start_ms, end_ms, shift_ms,
 * speed, pieces, cut } }. `shift_ms` is how far the reviewer moved the line (its first piece).
 */
export function linePlacements(edit, renders) {
    const rate = edit.rate;
    const out = {};
    for (const [key, rows] of Object.entries(edit.rows)) {
        const byRow = new Map();
        for (const p of edit.tracks[key] || []) {
            if (p.row == null) continue;
            if (!byRow.has(p.row)) byRow.set(p.row, []);
            byRow.get(p.row).push(p);
        }
        for (const [row, extent] of Object.entries(rows)) {
            const kept = (byRow.get(Number(row)) || []).sort(byAt);
            if (!kept.length) {
                out[row] = extent[0] === extent[1] ? { silent: true, track: Number(key) } : { deleted: true, track: Number(key) };
                continue;
            }
            const longest = kept.reduce((a, b) => (length(b) > length(a) ? b : a));
            out[row] = {
                deleted: false, track: Number(key),
                start_ms: kept[0].at * 1000 / rate,
                end_ms: Math.max(...kept.map(endOf)) * 1000 / rate,
                shift_ms: Math.round((kept[0].at - naturalAt(kept[0], renders)) * 1000 / rate),
                speed: speedOf(longest, renders),
                pieces: kept.length,
                cut: kept.length > 1 || kept.some(p => p.fade_in || p.fade_out),
            };
        }
    }
    return out;
}

/**
 * A track's 10 ms peaks as the edit plays it: each piece's peaks copied from its source to where it
 * plays. `sources` maps src -> { peaks, perSecond } (the track as built, and each render). For the
 * overview, overlaps with the vocal stem and the lanes' zoomed-out waveform.
 */
export function editedPeaks(edit, key, sources, bins, perSecond = 100) {
    const out = new Uint8Array(bins);
    const rate = edit.rate;
    for (const p of edit.tracks[String(key)] || []) {
        const source = sources[p.src];
        if (!source) continue;
        const b0 = Math.floor(p.at / rate * perSecond);
        const b1 = Math.min(bins, Math.ceil(endOf(p) / rate * perSecond));
        for (let b = Math.max(0, b0); b < b1; b++) {
            // The source bins this output bin covers.
            const s0 = (p.start + (b / perSecond * rate - p.at)) / rate * source.perSecond;
            const s1 = s0 + source.perSecond / perSecond;
            let peak = 0;
            const lo = Math.max(0, Math.floor(Math.max(s0, p.start / rate * source.perSecond)));
            const hi = Math.min(source.peaks.length, Math.ceil(Math.min(s1, p.end / rate * source.perSecond)));
            for (let s = lo; s < Math.max(hi, lo + 1) && s < source.peaks.length; s++) if (source.peaks[s] > peak) peak = source.peaks[s];
            if (peak > out[b]) out[b] = peak;
        }
    }
    return out;
}

/** 10 ms peaks (0..255) of decoded samples: for renders, whose peaks the server doesn't keep. */
export function peaksOf(samples, rate, perSecond = 100) {
    const per = rate / perSecond;
    const bins = Math.ceil(samples.length / per);
    const out = new Uint8Array(bins);
    for (let b = 0; b < bins; b++) {
        let peak = 0;
        const end = Math.min(samples.length, Math.round((b + 1) * per));
        for (let s = Math.round(b * per); s < end; s++) {
            const v = samples[s] < 0 ? -samples[s] : samples[s];
            if (v > peak) peak = v;
        }
        out[b] = Math.min(255, Math.round(peak * 255));
    }
    return out;
}

/** The gain at sample n of a piece of `size` samples, fades `fadeIn`/`fadeOut` of F samples: the
 * server's _apply_fades, and the line Web Audio's ramps draw between the breakpoints below. */
export function fadeGain(n, size, F, fadeIn, fadeOut) {
    let g = 1;
    if (fadeIn) g = Math.min(g, n / F);
    if (fadeOut) g = Math.min(g, (size - n) / F);
    return Math.max(0, g);
}

/** Breakpoints (sample offsets) where fadeGain changes slope: ramping linearly between them draws it. */
export function fadeBreakpoints(size, F, fadeIn, fadeOut) {
    const points = new Set([0, size]);
    if (fadeIn) points.add(Math.min(size, F));
    if (fadeOut) points.add(Math.max(0, size - F));
    if (fadeIn && fadeOut) points.add(size / 2);
    return [...points].filter(n => n >= 0 && n <= size).sort((a, b) => a - b);
}
