/*
 * Where a track's audio (AD narration or a dubbed character) plays over the original dialogue,
 * found from the waveforms the page already has: a peak per 10 ms for each track and the vocal stem.
 *
 * A 10 ms bin is an overlap when the track and the stem are both above their thresholds there and
 * the track's audio there was not deleted with the scissor. Overlapping bins closer than GAP_MS are
 * joined (speech has short pauses), and overlaps shorter than MIN_MS are dropped: a breath or the
 * tail of a word is not a collision worth a reviewer's time.
 */

export const GAP_MS = 200;
export const MIN_MS = 150;
export const TRACK_LOUD = 6;            // peak 0..255: about -33 dBFS, as "no audio" uses
export const DEFAULT_STEM_DB = -30;     // the stem carries some bleed from the music: a little stricter

/** dBFS -> the peaks' 0..255 scale. */
export const dbToPeak = db => 255 * Math.pow(10, db / 20);

/**
 * tracks: [{ index, peaks, perSecond, deleted: [[startMs, endMs]] }]; stem: { peaks, perSecond };
 * lines: the session's lines (row, char_index, audio_start_ms, audio_end_ms).
 * Returns { regions: [{ track, start_ms, end_ms }], byRow: Map(row -> overlapping ms) }.
 */
export function findOverlaps({ tracks, stem, lines = [], stemThreshold = dbToPeak(DEFAULT_STEM_DB),
                               trackThreshold = TRACK_LOUD, gapMs = GAP_MS, minMs = MIN_MS }) {
    const regions = [];
    const BIN = 10;
    const stemAt = ms => stem.peaks[Math.floor(ms / 1000 * stem.perSecond)] || 0;
    for (const track of tracks) {
        const step = 1000 / track.perSecond;
        const deleted = [...(track.deleted || [])].sort((a, b) => a[0] - b[0]);
        let d = 0;
        let open = null;                // [startMs, lastLoudEndMs] of the overlap being built
        const close = () => {
            if (open && open[1] - open[0] >= minMs) regions.push({ track: track.index, start_ms: open[0], end_ms: open[1] });
            open = null;
        };
        for (let b = 0; b < track.peaks.length; b++) {
            const ms = b * step;
            while (d < deleted.length && deleted[d][1] <= ms) d++;
            const cut = d < deleted.length && deleted[d][0] <= ms && ms < deleted[d][1];
            const both = !cut && track.peaks[b] > trackThreshold && stemAt(ms) > stemThreshold;
            if (both) {
                if (open && ms - open[1] <= gapMs) open[1] = ms + step;
                else { close(); open = [ms, ms + step]; }
            }
        }
        close();
    }
    regions.sort((a, b) => a.start_ms - b.start_ms || a.track - b.track);

    // Each line's share: overlap inside its audio, on its own track.
    const byRow = new Map();
    for (const line of lines) {
        let total = 0;
        for (const r of regions) {
            if (r.track !== line.char_index) continue;
            total += Math.max(0, Math.min(r.end_ms, line.audio_end_ms) - Math.max(r.start_ms, line.audio_start_ms));
        }
        if (total > 0) byRow.set(line.row, Math.round(total / BIN) * BIN);
    }
    return { regions, byRow };
}
