/*
 * LaneView: one lane per track on a shared, zoomable time axis, in the style of Subtitle Edit's
 * waveform. Each lane draws the scripted slots (TCR IN to OUT), the pieces of audio the edit plays
 * (edit_model.js) where they play, an underline wherever audio runs past its TCR OUT, and the cuts
 * the scissor made. The original vocal stem, when added, is the last lane, so overlaps with the
 * original dialogue can be seen and heard.
 *
 * The view shows `span` seconds from `start`: from 6 seconds (frame-level checks) to 5 minutes.
 * During playback it rolls with the playhead; scrolling it by hand pauses that for a few seconds.
 * Zoomed in far enough, the waveform is drawn from the decoded samples instead of the 10 ms peaks,
 * so it stays sharp at any zoom.
 *
 * Tools (chosen in the toolbar):
 *   none     click or drag to scrub
 *   move     click a piece to select it; click it again to pick it up (it follows the pointer along
 *            its lane, see-through); click to drop it. Where it would overlap another piece it
 *            lands in the nearest room that fits; with no room it stays in hand and says so.
 *            Right-click puts it back.
 *   scissor  click a piece to cut it in two. Near an edge the cut snaps to the exact edge, so no
 *            sliver of audio is ever left behind.
 * Right-click a piece (any tool) to play, delete or re-join it.
 */

import { canJoin, cutPoint, dropPosition, endOf, length, snapMove, snapSamples } from './edit_model.js';

export const MIN_SPAN = 6;
export const MAX_SPAN = 300;
export const MIN_LANE = 48;
export const MAX_LANE = 240;
const RULER_HEIGHT = 24;
const OVERVIEW_HEIGHT = 14;
const TICK_STEPS = [0.04, 0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60, 120];
const OVERRUN = '#e8590c';
const STEM_COLOUR = '#7048e8';
const CUT_COLOUR = '#14212c';
const FOLLOW_AT = 0.3;            // while playing, the playhead stays this far into the view
const FOLLOW_RESUME_MS = 3000;    // after the reviewer scrolls the view, it rolls again this much later
const EDGE_SCROLL_PX = 36;        // carrying a piece this close to the view's edge scrolls it

function el(tag, props = {}, ...children) {
    const node = Object.assign(document.createElement(tag), props);
    node.append(...children);
    return node;
}

function clockLabel(seconds, step) {
    const whole = Math.floor(seconds + 1e-6);
    const base = `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, '0')}`;
    if (step >= 1) return base;
    const tenths = Math.round((seconds - whole) * (step < 0.1 ? 100 : 10));
    return `${base}.${String(tenths).padStart(step < 0.1 ? 2 : 1, '0')}`;
}

function rgba(hex, alpha) {
    const n = parseInt(hex.slice(1), 16);
    return `rgba(${n >> 16}, ${(n >> 8) & 255}, ${n & 255}, ${alpha})`;
}

function roundRect(g, x, y, w, h, r) {
    r = Math.max(0, Math.min(r, w / 2, h / 2));
    g.beginPath();
    g.moveTo(x + r, y);
    g.arcTo(x + w, y, x + w, y + h, r);
    g.arcTo(x + w, y + h, x, y + h, r);
    g.arcTo(x, y + h, x, y, r);
    g.arcTo(x, y, x + w, y, r);
    g.closePath();
}

export class LaneView {
    /**
     * tracks: the session's tracks; lines: the lines as the edit plays them (app.js derives
     * audio_start_ms/audio_end_ms/shift_ms/deleted from the edit); edit, renders: the edit and its
     * renders' info; stem: null or { status, name, peaks, error, progress } for the vocal stem lane;
     * handlers: seek, mute, solo, volume, edit(next, label), select(selection), playRange,
     * removeStem, message, view, laneHeight, speed(selection).
     */
    constructor(root, { tracks, lines, peaks, colours, duration, edit, renders = {}, stem = null, span = 60,
                        laneHeight = 96, limit = Infinity, handlers }) {
        this.root = root;
        this.tracks = tracks;
        this.colours = colours;
        this.peaks = peaks;
        this.duration = Math.max(duration, 1);
        this.handlers = handlers;
        this.edit = edit;
        this.renders = renders;
        this.renderBuffers = new Map();   // render id -> AudioBuffer (sharp waveform when zoomed in)
        this.renderPeaks = new Map();     // render id -> Uint8Array of 10 ms peaks
        this.limit = limit;               // last timeline sample a piece may reach
        this.stem = stem;
        this.overlaps = [];               // [{ track, start_ms, end_ms }]: audio over the original dialogue
        this.buffers = [];
        this.laneHeight = laneHeight;
        this.tool = 'none';
        this.selection = null;            // { key, id }: the piece selected with the move tool
        this.carrying = null;             // { key, id, grab, at, land }: the piece picked up
        this.hover = null;                // { lane, at, snapped }: where the scissor would cut
        this.autoFollow = true;           // the Follow button
        this.followPausedUntil = 0;       // the reviewer scrolled the view: wait before rolling again
        this.time = 0;
        this.view = { start: 0, span: this._clampSpan(span) };
        this._setLines(lines);
        this._build();
        this._resizeObserver = new ResizeObserver(() => this.draw());
        this._resizeObserver.observe(this.timeline);
        this._onKey = event => {
            // Escape puts back a piece in hand (as right-click does); nothing else is bound here.
            if (event.key === 'Escape' && this.carrying) { event.preventDefault(); event.stopPropagation(); this.cancelCarry(); }
        };
        document.addEventListener('keydown', this._onKey, true);
        this.draw();
    }

    /* ---------------- view ---------------- */

    get maxSpan() { return Math.min(MAX_SPAN, Math.max(MIN_SPAN, this.duration)); }
    _clampSpan(span) { return Math.min(this.maxSpan || MAX_SPAN, Math.max(MIN_SPAN, span)); }
    _clampStart(start, span = this.view.span) { return Math.max(0, Math.min(start, this.duration - span)); }
    get rate() { return this.edit ? this.edit.rate : 24000; }

    /** Show `span` seconds, keeping `anchor` (seconds) at the same place on screen. */
    zoomTo(span, anchor = this.time) {
        span = this._clampSpan(span);
        const fraction = (anchor - this.view.start) / this.view.span;
        const keep = fraction >= 0 && fraction <= 1 ? fraction : FOLLOW_AT;
        this.view = { span, start: this._clampStart(anchor - keep * span, span) };
        this.draw();
        this.handlers.view?.({ span });
    }

    zoomBy(factor, anchor) { this.zoomTo(this.view.span * factor, anchor); }

    /** Fit a range (ms) in the view with a little room either side, at least 6 seconds. */
    showRange(startMs, endMs) {
        const length = (endMs - startMs) / 1000;
        const span = this._clampSpan(Math.max(MIN_SPAN, length * 1.4));
        this.view = { span, start: this._clampStart(startMs / 1000 - (span - length) / 2, span) };
        this._pauseFollow();
        this.draw();
        this.handlers.view?.({ span });
    }

    panTo(start) {
        const clamped = this._clampStart(start);
        if (Math.abs(clamped - this.view.start) < 1e-6) return;
        this.view.start = clamped;
        this.draw();
    }

    /** Play pressed (true): roll with the playhead again now. */
    setFollow(on) { if (on) this.followPausedUntil = 0; }
    /** The Follow button: roll with the playhead while playing at all. */
    setAutoFollow(on) { this.autoFollow = on; this.followPausedUntil = 0; }
    _pauseFollow() { this.followPausedUntil = performance.now() + FOLLOW_RESUME_MS; }

    /* ---------------- data ---------------- */

    _setLines(lines) {
        this.lines = lines;
        this.linesByTrack = this.tracks.map(t => lines.filter(l => l.char_index === t.index));
    }

    /** New lines, peaks and length after a line is regenerated. */
    update({ lines, peaks, duration }) {
        if (peaks) this.peaks = peaks;
        if (Number.isFinite(duration) && duration > 0) this.duration = Math.max(this.duration, duration);
        this._setLines(lines);
        this.draw();
    }

    /** The edit changed (a cut, a move, a speed, undo...): redraw it. */
    setEdit(edit, renders, lines, limit = this.limit) {
        this.edit = edit;
        this.renders = renders;
        this.limit = limit;
        if (lines) this._setLines(lines);
        if (this.selection && !this._selected()) this.select(null);
        if (this.carrying && !this._piece(this.carrying.key, this.carrying.id)) this._endCarry();
        this.hover = null;
        this.draw();
    }

    setRender(id, buffer, peaks) {
        if (buffer) this.renderBuffers.set(id, buffer);
        if (peaks) this.renderPeaks.set(id, peaks);
    }

    /** Decoded samples per track (and the stem last), for sharp waveforms when zoomed in. */
    setBuffers(buffers) {
        this.buffers = buffers;
        this.draw();
    }

    setOverlaps(regions) {
        this.overlaps = regions || [];
        this.draw();
    }

    setStem(stem) {
        const rebuild = Boolean(stem) !== Boolean(this.stem);
        this.stem = stem;
        if (rebuild) this._build();
        else this._renderStemHead();
        this.draw();
    }

    setLaneHeight(height) {
        this.laneHeight = Math.round(Math.min(MAX_LANE, Math.max(MIN_LANE, height)));
        this.root.style.setProperty('--lane-height', `${this.laneHeight}px`);
        this.draw();
    }

    /** 'none' (scrub), 'move' or 'scissor'. */
    setTool(tool) {
        if (this.carrying && tool !== 'move') this.cancelCarry();
        this.tool = tool;
        this.hover = null;
        this.timeline.classList.toggle('is-scissor', tool === 'scissor');
        this.timeline.classList.toggle('is-move', tool === 'move');
        this.draw();
    }

    /** Outline one line (Excel row) in its lane: the line selected in the script panel. */
    setSelected(row) {
        if (row === this.selectedRow) return;
        this.selectedRow = row;
        this.draw();
    }

    /** Select a piece ({ key, id }) or nothing. */
    select(selection, { notify = true } = {}) {
        const same = (selection && this.selection && selection.key === this.selection.key && selection.id === this.selection.id)
            || (!selection && !this.selection);
        this.selection = selection;
        if (!same && notify) this.handlers.select?.(selection ? this._selected() && selection : null);
        this.draw();
    }

    _piece(key, id) { return this.edit ? (this.edit.tracks[key] || []).find(p => p.id === id) || null : null; }
    _selected() { return this.selection ? this._piece(this.selection.key, this.selection.id) : null; }
    selectedPiece() { const piece = this._selected(); return piece ? { key: this.selection.key, piece } : null; }

    setDuration(seconds) {
        if (Number.isFinite(seconds) && seconds > 0 && Math.abs(seconds - this.duration) > 0.01) {
            this.duration = seconds;
            this.view.span = this._clampSpan(this.view.span);
            this.view.start = this._clampStart(this.view.start);
            this.draw();
        }
    }

    /** Move the playhead. Playing (and following), the view rolls with it; otherwise the view only
     * jumps when the playhead leaves it, e.g. after clicking a line in the script. */
    setPlayhead(seconds, playing = false) {
        const moved = Math.abs(seconds - this.time) > 1e-4;
        this.time = seconds;
        const { start, span } = this.view;
        const following = playing && this.autoFollow && !this.carrying && performance.now() >= this.followPausedUntil;
        if (following) {
            const target = this._clampStart(seconds - FOLLOW_AT * span);
            if (Math.abs(target - start) * this._pxPerSecond() >= 0.5) this.panTo(target);
        } else if (moved && !playing && (seconds < start || seconds > start + span)) {
            // Only a seek brings the view back; while paused the reviewer may look anywhere.
            this.panTo(seconds - FOLLOW_AT * span);
        }
        this._placePlayhead();
        if (moved) this._drawOverview();
    }

    _pxPerSecond() { return (this.timeline.clientWidth || 1) / this.view.span; }

    _placePlayhead() {
        const x = (this.time - this.view.start) * this._pxPerSecond();
        const visible = x >= 0 && x <= this.timeline.clientWidth;
        this.playhead.style.display = visible ? '' : 'none';
        if (visible) this.playhead.style.transform = `translateX(${x}px)`;
    }

    setMix(states) {
        states.forEach((state, i) => {
            const lane = this.heads[i];
            if (!lane) return;
            lane.mute.setAttribute('aria-pressed', String(state.muted));
            lane.solo.setAttribute('aria-pressed', String(state.solo));
            lane.head.classList.toggle('is-silent', !state.audible);
            this.canvases[i].parentElement.classList.toggle('is-silent', !state.audible);
        });
    }

    /* ---------------- DOM ---------------- */

    _laneHead(i, name, detail, colour, { stem = false } = {}) {
        const mute = el('button', { type: 'button', className: 'ms-btn', textContent: 'M',
            title: `Mute ${name}${!stem && i < 9 ? ` (${i + 1})` : ''}` });
        const solo = el('button', { type: 'button', className: 'ms-btn ms-solo', textContent: 'S',
            title: `Solo ${name}${!stem && i < 9 ? ` (Shift + ${i + 1})` : ''}` });
        mute.setAttribute('aria-pressed', 'false');
        solo.setAttribute('aria-pressed', 'false');
        mute.setAttribute('aria-label', `Mute ${name}`);
        solo.setAttribute('aria-label', `Solo ${name}`);
        const volume = el('input', { type: 'range', min: '0', max: '1.5', step: '0.01', value: '1', className: 'lane-vol' });
        volume.setAttribute('aria-label', `${name} volume`);
        mute.addEventListener('click', () => this.handlers.mute(i));
        solo.addEventListener('click', () => this.handlers.solo(i));
        volume.addEventListener('input', () => this.handlers.volume(i, Number(volume.value)));
        volume.addEventListener('dblclick', () => { volume.value = '1'; this.handlers.volume(i, 1); });
        const detailNode = el('span', { textContent: detail });
        const title = el('div', { className: 'lane-title' }, el('strong', { textContent: name, title: name }), detailNode);
        const grip = el('div', { className: 'lane-resize', title: 'Drag to make the lanes taller or shorter' });
        grip.setAttribute('aria-hidden', 'true');
        this._bindLaneResize(grip);
        const head = el('div', { className: `lane-head${stem ? ' stem-head' : ''}` },
            el('span', { className: 'lane-key', textContent: !stem && i < 9 ? String(i + 1) : '' }),
            el('span', { className: 'swatch', style: `background:${colour}` }),
            title, el('div', { className: 'lane-ms' }, mute, solo), volume, grip);
        head.style.setProperty('--lane', colour);
        return { head, mute, solo, volume, detail: detailNode, title };
    }

    /** Dragging the bottom edge of a lane's head sets the height of every lane. */
    _bindLaneResize(grip) {
        let from = null;
        grip.addEventListener('pointerdown', event => {
            if (event.button !== 0) return;
            event.preventDefault();
            from = { y: event.clientY, height: this.laneHeight };
            grip.setPointerCapture(event.pointerId);
            document.body.classList.add('is-resizing-rows');
        });
        grip.addEventListener('pointermove', event => {
            if (!from) return;
            this.setLaneHeight(from.height + event.clientY - from.y);
        });
        const end = () => {
            if (!from) return;
            from = null;
            document.body.classList.remove('is-resizing-rows');
            this.handlers.laneHeight?.(this.laneHeight);
        };
        grip.addEventListener('pointerup', end);
        grip.addEventListener('pointercancel', end);
    }

    _build() {
        this.overviewCanvas = el('canvas', { className: 'overview-canvas' });
        this.rulerCanvas = el('canvas', { className: 'ruler-canvas' });
        this.playhead = el('div', { className: 'playhead', ariaHidden: 'true' });
        this.canvases = [];
        this.heads = [];
        const heads = el('div', { className: 'lane-heads' },
            el('div', { className: 'lane-head ruler-head' }, el('span', { textContent: 'Tracks' }),
                this.spanLabel = el('span', { className: 'span-label' })));
        this.overview = el('div', { className: 'overview-body', title: 'The whole episode: click or drag to move the view' },
            this.overviewCanvas);
        this.timeline = el('div', { className: 'lane-timeline' },
            el('div', { className: 'lane-body ruler-body' }, this.overview, this.rulerCanvas), this.playhead);

        const lanes = this.tracks.map(track => ({
            name: track.character, detail: `${track.lines} line${track.lines === 1 ? '' : 's'}`,
            colour: this.colours(track.index), label: `${track.character} track` }));
        if (this.stem) lanes.push({ name: 'Vocal stem', detail: '', colour: STEM_COLOUR, label: 'Original vocal stem', stem: true });
        lanes.forEach((lane, i) => {
            const head = this._laneHead(i, lane.name, lane.detail, lane.colour, { stem: lane.stem });
            heads.append(head.head);
            this.heads.push(head);
            const canvas = el('canvas', { className: 'lane-canvas' });
            canvas.setAttribute('role', 'img');
            canvas.setAttribute('aria-label', lane.label);
            this.canvases.push(canvas);
            this.timeline.insertBefore(el('div', { className: `lane-body${lane.stem ? ' stem-body' : ''}` }, canvas), this.playhead);
        });
        if (this.stem) {
            const remove = el('button', { type: 'button', className: 'icon-btn stem-remove', title: 'Remove the vocal stem' });
            remove.setAttribute('aria-label', 'Remove the vocal stem');
            remove.insertAdjacentHTML('beforeend', '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18"/></svg>');
            remove.addEventListener('click', () => this.handlers.removeStem?.());
            this.heads[this.heads.length - 1].title.append(remove);
            this._renderStemHead();
        }
        this.root.style.setProperty('--lane-height', `${this.laneHeight}px`);
        this.root.replaceChildren(el('div', { className: 'lanes-grid' }, heads, this.timeline));
        this._bindPointer();
        this.timeline.classList.toggle('is-scissor', this.tool === 'scissor');
        this.timeline.classList.toggle('is-move', this.tool === 'move');
    }

    _renderStemHead() {
        if (!this.stem) return;
        const lane = this.heads[this.heads.length - 1];
        const s = this.stem;
        const ready = s.status === 'ready';
        // The file name is in the tooltip: the lane head has room for the lane's name and a status only.
        lane.detail.textContent = ready ? '' : s.status === 'error' ? "Couldn't be added" : 'Preparing…';
        lane.head.title = s.name ? `Original vocal stem: ${s.name}` : 'Original vocal stem';
        lane.head.classList.toggle('is-pending', !ready);
        [lane.mute, lane.solo, lane.volume].forEach(control => { control.disabled = !ready || !s.playable; });
    }

    /* ---------------- pointer: scrub, pan, zoom, tools, right-click ---------------- */

    _timeAt(clientX) {
        const rect = this.timeline.getBoundingClientRect();
        return this.view.start + (clientX - rect.left) / rect.width * this.view.span;
    }

    _sampleAt(clientX) { return Math.round(this._timeAt(clientX) * this.rate); }

    _laneAt(clientY) {
        return this.canvases.findIndex(c => {
            const r = c.getBoundingClientRect();
            return clientY >= r.top && clientY < r.bottom;
        });
    }

    /** The edit's key for lane i, or null for the stem lane (never edited). */
    _keyOf(lane) { return lane >= 0 && lane < this.tracks.length ? String(this.tracks[lane].index) : null; }
    _laneOf(key) { return this.tracks.findIndex(t => String(t.index) === key); }

    _snap() {
        const samplesPerPixel = this.view.span * this.rate / (this.timeline.clientWidth || 1);
        return snapSamples(samplesPerPixel, this.rate);
    }

    _bindPointer() {
        let dragging = null;
        let pending = null;
        const seekTo = clientX => {
            pending = Math.min(this.duration, Math.max(0, this._timeAt(clientX)));
            if (!this._scrubFrame) {
                // Coalesce pointer moves: at most one seek per animation frame.
                this._scrubFrame = requestAnimationFrame(() => {
                    this._scrubFrame = 0;
                    if (pending !== null) this.handlers.seek(pending);
                    pending = null;
                });
            }
        };
        const overviewTo = clientX => {
            const rect = this.overview.getBoundingClientRect();
            const t = (clientX - rect.left) / rect.width * this.duration;
            this._pauseFollow();
            this.panTo(t - this.view.span / 2);
        };
        this.timeline.addEventListener('pointerdown', event => {
            if (event.button !== 0) return;
            this._closeMenu();
            const lane = this._laneAt(event.clientY);
            const key = this._keyOf(lane);
            if (this.overview.contains(event.target)) {
                dragging = 'overview';
                overviewTo(event.clientX);
            } else if (this.carrying) {
                this._drop();
                return;
            } else if (this.tool === 'scissor' && key !== null) {
                this._cut(key, this._sampleAt(event.clientX));
                return;
            } else if (this.tool === 'move' && key !== null && this._pieceUnder(key, event.clientX)) {
                const piece = this._pieceUnder(key, event.clientX);
                const selected = this.selection && this.selection.key === key && this.selection.id === piece.id;
                if (selected) this._pickUp(key, piece, event.clientX);
                else this.select({ key, id: piece.id });
                return;
            } else {
                if (this.tool === 'move' && this.selection) this.select(null);
                dragging = 'scrub';
                this.timeline.classList.add('is-scrubbing');
                seekTo(event.clientX);
            }
            this.timeline.setPointerCapture(event.pointerId);
        });
        this.timeline.addEventListener('pointermove', event => {
            this._lastX = event.clientX;
            if (dragging === 'scrub') seekTo(event.clientX);
            else if (dragging === 'overview') overviewTo(event.clientX);
            else if (this.carrying) this._carryTo(event.clientX);
            else if (this.tool === 'scissor') this._hoverCut(event.clientX, event.clientY);
        });
        this.timeline.addEventListener('pointerleave', () => {
            if (this.hover) { this.hover = null; this.draw(); }
        });
        const end = () => { dragging = null; this.timeline.classList.remove('is-scrubbing'); };
        this.timeline.addEventListener('pointerup', end);
        this.timeline.addEventListener('pointercancel', end);

        this.timeline.addEventListener('wheel', event => {
            if (event.ctrlKey || event.metaKey) {
                event.preventDefault();               // also stops the browser's page zoom
                this.zoomBy(Math.exp(event.deltaY * 0.0025), this._timeAt(event.clientX));
            } else if (event.shiftKey || Math.abs(event.deltaX) > Math.abs(event.deltaY)) {
                event.preventDefault();
                this._pauseFollow();                  // looking elsewhere: roll again in a moment
                const delta = event.shiftKey ? event.deltaY || event.deltaX : event.deltaX;
                this.panTo(this.view.start + delta / this._pxPerSecond());
                if (this.carrying) this._carryTo(event.clientX);
            }
        }, { passive: false });

        this.timeline.addEventListener('contextmenu', event => {
            if (this.carrying) {                      // right-click: put it back where it was
                event.preventDefault();
                this.cancelCarry();
                return;
            }
            const key = this._keyOf(this._laneAt(event.clientY));
            if (key === null) return;
            const piece = this._pieceUnder(key, event.clientX);
            if (!piece) return;
            event.preventDefault();
            this._openMenu(event.clientX, event.clientY, key, piece);
        });
    }

    /** The piece under the pointer on a track (within a couple of pixels of a short piece). */
    _pieceUnder(key, clientX) {
        const sample = this._sampleAt(clientX);
        const slack = Math.round(2 * this.view.span * this.rate / (this.timeline.clientWidth || 1));
        const list = this.edit.tracks[key] || [];
        return list.find(p => p.at <= sample && sample < endOf(p))
            || list.find(p => p.at - slack <= sample && sample < endOf(p) + slack) || null;
    }

    /* ---------------- scissor ---------------- */

    _hoverCut(clientX, clientY) {
        const lane = this._laneAt(clientY);
        const key = this._keyOf(lane);
        const next = key === null ? null : (() => {
            const point = cutPoint(this.edit, key, this._sampleAt(clientX), this._snap());
            return point ? { lane, at: point.at, snapped: point.snapped } : null;
        })();
        const same = next && this.hover && next.lane === this.hover.lane && next.at === this.hover.at;
        if (same || (!next && !this.hover)) return;
        const lanes = new Set([next?.lane, this.hover?.lane].filter(l => l != null));
        this.hover = next;
        for (const l of lanes) this._drawLane(this.canvases[l], l);
    }

    _cut(key, sample) {
        const point = cutPoint(this.edit, key, sample, this._snap());
        if (!point) {
            this.handlers.message?.('Click on a piece of audio to cut it.');
            return;
        }
        if (point.snapped) {
            // At the edge already: cutting here would leave nothing (or a sliver) on one side.
            this.handlers.message?.(`That is the exact ${point.snapped} of the piece: there is nothing to cut off there.`);
            return;
        }
        this.handlers.edit({ op: 'split', key, id: point.piece.id, at: point.at }, 'Cut');
    }

    /* ---------------- move ---------------- */

    _pickUp(key, piece, clientX) {
        this.carrying = { key, id: piece.id, grab: this._sampleAt(clientX) - piece.at, at: piece.at, land: piece.at };
        this.timeline.classList.add('is-carrying');
        // A click anywhere outside the lanes (the script, the toolbar) puts the piece back.
        this._carryAway = event => { if (!this.timeline.contains(event.target)) this.cancelCarry(); };
        document.addEventListener('pointerdown', this._carryAway, true);
        this._carryTo(clientX);
        this._edgeLoop();
    }

    _endCarry() {
        this.carrying = null;
        cancelAnimationFrame(this._edgeFrame);
        this.timeline.classList.remove('is-carrying');
        document.removeEventListener('pointerdown', this._carryAway, true);
    }

    _carryTo(clientX) {
        const c = this.carrying;
        if (!c) return;
        const piece = this._piece(c.key, c.id);
        if (!piece) { this.cancelCarry(); return; }
        const size = length(piece);
        const limit = Number.isFinite(this.limit) ? this.limit : Infinity;
        let at = Math.max(0, this._sampleAt(clientX) - c.grab);
        at = Math.min(at, Math.max(0, limit - size));
        c.at = snapMove(this.edit, c.key, c.id, size, at, this._snap());
        c.land = dropPosition(this.edit, c.key, c.id, size, c.at, limit);
        this._drawLane(this.canvases[this._laneOf(c.key)], this._laneOf(c.key));
    }

    /** While carrying, the view scrolls when the pointer is near its left or right edge. */
    _edgeLoop() {
        if (!this.carrying) return;
        const rect = this.timeline.getBoundingClientRect();
        const x = this._lastX;
        if (x != null) {
            const left = x - rect.left, right = rect.right - x;
            const speed = left < EDGE_SCROLL_PX ? -(EDGE_SCROLL_PX - left) : right < EDGE_SCROLL_PX ? EDGE_SCROLL_PX - right : 0;
            if (speed) {
                this.panTo(this.view.start + speed * 0.5 / this._pxPerSecond());
                this._carryTo(x);
            }
        }
        this._edgeFrame = requestAnimationFrame(() => this._edgeLoop());
    }

    _drop() {
        const c = this.carrying;
        if (!c) return;
        if (c.land === null) {
            this.handlers.message?.('There is no room on this track for this piece: no gap is long enough. '
                + 'Move or delete another piece first, or right-click to put it back.');
            return;                           // still in hand
        }
        const piece = this._piece(c.key, c.id);
        this._endCarry();
        if (piece && c.land !== piece.at) {
            const nudged = c.land !== c.at;
            this.handlers.edit({ op: 'move', key: c.key, id: c.id, at: c.land }, 'Move');
            if (nudged) this.handlers.message?.('Another piece was there, so it went to the nearest place it fits.');
        } else {
            this.draw();
        }
    }

    cancelCarry() {
        if (!this.carrying) return;
        this._endCarry();
        this.draw();
    }

    /* ---------------- right-click menu ---------------- */

    _openMenu(x, y, key, piece) {
        this._closeMenu();
        const list = [...(this.edit.tracks[key] || [])].sort((a, b) => a.at - b.at);
        const i = list.findIndex(p => p.id === piece.id);
        const left = list[i - 1], right = list[i + 1];
        const rate = this.rate;
        const items = [
            ['Play this piece', () => this.handlers.playRange(piece.at / rate, endOf(piece) / rate)],
            ['Select', () => { this.handlers.chooseTool?.('move'); this.select({ key, id: piece.id }); }],
            ['Change speed…', () => { this.select({ key, id: piece.id }); this.handlers.speed?.(); }],
            ['Delete this piece', () => this.handlers.edit({ op: 'delete', key, ids: [piece.id] }, 'Delete'), 'danger'],
        ];
        if (canJoin(left, piece)) items.push(['Remove the cut on the left', () => this.handlers.edit({ op: 'join', key, left: left.id, right: piece.id }, 'Join')]);
        if (canJoin(piece, right)) items.push(['Remove the cut on the right', () => this.handlers.edit({ op: 'join', key, left: piece.id, right: right.id }, 'Join')]);
        const menu = el('div', { className: 'lane-menu', role: 'menu' });
        for (const [label, act, tone] of items) {
            const item = el('button', { type: 'button', className: `lane-menu-item${tone ? ` is-${tone}` : ''}`, textContent: label });
            item.setAttribute('role', 'menuitem');
            item.addEventListener('click', () => { this._closeMenu(); act(); });
            menu.append(item);
        }
        document.body.append(menu);
        const box = menu.getBoundingClientRect();
        menu.style.left = `${Math.min(x, window.innerWidth - box.width - 8)}px`;
        menu.style.top = `${Math.min(y, window.innerHeight - box.height - 8)}px`;
        menu.querySelector('button').focus();
        this.menu = menu;
        this._menuAway = event => { if (!menu.contains(event.target)) this._closeMenu(); };
        this._menuKey = event => { if (event.key === 'Escape') { event.stopPropagation(); this._closeMenu(); } };
        setTimeout(() => {
            document.addEventListener('pointerdown', this._menuAway, true);
            document.addEventListener('keydown', this._menuKey, true);
        });
    }

    _closeMenu() {
        if (!this.menu) return;
        this.menu.remove();
        this.menu = null;
        document.removeEventListener('pointerdown', this._menuAway, true);
        document.removeEventListener('keydown', this._menuKey, true);
    }

    /* ---------------- drawing ---------------- */

    _prepare(canvas, height) {
        const dpr = window.devicePixelRatio || 1;
        const width = canvas.parentElement.clientWidth;
        canvas.style.width = `${width}px`;
        canvas.style.height = `${height}px`;
        canvas.width = Math.max(1, Math.round(width * dpr));
        canvas.height = Math.round(height * dpr);
        const g = canvas.getContext('2d');
        g.setTransform(dpr, 0, 0, dpr, 0, 0);
        g.clearRect(0, 0, width, height);
        return { g, width, dpr };
    }

    draw() {
        if (!this.timeline.clientWidth) return;
        this._drawOverview();
        this._drawRuler();
        this.canvases.forEach((canvas, i) => this._drawLane(canvas, i));
        this._placePlayhead();
        const span = this.view.span;
        this.spanLabel.textContent = span >= 60 ? `${(span / 60).toFixed(span % 60 ? 1 : 0)} min` : `${Math.round(span)} s`;
    }

    _drawOverview() {
        const { g, width } = this._prepare(this.overviewCanvas, OVERVIEW_HEIGHT);
        g.fillStyle = '#eef1f3';
        g.fillRect(0, 3, width, OVERVIEW_HEIGHT - 6);
        // Where each track has audio, as faint ticks: enough to find your way round the episode.
        const scale = width / this.duration;
        g.fillStyle = 'rgba(4, 79, 137, 0.35)';
        if (this.edit) {
            for (const list of Object.values(this.edit.tracks)) {
                for (const p of list) g.fillRect(p.at / this.rate * scale, 5, Math.max(1, length(p) / this.rate * scale), OVERVIEW_HEIGHT - 10);
            }
        }
        g.fillStyle = '#e03131';          // overlaps, so they can be found from anywhere
        for (const r of this.overlaps) g.fillRect(r.start_ms / 1000 * scale, 2, Math.max(2, (r.end_ms - r.start_ms) / 1000 * scale), OVERVIEW_HEIGHT - 4);
        const x = this.view.start * scale;
        const w = Math.max(3, this.view.span * scale);
        g.fillStyle = 'rgba(4, 79, 137, 0.16)';
        g.fillRect(x, 0, w, OVERVIEW_HEIGHT);
        g.strokeStyle = '#044f89';
        g.lineWidth = 1.5;
        g.strokeRect(x + 0.75, 0.75, w - 1.5, OVERVIEW_HEIGHT - 1.5);
        g.fillStyle = '#d6336c';
        g.fillRect(this.time * scale - 0.5, 0, 1.5, OVERVIEW_HEIGHT);
    }

    _drawRuler() {
        const { g, width } = this._prepare(this.rulerCanvas, RULER_HEIGHT);
        const perSecond = width / this.view.span;
        const step = TICK_STEPS.find(s => s * perSecond >= 70) || TICK_STEPS[TICK_STEPS.length - 1];
        const minor = step / (step >= 10 ? 5 : 2);
        g.fillStyle = '#8a949d';
        g.font = '500 11px "IBM Plex Sans", system-ui, sans-serif';
        g.textBaseline = 'top';
        const first = Math.floor(this.view.start / minor) * minor;
        for (let t = first; t <= this.view.start + this.view.span + minor; t += minor) {
            const x = Math.round((t - this.view.start) * perSecond) + 0.5;
            if (x < -1 || x > width + 1) continue;
            const major = Math.abs(t / step - Math.round(t / step)) < 1e-6;
            g.fillRect(x - 0.5, major ? RULER_HEIGHT - 9 : RULER_HEIGHT - 4, 1, major ? 9 : 4);
            if (major && x + 34 < width) g.fillText(clockLabel(t, step), x + 4, 4);
        }
    }

    /**
     * Peak (0..255) of a source between source times s0 and s1 (seconds): from the decoded samples
     * when zoomed in, else the 10 ms peaks. `source` is { buffer, peaks, perSecond }.
     */
    _peakFn(source) {
        const buffer = source.buffer;
        const samplesPerColumn = buffer ? this.view.span * buffer.sampleRate / (this.timeline.clientWidth * (window.devicePixelRatio || 1)) : Infinity;
        if (buffer && samplesPerColumn <= 200) {
            const data = buffer.getChannelData(0);
            const rate = buffer.sampleRate;
            return (t0, t1) => {
                let peak = 0;
                const s1 = Math.min(data.length, Math.ceil(t1 * rate));
                for (let s = Math.max(0, Math.floor(t0 * rate)); s < s1; s++) {
                    const v = data[s] < 0 ? -data[s] : data[s];
                    if (v > peak) peak = v;
                }
                return Math.min(255, peak * 255);
            };
        }
        const peaks = source.peaks || [];
        const perSecond = source.perSecond || 100;
        return (t0, t1) => {
            let peak = 0;
            const b1 = Math.min(peaks.length, Math.max(Math.floor(t0 * perSecond) + 1, Math.ceil(t1 * perSecond)));
            for (let b = Math.max(0, Math.floor(t0 * perSecond)); b < b1; b++) if (peaks[b] > peak) peak = peaks[b];
            return peak;
        };
    }

    _sourceOf(lane, src) {
        if (src === 'track') {
            return { buffer: this.buffers[lane], peaks: this.peaks.tracks[String(this.tracks[lane].index)] || [],
                     perSecond: this.peaks.per_second };
        }
        return { buffer: this.renderBuffers.get(src), peaks: this.renderPeaks.get(src), perSecond: 100 };
    }

    /** Waveform columns for one piece drawn at timeline sample `at` (the piece's own, or a ghost's). */
    _drawPieceWave(g, lane, piece, at, colour, { dpr, width, mid, peakFns }) {
        const { start, span } = this.view;
        const rate = this.rate;
        const columns = Math.round(width * dpr);
        const perColumn = span / columns;
        const t0 = at / rate, t1 = (at + length(piece)) / rate;
        const c0 = Math.max(0, Math.floor((t0 - start) / perColumn));
        const c1 = Math.min(columns, Math.ceil((t1 - start) / perColumn));
        if (c1 <= c0) return;
        if (!peakFns.has(piece.src)) peakFns.set(piece.src, this._peakFn(this._sourceOf(lane, piece.src)));
        const peakOf = peakFns.get(piece.src);
        const offset = piece.start / rate - t0;          // source time = timeline time + offset
        g.fillStyle = colour;
        for (let c = c0; c < c1; c++) {
            const a = Math.max(t0, start + c * perColumn), b = Math.min(t1, start + (c + 1) * perColumn);
            if (b <= a) continue;
            const peak = peakOf(a + offset, b + offset);
            if (peak < 2) continue;
            const h = Math.sqrt(peak / 255) * (mid - 7);
            g.fillRect(c / dpr, mid - h, 1 / dpr, h * 2);
        }
    }

    _drawLane(canvas, i) {
        if (!canvas) return;
        const height = this.laneHeight;
        const { g, width, dpr } = this._prepare(canvas, height);
        const isStem = this.stem && i === this.tracks.length;
        const colour = isStem ? STEM_COLOUR : this.colours(this.tracks[i].index);
        const { start, span } = this.view;
        const msToX = ms => (ms / 1000 - start) / span * width;
        const sampleToX = s => (s / this.rate - start) / span * width;
        const mid = height / 2;

        if (isStem) {
            if (this.stem.status !== 'ready') {
                g.fillStyle = '#8a949d';
                g.font = '500 12.5px "IBM Plex Sans", system-ui, sans-serif';
                g.textBaseline = 'middle';
                const p = this.stem.progress;
                const text = this.stem.status === 'error' ? this.stem.error || "The vocal stem couldn't be added."
                    : p && p.phase === 'fetching' && p.total ? `Fetching from Google Drive… ${Math.round(100 * p.done / p.total)}%`
                    : p && p.phase === 'uploading' && p.total ? `Uploading the vocal stem… ${Math.round(100 * p.done / p.total)}%`
                    : 'Preparing the vocal stem…';
                g.fillText(text, 12, mid);
                return;
            }
            const whole = { at: 0, start: 0, end: Math.round(this.duration * this.rate), src: 'stem' };
            const peakFns = new Map([['stem', this._peakFn({ buffer: this.buffers[i], peaks: this.stem.peaks, perSecond: 100 })]]);
            this._drawPieceWave(g, i, whole, 0, colour, { dpr, width, mid, peakFns });
            this._drawOverlaps(g, this.overlaps, msToX, height);
            return;
        }

        const key = String(this.tracks[i].index);
        // Scripted slots: TCR IN to OUT, moved with the line when the reviewer moved it (the export
        // moves its TCRs too); its place in the script stays as a faint dashed outline.
        const lines = this.linesByTrack[i];
        for (const line of lines) {
            const shift = line.shift_ms || 0;
            const x0 = msToX(line.start_ms + shift), x1 = msToX(line.end_ms + shift);
            if (shift) {
                const o0 = msToX(line.start_ms), o1 = msToX(line.end_ms);
                if (o1 >= 0 && o0 <= width) {
                    g.setLineDash([4, 4]);
                    g.strokeStyle = rgba(colour, 0.35);
                    g.lineWidth = 1;
                    g.strokeRect(Math.round(o0) + 0.5, 4.5, Math.max(1, Math.round(o1 - o0) - 1), height - 9);
                    g.setLineDash([]);
                }
            }
            if (x1 < 0 || x0 > width) continue;
            g.fillStyle = rgba(colour, line.deleted ? 0.04 : 0.09);
            g.fillRect(x0, 4, Math.max(1, x1 - x0), height - 8);
            const selected = line.row === this.selectedRow;
            g.strokeStyle = selected ? '#14212c' : rgba(colour, 0.45);
            g.lineWidth = selected ? 2 : 1;
            g.strokeRect(Math.round(x0) + 0.5, 4.5, Math.max(1, Math.round(x1 - x0) - 1), height - 9);
        }

        // Pieces: a block each, its waveform inside. Deleted pieces are simply not there.
        const list = this.edit ? this.edit.tracks[key] || [] : [];
        const carrying = this.carrying && this.carrying.key === key ? this.carrying : null;
        const selectedId = this.selection && this.selection.key === key ? this.selection.id : null;
        const peakFns = new Map();
        const view0 = Math.floor(start * this.rate), view1 = Math.ceil((start + span) * this.rate);
        for (const p of list) {
            if (endOf(p) < view0 || p.at > view1) continue;
            const x0 = sampleToX(p.at), x1 = sampleToX(endOf(p));
            const lifted = carrying && carrying.id === p.id;
            const row = p.row != null && p.row === this.selectedRow;
            if (lifted) {                     // where it was: an empty outline while it is in hand
                g.setLineDash([3, 3]);
                g.strokeStyle = rgba(colour, 0.6);
                g.lineWidth = 1;
                roundRect(g, x0 + 0.5, 2.5, Math.max(1, x1 - x0 - 1), height - 5, 4);
                g.stroke();
                g.setLineDash([]);
                continue;
            }
            g.fillStyle = rgba(colour, p.id === selectedId ? 0.2 : row ? 0.13 : 0.07);
            roundRect(g, x0, 2, Math.max(1, x1 - x0), height - 4, 4);
            g.fill();
            this._drawPieceWave(g, i, p, p.at, colour, { dpr, width, mid, peakFns });
            if (p.id === selectedId) {
                g.strokeStyle = '#14212c';
                g.lineWidth = 2;
                roundRect(g, x0 + 1, 3, Math.max(1, x1 - x0 - 2), height - 6, 4);
                g.stroke();
            }
            const speed = p.src === 'track' ? 1 : this.renders[p.src]?.speed;
            if (speed && speed !== 1 && x1 - x0 > 34) {
                g.font = '600 10.5px "IBM Plex Sans", system-ui, sans-serif';
                g.textBaseline = 'top';
                const text = `${speed.toFixed(2)}x`;
                const w = g.measureText(text).width + 8;
                g.fillStyle = 'rgba(255, 255, 255, 0.88)';
                g.fillRect(Math.max(0, x0) + 3, 5, w, 14);
                g.fillStyle = '#14212c';
                g.fillText(text, Math.max(0, x0) + 7, 7);
            }
        }

        // Cuts: a dashed line with a notch at the top, at every edge the scissor made.
        g.strokeStyle = CUT_COLOUR;
        g.fillStyle = CUT_COLOUR;
        g.lineWidth = 1;
        g.setLineDash([3, 3]);
        for (const p of list) {
            if (carrying && carrying.id === p.id) continue;
            for (const [on, sample] of [[p.fade_in, p.at], [p.fade_out, endOf(p)]]) {
                if (!on) continue;
                const x = Math.round(sampleToX(sample)) + 0.5;
                if (x < 0 || x > width) continue;
                g.beginPath(); g.moveTo(x, 2); g.lineTo(x, height - 2); g.stroke();
                g.beginPath(); g.moveTo(x - 4, 0); g.lineTo(x + 4, 0); g.lineTo(x, 5); g.fill();
            }
        }
        g.setLineDash([]);

        this._drawOverlaps(g, this.overlaps.filter(r => r.track === this.tracks[i].index), msToX, height);

        // Audio running past TCR OUT (the slot moved with its line)
        g.fillStyle = OVERRUN;
        for (const line of lines) {
            if (line.deleted || !line.overrun_ms) continue;
            const slotEnd = line.end_ms + (line.shift_ms || 0);
            const x0 = msToX(Math.max(slotEnd, line.audio_start_ms));
            g.fillRect(x0, height - 4, Math.max(2, msToX(line.audio_end_ms) - x0), 3);
        }

        // The piece in hand: see-through, under the pointer; where it will land if that differs.
        if (carrying) {
            const p = this._piece(key, carrying.id);
            if (p) {
                const size = length(p);
                const gx0 = sampleToX(carrying.at), gx1 = sampleToX(carrying.at + size);
                const blocked = carrying.land === null;
                g.save();
                g.globalAlpha = 0.45;
                g.fillStyle = blocked ? 'rgba(224, 49, 49, 0.25)' : rgba(colour, 0.22);
                roundRect(g, gx0, 2, Math.max(1, gx1 - gx0), height - 4, 4);
                g.fill();
                this._drawPieceWave(g, i, p, carrying.at, blocked ? '#e03131' : colour, { dpr, width, mid, peakFns });
                g.restore();
                g.strokeStyle = blocked ? '#e03131' : '#14212c';
                g.lineWidth = 1.5;
                roundRect(g, gx0 + 0.75, 2.75, Math.max(1, gx1 - gx0 - 1.5), height - 5.5, 4);
                g.stroke();
                if (!blocked && carrying.land !== carrying.at) {
                    const lx0 = sampleToX(carrying.land), lx1 = sampleToX(carrying.land + size);
                    g.setLineDash([5, 3]);
                    g.strokeStyle = '#2b8a3e';
                    g.lineWidth = 2;
                    roundRect(g, lx0 + 1, 3, Math.max(1, lx1 - lx0 - 2), height - 6, 4);
                    g.stroke();
                    g.setLineDash([]);
                }
            }
        }

        // The scissor's cut line under the pointer: solid and labelled when it snaps to an edge.
        if (this.hover && this.hover.lane === i) {
            const x = Math.round(sampleToX(this.hover.at)) + 0.5;
            g.strokeStyle = this.hover.snapped ? '#d6336c' : CUT_COLOUR;
            g.lineWidth = this.hover.snapped ? 2 : 1;
            if (!this.hover.snapped) g.setLineDash([3, 2]);
            g.beginPath(); g.moveTo(x, 0); g.lineTo(x, height); g.stroke();
            g.setLineDash([]);
            if (this.hover.snapped) {
                g.font = '600 10.5px "IBM Plex Sans", system-ui, sans-serif';
                g.textBaseline = 'bottom';
                g.fillStyle = '#d6336c';
                const text = this.hover.snapped === 'start' ? 'start' : 'end';
                const w = g.measureText(text).width;
                g.fillText(text, this.hover.snapped === 'start' ? x + 4 : x - w - 4, height - 4);
            }
        }
    }

    /** Overlaps with the original dialogue: red, on top of the waveform so they can't be missed. */
    _drawOverlaps(g, regions, msToX, height) {
        const width = g.canvas.width;
        for (const r of regions) {
            const x0 = msToX(r.start_ms), x1 = msToX(r.end_ms);
            if (x1 < 0 || x0 > width) continue;
            g.fillStyle = 'rgba(224, 49, 49, 0.22)';
            g.fillRect(x0, 2, Math.max(2, x1 - x0), height - 4);
            g.fillStyle = '#e03131';
            g.fillRect(x0, 2, Math.max(2, x1 - x0), 3);
        }
    }

    destroy() {
        this._closeMenu();
        this.cancelCarry();
        document.removeEventListener('keydown', this._onKey, true);
        this._resizeObserver.disconnect();
        cancelAnimationFrame(this._scrubFrame);
        cancelAnimationFrame(this._edgeFrame);
        this.root.replaceChildren();
    }
}
