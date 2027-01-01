import { MultitrackPlayer } from './player.js';
import { findOverlaps, dbToPeak, DEFAULT_STEM_DB } from './overlaps.js';
import { LaneView, MIN_SPAN, MAX_SPAN } from './lanes.js';
import * as Edit from './edit_model.js';
import { ScriptPanel, renderDialogue } from './script.js';

const $ = id => document.getElementById(id);
const MB = 1024 * 1024;
const LIMITS = { script: 20 * MB, video: 500 * MB, zip: 1024 * MB, stem: 3 * 1024 * MB };
const AUDIO_EXT = ['.wav', '.mp3', '.m4a', '.aac', '.flac', '.ogg'];
const MAX_TRACKS = 8;
const POLL_MS = 800;
const PREROLL = 0.75;     // seconds of picture before a line when auditioning it
const POSTROLL = 0.4;     // and after it
const VIDEO_EXT = ['.mp4', '.m4v', '.webm', '.mov'];
const ALIGN_TOLERANCE_MS = 500;
// One colour per character, in order of first appearance; shared by the strip, lanes and panel.
const CAST_COLOURS = ['#2563a8', '#d9480f', '#2b8a3e', '#9c36b5', '#c2255c',
                      '#0b7285', '#b35c00', '#5f3dc4', '#5c940d', '#495057'];
const colourFor = i => CAST_COLOURS[i % CAST_COLOURS.length];

// How the reviewer likes the review laid out, kept in this browser between visits.
const VIEW_KEY = 'qc-view';
const VIEW_DEFAULTS = { videoRatio: 0.4, stageHeight: null, span: MAX_SPAN, laneHeight: 96, stemDb: DEFAULT_STEM_DB,
                        follow: true };
function loadView() {
    try { return { ...VIEW_DEFAULTS, ...JSON.parse(localStorage.getItem(VIEW_KEY) || '{}') }; }
    catch (_) { return { ...VIEW_DEFAULTS }; }
}
function saveView(changes) {
    Object.assign(state.view, changes);
    try { localStorage.setItem(VIEW_KEY, JSON.stringify(state.view)); } catch (_) { /* private mode: not kept */ }
}

// The frame rates a script's timecodes may use (AD version 2's list), from the page.
const FRAME_RATES = document.getElementById('upload-form').dataset.frameRates.split(',').map(Number);

const state = {
    fps: 25,              // the optional script's timecode frame rate (an AD zip's script)
    script: { file: null, status: 'empty', summary: null, error: '', check: 0 },
    // The audio to review. kind: 'ad' (the AD tool's tracks) or 'dub' (a Dubbing Tool run);
    // from: 'upload' (one of the two ZIP buttons) or 'server' (a recent output on this server).
    // An AD zip uploads once the review starts; a Dubbing zip uploads at once, to list its episodes.
    audio: { kind: null, from: null, file: null, name: '', meta: '', status: 'empty', error: '', tracks: [],
             runId: null, details: null, episode: null, loaded: 0, phase: '', xhr: null, check: 0 },
    recent: { open: false, status: 'idle', list: [] },    // recent output on this server
    // The original episode's vocal stem (optional): a file to upload, or a file in Google Drive.
    stem: { file: null, drive: null, status: 'empty', error: '' },
    // The edit (edit_model.js): every track's pieces, cut, moved and re-timed; the loudness adjustment.
    edit: null,
    renders: {},                                          // render id -> { track, base_start, base_end, speed, frames, url }
    history: { undo: [], redo: [] },                      // earlier edits, for Undo and Redo
    tool: 'none',                                         // 'none' (scrub), 'move' or 'scissor'
    derived: { lines: [], placements: {}, key: '' },      // the lines as the edit plays them
    // Where tracks play over the original dialogue: found once the vocal stem is in.
    overlaps: { regions: [], byRow: new Map(), key: '' },
    stemPeaks: null,
    view: loadView(),                                     // video width, zoom, lane height: kept between visits
    video: { file: null, status: 'empty', durationMs: null, error: '', url: null },
    dub: null,            // { id, record, upload: {status, loaded, total, error}, poll }
    session: null,
    player: null,
    lanes: null,
    panel: null,          // script panel (Block 4) with the line editor (Block 5)
};

/* ================================================================ helpers */

function sizeText(bytes) {
    return bytes >= MB ? `${(bytes / MB).toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1024))} KB`;
}
function clockText(ms) {
    const total = Math.round(ms / 1000);
    const h = Math.floor(total / 3600), m = Math.floor(total / 60) % 60, s = total % 60;
    return h ? `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}` : `${m}:${String(s).padStart(2, '0')}`;
}
function timecode(seconds, fps) {
    const frames = Math.floor(Math.max(0, seconds) * fps + 1e-4);
    const ff = frames % fps, total = Math.floor(frames / fps);
    const pad = n => String(n).padStart(2, '0');
    return `${pad(Math.floor(total / 3600))}:${pad(Math.floor(total / 60) % 60)}:${pad(total % 60)}:${pad(ff)}`;
}
function extOf(name) {
    const dot = name.lastIndexOf('.');
    return dot < 0 ? '' : name.slice(dot).toLowerCase();
}
function plural(n, word) { return `${n} ${word}${n === 1 ? '' : 's'}`; }
function el(tag, props = {}, ...children) {
    const node = Object.assign(document.createElement(tag), props);
    node.append(...children);
    return node;
}
let toastTimer;
function toast(message) {
    const box = $('toast');
    box.textContent = message;
    box.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { box.hidden = true; }, 2400);
}
function discardSession(id) {
    if (id) fetch(`session/${id}`, { method: 'DELETE' }).catch(() => {});
}

/** POST a FormData with upload progress (fetch cannot report upload progress). */
/** POST JSON; the parsed answer, or a readable error. */
function postJson(url, payload) { return postLine(url, payload); }

function send(url, formData, onProgress) {
    const xhr = new XMLHttpRequest();
    const promise = new Promise((resolve, reject) => {
        xhr.open('POST', url);
        xhr.responseType = 'json';
        xhr.upload.addEventListener('progress', event => {
            if (event.lengthComputable) onProgress(event.loaded, event.total);
        });
        xhr.addEventListener('load', () => {
            const data = xhr.response || {};
            if (xhr.status >= 200 && xhr.status < 300) resolve(data);
            else {
                const error = new Error(data.error || `The server answered HTTP ${xhr.status}.`);
                error.errors = data.errors || [];
                reject(error);
            }
        });
        xhr.addEventListener('error', () => reject(new Error('The connection to the server dropped. Check the app is running, then try again.')));
        xhr.addEventListener('abort', () => reject(Object.assign(new Error('aborted'), { aborted: true })));
        xhr.send(formData);
    });
    return { xhr, promise };
}

/* ================================================================ settings */

function settingsForm(form) {
    form.append('fps', String(state.fps));
    form.append('sheet', '');       // the first worksheet
    return form;
}

/* ================================================================ script (optional, for an AD zip) */

function recheckScript() {
    if (state.script.file) selectScript(state.script.file);
}

async function checkScript(file) {
    const check = ++state.script.check; // answers to superseded checks are ignored
    Object.assign(state.script, { file, status: 'checking', summary: null, error: '' });
    render();
    const form = settingsForm(new FormData());
    form.append('script', file);
    form.append('source', 'audio');     // reads the AD tool's script and AD version 2's workbook
    let result = { status: 'error', summary: null, error: '' };
    try {
        const response = await fetch('check-script', { method: 'POST', body: form });
        const body = await response.json().catch(() => ({}));
        result = response.ok ? { status: 'ok', summary: body.summary, error: '' }
            : { status: 'error', summary: null, error: body.error || `The server could not check the script (HTTP ${response.status}).` };
    } catch (_) {
        result.error = 'The server is not responding. Check the app is running, then try again.';
    }
    if (check !== state.script.check) return;
    Object.assign(state.script, result);
    render();
}

function selectScript(file) {
    if (!file || scriptIncluded()) return;
    $('form-error').hidden = true;
    let problem = '';
    if (!['.xlsx', '.csv'].includes(extOf(file.name))) problem = 'Use the script as an Excel workbook (.xlsx) or a .csv file.';
    else if (file.size > LIMITS.script) problem = `The script is ${sizeText(file.size)}; the limit is 20 MB.`;
    if (problem) {
        state.script.check++;
        Object.assign(state.script, { file, status: 'error', summary: null, error: problem });
        render();
        return;
    }
    checkScript(file);
}

/** A Dubbing Tool run (zip or on the server) brings its own script, frame rate and timings. */
const scriptIncluded = () => state.audio.kind === 'dub';

/* ================================================================ audio: a ZIP, or a recent output on this server */

/**
 * The file names and unpacked sizes in a ZIP, read from its central directory at the end of the file,
 * so the right button can be checked before anything is uploaded. ZIP64 is read too.
 */
async function zipEntries(file) {
    const tailSize = Math.min(file.size, 22 + 65535 + 20);
    const tail = new DataView(await file.slice(file.size - tailSize).arrayBuffer());
    let end = -1;
    for (let i = tail.byteLength - 22; i >= 0; i--) {
        if (tail.getUint32(i, true) === 0x06054b50) { end = i; break; }
    }
    if (end < 0) throw new Error('not a zip');
    let count = tail.getUint16(end + 10, true);
    let size = tail.getUint32(end + 12, true);
    let offset = tail.getUint32(end + 16, true);
    if (offset === 0xffffffff || size === 0xffffffff || count === 0xffff) {
        const locator = end - 20;
        if (locator < 0 || tail.getUint32(locator, true) !== 0x07064b50) throw new Error('not a zip');
        const at = Number(tail.getBigUint64(locator + 8, true));
        const z64 = new DataView(await file.slice(at, at + 56).arrayBuffer());
        count = Number(z64.getBigUint64(32, true));
        size = Number(z64.getBigUint64(40, true));
        offset = Number(z64.getBigUint64(48, true));
    }
    if (offset + size > file.size) throw new Error('not a zip');
    const dir = new DataView(await file.slice(offset, offset + size).arrayBuffer());
    const decoder = new TextDecoder();
    const entries = [];
    for (let p = 0, n = 0; n < count && p + 46 <= dir.byteLength; n++) {
        if (dir.getUint32(p, true) !== 0x02014b50) throw new Error('not a zip');
        const nameLength = dir.getUint16(p + 28, true);
        entries.push({ name: decoder.decode(new Uint8Array(dir.buffer, p + 46, nameLength)), size: dir.getUint32(p + 24, true) });
        p += 46 + nameLength + dir.getUint16(p + 30, true) + dir.getUint16(p + 32, true);
    }
    return entries;
}

const baseName = name => name.split('/').pop();
const AD_TRACK = /(?:^|[_\- ])(main|overlap[_\- ]?(\d+))$/i;

function isAudioMember(name) {
    const base = baseName(name);
    return !name.endsWith('/') && !name.startsWith('__MACOSX/') && !base.startsWith('.') && AUDIO_EXT.includes(extOf(base));
}

/** As the server's zip_kind(): "dub", "ad", "audio" or "". */
function zipKind(names) {
    if (names.some(n => baseName(n) === 'processing_report.csv' || ['pass1', 'pass2', 'lines'].includes(n.split('/')[0]))) return 'dub';
    const audio = names.filter(isAudioMember);
    if (audio.some(n => AD_TRACK.test(baseName(n).replace(/\.[^.]+$/, '')))) return 'ad';
    return audio.length ? 'audio' : '';
}

/** The AD ZIP's audio files in lane order: the main track, overlap tracks by number, then the rest. */
function adTracks(entries) {
    const key = (entry, i) => {
        const match = AD_TRACK.exec(baseName(entry.name).replace(/\.[^.]+$/, ''));
        if (!match) return [2, 0, i];
        return match[1].toLowerCase() === 'main' ? [0, 0, i] : [1, Number(match[2]), i];
    };
    return entries.filter(e => isAudioMember(e.name))
        .map((entry, i) => ({ entry, k: key(entry, i) }))
        .sort((a, b) => a.k[0] - b.k[0] || a.k[1] - b.k[1] || a.k[2] - b.k[2])
        .map(x => ({ name: baseName(x.entry.name), size: x.entry.size }));
}

const WRONG_ZIP = {
    ad: 'This is a Dubbing Tool ZIP, not an AD tool ZIP. Use Upload Dubbing zip instead.',
    dub: 'This is an AD tool ZIP (main and overlap tracks), not a Dubbing Tool ZIP. Use Upload AD zip instead.',
};
const KIND_NAMES = { ad: 'AD', dub: 'Dubbing' };
function kindTag(kind) {
    const tag = el('span', { className: 'kind-tag' }, KIND_NAMES[kind]);
    tag.dataset.kind = kind;
    return tag;
}

/** Start a new choice of audio; answers to an earlier one are ignored. */
function beginAudio(fields) {
    const a = state.audio;
    if (a.xhr) a.xhr.abort();
    Object.assign(a, { kind: null, from: null, file: null, name: '', meta: '', status: 'checking', error: '', tracks: [],
                       runId: null, details: null, episode: null, loaded: 0, phase: 'reading', xhr: null }, fields);
    $('form-error').hidden = true;
    state.recent.open = false;
    render();
    return ++a.check;
}

function failAudio(check, error) {
    if (check !== state.audio.check) return;
    Object.assign(state.audio, { status: 'error', error });
    render();
}

function acceptRun(check, details) {
    if (check !== state.audio.check) return;
    Object.assign(state.audio, { status: 'ok', runId: details.id, details, episode: details.episodes[0].episode, xhr: null });
    render();
}

/** A ZIP from one of the two buttons: checked here first, so a ZIP in the wrong button never uploads. */
async function selectZip(kind, file) {
    if (!file) return;
    const check = beginAudio({ kind, from: 'upload', file, name: file.name, meta: sizeText(file.size) });
    const tool = kind === 'ad' ? 'the AD tool' : 'the Dubbing Tool';
    if (extOf(file.name) !== '.zip') return failAudio(check, `This is not a ZIP. Choose the .zip that ${tool} delivered.`);
    if (file.size === 0) return failAudio(check, 'This file is empty.');
    if (file.size > LIMITS.zip) return failAudio(check, `${sizeText(file.size)}; the limit is ${LIMITS.zip / MB} MB.`);
    let entries;
    try {
        entries = await zipEntries(file);
    } catch (_) {
        return failAudio(check, `This file is not a ZIP that can be opened. Upload the ZIP ${tool} delivered, as it was downloaded.`);
    }
    if (check !== state.audio.check) return;
    const found = zipKind(entries.map(e => e.name));

    if (kind === 'ad') {
        if (found === 'dub') return failAudio(check, WRONG_ZIP.ad);
        if (!found) return failAudio(check, 'There are no audio files in this ZIP. Upload the ZIP the AD tool delivered: it holds a main track, plus overlap tracks if any lines overlapped (.wav).');
        const tracks = adTracks(entries);
        if (tracks.length > MAX_TRACKS) return failAudio(check, `This ZIP holds ${tracks.length} audio files; at most ${MAX_TRACKS} can be reviewed together.`);
        Object.assign(state.audio, { status: 'ok', tracks });
        render();
        return;
    }

    if (found === 'ad') return failAudio(check, WRONG_ZIP.dub);
    if (!entries.some(e => baseName(e.name) === 'processing_report.csv')) {
        return failAudio(check, "This doesn't look like a Dubbing Tool ZIP: it has no processing_report.csv. Upload the ZIP the Dubbing Tool delivered.");
    }
    // The episodes are listed in the ZIP's report, so the server reads it now.
    state.audio.phase = 'uploading';
    render();
    const form = new FormData();
    form.append('dub', file);
    const job = send('v2-runs', form, loaded => {
        if (check !== state.audio.check) return;
        state.audio.loaded = loaded;
        renderAudioSlot();
    });
    state.audio.xhr = job.xhr;
    try {
        acceptRun(check, await job.promise);
    } catch (error) {
        if (!error.aborted) failAudio(check, error.message);
    }
}

/** A recent output on this server: nothing to upload. */
async function selectRecent(run) {
    const check = beginAudio({ kind: run.kind, from: 'server', name: run.name, meta: `On this server, ${dateText(run.finished)}` });
    const url = run.kind === 'dub' ? `v2-runs/${run.id}` : `ad-runs/${run.id}`;
    try {
        const response = await fetch(url, { cache: 'no-store' });
        const body = await response.json().catch(() => ({}));
        if (!response.ok) return failAudio(check, body.error || `The server could not read this output (HTTP ${response.status}).`);
        if (run.kind === 'dub') return acceptRun(check, body);
        if (check !== state.audio.check) return;
        Object.assign(state.audio, { status: 'ok', runId: run.id, tracks: body.tracks });
        render();
    } catch (_) {
        failAudio(check, 'The server is not responding. Check the app is running, then try again.');
    }
}

function clearAudio() {
    const a = state.audio;
    if (a.xhr) a.xhr.abort();
    Object.assign(a, { kind: null, from: null, file: null, name: '', meta: '', status: 'empty', error: '', tracks: [],
                       runId: null, details: null, episode: null, loaded: 0, phase: '', xhr: null, check: a.check + 1 });
    render();
}

function runSummary(a = state.audio) {
    if (a.kind !== 'dub' || a.status !== 'ok') return null;
    return a.details.episodes.find(e => e.episode === a.episode) || null;
}

function dateText(seconds) {
    if (!seconds) return '';
    return new Date(seconds * 1000).toLocaleString([], { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
}

async function toggleRecent() {
    const recent = state.recent;
    recent.open = !recent.open;
    if (recent.open) {
        recent.status = 'loading';     // read every time: outputs finish and expire all day
        renderRecent();
        try {
            const response = await fetch('recent', { cache: 'no-store' });
            const body = await response.json();
            if (!response.ok) throw new Error(body.error);
            Object.assign(recent, { status: 'ok', list: body.runs });
        } catch (_) {
            Object.assign(recent, { status: 'error', list: [] });
        }
    }
    renderRecent();
}

function renderRecent() {
    const { open, status, list } = state.recent;
    $('recent-toggle').setAttribute('aria-expanded', String(open));
    $('recent-list').hidden = !open;
    if (!open) return;
    if (status !== 'ok' || !list.length) {
        const text = status === 'loading' ? 'Looking on the server…'
            : status === 'error' ? "Couldn't read the server's recent output."
            : 'Nothing on the server from the last 15 hours. Upload a ZIP instead.';
        $('recent-list').replaceChildren(el('li', { className: 'run-empty' }, text));
        return;
    }
    $('recent-list').replaceChildren(...list.map(run => {
        const what = run.kind === 'ad' ? plural(run.tracks, 'track')
            : run.episodes.length === 1 ? `Episode ${run.episodes[0]}` : `${run.episodes.length} episodes`;
        const button = el('button', { type: 'button', className: 'run-item' },
            kindTag(run.kind),
            el('b', {}, run.name), el('span', {}, `${what}, ${dateText(run.finished)}`));
        button.addEventListener('click', () => selectRecent(run));
        return el('li', {}, button);
    }));
}

function renderAudioSlot() {
    const a = state.audio;
    const slot = $('audio-slot');
    const uploading = a.status === 'checking' && a.phase === 'uploading';
    slot.dataset.state = a.status;
    slot.classList.toggle('is-busy', uploading);
    $('audio-name').textContent = a.name;
    $('audio-size').textContent = a.meta;
    $('audio-tag').textContent = a.kind ? KIND_NAMES[a.kind] : '';
    $('audio-tag').dataset.kind = a.kind || '';
    $('audio-progress').style.width = uploading ? `${(100 * a.loaded / a.file.size).toFixed(1)}%` : '0';

    let body = [];
    if (a.status === 'checking') {
        body = [el('p', { className: 'checking' }, uploading
            ? `Uploading and reading the run: ${sizeText(a.loaded)} of ${sizeText(a.file.size)}`
            : a.from === 'server' ? 'Reading it on the server…' : 'Reading the ZIP…')];
    } else if (a.status === 'error') {
        body = errorBody(a.from === 'server' ? "This output can't be used" : "This ZIP can't be used", a.error);
    } else if (a.status === 'ok' && a.kind === 'ad') {
        body = [el('ul', { className: 'track-list' }, ...a.tracks.map(t => el('li', {},
                    el('b', { title: t.name }, t.name), el('span', {}, sizeText(t.size))))),
                el('p', { className: 'sub' }, `${plural(a.tracks.length, 'track')}, each in its own lane.`)];
    } else if (a.status === 'ok') {
        const s = runSummary();
        const episodes = a.details.episodes;
        if (episodes.length > 1) {
            const select = el('select', { id: 'audio-episode' }, ...episodes.map(e =>
                el('option', { value: e.episode, selected: e.episode === a.episode }, `Episode ${e.episode} (${plural(e.lines, 'line')})`)));
            select.addEventListener('change', () => { a.episode = select.value; render(); });
            body.push(el('label', { className: 'field' }, el('span', {}, `Episode (${episodes.length} in this run)`), select));
        } else {
            body.push(el('p', { className: 'headline' }, `Episode ${s.episode}`));
        }
        body.push(el('p', { className: 'sub' }, `${plural(s.lines, 'line')}, ${plural(s.characters.length, 'character')}, ${a.details.fps} fps`),
                  el('p', { className: 'sub tc' }, `${s.first_start_tcr} to ${s.last_end_tcr}`));
    }
    $('audio-body').replaceChildren(...body);
}

['ad', 'dub'].forEach(kind => {
    const input = $(`zip-${kind}-input`);
    input.addEventListener('change', () => { selectZip(kind, input.files[0]); input.value = ''; });
    const button = document.querySelector(`[data-zip-kind="${kind}"]`);
    ['dragenter', 'dragover'].forEach(type => button.addEventListener(type, event => {
        event.preventDefault();
        event.stopPropagation();
        button.classList.add('is-dragover');
    }));
    ['dragleave', 'drop'].forEach(type => button.addEventListener(type, event => {
        event.preventDefault();
        event.stopPropagation();
        button.classList.remove('is-dragover');
    }));
    button.addEventListener('drop', event => {
        if (event.dataTransfer.files.length) selectZip(kind, event.dataTransfer.files[0]);
    });
});
$('recent-toggle').addEventListener('click', toggleRecent);

/* ================================================================ the original vocal stem (optional) */

function stemProblem(file) {
    if (!AUDIO_EXT.includes(extOf(file.name))) return `Not an audio file. Use ${AUDIO_EXT.join(', ')}.`;
    if (file.size === 0) return 'This file is empty.';
    if (file.size > LIMITS.stem) return `${sizeText(file.size)}; the limit is ${LIMITS.stem / MB / 1024} GB.`;
    return '';
}

/** The stem chosen on the upload page: { file } or { drive: { id, name, size } }. */
function setStemChoice(choice) {
    const problem = choice.file ? stemProblem(choice.file) : '';
    Object.assign(state.stem, { file: choice.file || null, drive: choice.drive || null,
                                status: problem ? 'error' : 'ok', error: problem });
    render();
}

function stemChoice() {
    const s = state.stem;
    return s.status === 'ok' ? (s.file ? { file: s.file } : { drive: s.drive }) : null;
}

function renderStemCard() {
    const s = state.stem;
    $('stem-card').dataset.state = s.status;
    if (s.status === 'empty') return;
    $('stem-name').textContent = s.file ? s.file.name : s.drive.name;
    $('stem-meta').textContent = s.status === 'error' ? s.error
        : s.file ? sizeText(s.file.size) : `From Google Drive${s.drive.size ? `, ${sizeText(s.drive.size)}` : ''}`;
}

$('stem-choose').addEventListener('click', () => openStemPicker(setStemChoice));
$('stem-clear').addEventListener('click', () => {
    Object.assign(state.stem, { file: null, drive: null, status: 'empty', error: '' });
    render();
});

/* The picker (upload page and review): upload a file, or pick one from the shared Drive folder. */
const DRIVE_READY = document.body.dataset.drive === 'yes';
let stemPick = null;

async function openStemPicker(onPick) {
    stemPick = onPick;
    $('stem-drive').hidden = !DRIVE_READY;
    $('stem-dialog').showModal();
    if (!DRIVE_READY) return;
    const list = $('stem-drive-list');
    list.replaceChildren(el('li', { className: 'run-empty' }, 'Looking in Google Drive…'));
    try {
        const body = await (await fetch('stems', { cache: 'no-store' })).json();
        if (body.error || !body.files.length) {
            list.replaceChildren(el('li', { className: 'run-empty' }, body.error || 'No audio files in the Drive folder yet.'));
            return;
        }
        list.replaceChildren(...body.files.map(file => {
            const when = file.modified ? new Date(file.modified).toLocaleString([], { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) : '';
            const button = el('button', { type: 'button', className: 'run-item' },
                el('b', { title: file.name }, file.name), el('span', {}, [file.size ? sizeText(file.size) : '', when].filter(Boolean).join(', ')));
            button.addEventListener('click', () => pickStem({ drive: { id: file.id, name: file.name, size: file.size } }));
            return el('li', {}, button);
        }));
    } catch (_) {
        list.replaceChildren(el('li', { className: 'run-empty' }, "Couldn't read Google Drive. Upload the file instead."));
    }
}

function pickStem(choice) {
    $('stem-dialog').close();
    const done = stemPick;
    stemPick = null;
    if (done) done(choice);
}

$('stem-input').addEventListener('change', () => {
    const file = $('stem-input').files[0];
    $('stem-input').value = '';
    if (file) pickStem({ file });
});
$('stem-close').addEventListener('click', () => { stemPick = null; $('stem-dialog').close(); });
['dragenter', 'dragover'].forEach(type => $('stem-drop').addEventListener(type, event => {
    event.preventDefault();
    $('stem-drop').classList.add('is-dragover');
}));
['dragleave', 'drop'].forEach(type => $('stem-drop').addEventListener(type, () => $('stem-drop').classList.remove('is-dragover')));
$('stem-drop').addEventListener('drop', event => {
    event.preventDefault();
    if (event.dataTransfer.files.length) pickStem({ file: event.dataTransfer.files[0] });
});

/* ================================================================ video */

function selectVideo(file) {
    if (!file) return;
    $('form-error').hidden = true;
    const v = state.video;
    if (v.url) URL.revokeObjectURL(v.url);
    Object.assign(v, { file, status: 'checking', durationMs: null, error: '', url: null });
    if (!VIDEO_EXT.includes(extOf(file.name))) {
        Object.assign(v, { status: 'error', error: 'Use an .mp4, .m4v, .webm or .mov file. MP4 (H.264) works in every browser.' });
    } else if (file.size > LIMITS.video) {
        Object.assign(v, { status: 'error', error: `The video is ${sizeText(file.size)}; the limit is 500 MB.` });
    } else if (file.size === 0) {
        Object.assign(v, { status: 'error', error: 'This file is empty.' });
    } else {
        // Read the length locally, before any upload, so the fit check is instant.
        const url = URL.createObjectURL(file);
        v.url = url;
        const probe = document.createElement('video');
        probe.preload = 'metadata';
        probe.muted = true;
        probe.addEventListener('loadedmetadata', () => {
            if (v.url !== url) return;
            Object.assign(v, { status: 'ok', durationMs: probe.duration * 1000 });
            render();
        }, { once: true });
        probe.addEventListener('error', () => {
            if (v.url !== url) return;
            Object.assign(v, { status: 'error',
                error: "This browser can't play this video, so it can't be reviewed. Convert it to MP4 (H.264 video, AAC audio) and add it again." });
            render();
        }, { once: true });
        probe.src = url;
    }
    render();
}

/* ================================================================ slots: clear, drop */

function clearSlot(kind) {
    if (kind === 'audio') return clearAudio();
    if (kind === 'script') {
        state.script.check++;
        Object.assign(state.script, { file: null, status: 'empty', summary: null, error: '' });
    } else {
        if (state.video.url) URL.revokeObjectURL(state.video.url);
        Object.assign(state.video, { file: null, status: 'empty', durationMs: null, error: '', url: null });
    }
    render();
}

const select = { script: files => selectScript(files[0]), video: files => selectVideo(files[0]) };
['script', 'video'].forEach(kind => {
    const slot = $(`${kind}-slot`);
    const input = $(`${kind}-input`);
    input.addEventListener('change', () => { select[kind](input.files); input.value = ''; });
    ['dragenter', 'dragover'].forEach(type => slot.addEventListener(type, event => {
        event.preventDefault();
        if (kind === 'script' && scriptIncluded()) return;
        slot.classList.add('is-dragover');
    }));
    slot.addEventListener('dragleave', event => {
        if (!slot.contains(event.relatedTarget)) slot.classList.remove('is-dragover');
    });
    slot.addEventListener('drop', event => {
        event.preventDefault();
        slot.classList.remove('is-dragover');
        if (event.dataTransfer.files.length) select[kind](event.dataTransfer.files);   // a drop replaces
    });
});
document.querySelectorAll('[data-clear]').forEach(btn =>
    btn.addEventListener('click', () => clearSlot(btn.dataset.clear)));
window.addEventListener('dragover', event => event.preventDefault());
window.addEventListener('drop', event => event.preventDefault());

/* ================================================================ timeline strip */

function drawStrip(strip, summary, videoMs) {
    const scriptEnd = summary.last_end_ms;
    const hasVideo = Number.isFinite(videoMs) && videoMs > 0;
    const total = Math.max(scriptEnd, hasVideo ? videoMs : 0) * 1.02;
    const pct = ms => `${(ms / total * 100).toFixed(3)}%`;
    const parts = [];
    if (hasVideo && scriptEnd > videoMs) parts.push(el('div', { className: 'overflow', style: `left:${pct(videoMs)}` }));
    parts.push(el('div', { className: 'span', style: `left:${pct(summary.first_start_ms)};width:${pct(scriptEnd - summary.first_start_ms)}` }));
    for (const [start, end, who] of summary.cues) {
        parts.push(el('div', { className: 'cue', style: `left:${pct(start)};width:${pct(end - start)};background:${colourFor(who)}` }));
    }
    if (hasVideo) parts.push(el('div', { className: 'end', style: `left:${pct(videoMs)}`, title: `Video ends at ${clockText(videoMs)}` }));
    strip.replaceChildren(...parts);
    strip.setAttribute('role', 'img');
    strip.setAttribute('aria-label', `Dialogue from ${summary.first_start_tcr} to ${summary.last_end_tcr}`
        + (hasVideo ? `; video length ${clockText(videoMs)}` : ''));
}

function writeFitNote(note, summary, videoMs) {
    note.replaceChildren();
    if (!Number.isFinite(videoMs)) {
        note.className = 'fit-note';
        note.append('Dialogue runs from ', el('b', {}, summary.first_start_tcr), ' to ', el('b', {}, summary.last_end_tcr), '. Add the video to check it fits.');
        return 'none';
    }
    if (summary.last_end_ms > videoMs + ALIGN_TOLERANCE_MS) {
        note.className = 'fit-note warn';
        note.append('The last line ends at ', el('b', {}, summary.last_end_tcr), ', after the video ends at ',
            el('b', {}, clockText(videoMs)), summary.kind === 'ad' ? '. Check this is the right video.'
                : `. Check this is the video for episode ${summary.episode}.`);
        return 'warn';
    }
    note.className = 'fit-note ok';
    note.append('Script fits the video. The last line ends at ', el('b', {}, summary.last_end_tcr),
        ' and the video runs ', el('b', {}, clockText(videoMs)), '.');
    return 'ok';
}

/* ================================================================ render the upload form */

function errorBody(title, message) {
    const items = (message || '').split('\n').filter(Boolean);
    if (items.length <= 1) return [el('p', { className: 'error-title' }, title), el('p', { className: 'sub' }, items[0] || '')];
    return [el('p', { className: 'error-title' }, `${plural(items.length, 'problem')} to fix`),
            el('ul', { className: 'error-list' }, ...items.map(item => el('li', {}, item)))];
}

function renderSlot(kind, slotState, body) {
    const slot = $(`${kind}-slot`);
    const s = state[kind];
    slot.dataset.state = slotState;
    if (s.file) {
        $(`${kind}-name`).textContent = s.file.name;
        $(`${kind}-size`).textContent = sizeText(s.file.size);
    }
    $(`${kind}-body`).replaceChildren(...body);
}

function renderScriptSlot() {
    const { script, audio } = state;
    if (scriptIncluded()) {
        // The slot stays where it is, filled in for the reviewer: nothing to add.
        $('script-slot').dataset.state = 'included';
        $('script-name').textContent = 'Script';
        $('script-size').textContent = audio.from === 'server' ? 'Comes with the Dubbing Tool run' : 'Inside the Dubbing zip';
        $('script-body').replaceChildren(el('p', { className: 'sub' },
            "The Dubbing Tool's script, frame rate and timings come with the run. Nothing to add here."));
        return;
    }
    let body = [];
    if (script.status === 'checking') body = [el('p', { className: 'checking' }, 'Checking the script…')];
    else if (script.status === 'error') body = errorBody("This script can't be used", script.error);
    else if (script.status === 'ok') {
        const s = script.summary;
        const fps = el('select', { id: 'script-fps' }, ...FRAME_RATES.map(rate =>
            el('option', { value: rate, selected: rate === state.fps }, `${rate} fps`)));
        fps.addEventListener('change', () => { state.fps = Number(fps.value); recheckScript(); });
        body = [el('p', { className: 'headline' }, s.kind === 'ad' ? 'AD script' : `Episode ${s.episode}`),
                el('p', { className: 'sub' }, `${plural(s.lines, 'line')}, `, el('span', { className: 'tc' }, `${s.first_start_tcr} to ${s.last_end_tcr}`)),
                el('label', { className: 'fps-field' }, el('span', {}, 'Timecodes at'), fps)];
    }
    renderSlot('script', script.status, body);
}

function render() {
    const { script, video, audio } = state;
    renderStemCard();
    renderAudioSlot();
    renderRecent();
    renderScriptSlot();
    const included = scriptIncluded();

    // The strip shows the lines against the video: the run's episode, or an AD zip's script.
    const summary = audio.kind === 'dub' ? runSummary() : (script.status === 'ok' ? script.summary : null);
    let body = [];
    if (video.status === 'checking') body = [el('p', { className: 'checking' }, 'Reading the video…')];
    else if (video.status === 'ok') body = [el('p', { className: 'headline tc' }, clockText(video.durationMs)), el('p', { className: 'sub' }, 'Video length')];
    else if (video.status === 'error') body = errorBody("This video can't be used", video.error);
    let videoState = video.status;
    $('upload-fit').hidden = !summary;
    if (summary) {
        const videoMs = video.status === 'ok' ? video.durationMs : NaN;
        drawStrip($('upload-strip'), summary, videoMs);
        if (writeFitNote($('upload-fit-note'), summary, videoMs) === 'warn') videoState = 'warn';
    }
    renderSlot('video', videoState, body);

    const scriptReady = included || script.status === 'empty' || script.status === 'ok';
    const stemReady = state.stem.status !== 'error';
    $('load-btn').disabled = !(audio.status === 'ok' && video.status === 'ok' && scriptReady && stemReady);
    let label;
    if (audio.status === 'checking') label = audio.phase === 'uploading' ? 'Uploading the Dubbing zip…' : 'Reading the audio…';
    else if (audio.status === 'error') label = 'Choose audio that can be used';
    else if (!included && script.status === 'checking') label = 'Checking the script…';
    else if (!included && script.status === 'error') label = 'Fix or remove the script to continue';
    else if (video.status === 'error') label = 'Add a playable video to continue';
    else if (!stemReady) label = 'Remove the vocal stem, or choose another, to continue';
    else if (audio.status === 'empty' && video.status === 'empty') label = 'Add the audio and the video to continue';
    else if (audio.status === 'empty') label = 'Add the audio to continue';
    else if (video.status === 'empty') label = 'Add the video to continue';
    else if (video.status === 'checking') label = 'Reading the video…';
    else if (audio.kind === 'dub') label = `Review episode ${summary.episode} (${plural(summary.lines, 'line')})`;
    else label = `Review ${plural(audio.tracks.length, 'AD track')}${script.status === 'ok' ? ` with ${plural(script.summary.lines, 'script line')}` : ''}`;
    $('load-label').textContent = label;
}

/* ================================================================ dub: generate + upload in parallel */

function showView(name) {
    $('upload-view').hidden = name !== 'upload';
    $('dub-view').hidden = name !== 'dub';
    $('review-view').hidden = name !== 'review';
    setStep(name);
    window.scrollTo({ top: 0 });
}

$('upload-form').addEventListener('submit', async event => {
    event.preventDefault();
    if ($('load-btn').disabled) return;
    $('form-error').hidden = true;
    $('load-btn').disabled = true;
    $('load-label').textContent = 'Starting…';
    const form = settingsForm(new FormData());
    const a = state.audio;
    let adZip = null;
    if (a.kind === 'dub') {                 // a Dubbing Tool run: uploaded already, or on the server
        form.append('source', 'v2');
        form.append('run', a.runId);
        form.append('episode', a.episode);
    } else {                                // AD tracks: the ZIP uploads next, or is on the server
        form.append('source', 'audio');
        if (a.from === 'server') {
            form.append('ad_run', a.runId);
        } else {
            adZip = a.file;
            form.append('zip_name', adZip.name);
            form.append('zip_size', String(adZip.size));
        }
        if (state.script.status === 'ok') form.append('script', state.script.file);
    }
    let record;
    try {
        const response = await fetch('sessions', { method: 'POST', body: form });
        record = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(record.error || `The server answered HTTP ${response.status}.`);
    } catch (error) {
        $('form-error').textContent = error.message.startsWith('Failed to fetch')
            ? 'The server is not responding. Check the app is running, then try again.' : error.message;
        $('form-error').hidden = false;
        render();
        return;
    }
    startDubView(record, state.video.file, adZip, stemChoice());
});

function startDubView(record, videoFile, adZip = null, stem = null) {
    stopPolling();
    state.dub = { id: record.session_id, record, upload: { status: 'idle', loaded: 0, total: 0, error: '' }, poll: 0, xhr: null,
                  audio: { status: 'idle', file: adZip, loaded: 0, error: '' }, audioXhr: null };
    try { sessionStorage.setItem('qc-session', record.session_id); } catch (_) { /* optional */ }
    const fromRun = record.source === 'v2';
    const uploaded = record.source === 'audio';
    $('dub-title').textContent = uploaded ? `Preparing ${record.title}`
        : `${fromRun ? 'Preparing' : 'Dubbing'} episode ${record.summary.episode}`;
    $('dub-heading').textContent = uploaded ? 'Uploading and unpacking the AD zip'
        : fromRun ? 'Building tracks from AD Tool V2 audio' : 'Dubbing with ElevenLabs';
    $('dub-retry').textContent = fromRun || uploaded ? 'Try again' : 'Retry from this line';
    showView('dub');
    if (record.video) state.dub.upload.status = 'done';
    else if (videoFile) uploadVideo(videoFile);
    else state.dub.upload = { status: 'error', loaded: 0, total: 0,
        error: 'The page was reloaded before the video finished uploading. Choose the video again.' };
    state.dub.stem = { status: stem ? 'running' : 'none', loaded: 0, total: stem && stem.file ? stem.file.size : 0, error: '', choice: stem };
    $('job-stem').hidden = !stem;
    if (stem) sendStem();
    if (uploaded && record.status === 'uploading') {
        if (adZip) uploadAudio();
        else Object.assign(state.dub.audio, { status: 'error', error:
            'The page was reloaded before the ZIP finished uploading. Cancel and upload it again.' });
    }
    renderDub();
    poll();
}

/** Send the AD zip; the server unpacks and converts it as soon as it has arrived. */
async function uploadAudio() {
    const dub = state.dub;
    const a = dub.audio;
    Object.assign(a, { status: 'running', error: '', loaded: 0 });
    const form = new FormData();
    form.append('zip', a.file);
    const job = send(`session/${dub.id}/audio`, form, loaded => {
        a.loaded = loaded;
        renderDub();
    });
    dub.audioXhr = job.xhr;
    try {
        dub.record = await job.promise;
    } catch (error) {
        if (state.dub !== dub || error.aborted) return;
        Object.assign(a, { status: 'error', error: error.message });
        renderDub();
        return;
    }
    if (state.dub !== dub) return;
    Object.assign(a, { status: 'done', loaded: a.file.size });
    dub.audioXhr = null;
    stopPolling();
    poll();
}

function uploadVideo(file) {
    const dub = state.dub;
    dub.upload = { status: 'running', loaded: 0, total: file.size, error: '' };
    const form = new FormData();
    form.append('video', file);
    const job = send(`session/${dub.id}/video`, form, (loaded, total) => {
        Object.assign(dub.upload, { loaded, total });
        renderDub();
    });
    dub.xhr = job.xhr;
    job.promise.then(record => {
        if (state.dub !== dub) return;
        dub.record = record;
        dub.upload.status = 'done';
        renderDub();
        maybeOpenReview();
    }, error => {
        if (state.dub !== dub || error.aborted) return;
        Object.assign(dub.upload, { status: 'error', error: error.message });
        renderDub();
    });
}

/** The vocal stem goes up alongside the video: a file uploads, a Drive file is fetched by the server. */
async function sendStem() {
    const dub = state.dub;
    const stem = dub.stem;
    try {
        if (stem.choice.file) {
            const form = new FormData();
            form.append('stem', stem.choice.file);
            const job = send(`session/${dub.id}/stem`, form, (loaded, total) => {
                Object.assign(stem, { loaded, total });
                renderDub();
            });
            dub.stemXhr = job.xhr;
            await job.promise;
        } else {
            await postJson(`session/${dub.id}/stem`, { drive_id: stem.choice.drive.id });
        }
        if (state.dub !== dub) return;
        stem.status = 'done';
    } catch (error) {
        if (state.dub !== dub || error.aborted) return;
        // Optional: the review still opens, and the stem can be added again from there.
        Object.assign(stem, { status: 'error', error: error.message });
    }
    renderDub();
    maybeOpenReview();
}

function stopPolling() {
    if (state.dub) clearTimeout(state.dub.poll);
}

async function poll() {
    const dub = state.dub;
    if (!dub) return;
    try {
        const response = await fetch(`session/${dub.id}`, { cache: 'no-store' });
        if (response.status === 404) { backToUpload('This session no longer exists on the server. Start again.'); return; }
        if (response.ok && state.dub === dub) dub.record = await response.json();
    } catch (_) { /* transient: keep polling */ }
    if (state.dub !== dub) return;
    renderDub();
    if (maybeOpenReview()) return;
    if (dub.record.status === 'dubbing') dub.poll = setTimeout(poll, POLL_MS);
    // While the AD zip uploads, uploadAudio() polls again once it is in.
}

function maybeOpenReview() {
    const dub = state.dub;
    if (!dub || dub.record.status !== 'dubbed' || dub.upload.status !== 'done' || dub.stem?.status === 'running') return false;
    if (dub.stem?.status === 'error') toast(`The vocal stem wasn't added: ${dub.stem.error} Add it from the waveform tools.`);
    stopPolling();
    state.dub = null;
    // Re-read so the record includes both the audio and the video.
    fetch(`session/${dub.id}`, { cache: 'no-store' }).then(r => r.json()).then(openReview);
    return true;
}

function setJob(id, jobState, fraction, count, note) {
    $(`job-${id}`).dataset.state = jobState;
    $(`${id}-bar`).style.width = `${Math.round(Math.min(1, fraction) * 100)}%`;
    $(`${id}-count`).textContent = count;
    $(`${id}-note`).textContent = note;
}

function renderAudioJob() {
    const dub = state.dub;
    const r = dub.record;
    const a = dub.audio;
    const p = r.progress || { phase: 'extracting', done: 0, total: 0, current: '' };
    if (r.status === 'uploading') {
        const total = r.zip.size;
        const fraction = total ? a.loaded / total : 0;
        if (a.status === 'error') setJob('dub', 'error', fraction, '', a.error);
        else setJob('dub', 'running', fraction, `${Math.round(fraction * 100)}%`,
            `Uploading ${r.zip.name}: ${sizeText(a.loaded)} of ${sizeText(total)}`);
    } else if (r.status === 'error') {
        setJob('dub', 'error', 1, '', r.error || 'Reading the ZIP stopped.');
    } else if (r.status === 'dubbed') {
        const lines = r.audio.lines.length;
        setJob('dub', 'ok', 1, '', `Done. ${plural(r.audio.tracks.length, 'track')} ready${lines ? `, ${plural(lines, 'script line')} placed` : ''}.`);
    } else if (p.phase === 'measuring') {
        setJob('dub', 'running', 1, `${p.total} of ${p.total}`, 'Reading the waveforms and finding each line…');
    } else if (p.phase === 'converting') {
        setJob('dub', 'running', p.done / Math.max(1, p.total), `${p.done} of ${p.total}`, p.current || 'Converting…');
    } else {
        setJob('dub', 'running', 0, '', 'Opening the ZIP…');
    }
    $('dub-actions').hidden = !(r.status === 'error' || (r.status === 'uploading' && a.status === 'error' && a.file));
}

function renderDub() {
    const dub = state.dub;
    if (!dub) return;
    const r = dub.record;
    const p = r.progress || { phase: 'dubbing', done: 0, total: r.summary.lines, current: '' };
    if (r.source === 'audio') {
        renderAudioJob();
    } else if (r.status === 'error') {
        setJob('dub', 'error', p.done / p.total, `${p.done} of ${p.total}`, r.error || 'Dubbing stopped.');
    } else if (r.status === 'dubbed') {
        setJob('dub', 'ok', 1, `${p.total} of ${p.total}`, `Done. ${plural(r.audio.tracks.length, 'character track')} built.`);
    } else if (p.phase === 'building') {
        setJob('dub', 'running', 1, `${p.total} of ${p.total}`, 'Placing lines and building one track per character…');
    } else {
        setJob('dub', 'running', p.done / p.total, `${p.done} of ${p.total}`,
            p.current ? `Line ${Math.min(p.done + 1, p.total)}: ${p.current}` : 'Starting…');
    }
    if (r.source !== 'audio') $('dub-actions').hidden = r.status !== 'error';

    const st = dub.stem;
    if (st && st.status !== 'none') {
        const drive = !st.choice.file;
        if (st.status === 'error') setJob('stem', 'error', 1, '', st.error);
        else if (st.status === 'done') setJob('stem', 'ok', 1, '', drive
            ? 'Fetching from Google Drive on the server. It appears as a lane in the review when ready.'
            : 'Uploaded. It appears as a lane in the review once converted.');
        else if (drive) setJob('stem', 'running', 0.1, '', `Asking for ${st.choice.drive.name} from Google Drive…`);
        else {
            const fraction = st.total ? st.loaded / st.total : 0;
            setJob('stem', 'running', fraction, `${Math.round(fraction * 100)}%`, `${sizeText(st.loaded)} of ${sizeText(st.total)}`);
        }
    }

    const u = dub.upload;
    if (u.status === 'done') setJob('video', 'ok', 1, '', 'Uploaded.');
    else if (u.status === 'error') setJob('video', 'error', 0, '', u.error);
    else {
        const pct = u.total ? u.loaded / u.total : 0;
        setJob('video', 'running', pct, u.total ? `${Math.round(pct * 100)}%` : '',
            u.total ? `${sizeText(u.loaded)} of ${sizeText(u.total)}` : 'Starting…');
    }
    $('video-actions').hidden = u.status !== 'error';
}

$('dub-retry').addEventListener('click', async () => {
    const dub = state.dub;
    if (!dub) return;
    if (dub.record.source === 'audio' && dub.record.status === 'uploading') {
        if (dub.audio.file) uploadAudio();    // sends the ZIP again
        renderDub();
        return;
    }
    $('dub-retry').disabled = true;
    try {
        const response = await fetch(`session/${dub.id}/retry`, { method: 'POST' });
        const body = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(body.error || `HTTP ${response.status}`);
        dub.record = body;
        renderDub();
        stopPolling();
        poll();
    } catch (error) {
        toast(`Retry failed: ${error.message}`);
    } finally {
        $('dub-retry').disabled = false;
    }
});
$('video-retry').addEventListener('click', () => {
    // Re-use the file chosen on the upload screen if we still have it; otherwise ask again.
    if (state.video.file && state.dub && state.dub.upload.error.indexOf('reloaded') < 0) uploadVideo(state.video.file);
    else $('video-again').click();
    renderDub();
});
$('video-again').addEventListener('change', () => {
    const file = $('video-again').files[0];
    $('video-again').value = '';
    if (file && state.dub) { uploadVideo(file); renderDub(); }
});

function backToUpload(message) {
    stopPolling();
    if (state.dub && state.dub.xhr) state.dub.xhr.abort();
    if (state.dub && state.dub.audioXhr) state.dub.audioXhr.abort();
    if (state.dub && state.dub.stemXhr) state.dub.stemXhr.abort();
    state.dub = null;
    try { sessionStorage.removeItem('qc-session'); } catch (_) { /* optional */ }
    showView('upload');
    render();
    if (message) { $('form-error').textContent = message; $('form-error').hidden = false; }
}

$('dub-cancel').addEventListener('click', () => {
    const id = state.dub && state.dub.id;
    discardSession(id); // stops the dub on the server before its next ElevenLabs request
    backToUpload();
});

/* ================================================================ review */

function setStep(active) {
    const order = ['upload', 'dub', 'review', 'export'];
    const index = order.indexOf(active);
    order.forEach((name, i) => {
        const step = $(`step-${name}`);
        step.classList.toggle('is-active', i === index);
        step.classList.toggle('is-done', i < index);
        if (i === index) step.setAttribute('aria-current', 'step'); else step.removeAttribute('aria-current');
    });
}

function renderNotes(session) {
    const audio = session.audio;
    if (session.source === 'audio') {
        const names = session.files.map(f => f.label).join(', ');
        const notes = [el('li', { className: 'note-ok' }, `${plural(audio.tracks.length, 'track')} from the AD zip: ${names}.`)];
        notes.push(audio.lines.length
            ? el('li', { className: 'note-ok' }, `${plural(audio.lines.length, 'script line')}, each shown on the track its audio is on.`)
            : el('li', {}, 'No script was added, so there are no lines or subtitles. Add the script next time to see them.'));
        notes.push(el('li', {}, 'AD tracks are for checking only: lines can\'t be edited, re-timed or exported here. Fix them in the AD tool.'));
        for (const warning of audio.warnings) notes.push(el('li', { className: 'note-warn' }, warning));
        $('import-notes').replaceChildren(...notes);
        return;
    }
    const from = session.source === 'v2' ? ` from AD Tool V2 (${session.run.name})` : ' with ElevenLabs';
    const notes = [el('li', { className: 'note-ok' }, `${plural(audio.lines.length, 'line')} dubbed${from}, on ${plural(audio.tracks.length, 'character track')}.`)];
    const fitted = audio.lines.filter(l => l.fit_speed !== 1).length;
    if (fitted) notes.push(el('li', { className: 'note-ok' }, `${plural(fitted, 'line')} fitted to ${fitted === 1 ? 'its slot' : 'their slots'} by FFmpeg (${SPEED_MIN.toFixed(2)}x to ${SPEED_MAX.toFixed(2)}x).`));
    for (const warning of audio.warnings) notes.push(el('li', { className: 'note-warn' }, warning));
    $('import-notes').replaceChildren(...notes);
}

function renderFacts(session) {
    const s = session.summary;
    const audio = session.audio;
    const edited = audio.lines.filter(l => l.edited).length;
    // As the edit plays them: a line cut, moved or re-timed may now fit, or no longer.
    const derived = state.derived.lines.length === audio.lines.length ? state.derived.lines : audio.lines;
    const overrun = derived.filter(l => l.overrun_ms && !l.deleted).length;
    const deleted = derived.filter(l => l.deleted).length;
    const fact = (value, label, cls = '') => el('li', { className: cls }, el('b', {}, String(value)), ` ${label}`);
    if (session.source === 'audio') {
        const silent = audio.lines.filter(l => l.silent).length;
        $('episode-facts').replaceChildren(
            fact(audio.tracks.length, audio.tracks.length === 1 ? 'track' : 'tracks'),
            fact(clockText(audio.duration_ms), 'long'),
            ...(audio.lines.length ? [fact(audio.lines.length, audio.lines.length === 1 ? 'line' : 'lines'), fact(s.fps, 'fps')] : []),
            ...(overrun ? [fact(overrun, 'past TCR OUT', 'fact-warn')] : []),
            ...(deleted ? [fact(deleted, deleted === 1 ? 'line deleted' : 'lines deleted', 'fact-edit')] : []),
            ...(silent ? [fact(silent, silent === 1 ? 'line with no audio' : 'lines with no audio', 'fact-warn')] : []),
            ...overlapFacts(fact));
        return;
    }
    $('episode-facts').replaceChildren(
        fact(s.lines, s.lines === 1 ? 'line' : 'lines'),
        fact(s.characters.length, s.characters.length === 1 ? 'character' : 'characters'),
        fact(s.fps, 'fps'),
        ...(overrun ? [fact(overrun, 'past TCR OUT', 'fact-warn')] : []),
        ...(deleted ? [fact(deleted, deleted === 1 ? 'line deleted' : 'lines deleted', 'fact-edit')] : []),
        ...(edited ? [fact(edited, edited === 1 ? 'line edited' : 'lines edited', 'fact-edit')] : []),
        ...overlapFacts(fact));
}

/** The overlap count for the header: lines when there is a script, else stretches of audio. */
function overlapFacts(fact) {
    if (!state.stemPeaks) return [];
    const { regions, byRow } = state.overlaps;
    if (byRow.size) return [fact(byRow.size, byRow.size === 1 ? 'line overlaps dialogue' : 'lines overlap dialogue', 'fact-bad')];
    if (regions.length) return [fact(regions.length, regions.length === 1 ? 'overlap with dialogue' : 'overlaps with dialogue', 'fact-bad')];
    return [fact('No', 'overlaps with dialogue', 'fact-ok')];
}

async function openReview(session) {
    if (!session.edit) {
        // Made before the edit existed (or answered by an upload): the full record carries it.
        const response = await fetch(`session/${session.session_id}`, { cache: 'no-store' });
        if (response.ok) session = await response.json();
    }
    state.session = session;
    state.edit = session.edit;
    state.renders = session.renders || {};
    state.derived = deriveLines();
    const s = session.summary;
    const audio = session.audio;
    try { sessionStorage.setItem('qc-session', session.session_id); } catch (_) { /* optional */ }

    const uploaded = session.source === 'audio';
    $('episode-title').textContent = uploaded ? session.title : `Episode ${s.episode}`;
    renderFacts(session);
    renderNotes(session);
    const files = [...(session.script ? [`${session.script.name} (${session.script.size})`] : []),
                   ...(uploaded ? [`${session.zip.name} (${session.zip.size_text})`] : []),
                   `${session.video.name} (${session.video.size})`];
    $('file-meta').replaceChildren(...files.flatMap((text, i) => i ? [el('br'), text] : [text]));
    // AD tracks are edited (cut, moved, re-timed, normalized) and downloaded, not exported.
    $('export-btn').hidden = uploaded;
    $('download-audio').href = `session/${session.session_id}/audio.wav`;
    state.history = { undo: [], redo: [] };
    updateUndoButtons();
    setTool('none');
    $('lane-height').value = String(state.view.laneHeight);
    setFollowButton(state.view.follow);
    showGain();
    state.stemPeaks = null;
    state.overlaps = { regions: [], byRow: new Map(), key: '' };
    $('stem-level').value = String(state.view.stemDb);
    $('stem-level-value').textContent = `${state.view.stemDb} dB`.replace('-', '−');
    setStemButton(session.stem);

    showView('review');
    applyStageSize();

    // Player and lanes
    const video = $('player');
    video.src = session.video_url;
    video.load();
    const player = new MultitrackPlayer(video, { sampleRate: audio.sample_rate, fps: s.fps });
    state.player = player;
    player.setVideoSound(false, Number($('video-volume').value));
    $('video-sound').setAttribute('aria-pressed', 'false');
    player.setMasterVolume(Number($('master-volume').value));
    setTransportEnabled(false);
    $('loading-overlay').hidden = false;
    $('loading-text').textContent = 'Loading audio…';
    $('loading-bar').style.width = '0';

    try {
        const peaks = await (await fetch(session.peaks_url, { cache: 'no-store' })).json();
        if (state.player !== player) return;
        // Lane i is track i; the vocal stem's lane comes last, as does its track in the player.
        const playerIndex = i => (i < audio.tracks.length ? i : player.tracks.findIndex(t => t.stem));
        const withTrack = (i, fn) => { const k = playerIndex(i); if (k >= 0 && player.tracks[k]) fn(k); };
        state.lanes = new LaneView($('lanes'), {
            tracks: audio.tracks, lines: state.derived.lines, peaks, colours: colourFor,
            duration: Math.max(audio.duration_ms / 1000, Edit.timelineEnd(state.edit) / state.edit.rate),
            edit: state.edit, renders: state.renders, limit: session.edit_limit,
            stem: session.stem ? { ...session.stem, playable: false } : null,
            span: state.view.span, laneHeight: state.view.laneHeight,
            handlers: {
                seek: t => player.seek(t),
                mute: i => withTrack(i, k => player.setMuted(k, !player.tracks[k].muted)),
                solo: i => withTrack(i, k => player.setSolo(k, !player.tracks[k].solo)),
                volume: (i, v) => withTrack(i, k => player.setVolume(k, v)),
                edit: (op, label) => applyOp(op, label),
                select: () => updateSpeedControl(),
                chooseTool: tool => setTool(tool),
                speed: () => { updateSpeedControl(); $('speed-input').focus(); $('speed-input').select(); },
                playRange: (a, b) => player.playRange(Math.max(0, a - 0.15), b + 0.15),
                removeStem: () => removeStem(),
                message: text => toast(text),
                view: ({ span }) => { saveView({ span }); syncZoom(); },
                laneHeight: height => { saveView({ laneHeight: height }); $('lane-height').value = String(height); },
            },
        });
        state.lanes.setAutoFollow(state.view.follow);
        syncZoom();
        state.panel = new ScriptPanel($('panel-script'), {
            lines: state.derived.lines, colours: colourFor, readOnly: uploaded,
            emptyText: 'No script was added, so there are no lines to show. The lanes below show the audio.',
            handlers: {
                seek: line => player.seek(Math.max(0, playedLine(line).audio_start_ms / 1000 - 0.2)),
                playLine: line => playLine(line),
                select: row => { if (state.lanes) state.lanes.setSelected(row); updateSpeedControl(); },
                regenerate: (row, text) => regenerateLine(row, text),
            },
        });
        await player.load(audio.tracks, fraction => {
            $('loading-bar').style.width = `${Math.round(fraction * 100)}%`;
            $('loading-text').textContent = fraction < 1 ? `Loading audio ${Math.round(fraction * 100)}%` : 'Decoding audio…';
        });
        if (state.player !== player) return;
        await loadRenders(Object.keys(state.renders));
        if (state.player !== player) return;
        player.setEdit(state.edit);
        $('loading-overlay').hidden = true;
        setTransportEnabled(true);
        state.lanes.setBuffers(player.tracks.map(t => t.buffer));
        updateSpeedControl();
        bindPlayer(player);
        updateMix();
        if (session.stem) handleStem(session.stem);
    } catch (error) {
        $('loading-text').textContent = `${error.message} Reload the page to try again.`;
    }
}

function setTransportEnabled(on) {
    ['frame-back', 'play-btn', 'frame-fwd', 'video-sound', 'video-volume', 'master-volume'].forEach(id => { $(id).disabled = !on; });
}

function updateMix() {
    const player = state.player;
    if (!player || !state.lanes) return;
    state.lanes.setMix(player.tracks.map((t, i) => ({ muted: t.muted, solo: t.solo, audible: player.audible(i) })));
}

function bindPlayer(player) {
    const fps = state.session.summary.fps;
    const video = player.video;
    const total = () => player.duration;
    const showTotal = () => {
        $('tc-total').textContent = `/ ${timecode(total(), fps)}`;
        state.lanes.setDuration(total());
    };
    // Listeners on the shared <video> die with this player (signal), so sessions don't stack them.
    video.addEventListener('loadedmetadata', showTotal, { signal: player.signal });
    if (video.readyState >= 1) showTotal();
    player.addEventListener('mix', updateMix);
    player.addEventListener('state', () => {
        const playing = player.playing;
        if (playing) state.lanes.setFollow(true);     // Play brings the view back to the playhead
        $('play-btn').classList.toggle('is-playing', playing);
        $('play-btn').setAttribute('aria-label', playing ? 'Pause' : 'Play');
        $('play-btn').title = playing ? 'Pause (Space)' : 'Play (Space)';
    });
    player.addEventListener('error', event => toast(event.detail.message));
    player.dispatchEvent(new CustomEvent('state'));
    let lastTc = '';
    player.addEventListener('tick', () => {
        const t = player.currentTime;
        const tc = timecode(t, fps);
        if (tc !== lastTc) { $('tc-now').textContent = tc; lastTc = tc; }
        state.lanes.setPlayhead(t, player.playing);
        renderSubs(state.panel.setTime(t * 1000, player.playing));
        const sync = $('sync-state');
        const off = Math.round(player.drift * 1000);
        sync.textContent = player.playing ? `Sync ${off >= 0 ? '+' : '−'}${Math.abs(off)} ms` : 'Sync';
        sync.classList.toggle('is-live', player.playing);
    });
}

/* ================================================================ Block 4: subtitles and tabs */

let subsKey = '';
function renderSubs(lines) {
    const on = $('subs-toggle').getAttribute('aria-pressed') === 'true';
    const key = on ? lines.map(l => `${l.row}:${l.text}`).join('|') : '';
    if (key === subsKey) return;
    subsKey = key;
    $('subs').replaceChildren(...(on ? lines : []).map(line =>
        el('p', { className: 'sub-line' },
            el('b', { style: `color:${colourFor(line.char_index)}` }, line.character), ' ', renderDialogue(line.text))));
}
function toggleSubs() {
    const on = $('subs-toggle').getAttribute('aria-pressed') !== 'true';
    $('subs-toggle').setAttribute('aria-pressed', String(on));
    subsKey = null;
    if (state.player && state.panel) renderSubs(state.panel.setTime(state.player.currentTime * 1000, false));
}
$('subs-toggle').addEventListener('click', toggleSubs);

function showTab(name) {
    ['script', 'info'].forEach(tab => {
        $(`tab-${tab}`).setAttribute('aria-selected', String(tab === name));
        $(`panel-${tab}`).hidden = tab !== name;
    });
}
$('tab-script').addEventListener('click', () => showTab('script'));
$('tab-info').addEventListener('click', () => showTab('info'));

/* ================================================================ Block 5: regenerate one line */

/** POST JSON to a line endpoint; returns the updated session or throws a readable error. */
async function postLine(url, payload) {
    try {
        const response = await fetch(url, {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
        });
        const body = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(body.error || `The server answered HTTP ${response.status}.`);
        return body;
    } catch (error) {
        throw new Error(error.message === 'Failed to fetch'
            ? 'The server is not responding. Check the app is running, then try again.' : error.message);
    }
}

async function regenerateLine(row, text) {
    const session = state.session;
    await flushEdit();              // the server merges the new take into the edit as saved
    const body = await postLine(`session/${session.session_id}/lines/${row}`, { text });
    if (state.session === session) await applyLineChange(body, row, 'regenerated');
}

/**
 * After a line was re-dubbed on the server: swap only the rebuilt tracks into the running player,
 * take the server's edit (it kept every other change, and the line's moved place), redraw lanes and
 * script, say what else moved, and play the line.
 */
async function applyLineChange(body, row, verb) {
    const player = state.player;
    const before = state.session.audio.lines.find(l => l.row === row);
    const stamp = Date.now(); // cache-buster: the track URLs do not change, their content does
    await player.replaceTracks(body.changed_tracks.map(index => ({
        index, url: `${body.audio.tracks.find(t => t.index === index).url}?v=${stamp}` })));
    const peaks = await (await fetch(`${body.peaks_url}?v=${stamp}`, { cache: 'no-store' })).json();
    const stem = state.session.stem;
    state.session = Object.assign(body, { stem });
    state.renders = body.renders || {};
    await loadRenders(Object.keys(state.renders));
    // The tracks changed under the edit: the undo history starts again from here.
    state.history = { undo: [], redo: [] };
    updateUndoButtons();
    state.lanes.update({ lines: state.derived.lines, peaks, duration: player.duration });
    adoptEdit(body.edit, state.renders, body.edit_limit);
    state.lanes.setBuffers(player.tracks.map(t => t.buffer));
    renderNotes(body);
    updateSpeedControl();
    $('tc-total').textContent = `/ ${timecode(player.duration, body.summary.fps)}`;
    if (body.homeless && body.homeless.length) {
        toast(`Row ${body.homeless.join(', ')} had no room left on its track, so its new audio was not placed. `
              + 'Make room and re-dub it again.');
    }

    const line = playedLine(body.audio.lines.find(l => l.row === row));
    let message = `Row ${row} ${verb}.`;
    if (body.moved.length) {
        const who = [...new Set(body.moved.map(m => m.character))].join(', ');
        const shift = Math.max(...body.moved.map(m => Math.abs(m.shift_ms))) / 1000;
        const dir = body.moved.every(m => m.shift_ms < 0) ? 'earlier' : body.moved.every(m => m.shift_ms > 0) ? 'later' : 'around';
        message += ` ${body.moved.length} later ${who} line${body.moved.length === 1 ? '' : 's'} moved ${dir} (up to ${shift.toFixed(1)} s).`;
    }
    if (line.overrun_ms) message += ` Still ${(line.overrun_ms / 1000).toFixed(1)} s past TCR OUT.`;
    else if (before && before.overrun_ms) message += ' It now fits before TCR OUT.';
    if (!(body.homeless && body.homeless.length)) toast(message);
    playLine(line);
}

/* ================================================================ the edit: cut, move, speed, normalize */

const HAS_FFMPEG = document.body.dataset.ffmpeg === 'yes';
const SPEED_MIN = Number($('speed-input').min);
const SPEED_MAX = Number($('speed-input').max);

/** A line as the edit plays it (its derived copy), for playing, seeking and zooming to it. */
function playedLine(line) {
    if (!line) return line;
    return state.derived.lines.find(l => l.row === line.row) || line;
}

function playLine(line) {
    const played = playedLine(line);
    const shift = played.shift_ms || 0;
    const from = played.deleted ? played.start_ms + shift : played.audio_start_ms;
    const to = played.deleted ? played.end_ms + shift : played.audio_end_ms;
    state.player.playRange(Math.max(0, from / 1000 - PREROLL), to / 1000 + POSTROLL);
}

/**
 * The lines as the edit plays them. A line the reviewer only moved keeps the numbers the server
 * measured (overrun, delay), moved with it; a line that was cut or re-timed is measured from its
 * pieces; a deleted line has no audio.
 */
function deriveLines() {
    const session = state.session;
    if (!session || !session.audio || !state.edit) return { lines: session?.audio?.lines || [], placements: {}, key: '' };
    const placements = Edit.linePlacements(state.edit, state.renders);
    const lines = session.audio.lines.map(line => {
        const p = placements[String(line.row)];
        if (!p || p.silent) return { ...line, shift_ms: 0, moved: false, deleted: false };
        if (p.deleted) {
            return { ...line, deleted: true, shift_ms: 0, moved: false, audio_start_ms: line.start_ms,
                     audio_end_ms: line.start_ms, overrun_ms: 0, delay_ms: 0 };
        }
        const shift = p.shift_ms;
        const slotStart = line.start_ms + shift, slotEnd = line.end_ms + shift;
        const edited = p.cut || p.speed !== 1;
        const start = edited ? Math.round(p.start_ms) : line.audio_start_ms + shift;
        const end = edited ? Math.round(p.end_ms) : line.audio_end_ms + shift;
        return {
            ...line, deleted: false, shift_ms: shift, moved: shift !== 0, cut: p.cut, piece_speed: p.speed,
            audio_start_ms: start, audio_end_ms: end,
            overrun_ms: edited ? Math.max(0, end - slotEnd) : line.overrun_ms,
            delay_ms: edited ? Math.max(0, start - slotStart) : line.delay_ms,
            line_speed: (line.line_speed || 1) * p.speed,
            speed_set: Boolean(line.speed_set) || p.speed !== 1,
        };
    });
    const key = lines.map(l => `${l.row}:${l.audio_start_ms}:${l.audio_end_ms}:${l.shift_ms}:${l.deleted ? 1 : 0}:`
        + `${l.line_speed}:${l.overrun_ms}:${l.delay_ms}:${l.cut ? 1 : 0}`).join('|');
    return { lines, placements, key };
}

/** Decode the renders the page hasn't got yet (the player plays them, the lanes draw them). */
async function loadRenders(ids) {
    const player = state.player;
    await Promise.all(ids.filter(id => !player.renders.has(id)).map(async id => {
        const info = state.renders[id] || (state.session.renders || {})[id];
        if (!info) return;
        try {
            const buffer = await player.loadRender(id, info.url);
            if (state.lanes) state.lanes.setRender(id, buffer, Edit.peaksOf(buffer.getChannelData(0), buffer.sampleRate));
        } catch (error) {
            toast(error.message);
        }
    }));
}

/** Everything that follows from the edit: player, lanes, the script panel's lines and overlaps. */
function showEdit() {
    const before = state.derived.key;
    state.derived = deriveLines();
    if (state.player) state.player.setEdit(state.edit);
    if (state.lanes) {
        state.lanes.setEdit(state.edit, state.renders, state.derived.lines, state.session.edit_limit);
        // A piece moved or slowed past the end of the episode makes the timeline longer.
        if (state.player) {
            state.lanes.setDuration(Math.max(state.lanes.duration, state.player.duration));
            $('tc-total').textContent = `/ ${timecode(state.player.duration, state.session.summary.fps)}`;
        }
    }
    if (state.panel && state.derived.key !== before) state.overlaps.key = '';   // the panel needs redrawing
    refreshOverlaps();
    showGain();
    updateSpeedControl();
}

/** Make `next` the edit (an undoable step unless `record` is false) and save it shortly. */
function setEdit(next, { record = true } = {}) {
    const problem = Edit.problems(next, state.renders);
    if (problem) { toast(`Not changed: ${problem}`); return false; }
    if (record) {
        state.history.undo.push(state.edit);
        if (state.history.undo.length > 200) state.history.undo.shift();
        state.history.redo = [];
    }
    state.edit = next;
    updateUndoButtons();
    showEdit();
    saveEditSoon();
    return true;
}

/** The server's edit (after a re-dub, or when a save found the page out of date). */
function adoptEdit(edit, renders, limit) {
    state.edit = edit;
    state.renders = renders;
    if (limit) state.session.edit_limit = limit;
    state.session.edit = edit;
    state.session.renders = renders;
    showEdit();
}

/** What the lanes asked for: { op: 'split' | 'delete' | 'move' | 'join', ... }. */
function applyOp(op, label) {
    let next = state.edit;
    if (op.op === 'split') next = Edit.split(next, op.key, op.id, op.at);
    else if (op.op === 'delete') next = Edit.remove(next, op.key, op.ids);
    else if (op.op === 'move') next = Edit.move(next, op.key, op.id, op.at);
    else if (op.op === 'join') next = Edit.join(next, op.key, op.left, op.right);
    if (next === state.edit) return;
    if (setEdit(next) && label === 'Delete') toast('Piece deleted. Undo brings it back.');
}

function undoEdit() {
    const previous = state.history.undo.pop();
    if (!previous) return;
    state.history.redo.push(state.edit);
    setEdit(previous, { record: false });
}

function redoEdit() {
    const next = state.history.redo.pop();
    if (!next) return;
    state.history.undo.push(state.edit);
    setEdit(next, { record: false });
}

function updateUndoButtons() {
    $('undo-btn').disabled = !state.history.undo.length;
    $('redo-btn').disabled = !state.history.redo.length;
}
$('undo-btn').addEventListener('click', undoEdit);
$('redo-btn').addEventListener('click', redoEdit);

// The edit is saved with the session shortly after each change, and always before a re-dub, a
// download or an export. One save at a time; a change made during a save is sent after it.
let editTimer = 0;
let editSaving = null;
let editDirty = false;
function saveEditSoon() {
    editDirty = true;
    clearTimeout(editTimer);
    editTimer = setTimeout(saveEdit, 400);
}
function saveEdit() {
    clearTimeout(editTimer);
    editTimer = 0;
    const session = state.session;
    if (!session || !state.edit) return Promise.resolve();
    if (editSaving) return editSaving.then(() => (editDirty ? saveEdit() : undefined));
    editDirty = false;
    const sent = state.edit;
    editSaving = fetch(`session/${session.session_id}/edit`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(sent),
    }).then(async response => {
        const body = await response.json().catch(() => ({}));
        if (state.session !== session) return;
        if (response.status === 409 && body.stale) {
            // A line was re-dubbed since this edit was made: the server's edit is the one to keep.
            state.history = { undo: [], redo: [] };
            updateUndoButtons();
            state.renders = body.renders || {};
            await loadRenders(Object.keys(state.renders));
            adoptEdit(body.edit, state.renders);
            toast(body.error);
        } else if (!response.ok) {
            toast(`Edit not saved: ${body.error || `the server answered HTTP ${response.status}`}`);
        } else if (state.edit === sent) {
            session.edit = body.edit;
        }
    }).catch(() => {
        editDirty = true;               // try again with the next change, or before a download
        toast('The edit could not be saved: the server is not responding.');
    }).finally(() => { editSaving = null; });
    return editSaving;
}
async function flushEdit() {
    if (editTimer || editDirty) await saveEdit();
    else if (editSaving) await editSaving;
}

/* ---------------- tools: move, scissor, delete, follow ---------------- */

function setTool(tool) {
    state.tool = tool;
    $('move-btn').setAttribute('aria-pressed', String(tool === 'move'));
    $('scissor-btn').setAttribute('aria-pressed', String(tool === 'scissor'));
    if (state.lanes) state.lanes.setTool(tool);
}
$('move-btn').addEventListener('click', () => setTool(state.tool === 'move' ? 'none' : 'move'));
$('scissor-btn').addEventListener('click', () => setTool(state.tool === 'scissor' ? 'none' : 'scissor'));

function deleteSelected() {
    const chosen = state.lanes && state.lanes.selectedPiece();
    if (!chosen) { toast('Select a piece first: choose the Move tool and click a piece.'); return; }
    applyOp({ op: 'delete', key: chosen.key, ids: [chosen.piece.id] }, 'Delete');
}
$('delete-btn').addEventListener('click', deleteSelected);

function setFollowButton(on) {
    $('follow-btn').setAttribute('aria-pressed', String(on));
}
$('follow-btn').addEventListener('click', () => {
    const on = $('follow-btn').getAttribute('aria-pressed') !== 'true';
    saveView({ follow: on });
    setFollowButton(on);
    if (state.lanes) state.lanes.setAutoFollow(on);
});

/* ---------------- speed: 0.5x to 2.0x for one piece ---------------- */

let speedBusy = false;

function selectedLine() {
    if (!state.panel || state.panel.selected == null || !state.session) return null;
    return state.derived.lines.find(l => l.row === state.panel.selected) || null;
}

/** The piece the Speed tool works on: the selected piece, else the selected line when it is one piece. */
function speedTarget() {
    const chosen = state.lanes && state.lanes.selectedPiece();
    if (chosen) return chosen;
    const line = selectedLine();
    if (!line || !state.edit) return null;
    const key = String(line.char_index);
    const pieces = (state.edit.tracks[key] || []).filter(p => p.row === line.row);
    return pieces.length === 1 ? { key, piece: pieces[0] } : null;
}

/** Point the speed field at the target piece, with the speed that fits its line's slot as a hint. */
function updateSpeedControl() {
    const target = speedTarget();
    const input = $('speed-input');
    const box = $('speed-box');
    const hint = $('speed-hint');
    const ready = Boolean(target) && HAS_FFMPEG && !speedBusy;
    box.classList.toggle('is-active', Boolean(target));
    input.disabled = !ready;
    $('speed-apply').disabled = !ready;
    hint.hidden = true;
    if (!target) {
        input.value = '1.00';
        return;
    }
    const speed = Edit.speedOf(target.piece, state.renders);
    if (document.activeElement !== input) input.value = speed.toFixed(2);
    const line = target.piece.row != null ? state.derived.lines.find(l => l.row === target.piece.row) : null;
    if (line && line.overrun_ms && !line.deleted) {
        // How fast this piece must play for the line to end by its TCR OUT.
        const [a, b] = Edit.baseRange(target.piece, state.renders);
        const rate = state.edit.rate;
        const room = (line.end_ms + (line.shift_ms || 0)) - (target.piece.at * 1000 / rate)
            - (line.audio_end_ms - Edit.endOf(target.piece) * 1000 / rate);
        const needed = room > 0 ? (b - a) * 1000 / rate / room : Infinity;
        hint.hidden = false;
        hint.classList.toggle('is-over', needed > SPEED_MAX);
        hint.textContent = needed > SPEED_MAX ? `Needs over ${SPEED_MAX.toFixed(1)}x to fit its slot`
            : `Fits its slot at ${Math.max(needed, SPEED_MIN).toFixed(2)}x`;
        hint.title = `Row ${line.row} runs ${(line.overrun_ms / 1000).toFixed(2)} s past TCR OUT. A suggestion only.`;
    }
}

async function applySpeed() {
    const target = speedTarget();
    if (!target || speedBusy) return;
    const input = $('speed-input');
    const value = Number(input.value);
    if (!Number.isFinite(value) || value < SPEED_MIN || value > SPEED_MAX) {
        toast(`Type a speed from ${SPEED_MIN.toFixed(1)}x to ${SPEED_MAX.toFixed(1)}x.`);
        updateSpeedControl();
        return;
    }
    const speed = Math.round(value * 1000) / 1000;
    const { key, piece } = target;
    const keepSelected = Boolean(state.lanes && state.lanes.selectedPiece());
    const limit = state.session.edit_limit;
    if (speed === Edit.speedOf(piece, state.renders)) return;
    if (speed === 1) {                              // back to the audio as built
        const result = Edit.useTrack(state.edit, key, piece.id, state.renders, limit);
        if (result.error) toast(`Speed not changed: ${result.error}`);
        else if (setEdit(result.edit)) { selectReplacement(key, result.edit, piece, keepSelected); toast('Back to 1.00x.'); }
        return;
    }
    const session = state.session;
    const [start, end] = Edit.baseRange(piece, state.renders);
    speedBusy = true;
    $('speed-box').classList.add('is-busy');
    updateSpeedControl();
    try {
        await flushEdit();
        const body = await postJson(`session/${session.session_id}/renders`,
                                    { track: Number(key), start, end, speed, row: piece.row });
        if (state.session !== session) return;
        state.renders = { ...state.renders, [body.id]: body.render };
        await loadRenders([body.id]);
        const current = Edit.findPiece(state.edit, key, piece.id);
        if (!current) { toast('The piece changed while its speed was being made. Try again.'); return; }
        const result = Edit.useRender(state.edit, key, piece.id, body.id, body.render.frames, limit);
        if (result.error) {
            toast(`Speed not changed: ${result.error} Move the next piece or choose a faster speed.`);
            return;
        }
        if (setEdit(result.edit)) {
            selectReplacement(key, result.edit, piece, keepSelected);
            toast(`Now ${speed.toFixed(2)}x.`);
        }
    } catch (error) {
        toast(`Speed not changed: ${error.message}`);
    } finally {
        speedBusy = false;
        $('speed-box').classList.remove('is-busy');
        updateSpeedControl();
    }
}

/** Keep the new piece selected after its speed changed (it has a new id). */
function selectReplacement(key, edit, old, keep) {
    if (!state.lanes || !keep) return;
    const piece = (edit.tracks[key] || []).find(p => p.at === old.at && p.row === old.row);
    if (piece) state.lanes.select({ key, id: piece.id }, { notify: false });
    updateSpeedControl();
}

$('speed-apply').addEventListener('click', applySpeed);
$('speed-input').addEventListener('change', applySpeed);        // typed and left the field, or Enter
$('speed-input').addEventListener('keydown', event => { if (event.key === 'Enter') { event.preventDefault(); applySpeed(); } });

/* ---------------- normalize: match the dub's loudness to the video ---------------- */

function showGain() {
    const db = state.edit ? state.edit.gain_db : 0;
    const out = $('gain-value');
    out.textContent = db ? `${db > 0 ? '+' : '−'}${Math.abs(db).toFixed(1)} dB` : '0 dB';
    out.classList.toggle('is-set', Boolean(db));
}

let normalizing = false;
async function normalize() {
    const session = state.session;
    if (!session || normalizing) return;
    normalizing = true;
    const button = $('normalize-btn');
    button.disabled = true;
    button.classList.add('is-busy');
    $('gain-value').textContent = 'Measuring…';
    try {
        await flushEdit();
        let body = await postJson(`session/${session.session_id}/normalize`, {});
        let result = body.loudness;
        while (result && result.status === 'measuring') {
            $('gain-value').textContent = result.phase ? `${result.phase}…` : 'Measuring…';
            await new Promise(resolve => setTimeout(resolve, 700));
            if (state.session !== session) return;
            const response = await fetch(`session/${session.session_id}/normalize`, { cache: 'no-store' });
            body = await response.json();
            result = body.loudness;
        }
        if (!result || result.status !== 'done') throw new Error((result && result.error) || 'Measuring the loudness failed.');
        const what = result.reference === 'stem' ? 'the original vocal stem' : "the video's sound";
        const next = { ...state.edit, gain_db: result.gain_db };
        if (result.gain_db === state.edit.gain_db) {
            toast(`Already matched to ${what} (${result.gain_db.toFixed(1)} dB).`);
        } else if (setEdit(next)) {
            toast(`Tracks ${result.gain_db < 0 ? 'lowered' : 'raised'} by ${Math.abs(result.gain_db).toFixed(1)} dB to match ${what}`
                  + `${result.held_back ? ' (held back so the loudest moment stays under −1 dB)' : ''}. Undo takes it back.`);
        }
    } catch (error) {
        toast(`Not normalized: ${error.message}`);
    } finally {
        normalizing = false;
        button.disabled = false;
        button.classList.remove('is-busy');
        showGain();
    }
}
$('normalize-btn').addEventListener('click', normalize);

/* ---------------- toolbar tooltips: the tool's name and what it does ---------------- */

(() => {
    const tip = el('div', { className: 'tool-tip', role: 'tooltip' });
    tip.hidden = true;
    document.body.append(tip);
    let timer = 0;
    const show = target => {
        tip.replaceChildren(el('b', {}, target.dataset.tipTitle), el('span', {}, target.dataset.tip));
        tip.hidden = false;
        const box = target.getBoundingClientRect();
        const width = tip.offsetWidth;
        tip.style.left = `${Math.max(8, Math.min(window.innerWidth - width - 8, box.left + box.width / 2 - width / 2))}px`;
        const below = box.bottom + 8;
        tip.style.top = `${below + tip.offsetHeight > window.innerHeight - 8 ? box.top - tip.offsetHeight - 8 : below}px`;
    };
    const hide = () => { clearTimeout(timer); tip.hidden = true; };
    document.querySelectorAll('[data-tip]').forEach(target => {
        target.addEventListener('pointerenter', () => { clearTimeout(timer); timer = setTimeout(() => show(target), 300); });
        target.addEventListener('pointerleave', hide);
        target.addEventListener('focus', () => show(target));
        target.addEventListener('blur', hide);
        target.addEventListener('click', hide);
    });
})();

/* ================================================================ layout: resizable video, script and lanes */

// Three handles: between the video and the script panel (the video's share of the width), under
// them (how tall that row is; the lanes get the rest) and on each lane (every lane's height). Each
// is remembered in this browser; double-click a handle for its default.
const workspace = document.querySelector('.workspace');
const MIN_SIDE = 280;
const MIN_RATIO = 0.15, MAX_RATIO = 0.8;
const MIN_STAGE = 160;
const MIN_LANES = 150;            // the lanes area never gets smaller than this

/** The row's default height: a 16:9 picture of the video's width, at most 62% of the window. */
function defaultStageHeight(width) {
    return Math.round(Math.max(180, Math.min(width * 9 / 16, window.innerHeight * 0.62)));
}

function applyStageSize() {
    const total = workspace.clientWidth;
    if (!total) return;
    const ratio = Math.min(MAX_RATIO, Math.max(MIN_RATIO, state.view.videoRatio));
    const width = Math.round(Math.max(240, Math.min(ratio * window.innerWidth, total - 14 - MIN_SIDE)));
    const maxStage = Math.max(MIN_STAGE, window.innerHeight - 330 - MIN_LANES);
    const height = Math.round(Math.min(maxStage, Math.max(MIN_STAGE, state.view.stageHeight || defaultStageHeight(width))));
    workspace.style.setProperty('--video-w', `${width}px`);
    workspace.style.setProperty('--stage-h', `${height}px`);
    $('stage-resize').setAttribute('aria-valuenow', String(Math.round(ratio * 100)));
    $('rows-resize').setAttribute('aria-valuenow', String(height));
}
window.addEventListener('resize', applyStageSize);

/** A drag handle: `move(event)` while dragging, `done()` when released. */
function dragHandle(handle, cls, move, done) {
    let dragging = false;
    handle.addEventListener('pointerdown', event => {
        if (event.button !== 0) return;
        event.preventDefault();
        dragging = true;
        handle.setPointerCapture(event.pointerId);
        handle.classList.add('is-dragging');
        document.body.classList.add(cls);
    });
    handle.addEventListener('pointermove', event => { if (dragging) move(event); });
    const end = () => {
        if (!dragging) return;
        dragging = false;
        handle.classList.remove('is-dragging');
        document.body.classList.remove(cls);
        done();
    };
    handle.addEventListener('pointerup', end);
    handle.addEventListener('pointercancel', end);
}

dragHandle($('stage-resize'), 'is-resizing', event => {
    const left = workspace.getBoundingClientRect().left;
    state.view.videoRatio = Math.min(MAX_RATIO, Math.max(MIN_RATIO, (event.clientX - left) / window.innerWidth));
    applyStageSize();
}, () => saveView({ videoRatio: state.view.videoRatio }));
$('stage-resize').addEventListener('dblclick', () => { saveView({ videoRatio: VIEW_DEFAULTS.videoRatio }); applyStageSize(); });
$('stage-resize').addEventListener('keydown', event => {
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
    event.preventDefault();
    event.stopPropagation();
    saveView({ videoRatio: Math.min(MAX_RATIO, Math.max(MIN_RATIO, state.view.videoRatio + (event.key === 'ArrowLeft' ? -0.02 : 0.02))) });
    applyStageSize();
});

dragHandle($('rows-resize'), 'is-resizing-rows', event => {
    state.view.stageHeight = Math.max(MIN_STAGE, event.clientY - workspace.getBoundingClientRect().top - 6);
    applyStageSize();
}, () => saveView({ stageHeight: state.view.stageHeight }));
$('rows-resize').addEventListener('dblclick', () => { saveView({ stageHeight: null }); applyStageSize(); });
$('rows-resize').addEventListener('keydown', event => {
    if (event.key !== 'ArrowUp' && event.key !== 'ArrowDown') return;
    event.preventDefault();
    event.stopPropagation();
    const now = parseInt(getComputedStyle(workspace).getPropertyValue('--stage-h'), 10) || 340;
    saveView({ stageHeight: Math.max(MIN_STAGE, now + (event.key === 'ArrowUp' ? -20 : 20)) });
    applyStageSize();
});

/* ================================================================ waveform tools: zoom, lane height, scissor, undo */

// The zoom slider runs on a log scale: equal steps feel equal from 6 seconds to 5 minutes.
const zoomToSlider = span => Math.round(1000 * Math.log(span / MIN_SPAN) / Math.log(MAX_SPAN / MIN_SPAN));
const sliderToZoom = value => MIN_SPAN * Math.pow(MAX_SPAN / MIN_SPAN, value / 1000);
function syncZoom() {
    if (!state.lanes) return;
    const span = state.lanes.view.span;
    $('zoom').value = String(zoomToSlider(span));
    $('zoom-value').textContent = span >= 60 ? `${+(span / 60).toFixed(1)} min` : `${Math.round(span)} s`;
}
$('zoom').addEventListener('input', () => state.lanes && state.lanes.zoomTo(sliderToZoom(Number($('zoom').value))));
$('zoom-in').addEventListener('click', () => state.lanes && state.lanes.zoomBy(0.5));
$('zoom-out').addEventListener('click', () => state.lanes && state.lanes.zoomBy(2));
function zoomToLine() {
    const line = selectedLine();
    if (!state.lanes) return;
    if (!line) { toast('Select a line in the script first.'); return; }
    const shift = line.shift_ms || 0;
    state.lanes.showRange(Math.min(line.start_ms + shift, line.audio_start_ms), Math.max(line.end_ms + shift, line.audio_end_ms));
}
$('zoom-line').addEventListener('click', zoomToLine);
$('lane-height').addEventListener('input', () => {
    const height = Number($('lane-height').value);
    saveView({ laneHeight: height });
    if (state.lanes) state.lanes.setLaneHeight(height);
});

$('download-audio').addEventListener('click', async event => {
    event.preventDefault();
    if (!state.session) return;
    if (state.player) state.player.pause();
    await flushEdit();
    toast('Preparing the audio file. Your browser will save it in a moment.');
    window.location.href = $('download-audio').href;
});

/* ================================================================ the vocal stem in the review */

let stemPoll = 0;

/** Show the stem's lane as the server describes it; load it once it is ready. */
function handleStem(stem) {
    clearTimeout(stemPoll);
    state.session.stem = stem;
    setStemButton(stem);
    if (!stem) return;
    if (stem.status === 'ready') { loadStem(stem); return; }
    state.lanes.setStem({ ...stem, playable: false });
    if (stem.status !== 'error') {
        const session = state.session;
        stemPoll = setTimeout(async () => {
            try {
                const record = await (await fetch(`session/${session.session_id}`, { cache: 'no-store' })).json();
                if (state.session === session) handleStem(record.stem);
            } catch (_) { if (state.session === session) handleStem(stem); }
        }, 1500);
    }
}

async function loadStem(stem) {
    const player = state.player;
    const session = state.session;
    state.lanes.setStem({ ...stem, status: 'loading', playable: false });
    try {
        const peaks = await (await fetch(stem.peaks_url, { cache: 'no-store' })).json();
        const old = player.tracks.findIndex(t => t.stem);
        if (old >= 0) player.removeTrack(old);
        await player.addTrack({ url: stem.url, character: 'Original vocals', stem: true });
        if (state.player !== player || state.session !== session) return;
        state.lanes.setStem({ ...stem, peaks: peaks.peaks, playable: true });
        state.lanes.setBuffers(player.tracks.map(t => t.buffer));
        state.stemPeaks = peaks;
        refreshOverlaps();
        updateMix();
    } catch (error) {
        state.lanes.setStem({ ...stem, status: 'error', error: error.message, playable: false });
    }
}

async function addStemInReview(choice) {
    const session = state.session;
    const name = choice.file ? choice.file.name : choice.drive.name;
    const problem = choice.file ? stemProblem(choice.file) : '';
    if (problem) { toast(`${name}: ${problem}`); return; }
    // A new stem replaces the one there (if any): its overlaps go until the new one is in.
    state.stemPeaks = null;
    refreshOverlaps();
    setStemButton({ status: 'converting' });
    state.lanes.setStem({ status: 'converting', name, playable: false,
                          progress: choice.file ? { phase: 'uploading', done: 0, total: choice.file.size } : null });
    try {
        let record;
        if (choice.file) {
            const form = new FormData();
            form.append('stem', choice.file);
            record = await send(`session/${session.session_id}/stem`, form, (done, total) => {
                if (state.session === session) state.lanes.setStem({ status: 'converting', name, playable: false, progress: { phase: 'uploading', done, total } });
            }).promise;
        } else {
            record = await postJson(`session/${session.session_id}/stem`, { drive_id: choice.drive.id });
        }
        if (state.session === session) handleStem(record.stem);
    } catch (error) {
        if (state.session !== session) return;
        state.lanes.setStem({ status: 'error', name, error: error.message, playable: false });
        setStemButton({ status: 'error' });
    }
}
$('stem-add').addEventListener('click', () => state.lanes && openStemPicker(addStemInReview));

async function removeStem() {
    const session = state.session;
    clearTimeout(stemPoll);
    if (session.stem && session.stem.status !== 'error' && !(session.stem.status === 'ready')) {
        toast('The vocal stem is still being prepared. Remove it when it is ready.');
        return;
    }
    try {
        if (session.stem) await fetch(`session/${session.session_id}/stem`, { method: 'DELETE' });
    } catch (_) { /* the lane goes either way */ }
    if (state.session !== session) return;
    const index = state.player.tracks.findIndex(t => t.stem);
    if (index >= 0) state.player.removeTrack(index);
    session.stem = null;
    state.lanes.setStem(null);
    state.lanes.setBuffers(state.player.tracks.map(t => t.buffer));
    state.stemPeaks = null;
    refreshOverlaps();
    setStemButton(null);
    updateMix();
}

/** The stem button stays: "Vocal stem" adds one, "Replace vocal stem" swaps a wrong one. */
function setStemButton(stem) {
    const preparing = stem && (stem.status === 'converting' || stem.status === 'fetching' || stem.status === 'loading');
    $('stem-add').hidden = false;
    $('stem-add').disabled = Boolean(preparing);
    $('stem-add-label').textContent = stem ? 'Replace vocal stem' : 'Vocal stem';
    $('stem-add').title = preparing ? 'The vocal stem is being prepared'
        : stem ? 'Choose a different vocal stem: it replaces the one in the review'
        : "Add the original episode's vocal stem as a lane, to check overlaps";
}

/* ---------------- overlaps with the original dialogue ---------------- */

/** Find overlaps again (stem loaded, cuts or a line changed, stem level moved) and show them. */
function refreshOverlaps() {
    const session = state.session;
    const lanes = state.lanes;
    if (!session || !lanes) return;
    let found = { regions: [], byRow: new Map() };
    const lines = state.derived.lines.filter(l => !l.deleted);
    if (state.stemPeaks) {
        // Each track's waveform as the edit plays it: moved, re-timed and deleted pieces included.
        const perSecond = lanes.peaks.per_second;
        const bins = Math.ceil(Math.max(lanes.duration, Edit.timelineEnd(state.edit) / state.edit.rate) * perSecond) + 1;
        found = findOverlaps({
            tracks: session.audio.tracks.map(t => {
                const sources = { track: { peaks: lanes.peaks.tracks[String(t.index)] || [], perSecond } };
                for (const [id, peaks] of lanes.renderPeaks) sources[id] = { peaks, perSecond: 100 };
                return { index: t.index, perSecond, peaks: Edit.editedPeaks(state.edit, t.index, sources, bins, perSecond), deleted: [] };
            }),
            stem: { peaks: state.stemPeaks.peaks, perSecond: state.stemPeaks.per_second },
            lines,
            stemThreshold: dbToPeak(state.view.stemDb),
        });
    }
    lanes.setOverlaps(found.regions);
    // Badges in the script panel: redraw it only when they or the lines changed (it keeps the selection).
    const key = `${[...found.byRow].join(';')}#${state.derived.key}`;
    if (key !== state.overlaps.key && state.panel) {
        state.panel.setLines(state.derived.lines.map(l => ({ ...l, overlap_ms: found.byRow.get(l.row) || 0 })));
    }
    state.overlaps = { ...found, key };
    $('overlap-tools').hidden = !state.stemPeaks;
    const overlapping = found.byRow.size;
    const count = overlapping || found.regions.length;
    $('overlap-count').textContent = overlapping ? `${overlapping} ${overlapping === 1 ? 'line overlaps' : 'lines overlap'}`
        : count ? `${count} ${count === 1 ? 'overlap' : 'overlaps'}` : 'No overlaps';
    $('overlap-count').classList.toggle('has-overlaps', count > 0);
    $('overlap-prev').disabled = $('overlap-next').disabled = !count;
    renderFacts(session);
}

/** Jump to the next (or previous) overlap: the playhead goes just before it and its line is selected. */
function stepOverlap(direction) {
    const regions = state.overlaps.regions;
    if (!regions.length || !state.player) return;
    const now = state.player.currentTime * 1000;
    const target = direction > 0
        ? regions.find(r => r.start_ms - 300 > now + 50)
        : [...regions].reverse().find(r => r.start_ms - 300 < now - 50);
    const region = target || (direction > 0 ? regions[0] : regions[regions.length - 1]);
    const line = state.derived.lines.find(l => !l.deleted && l.char_index === region.track
        && l.audio_start_ms <= region.end_ms && l.audio_end_ms >= region.start_ms);
    if (line && state.panel) state.panel.select(line.row, true);
    state.player.seek(Math.max(0, region.start_ms / 1000 - 0.3));
    state.lanes.showRange(Math.max(0, region.start_ms - 1500), region.end_ms + 1500);
}
$('overlap-next').addEventListener('click', () => stepOverlap(1));
$('overlap-prev').addEventListener('click', () => stepOverlap(-1));
$('stem-level').addEventListener('input', () => {
    const db = Number($('stem-level').value);
    $('stem-level-value').textContent = `${db} dB`.replace('-', '−');
    saveView({ stemDb: db });
    refreshOverlaps();
});

/* ================================================================ Block 6: export */

function openExport() {
    const session = state.session;
    if (!session || !session.audio) return;
    const audio = session.audio;
    const lines = state.derived.lines;
    const edited = lines.filter(l => l.edited).length;
    const sped = lines.filter(l => !l.deleted && l.piece_speed && l.piece_speed !== 1).length;
    const moved = lines.filter(l => l.moved).length;
    const deleted = lines.filter(l => l.deleted).length;
    const cut = lines.filter(l => l.cut).length;
    const changed = lines.filter(l => l.edited || l.speed_set || l.moved || l.deleted || l.cut).length;
    const stem = session.script.name.replace(/\.xlsx$/i, '');
    const gain = state.edit.gain_db;
    const details = [sped && `${sped} re-timed`, moved && `${moved} moved`, cut && `${cut} cut`, deleted && `${deleted} deleted`]
        .filter(Boolean).join(', ');
    const item = (title, detail) => el('li', {}, el('b', {}, title), el('span', {}, detail));
    $('export-title').textContent = `Export episode ${session.summary.episode}`;
    $('export-list').replaceChildren(
        item(`${plural(audio.tracks.length, 'character track')} (.wav)`,
             `${audio.sample_rate / 1000} kHz mono, as you hear them in the review`
             + (gain ? `, ${gain > 0 ? 'raised' : 'lowered'} ${Math.abs(gain).toFixed(1)} dB to match the video` : '')),
        item('Timeline and processing report (.csv)', 'Same columns as AD version 2, with every line where it now plays'
             + (deleted ? '; deleted lines are left out of the timeline' : '')),
        item(`${stem}_qc.xlsx`, edited || moved
            ? [edited && `${plural(edited, 'edited line')} written into TARGET DIALOGUE`,
               moved && `new TCR IN and TCR OUT for ${plural(moved, 'moved line')}`].filter(Boolean).join('; ')
              + ', highlighted, each with a note'
            : 'No lines edited or moved: the script as uploaded'),
        item('qc_changes.csv', changed
            ? `${plural(changed, 'line')} changed in review${details ? ` (${details})` : ''}`
            : 'No changes made in review'));
    $('export-download').href = `session/${session.session_id}/export`;
    if (state.player) state.player.pause();
    $('export-dialog').showModal();
}
$('export-btn').addEventListener('click', openExport);
$('export-close').addEventListener('click', () => $('export-dialog').close());
$('export-download').addEventListener('click', async event => {
    event.preventDefault();
    await flushEdit();
    window.location.href = $('export-download').href;
    setStep('export');
    toast('Preparing the ZIP. Your browser will save it in a moment.');
    setTimeout(() => $('export-dialog').close(), 300);
});

/* transport controls */
$('play-btn').addEventListener('click', () => state.player && state.player.toggle());
$('frame-back').addEventListener('click', () => state.player && state.player.step(-1));
$('frame-fwd').addEventListener('click', () => state.player && state.player.step(1));
$('video-sound').addEventListener('click', () => toggleVideoSound());
$('video-volume').addEventListener('input', () => {
    if (!state.player) return;
    state.player.setVideoSound(true, Number($('video-volume').value));
    $('video-sound').setAttribute('aria-pressed', 'true');
});
$('master-volume').addEventListener('input', () => state.player && state.player.setMasterVolume(Number($('master-volume').value)));
$('master-volume').addEventListener('dblclick', () => { $('master-volume').value = '1'; state.player && state.player.setMasterVolume(1); });
function toggleVideoSound() {
    if (!state.player) return;
    const on = $('video-sound').getAttribute('aria-pressed') !== 'true';
    state.player.setVideoSound(on, Number($('video-volume').value));
    $('video-sound').setAttribute('aria-pressed', String(on));
    toast(on ? 'Video sound on' : 'Video sound off');
}
$('player').addEventListener('click', () => state.player && state.player.ready && state.player.toggle());

/* keyboard: the review is driven from the keyboard as much as the mouse */
document.addEventListener('keydown', event => {
    const player = state.player;
    if (!player || !player.ready || $('review-view').hidden || $('export-dialog').open) return;
    const target = event.target;
    if (target.matches('input[type="text"], textarea, select, [contenteditable="true"]')) return;
    if ((event.metaKey || event.ctrlKey) && !event.altKey && (event.key === 'z' || event.key === 'Z' || event.key === 'y')) {
        event.preventDefault();
        if (event.key === 'y' || event.shiftKey) redoEdit(); else undoEdit();
        return;
    }
    if (event.metaKey || event.ctrlKey || event.altKey) return;
    const onSlider = target.matches('input[type="range"]');

    if (event.code === 'Space') {
        event.preventDefault(); // also stops Space from re-clicking the last focused button
        player.toggle();
    } else if ((event.key === 'ArrowLeft' || event.key === 'ArrowRight') && !onSlider) {
        event.preventDefault();
        const dir = event.key === 'ArrowLeft' ? -1 : 1;
        if (event.shiftKey) player.seek(player.currentTime + dir);
        else player.step(dir);
    } else if (event.key === 'Home' && !onSlider) {
        event.preventDefault();
        player.seek(0);
    } else if (/^Digit[1-9]$/.test(event.code)) {
        const i = Number(event.code.slice(5)) - 1;
        if (i >= player.tracks.length) return;
        event.preventDefault();
        if (event.shiftKey) player.setSolo(i, !player.tracks[i].solo);
        else player.setMuted(i, !player.tracks[i].muted);
    } else if ((event.key === 'ArrowUp' || event.key === 'ArrowDown') && !onSlider && state.panel && state.panel.lines.length) {
        event.preventDefault();
        showTab('script');
        const line = playedLine(state.panel.step(event.key === 'ArrowUp' ? -1 : 1));
        player.seek(Math.max(0, line.audio_start_ms / 1000 - 0.2));
    } else if ((event.key === 'p' || event.key === 'P') && state.panel && state.panel.selected != null) {
        playLine(state.panel.lines.find(l => l.row === state.panel.selected));
    } else if (event.key === 'Enter' && state.panel && (target === document.body || target.closest('.line'))) {
        event.preventDefault();
        showTab('script');
        state.panel.edit();
    } else if ((event.key === '+' || event.key === '=') && state.lanes) {
        event.preventDefault();
        state.lanes.zoomBy(0.5);
    } else if ((event.key === '-' || event.key === '_') && state.lanes) {
        event.preventDefault();
        state.lanes.zoomBy(2);
    } else if (event.key === 'z' || event.key === 'Z') {
        zoomToLine();
    } else if (event.key === 'o' || event.key === 'O') {
        stepOverlap(event.shiftKey ? -1 : 1);
    } else if (event.key === 'c' || event.key === 'C') {
        setTool(state.tool === 'scissor' ? 'none' : 'scissor');
    } else if (event.key === 'Escape' && state.tool !== 'none') {
        setTool('none');
    } else if (event.key === 'v' || event.key === 'V') {
        toggleVideoSound();
    } else if (event.key === 's' || event.key === 'S') {
        toggleSubs();
    }
});


function closeReview() {
    clearTimeout(stemPoll);
    clearTimeout(editTimer);
    editTimer = 0;
    editDirty = false;
    setTool('none');
    if (state.player) state.player.destroy();
    if (state.lanes) state.lanes.destroy();
    state.player = null;
    state.lanes = null;
    state.panel = null;
    state.edit = null;
    state.renders = {};
    state.history = { undo: [], redo: [] };
    state.derived = { lines: [], placements: {}, key: '' };
    $('panel-script').replaceChildren();
    updateSpeedControl();
    subsKey = null;
    $('subs').replaceChildren();
    showTab('script');
    const video = $('player');
    video.pause();
    video.removeAttribute('src');
    video.load();
}

$('reset-btn').addEventListener('click', () => {
    const id = state.session && state.session.session_id;
    closeReview();
    discardSession(id);
    state.session = null;
    clearSlot('audio');
    clearSlot('script');
    clearSlot('video');
    Object.assign(state.stem, { file: null, drive: null, status: 'empty', error: '' });
    $('stem-add').hidden = false;
    $('export-btn').hidden = false;
    backToUpload();
});

// ?debug in the address exposes the page's state to the console (and to the browser tests).
if (new URLSearchParams(location.search).has('debug')) window.__state = state;

// Reloading the page reopens the current episode (review or dubbing) instead of starting over.
(async () => {
    render();
    let id = null;
    try { id = sessionStorage.getItem('qc-session'); } catch (_) { /* optional */ }
    if (!id) return;
    try {
        const response = await fetch(`session/${id}`, { cache: 'no-store' });
        const record = response.ok ? await response.json() : null;
        if (!record) sessionStorage.removeItem('qc-session');
        else if (record.ready) openReview(record);
        else startDubView(record, null);
    } catch (_) { /* server unavailable: stay on the upload screen */ }
})();
