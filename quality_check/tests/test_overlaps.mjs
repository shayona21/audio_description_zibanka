import { findOverlaps, dbToPeak } from '../static/overlaps.js';
import assert from 'node:assert/strict';
const bins = (len, on) => { const a = new Array(len).fill(0); for (const [s, e] of on) for (let i = s / 10; i < e / 10; i++) a[i] = 120; return a; };
// Track: speech 1000-3000 and 5000-7500; stem dialogue 2500-3400, 5600-5650 (too short), 7000-9000.
const track = { index: 0, perSecond: 100, peaks: bins(1200, [[1000, 3000], [5000, 7500]]), deleted: [] };
const stem = { perSecond: 100, peaks: bins(1200, [[2500, 3400], [5600, 5650], [7000, 9000]]) };
const lines = [{ row: 2, char_index: 0, audio_start_ms: 1000, audio_end_ms: 3000 }, { row: 3, char_index: 0, audio_start_ms: 5000, audio_end_ms: 7500 }];
let r = findOverlaps({ tracks: [track], stem, lines });
assert.deepEqual(r.regions, [{ track: 0, start_ms: 2500, end_ms: 3000 }, { track: 0, start_ms: 7000, end_ms: 7500 }]);
assert.deepEqual([...r.byRow], [[2, 500], [3, 500]]);
// A small pause inside the overlap is bridged; a deleted piece is not an overlap.
const t2 = { ...track, peaks: bins(1200, [[1000, 2700], [2800, 3000]]) };
r = findOverlaps({ tracks: [t2], stem, lines: [] });
assert.deepEqual(r.regions, [{ track: 0, start_ms: 2500, end_ms: 3000 }]);
r = findOverlaps({ tracks: [{ ...track, deleted: [[2400, 3100]] }], stem, lines });
assert.deepEqual(r.regions, [{ track: 0, start_ms: 7000, end_ms: 7500 }]);
// A quiet stem (bleed) below the threshold is not dialogue.
const quiet = { perSecond: 100, peaks: bins(1200, [[1000, 3000]]).map(v => v ? 6 : 0) };
assert.equal(findOverlaps({ tracks: [track], stem: quiet }).regions.length, 0);
assert.ok(Math.abs(dbToPeak(-30) - 8.06) < 0.01);
console.log('overlaps: all checks pass');
