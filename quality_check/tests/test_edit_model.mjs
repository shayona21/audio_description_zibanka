// The page's edit model (static/edit_model.js). Run: node quality_check/tests/test_edit_model.mjs
import assert from 'node:assert/strict';
import * as M from '../static/edit_model.js';

const RATE = 24000;
const ms = n => n * RATE / 1000;
const piece = (id, start, end, extra = {}) => ({ id, src: 'track', start, end, at: start, fade_in: false, fade_out: false, row: null, ...extra });
const base = () => ({
    version: 1, base: 'b', rate: RATE, gain_db: 0,
    tracks: { 0: [piece('a', ms(1000), ms(2800), { row: 2 }), piece('b', ms(5000), ms(7500), { row: 3 })], 1: [] },
    rows: { 0: { 2: [ms(1000), ms(2800)], 3: [ms(5000), ms(7500)], 4: [ms(9000), ms(9000)] }, 1: {} },
    frames: { 0: ms(12000), 1: ms(12000) },
});
const limit = ms(72000);

// ---- scissor: snapping and splitting
const snap = M.snapSamples(ms(10), RATE);                 // 10 ms per pixel: 8 px = 80 ms
assert.equal(snap, ms(80));
assert.equal(M.snapSamples(ms(1000), RATE), ms(150));     // zoomed right out: held to 150 ms
assert.equal(M.snapSamples(1, RATE), ms(20));             // zoomed right in: never under the 20 ms minimum
let e = base();
let cut = M.cutPoint(e, 0, ms(1000) + ms(50), snap);      // 50 ms from the start: snaps there
assert.deepEqual([cut.snapped, cut.at], ['start', ms(1000)]);
cut = M.cutPoint(e, 0, ms(1000) - ms(30), snap);          // a little before the audio: still its start
assert.deepEqual([cut.piece.id, cut.snapped], ['a', 'start']);
cut = M.cutPoint(e, 0, ms(2800) - 5, snap);               // 5 samples from the end
assert.deepEqual([cut.snapped, cut.at], ['end', ms(2800)]);
assert.equal(M.cutPoint(e, 0, ms(4000), snap), null);     // nothing there
cut = M.cutPoint(e, 0, ms(1500) + 7, snap);
assert.deepEqual([cut.snapped, cut.at], [null, ms(1500) + 7]);
e = M.split(e, 0, 'a', cut.at);
let list = M.pieces(e, 0);
assert.equal(list.length, 3);
assert.deepEqual([list[0].end, list[0].fade_out, list[1].start, list[1].at, list[1].fade_in, list[1].row],
                 [ms(1500) + 7, true, ms(1500) + 7, ms(1500) + 7, true, 2]);
assert.equal(base().tracks[0].length, 2);                 // the input is never changed
assert.equal(M.problems(e, {}), '');

// ---- delete, join
const right = list[1];
assert.ok(M.canJoin(list[0], right));
const joined = M.join(e, 0, list[0].id, right.id);
assert.deepEqual(M.pieces(joined, 0).map(p => [p.start, p.end, p.fade_in, p.fade_out]),
                 [[ms(1000), ms(2800), false, false], [ms(5000), ms(7500), false, false]]);
e = M.remove(e, 0, [right.id]);
assert.equal(M.pieces(e, 0).length, 2);
let lines = M.linePlacements(e, {});
assert.equal(lines[2].cut, true);
assert.equal(lines[2].end_ms, (ms(1500) + 7) * 1000 / RATE);
assert.equal(lines[4].silent, true);
assert.equal(M.linePlacements(M.remove(e, 0, ['b']), {})[3].deleted, true);

// ---- move: dropping where it fits, or the nearest room, or nowhere
e = base();
const size = M.length(e.tracks[0][1]);                    // 2.5 s
assert.equal(M.dropPosition(e, 0, 'b', size, ms(3000), limit), ms(3000));       // free
assert.equal(M.dropPosition(e, 0, 'b', size, ms(2000), limit), ms(2800));       // just after a
assert.equal(M.dropPosition(e, 0, 'b', size, ms(200), limit), ms(2800));        // before a is too small (1 s)
assert.equal(M.dropPosition(e, 0, 'b', size, ms(200), ms(5000)), null);         // no room anywhere
assert.equal(M.snapMove(e, 0, 'b', size, ms(2830), ms(50)), ms(2800));          // butts onto a's end
assert.equal(M.snapMove(e, 0, 'b', size, ms(3100), ms(50)), ms(3100));
e = M.move(e, 0, 'b', ms(8000));
lines = M.linePlacements(e, {});
assert.equal(lines[3].shift_ms, 3000);
assert.equal(M.timelineEnd(e), ms(10500));

// ---- speed: a render in place of a piece, and back
e = base();
const renders = { vr: { track: 0, base_start: ms(1000), base_end: ms(2800), speed: 1.5, frames: ms(1200) } };
let result = M.useRender(e, 0, 'a', 'vr', ms(1200), limit);
assert.ok(result.edit);
const sped = M.pieces(result.edit, 0)[0];
assert.deepEqual([sped.src, sped.at, sped.start, sped.end, sped.row], ['vr', ms(1000), 0, ms(1200), 2]);
assert.deepEqual(M.baseRange(sped, renders), [ms(1000), ms(2800)]);
assert.equal(M.linePlacements(result.edit, renders)[2].speed, 1.5);
assert.equal(M.linePlacements(result.edit, renders)[2].shift_ms, 0);
const back = M.useTrack(result.edit, 0, sped.id, renders, limit);
assert.deepEqual(M.pieces(back.edit, 0).map(p => [p.src, p.start, p.end, p.at]),
                 [['track', ms(1000), ms(2800), ms(1000)], ['track', ms(5000), ms(7500), ms(5000)]]);
const slow = { vs: { track: 0, base_start: ms(1000), base_end: ms(2800), speed: 0.5, frames: ms(3600) } };
result = M.useRender(e, 0, 'a', 'vs', ms(4100), limit);  // 4.1 s from 1.0 s runs into b at 5.0 s
assert.ok(result.error);
assert.match(result.error, /4\.00 s of room/);
// A split render piece maps back to its part of the track
const half = { id: 'h', src: 'vr', start: ms(600), end: ms(1200), at: ms(1600), fade_in: true, fade_out: false, row: 2 };
assert.deepEqual(M.baseRange(half, renders), [ms(1900), ms(2800)]);
assert.equal(M.naturalAt(half, renders), ms(1600));

// ---- problems the server would refuse
const bad = base();
bad.tracks[0][1] = { ...bad.tracks[0][1], at: ms(2000) };
assert.match(M.problems(bad, {}), /overlap/);
const twice = base();
twice.tracks[0].push(piece('c', ms(1500), ms(1600), { at: ms(9000) }));
assert.match(M.problems(twice, {}), /twice/);

// ---- peaks as edited
const sources = { track: { peaks: Uint8Array.from({ length: 1200 }, (_, b) => (b >= 100 && b < 280 ? 200 : b >= 500 && b < 750 ? 90 : 0)), perSecond: 100 } };
const moved = M.move(base(), 0, 'b', ms(8000));
const peaks = M.editedPeaks(moved, 0, sources, 1200);
assert.equal(peaks[150], 200);
assert.equal(peaks[600], 0);                              // b is no longer here...
assert.equal(peaks[900], 90);                             // ...it plays from 8 s
assert.equal(peaks[1100], 0);
assert.deepEqual([...M.peaksOf(Float32Array.from([0, 0.5, -1, 0]), 400, 100)], [255]);

// ---- fades: the breakpoints draw the same line the server multiplies by
const F = ms(M.FADE_MS);
for (const [n, fi, fo] of [[60, true, false], [500, true, true], [200, false, true]]) {
    const points = M.fadeBreakpoints(n, F, fi, fo);
    for (let s = 0; s <= n; s++) {
        const k = points.findIndex(p => p >= s);
        const a = points[Math.max(0, k - 1)], b = points[k];
        const ga = M.fadeGain(a, n, F, fi, fo), gb = M.fadeGain(b, n, F, fi, fo);
        const lerp = b === a ? gb : ga + (gb - ga) * (s - a) / (b - a);
        assert.ok(Math.abs(lerp - M.fadeGain(s, n, F, fi, fo)) < 1e-9, `${n} ${s}`);
    }
}
console.log('edit model: all checks pass');
