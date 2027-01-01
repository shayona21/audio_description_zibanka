/*
 * MultitrackPlayer: plays the per-character dub tracks locked to a <video> element.
 *
 * The video is the master clock: it owns play, pause, seek and buffering. The dub tracks are
 * decoded once into AudioBuffers and played through Web Audio, one source per track, with a gain
 * per track for mute, solo and volume. Two things keep picture and sound together:
 *
 *  1. Latency compensation. Audio scheduled now is heard `outputLatency` later (more over
 *     Bluetooth), so each start reads ahead by that amount: the sample under the playhead
 *     comes out of the speakers when its frame is on screen.
 *  2. Drift correction. Every animation frame we compare what is being heard (from
 *     AudioContext.getOutputTimestamp) with the video's media clock (from
 *     requestVideoFrameCallback). If the smoothed difference exceeds one frame we restart the
 *     sources at the right offset, behind a 10 ms fade so the correction does not click.
 *
 * The dub tracks play as the edit says (edit_model.js): each piece is its own buffer source,
 * started at its place on the timeline, from the track as built or from a re-timed render, with a
 * 5 ms fade at edges the scissor made. Pieces are scheduled a few seconds ahead as playback runs,
 * so an hour-long episode with thousands of pieces costs no more than a short one. The loudness
 * adjustment (Normalize) is one gain on the dub tracks; the vocal stem is never changed.
 * renderOffline() plays the same schedule into an OfflineAudioContext: the browser tests compare
 * it with the server's download, sample for sample.
 */

import { FADE_MS, endOf, fadeBreakpoints, fadeGain, length } from './edit_model.js';

const LEAD = 0.03;                 // seconds of scheduling headroom for each (re)start
const FADE = 0.01;                 // fade time for starts, stops and resyncs
const DRIFT_SMOOTHING = 0.15;      // EMA weight of each new drift sample
const SETTLE = 0.4;                // ignore drift right after a (re)start while clocks settle
const AHEAD = 8;                   // seconds of pieces scheduled ahead of the playhead...
const REFILL = 4;                  // ...topped up when less than this is left
const PUMP_MS = 250;               // how often to top up (timers keep running in background tabs)

export const dbToGain = db => Math.pow(10, (db || 0) / 20);

/**
 * Schedule one piece on `ctx` into `dest`: it starts playing at context time `pieceStart` (which
 * may be in the past: the part already gone is skipped), never before `earliest`. `rate` is the
 * edit's sample rate (what piece positions count in). Returns the source, or null.
 */
function schedulePiece(ctx, dest, buffer, piece, rate, pieceStart, earliest) {
    if (!buffer) return null;
    const total = length(piece) / rate;
    const startAt = Math.max(pieceStart, earliest);
    const skip = startAt - pieceStart;
    if (skip >= total - 1e-6) return null;
    const source = ctx.createBufferSource();
    source.buffer = buffer;
    let out = dest;
    if (piece.fade_in || piece.fade_out) {
        // The server's fade: gain n/F in, (L - n)/F out, drawn with linear ramps between breakpoints.
        const gain = ctx.createGain();
        const size = length(piece);
        const F = Math.max(1, Math.round(FADE_MS * rate / 1000));
        const n0 = skip * rate;
        const g = gain.gain;
        g.setValueAtTime(fadeGain(n0, size, F, piece.fade_in, piece.fade_out), startAt);
        for (const n of fadeBreakpoints(size, F, piece.fade_in, piece.fade_out)) {
            if (n > n0) g.linearRampToValueAtTime(fadeGain(n, size, F, piece.fade_in, piece.fade_out), pieceStart + n / rate);
        }
        gain.connect(dest);
        out = gain;
    }
    source.connect(out);
    source.start(startAt, piece.start / rate + skip, total - skip);
    source.onended = () => { source._done = true; source.disconnect(); if (out !== dest) out.disconnect(); };
    return source;
}

/** Pieces of a track sorted by start, for quick window lookups. */
function indexPieces(list) {
    return [...list].sort((a, b) => a.at - b.at);
}

/** First index in `sorted` whose piece starts at or after `sample`. */
function firstFrom(sorted, sample) {
    let lo = 0, hi = sorted.length;
    while (lo < hi) {
        const mid = (lo + hi) >> 1;
        if (sorted[mid].at < sample) lo = mid + 1; else hi = mid;
    }
    return lo;
}

export class MultitrackPlayer extends EventTarget {
    constructor(video, { sampleRate, fps }) {
        super();
        this.video = video;
        this.fps = fps;
        try {
            // Decoding at the tracks' own rate (24 kHz) halves memory against a 48 kHz context.
            this.ctx = new AudioContext({ sampleRate, latencyHint: 'interactive' });
        } catch (_) {
            this.ctx = new AudioContext({ latencyHint: 'interactive' });
        }
        this.master = this.ctx.createGain();
        this.bus = this.ctx.createGain();   // transport fades live here, user volume on master
        this.bus.gain.value = 0;
        this.bus.connect(this.master).connect(this.ctx.destination);
        this.editGain = this.ctx.createGain();   // the loudness adjustment: dub tracks only
        this.editGain.connect(this.bus);
        this.edit = null;                  // the edit (edit_model.js); null plays the tracks whole
        this.sorted = {};                  // track key -> its pieces by start
        this.renders = new Map();          // render id -> AudioBuffer
        this.scheduledUntil = 0;           // timeline seconds scheduled so far (pieces started before it)
        this.tracks = [];
        this.sources = [];
        this.anchor = null;               // { when, offset }: source position `offset` at ctx time `when`
        this.drift = 0;
        this.resyncs = 0;
        this.frameClock = null;           // { mediaTime, at } from requestVideoFrameCallback
        this.ready = false;
        this.stopAt = null;               // auto-pause point for playRange()
        this._raf = 0;
        this._pump = setInterval(() => this._refill(), PUMP_MS);
        this._bindVideo();
    }

    /* ---------------- loading ---------------- */

    /** Fetch and decode every track. `onProgress(fraction)` reports bytes downloaded. Each track's
     * `key` (its index, as a string) names its pieces in the edit. */
    async load(trackList, onProgress = () => {}) {
        const totals = trackList.map(() => 0);
        const loaded = trackList.map(() => 0);
        const report = () => {
            const total = totals.reduce((a, b) => a + b, 0);
            onProgress(total ? loaded.reduce((a, b) => a + b, 0) / total : 0);
        };
        const buffers = await Promise.all(trackList.map(async (track, i) => {
            const response = await fetch(track.url, { cache: 'no-store' });
            if (!response.ok) throw new Error(`Could not load the ${track.character} track (HTTP ${response.status}).`);
            totals[i] = Number(response.headers.get('Content-Length')) || 1;
            const reader = response.body.getReader();
            const chunks = [];
            for (;;) {
                const { done, value } = await reader.read();
                if (done) break;
                chunks.push(value);
                loaded[i] += value.length;
                report();
            }
            const bytes = new Uint8Array(loaded[i]);
            let pos = 0;
            for (const chunk of chunks) { bytes.set(chunk, pos); pos += chunk.length; }
            return this.ctx.decodeAudioData(bytes.buffer);
        }));
        this.tracks = buffers.map((buffer, i) => this._track(buffer, trackList[i].character,
                                                             { key: String(trackList[i].index ?? i) }));
        this.ready = true;
        this._applyGains(true);
        if (!this.video.paused) this._start();
    }

    /** One track's chain: sources -> gain (mute, solo, volume) -> the loudness adjustment (dub
     * tracks) -> bus. */
    _track(buffer, character, extra = {}) {
        const gain = this.ctx.createGain();
        gain.connect(extra.stem ? this.bus : this.editGain);
        return { buffer, gain, volume: 1, muted: false, solo: false, character, key: null, ...extra };
    }

    /** Fetch and decode a re-timed piece's audio (once: a render never changes). */
    async loadRender(id, url) {
        if (this.renders.has(id)) return this.renders.get(id);
        const response = await fetch(url);
        if (!response.ok) throw new Error(`Could not load the re-timed audio (HTTP ${response.status}).`);
        const buffer = await this.ctx.decodeAudioData(await response.arrayBuffer());
        this.renders.set(id, buffer);
        return buffer;
    }

    /** Play the dub tracks as `edit` says from now on (renders it uses must be loaded first). */
    setEdit(edit) {
        this.edit = edit;
        this.sorted = {};
        if (edit) for (const [key, list] of Object.entries(edit.tracks)) this.sorted[key] = indexPieces(list);
        this.setEditGain(edit ? edit.gain_db : 0);
        if (this.playing) this._start();          // reschedule from here, behind a 10 ms fade
    }

    setEditGain(db) {
        this.editGain.gain.setTargetAtTime(dbToGain(db), this.ctx.currentTime, 0.015);
    }

    /** Add a track while the review runs (the original vocal stem). Returns its index. */
    async addTrack({ url, character, stem = false }, onProgress = () => {}) {
        const response = await fetch(url, { cache: 'no-store' });
        if (!response.ok) throw new Error(`Could not load ${character} (HTTP ${response.status}).`);
        const total = Number(response.headers.get('Content-Length')) || 0;
        const reader = response.body.getReader();
        const chunks = [];
        let loaded = 0;
        for (;;) {
            const { done, value } = await reader.read();
            if (done) break;
            chunks.push(value);
            loaded += value.length;
            if (total) onProgress(loaded / total);
        }
        const bytes = new Uint8Array(loaded);
        let pos = 0;
        for (const chunk of chunks) { bytes.set(chunk, pos); pos += chunk.length; }
        const buffer = await this.ctx.decodeAudioData(bytes.buffer);
        this.tracks.push(this._track(buffer, character, { stem }));
        this._applyGains(true);
        if (this.playing) this._start();
        return this.tracks.length - 1;
    }

    removeTrack(index) {
        const [track] = this.tracks.splice(index, 1);
        if (!track) return;
        if (this.playing) this._start();          // the old source stops with the rest
        track.gain.disconnect();
        this._emitMix();
    }

    /** Swap in rebuilt tracks after a line is regenerated, without interrupting the review. */
    async replaceTracks(list) {
        const decoded = await Promise.all(list.map(async ({ index, url }) => {
            const response = await fetch(url, { cache: 'no-store' });
            if (!response.ok) throw new Error(`Could not reload the ${this.tracks[index].character} track (HTTP ${response.status}).`);
            return [index, await this.ctx.decodeAudioData(await response.arrayBuffer())];
        }));
        for (const [index, buffer] of decoded) this.tracks[index].buffer = buffer;
        if (this.playing) this._start(); // restart on the new buffers at the current position
    }

    /* ---------------- transport (delegates to the video) ---------------- */

    get duration() {
        const edited = this.edit ? Math.max(0, ...Object.values(this.sorted).flatMap(list => list.map(endOf))) / this.edit.rate : 0;
        const audio = Math.max(edited, ...this.tracks.map(t => t.buffer.duration));
        return Number.isFinite(this.video.duration) ? Math.max(this.video.duration, audio) : audio;
    }

    get currentTime() { return this.video.currentTime; }

    get playing() { return !this.video.paused && !this.video.ended; }

    async play() {
        // resume() must run inside the user's click or key press (autoplay policy).
        if (this.ctx.state !== 'running') await this.ctx.resume();
        try { await this.video.play(); } catch (error) { this._emit('error', { message: error.message }); }
    }

    pause() { this.stopAt = null; this.video.pause(); }

    /** Play from `start` and pause by itself at `end` (seconds): used to audition one line. */
    playRange(start, end) {
        this.seek(start);
        this.stopAt = end;
        return this.play();
    }

    toggle() { return this.playing ? this.pause() : this.play(); }

    seek(seconds) {
        this.stopAt = null;
        const end = Number.isFinite(this.video.duration) ? this.video.duration : this.duration;
        this.video.currentTime = Math.min(Math.max(0, seconds), Math.max(0, end - 0.001));
    }

    /** Step whole frames from the frame on screen. Lands just inside the frame to avoid rounding back. */
    step(frames) {
        this.pause();
        const current = Math.floor(this.video.currentTime * this.fps + 1e-4);
        this.seek((current + frames) / this.fps + 0.001);
    }

    /* ---------------- mixer ---------------- */

    setVolume(i, volume) { this.tracks[i].volume = volume; this._applyGains(); }
    setMuted(i, muted) { this.tracks[i].muted = muted; this._applyGains(); this._emitMix(); }
    setSolo(i, solo) { this.tracks[i].solo = solo; this._applyGains(); this._emitMix(); }
    setMasterVolume(volume) { this.master.gain.setTargetAtTime(volume, this.ctx.currentTime, 0.015); }
    setVideoSound(on, volume) {
        this.video.muted = !on;
        if (volume !== undefined) this.video.volume = volume;
    }

    /** True if track i is currently audible given mute and solo states. */
    audible(i) {
        const anySolo = this.tracks.some(t => t.solo);
        const t = this.tracks[i];
        return anySolo ? t.solo : !t.muted;
    }

    _applyGains(immediate = false) {
        const now = this.ctx.currentTime;
        this.tracks.forEach((track, i) => {
            const value = this.audible(i) ? track.volume : 0;
            if (immediate) track.gain.gain.value = value;
            else track.gain.gain.setTargetAtTime(value, now, 0.012); // ~40 ms, click-free
        });
    }

    /* ---------------- clocks ---------------- */

    /** Seconds between scheduling a sample and hearing it. */
    get outputLatency() {
        const ts = this.ctx.getOutputTimestamp ? this.ctx.getOutputTimestamp() : null;
        if (ts && ts.contextTime > 0) return Math.max(0, this.ctx.currentTime - ts.contextTime);
        return (this.ctx.baseLatency || 0) + (this.ctx.outputLatency || 0);
    }

    /** The video's media time at performance-clock time `perfNow` (ms). */
    _videoTimeAt(perfNow) {
        const fc = this.frameClock;
        if (fc && this.playing && perfNow - fc.at < 250) {
            return fc.mediaTime + (perfNow - fc.at) / 1000 * this.video.playbackRate;
        }
        return this.video.currentTime;
    }

    /** Media time being heard right now and the performance time it refers to. */
    _heard() {
        if (!this.anchor) return null;
        const ts = this.ctx.getOutputTimestamp ? this.ctx.getOutputTimestamp() : null;
        if (ts && ts.contextTime > 0 && ts.performanceTime > 0) {
            return { media: this.anchor.offset + (ts.contextTime - this.anchor.when), perf: ts.performanceTime };
        }
        const media = this.anchor.offset + (this.ctx.currentTime - this.anchor.when) - this.outputLatency;
        return { media, perf: performance.now() };
    }

    /* ---------------- sources ---------------- */

    _start() {
        if (!this.ready || this.video.paused || this.video.seeking) return;
        this._stopSources(true);
        const ctx = this.ctx;
        const when = ctx.currentTime + LEAD;
        // Position the audio so the sample heard at `when + latency` matches the frame shown then.
        const offset = this.video.currentTime + LEAD + this.outputLatency;
        this.anchor = { when, offset };
        this.sources = [];
        for (const track of this.tracks) {
            if (this.edit && !track.stem && this.sorted[track.key]) continue;   // pieces, below
            if (offset >= track.buffer.duration) continue;
            const source = ctx.createBufferSource();
            source.buffer = track.buffer;
            source.connect(track.gain);
            source.start(when, offset);
            source.onended = () => { source._done = true; source.disconnect(); };
            this.sources.push(source);
        }
        this.scheduledUntil = offset;
        this._schedulePieces(offset, offset + AHEAD, true);
        this.startedAt = performance.now();
        this.drift = 0;
        const g = this.bus.gain;
        g.cancelScheduledValues(ctx.currentTime);
        g.setValueAtTime(0, when);
        g.linearRampToValueAtTime(1, when + FADE);
        this._emit('state');
    }

    /**
     * Start the pieces that begin in [from, to) timeline seconds (`first`: also those already
     * playing at `from`), each at its place against the current anchor.
     */
    _schedulePieces(from, to, first) {
        if (!this.edit || !this.anchor) return;
        const { when, offset } = this.anchor;
        const rate = this.edit.rate;
        const earliest = this.ctx.currentTime + 0.005;
        for (const track of this.tracks) {
            const sorted = !track.stem && this.sorted[track.key];
            if (!sorted) continue;
            // Pieces are apart on a track, so only the one before `from` can still be playing.
            let i = firstFrom(sorted, Math.ceil(from * rate));
            if (first && i > 0 && endOf(sorted[i - 1]) > from * rate) i -= 1;
            for (; i < sorted.length && sorted[i].at < to * rate; i++) {
                const piece = sorted[i];
                const buffer = piece.src === 'track' ? track.buffer : this.renders.get(piece.src);
                const source = schedulePiece(this.ctx, track.gain, buffer, piece, rate,
                                             when + (piece.at / rate - offset), Math.max(when, earliest));
                if (source) this.sources.push(source);
            }
        }
        this.scheduledUntil = to;
    }

    /** Keep AHEAD seconds of pieces scheduled while playing. */
    _refill() {
        if (!this.anchor || !this.playing || !this.edit) return;
        const now = this.anchor.offset + (this.ctx.currentTime - this.anchor.when);
        if (this.scheduledUntil - now < REFILL) {
            this.sources = this.sources.filter(s => !s._done);
            this._schedulePieces(this.scheduledUntil, now + AHEAD, false);
        }
    }

    _stopSources(quick = false) {
        const ctx = this.ctx;
        const now = ctx.currentTime;
        const g = this.bus.gain;
        g.cancelScheduledValues(now);
        g.setValueAtTime(g.value, now);
        g.linearRampToValueAtTime(0, now + FADE);
        for (const source of this.sources) {
            if (!source) continue;
            try { source.stop(now + FADE + (quick ? 0 : 0.002)); } catch (_) { /* already stopped */ }
        }
        this.sources = [];
        this.anchor = null;
    }

    _stop() {
        this._stopSources();
        this._emit('state');
    }

    /* ---------------- video events and the sync loop ---------------- */

    _bindVideo() {
        const v = this.video;
        // The <video> element outlives this player (New episode), so listeners are removable.
        this._listeners = new AbortController();
        const on = (type, fn) => v.addEventListener(type, fn, { signal: this._listeners.signal });
        v.playbackRate = 1; // review always runs at real time
        on('playing', () => this._start());
        on('pause', () => this._stop());
        on('waiting', () => this._stop());       // buffering: hold the dub too
        on('seeking', () => this._stopSources());
        on('seeked', () => { if (!v.paused) this._start(); this._emit('state'); });
        on('ended', () => this._stop());
        on('ratechange', () => { if (v.playbackRate !== 1) v.playbackRate = 1; });

        if ('requestVideoFrameCallback' in HTMLVideoElement.prototype) {
            const onFrame = (now, meta) => {
                if (this._destroyed) return;
                this.frameClock = { mediaTime: meta.mediaTime, at: meta.expectedDisplayTime || now };
                v.requestVideoFrameCallback(onFrame);
            };
            v.requestVideoFrameCallback(onFrame);
        }

        const loop = () => {
            this._raf = requestAnimationFrame(loop);
            this._checkDrift();
            if (this.stopAt != null && this.video.currentTime >= this.stopAt) this.pause();
            this._emit('tick');
        };
        this._raf = requestAnimationFrame(loop);
    }

    _checkDrift() {
        if (!this.anchor || !this.playing) return;
        if ((performance.now() - this.startedAt) / 1000 < SETTLE) return;
        const heard = this._heard();
        if (!heard) return;
        const sample = heard.media - this._videoTimeAt(heard.perf);
        this.drift += (sample - this.drift) * DRIFT_SMOOTHING;
        // One frame of drift is the threshold: beyond it lips visibly lead or lag the voice.
        if (Math.abs(this.drift) > 1 / this.fps) {
            this.resyncs += 1;
            this._start();
        }
    }

    /** Aborted on destroy(): use it for any listener added to the shared <video>. */
    get signal() { return this._listeners.signal; }

    _emit(type, detail = {}) { this.dispatchEvent(new CustomEvent(type, { detail })); }
    _emitMix() { this._emit('mix'); }

    /**
     * The dub tracks as `edit` plays them, rendered offline: a Float32Array of `frames` samples at
     * `rate`, every track mixed (volume 1, nothing muted) with the loudness adjustment. `buffers`
     * maps a track key to its AudioBuffer, `renders` a render id to its AudioBuffer.
     */
    static async renderOffline({ edit, buffers, renders, frames }) {
        const rate = edit.rate;
        const ctx = new OfflineAudioContext(1, frames, rate);
        const gain = ctx.createGain();
        gain.gain.value = dbToGain(edit.gain_db);
        gain.connect(ctx.destination);
        for (const [key, list] of Object.entries(edit.tracks)) {
            for (const piece of list) {
                const buffer = piece.src === 'track' ? buffers[key] : renders.get(piece.src);
                schedulePiece(ctx, gain, buffer, piece, rate, piece.at / rate, 0);
            }
        }
        const out = await ctx.startRendering();
        return out.getChannelData(0);
    }

    destroy() {
        clearInterval(this._pump);
        this._destroyed = true;
        this._listeners.abort();
        cancelAnimationFrame(this._raf);
        this._stopSources(true);
        this.ctx.close();
    }
}
