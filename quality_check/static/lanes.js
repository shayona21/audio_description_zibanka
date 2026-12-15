/*
 * LaneView: one lane per track on a shared, zoomable time axis, in the style of Subtitle Edit's
 * waveform. Each lane draws the scripted slots (TCR IN to OUT), the audio where it actually plays,
 * an underline wherever audio runs past its TCR OUT, and the scissor tool's splits and deleted pieces.
 * The original vocal stem, when added, is the last lane, so overlaps with the original dialogue
 * can be seen and heard.
 *
 * The view shows `span` seconds from `start`: from 6 seconds (frame-level checks) to 5 minutes.
 * During playback it rolls with the playhead. Zoomed in far enough, the waveform is drawn from the
 * decoded samples instead of the 10 ms peaks, so it stays sharp at any zoom.
 *
 * Mouse: click or drag to scrub, Ctrl/Cmd + wheel to zoom, Shift + wheel (or a sideways swipe)
 * to pan, the bar above the ruler to jump anywhere in the episode. With the scissor on, a click
 * splits the line's audio there; right-click a piece to delete, restore or play it.
 */

export const MIN_SPAN = 6;
export const MAX_SPAN = 300;
const RULER_HEIGHT = 24;
const OVERVIEW_HEIGHT = 14;
const TICK_STEPS = [0.04, 0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60, 120];
const OVERRUN = '#e8590c';
const STEM_COLOUR = '#7048e8';
const FOLLOW_AT = 0.3;            // while playing, the playhead stays this far into the view
const LOUD = 6;                   // peak (0..255) that counts as sound, as on the server
const GAP_MS = 500;               // a silence this long separates two pieces of sound
const SNAP_MS = 20;               // a split this close to an edge or another split is ignored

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

/** Stretches of sound in 10 ms peaks, as [start_ms, end_ms]: the pieces of a track with no script. */
function soundRegions(peaks) {
    const regions = [];
    let start = -1, last = -1;
    for (let b = 0; b < peaks.length; b++) {
        if (peaks[b] <= LOUD) continue;
        if (start < 0) start = b;
        else if ((b - last) * 10 >= GAP_MS) { regions.push([start * 10, (last + 1) * 10]); start = b; }
        last = b;
    }
    if (start >= 0) regions.push([start * 10, (last + 1) * 10]);
    return regions;
}

export class LaneView {
    /**
     * tracks: the session's tracks; stem: null or { status, name, peaks, error, progress } for the
     * vocal stem lane; cuts: { points, deleted }; handlers: seek, mute, solo, volume, cuts,
     * playRange, removeStem, view (the view changed: save it).
     */
    constructor(root, { tracks, lines, peaks, colours, duration, cuts, stem = null, span = 60, laneHeight = 80, handlers }) {
        this.root = root;
        this.tracks = tracks;
        this.colours = colours;
        this.peaks = peaks;
        this.duration = Math.max(duration, 1);
        this.handlers = handlers;
        this.cuts = cuts || { points: [], deleted: [] };
        this.stem = stem;
        this.overlaps = [];               // [{ track, start_ms, end_ms }]: audio over the original dialogue
        this.buffers = [];
        this.laneHeight = laneHeight;
        this.scissor = false;
        this.follow = true;
        this.time = 0;
        this.view = { start: 0, span: this._clampSpan(span) };
        this._setLines(lines);
        this._build();
        this._resizeObserver = new ResizeObserver(() => this.draw());
        this._resizeObserver.observe(this.timeline);
        this.draw();
    }

    /* ---------------- view ---------------- */

    get maxSpan() { return Math.min(MAX_SPAN, Math.max(MIN_SPAN, this.duration)); }
    _clampSpan(span) { return Math.min(this.maxSpan || MAX_SPAN, Math.max(MIN_SPAN, span)); }
    _clampStart(start, span = this.view.span) { return Math.max(0, Math.min(start, this.duration - span)); }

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
        this.draw();
        this.handlers.view?.({ span });
    }

    panTo(start) {
        const clamped = this._clampStart(start);
        if (Math.abs(clamped - this.view.start) < 1e-6) return;
        this.view.start = clamped;
        this.draw();
    }

    setFollow(on) { this.follow = on; }

    /* ---------------- data ---------------- */

    _setLines(lines) {
        this.lines = lines;
        this.linesByTrack = this.tracks.map(t => lines.filter(l => l.char_index === t.index));
        // What the scissor can split: each line's audio, or stretches of sound on a lane with no lines.
        this.clips = this.tracks.map((t, i) => this.linesByTrack[i].length
            ? this.linesByTrack[i].map(l => [l.audio_start_ms, l.audio_end_ms]).sort((a, b) => a[0] - b[0])
            : soundRegions(this.peaks.tracks[String(t.index)] || []));
    }

    /** New lines, peaks and length after a line is regenerated. */
    update({ lines, peaks, duration }) {
        this.peaks = peaks;
        if (Number.isFinite(duration) && duration > 0) this.duration = Math.max(this.duration, duration);
        this._setLines(lines);
        this.draw();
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

    setCuts(cuts) {
        this.cuts = cuts;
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
        this.laneHeight = height;
        this.root.style.setProperty('--lane-height', `${height}px`);
        this.draw();
    }

    setScissor(on) {
        this.scissor = on;
        this.timeline.classList.toggle('is-scissor', on);
    }

    /** Outline one line (Excel row) in its lane: the line selected in the script panel. */
    setSelected(row) {
        if (row === this.selected) return;
        this.selected = row;
        this.draw();
    }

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
        if (playing && this.follow) {
            const target = this._clampStart(seconds - FOLLOW_AT * span);
            if (Math.abs(target - start) * this._pxPerSecond() >= 0.5) this.panTo(target);
        } else if (moved && (seconds < start || seconds > start + span)) {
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
        const head = el('div', { className: `lane-head${stem ? ' stem-head' : ''}` },
            el('span', { className: 'lane-key', textContent: !stem && i < 9 ? String(i + 1) : '' }),
            el('span', { className: 'swatch', style: `background:${colour}` }),
            title, el('div', { className: 'lane-ms' }, mute, solo), volume);
        head.style.setProperty('--lane', colour);
        return { head, mute, solo, volume, detail: detailNode, title };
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

        const lanes = this.tracks.map((track, i) => ({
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
        this.setScissor(this.scissor);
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

    /* ---------------- pointer: scrub, pan, zoom, scissor, right-click ---------------- */

    _timeAt(clientX) {
        const rect = this.timeline.getBoundingClientRect();
        return this.view.start + (clientX - rect.left) / rect.width * this.view.span;
    }

    _laneAt(clientY) {
        const index = this.canvases.findIndex(c => {
            const r = c.getBoundingClientRect();
            return clientY >= r.top && clientY < r.bottom;
        });
        return index;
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
            this.follow = false;
            this.panTo(t - this.view.span / 2);
        };
        this.timeline.addEventListener('pointerdown', event => {
            if (event.button !== 0) return;
            this._closeMenu();
            if (this.overview.contains(event.target)) {
                dragging = 'overview';
                overviewTo(event.clientX);
            } else if (this.scissor && this._laneAt(event.clientY) >= 0) {
                this._split(this._laneAt(event.clientY), this._timeAt(event.clientX) * 1000);
                return;
            } else {
                dragging = 'scrub';
                this.timeline.classList.add('is-scrubbing');
                seekTo(event.clientX);
            }
            this.timeline.setPointerCapture(event.pointerId);
        });
        this.timeline.addEventListener('pointermove', event => {
            if (dragging === 'scrub') seekTo(event.clientX);
            else if (dragging === 'overview') overviewTo(event.clientX);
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
                this.follow = false;                  // looking elsewhere: stop rolling until Play
                const delta = event.shiftKey ? event.deltaY || event.deltaX : event.deltaX;
                this.panTo(this.view.start + delta / this._pxPerSecond());
            }
        }, { passive: false });

        this.timeline.addEventListener('contextmenu', event => {
            const lane = this._laneAt(event.clientY);
            if (lane < 0 || lane >= this.tracks.length) return;
            const piece = this._pieceAt(lane, this._timeAt(event.clientX) * 1000);
            if (!piece) return;
            event.preventDefault();
            this._openMenu(event.clientX, event.clientY, lane, piece);
        });
    }

    /* ---------------- scissor: pieces, splits, deletes ---------------- */

    _pointsOn(lane) {
        return this.cuts.points.filter(p => p.track === this.tracks[lane].index).map(p => p.ms).sort((a, b) => a - b);
    }

    _isDeleted(lane, a, b) {
        const index = this.tracks[lane].index;
        return this.cuts.deleted.some(d => d.track === index && d.start_ms <= a + 1 && d.end_ms >= b - 1);
    }

    /** The piece of a clip under `ms`: the clip's own edges or the splits inside it. */
    _pieceAt(lane, ms) {
        const clip = this.clips[lane].find(([a, b]) => ms >= a && ms <= b);
        if (!clip) return null;
        const inside = this._pointsOn(lane).filter(p => p > clip[0] && p < clip[1]);
        const edges = [clip[0], ...inside, clip[1]];
        for (let k = 0; k < edges.length - 1; k++) {
            if (ms >= edges[k] && ms <= edges[k + 1]) {
                return { start: edges[k], end: edges[k + 1], clip, leftCut: k > 0, rightCut: k < edges.length - 2,
                         deleted: this._isDeleted(lane, edges[k], edges[k + 1]) };
            }
        }
        return null;
    }

    _change(next, label) { this.handlers.cuts(next, label); }

    _split(lane, ms) {
        if (lane >= this.tracks.length) return;                      // the stem is not cut
        ms = Math.round(ms);
        const piece = this._pieceAt(lane, ms);
        if (!piece) {
            this.handlers.message?.("Click inside a line's audio to split it.");
            return;
        }
        if (ms - piece.start < SNAP_MS || piece.end - ms < SNAP_MS) return;
        const track = this.tracks[lane].index;
        // Splitting a deleted piece leaves both halves deleted.
        const deleted = piece.deleted
            ? this.cuts.deleted.flatMap(d => d.track === track && d.start_ms <= piece.start + 1 && d.end_ms >= piece.end - 1
                ? [{ track, start_ms: piece.start, end_ms: ms }, { track, start_ms: ms, end_ms: piece.end }] : [d])
            : this.cuts.deleted;
        this._change({ points: [...this.cuts.points, { track, ms }], deleted }, 'Split');
    }

    _setDeleted(lane, piece, on) {
        const track = this.tracks[lane].index;
        const others = this.cuts.deleted.filter(d => !(d.track === track && d.start_ms < piece.end && d.end_ms > piece.start));
        this._change({ points: this.cuts.points,
                       deleted: on ? [...others, { track, start_ms: piece.start, end_ms: piece.end }] : others },
                     on ? 'Delete piece' : 'Restore piece');
    }

    _removeSplit(lane, ms) {
        const track = this.tracks[lane].index;
        this._change({ points: this.cuts.points.filter(p => !(p.track === track && p.ms === ms)), deleted: this.cuts.deleted },
                     'Remove split');
    }

    _openMenu(x, y, lane, piece) {
        this._closeMenu();
        const neighbour = ms => this._pieceAt(lane, ms);
        const items = [
            ['Play this piece', () => this.handlers.playRange(piece.start / 1000, piece.end / 1000)],
            piece.deleted ? ['Restore this piece', () => this._setDeleted(lane, piece, false)]
                          : ['Delete this piece', () => this._setDeleted(lane, piece, true), 'danger'],
        ];
        // A split can go when the pieces either side are both kept (else what to keep is unclear).
        if (piece.leftCut && !piece.deleted && !neighbour(piece.start - 1)?.deleted) {
            items.push(['Remove the split on the left', () => this._removeSplit(lane, piece.start)]);
        }
        if (piece.rightCut && !piece.deleted && !neighbour(piece.end + 1)?.deleted) {
            items.push(['Remove the split on the right', () => this._removeSplit(lane, piece.end)]);
        }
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
        for (const lane of this.linesByTrack) {
            for (const line of lane) g.fillRect(line.start_ms / 1000 * scale, 5, Math.max(1, (line.end_ms - line.start_ms) / 1000 * scale), OVERVIEW_HEIGHT - 10);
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

    /** Peak (0..255) in [t0, t1) seconds of lane i: from the samples when zoomed in, else the 10 ms peaks. */
    _peakFn(i) {
        const isStem = this.stem && i === this.tracks.length;
        const peaks = isStem ? (this.stem.peaks || []) : (this.peaks.tracks[String(this.tracks[i].index)] || []);
        const perSecond = isStem ? 100 : this.peaks.per_second;
        const buffer = this.buffers[i];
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
        return (t0, t1) => {
            let peak = 0;
            const b1 = Math.min(peaks.length, Math.max(Math.floor(t0 * perSecond) + 1, Math.ceil(t1 * perSecond)));
            for (let b = Math.max(0, Math.floor(t0 * perSecond)); b < b1; b++) if (peaks[b] > peak) peak = peaks[b];
            return peak;
        };
    }

    _drawLane(canvas, i) {
        const height = this.laneHeight;
        const { g, width, dpr } = this._prepare(canvas, height);
        const isStem = this.stem && i === this.tracks.length;
        const colour = isStem ? STEM_COLOUR : this.colours(this.tracks[i].index);
        const { start, span } = this.view;
        const msToX = ms => (ms / 1000 - start) / span * width;
        const mid = height / 2;

        if (isStem && this.stem.status !== 'ready') {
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

        // Scripted slots
        const lines = isStem ? [] : this.linesByTrack[i];
        for (const line of lines) {
            const x0 = msToX(line.start_ms), x1 = msToX(line.end_ms);
            if (x1 < 0 || x0 > width) continue;
            g.fillStyle = rgba(colour, 0.09);
            g.fillRect(x0, 4, Math.max(1, x1 - x0), height - 8);
            const selected = line.row === this.selected;
            g.strokeStyle = selected ? '#14212c' : rgba(colour, 0.45);
            g.lineWidth = selected ? 2 : 1;
            g.strokeRect(Math.round(x0) + 0.5, 4.5, Math.max(1, Math.round(x1 - x0) - 1), height - 9);
            if (selected) {
                const a0 = msToX(line.audio_start_ms), a1 = msToX(line.audio_end_ms);
                g.fillStyle = 'rgba(20, 33, 44, 0.06)';
                g.fillRect(a0, 2, Math.max(1, a1 - a0), height - 4);
            }
        }

        // Deleted pieces: hatched, and their waveform drawn faint.
        const track = isStem ? -1 : this.tracks[i].index;
        const deleted = isStem ? [] : this.cuts.deleted.filter(d => d.track === track);
        const isCut = t => deleted.some(d => t * 1000 >= d.start_ms && t * 1000 < d.end_ms);
        for (const d of deleted) {
            const x0 = msToX(d.start_ms), x1 = msToX(d.end_ms);
            if (x1 < 0 || x0 > width) continue;
            g.save();
            g.beginPath();
            g.rect(x0, 2, x1 - x0, height - 4);
            g.clip();
            g.fillStyle = 'rgba(20, 33, 44, 0.05)';
            g.fillRect(x0, 2, x1 - x0, height - 4);
            g.strokeStyle = 'rgba(20, 33, 44, 0.16)';
            g.lineWidth = 1;
            for (let x = x0 - height; x < x1; x += 7) { g.beginPath(); g.moveTo(x, height); g.lineTo(x + height, 0); g.stroke(); }
            g.restore();
        }

        // Waveform: max peak per device-pixel column. Square-root scaling keeps quiet speech visible.
        const peakOf = this._peakFn(i);
        const columns = Math.round(width * dpr);
        const secondsPerColumn = span / columns;
        const faint = rgba(colour, 0.25);
        for (let c = 0; c < columns; c++) {
            const t0 = start + c * secondsPerColumn;
            const peak = peakOf(t0, t0 + secondsPerColumn);
            if (peak < 2) continue;
            const h = Math.sqrt(peak / 255) * (mid - 5);
            g.fillStyle = deleted.length && isCut(t0) ? faint : colour;
            g.fillRect(c / dpr, mid - h, 1 / dpr, h * 2);
        }

        // Overlaps with the original dialogue: red over the track's audio, and over the stem where it
        // collides with any track. Drawn on top of the waveform so they can't be missed.
        const hits = isStem ? this.overlaps : this.overlaps.filter(r => r.track === track);
        for (const r of hits) {
            const x0 = msToX(r.start_ms), x1 = msToX(r.end_ms);
            if (x1 < 0 || x0 > width) continue;
            g.fillStyle = 'rgba(224, 49, 49, 0.22)';
            g.fillRect(x0, 2, Math.max(2, x1 - x0), height - 4);
            g.fillStyle = '#e03131';
            g.fillRect(x0, 2, Math.max(2, x1 - x0), 3);
        }

        // Splits: a dashed line with a notch at the top, on this lane only.
        g.strokeStyle = '#14212c';
        g.fillStyle = '#14212c';
        g.lineWidth = 1;
        g.setLineDash([3, 3]);
        for (const ms of isStem ? [] : this._pointsOn(i)) {
            const x = Math.round(msToX(ms)) + 0.5;
            if (x < 0 || x > width) continue;
            g.beginPath(); g.moveTo(x, 2); g.lineTo(x, height - 2); g.stroke();
            g.beginPath(); g.moveTo(x - 4, 0); g.lineTo(x + 4, 0); g.lineTo(x, 5); g.fill();
        }
        g.setLineDash([]);

        // Audio running past TCR OUT
        g.fillStyle = OVERRUN;
        for (const line of lines) {
            if (!line.overrun_ms) continue;
            const x0 = msToX(Math.max(line.end_ms, line.audio_start_ms));
            g.fillRect(x0, height - 4, Math.max(2, msToX(line.audio_end_ms) - x0), 3);
        }
    }

    destroy() {
        this._closeMenu();
        this._resizeObserver.disconnect();
        cancelAnimationFrame(this._scrubFrame);
        this.root.replaceChildren();
    }
}
