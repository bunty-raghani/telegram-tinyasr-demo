/* TinyASR Studio — front-end (vanilla ES module, no build step) */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const STAGE_TEXT = {
  awaiting_upload: 'Uploading',
  queued: 'Queued',
  downloading: 'Downloading media',
  preparing: 'Reading media',
  detecting: 'Detecting spoken language',
  loading_model: 'Loading model',
  transcribing: 'Transcribing',
  saving: 'Saving to library',
  done: 'Done',
  error: 'Failed',
  cancelled: 'Cancelled',
};

const state = {
  status: null,
  view: 'workspace',
  sourceTab: 'upload',
  source: { file: null, url: '', sampleLoaded: false },
  options: { language: 'auto', beam: 4, paragraph: true, autosave: true },
  context: { title: '', caption: '', description: '', score: 1.5 },
  activeJobId: null,
  uploadXhr: null,
  pollTimer: null,
  pollFails: 0,
  job: null,
  vm: null,            // current view model rendered in the result panel
  edit: { title: '', reaction: '', tags: [], notes: '', dirty: false },
  words: [],           // [{ el, start, end }] for the rendered transcript
  currentWordEl: null,
  liveKey: '',
  entries: [],
  library: { q: '', language: '', tag: '', reaction: '', total: 0, tags: [], languages: [] },
  recording: { active: false, recorder: null, stream: null, chunks: [], ctx: null, analyser: null, raf: 0, startTs: 0, timer: 0, mime: '' },
  toastTimers: new WeakMap(),
  debounce: {},
  initDone: false,
};

/* ------------------------------------------------------------------ helpers */

function el(tag, attrs = {}, ...kids) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === 'class') node.className = v;
    else if (k === 'text') node.textContent = v;
    else if (k === 'html') node.innerHTML = v; // trusted static strings only
    else if (k === 'dataset') Object.assign(node.dataset, v);
    else if (k === 'style') node.style.cssText = v;
    else if (k.startsWith('on') && typeof v === 'function') node.addEventListener(k.slice(2).toLowerCase(), v);
    else if (k === 'disabled' || k === 'hidden' || k === 'checked' || k === 'readOnly' || k === 'selected') node[k] = !!v;
    else node.setAttribute(k, v === true ? '' : String(v));
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue;
    node.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  }
  return node;
}

const pad = (n, len = 2) => String(n).padStart(len, '0');

function fmtClock(sec) {
  sec = Math.max(0, Math.floor(Number(sec) || 0));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  return h ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
}

function fmtDuration(sec) {
  if (sec === null || sec === undefined || isNaN(Number(sec))) return '—';
  sec = Number(sec);
  if (sec < 60) return `${sec.toFixed(1)} s`;
  return fmtClock(Math.round(sec));
}

function fmtSubtitleTime(sec, msSep = ',') {
  sec = Math.max(0, Number(sec) || 0);
  const ms = Math.round((sec - Math.floor(sec)) * 1000);
  const total = Math.floor(sec);
  const h = Math.floor(total / 3600), m = Math.floor((total % 3600) / 60), s = total % 60;
  return `${pad(h)}:${pad(m)}:${pad(s)}${msSep}${pad(ms, 3)}`;
}

function fmtBytes(n) {
  n = Number(n) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

function fmtDateLong(iso) {
  try {
    const d = new Date(iso);
    return d.toLocaleString(undefined, { day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' });
  } catch { return ''; }
}

function safeFilename(name) {
  return (String(name || 'transcript').replace(/[^\p{L}\p{N}\-_ ]+/gu, '').trim().replace(/\s+/g, '-').slice(0, 70)) || 'transcript';
}

function hostOf(url) {
  try { return new URL(url).hostname.replace(/^www\./, ''); } catch { return 'link'; }
}

function isReducedMotion() {
  return window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

/* ---------------------------------------------------------------------- API */

async function api(path, { method = 'GET', body, signal } = {}) {
  const opts = { method, headers: {}, signal };
  if (body !== undefined) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  let res;
  try {
    res = await fetch(path, opts);
  } catch (e) {
    if (e.name === 'AbortError') throw e;
    throw new Error('Cannot reach the local server. Is server/app.py still running?');
  }
  let data = null;
  try { data = await res.json(); } catch { /* ignore */ }
  if (!res.ok || (data && data.ok === false)) {
    throw new Error((data && data.error) || `Request failed (HTTP ${res.status})`);
  }
  return data;
}

function toast(message, kind = 'info', ms = 3400) {
  const box = $('#toasts');
  const node = el('div', { class: `toast toast--${kind}`, role: 'status', text: message });
  box.append(node);
  const timer = setTimeout(() => {
    node.classList.add('is-leaving');
    setTimeout(() => node.remove(), 240);
  }, ms);
  state.toastTimers.set(node, timer);
}

/* ------------------------------------------------------------------- status */

function renderStatusChips() {
  const wrap = $('#status-chips');
  wrap.innerHTML = '';
  const s = state.status;
  if (!s) return;
  const chips = [];
  const eng = s.engine;
  if (eng.available) {
    chips.push({ label: `TinyASR v${eng.version}`, title: 'Native tinyasr library (Rust, C API) loaded', cls: 'chip' });
    chips.push({ label: `${eng.threads} threads`, title: 'Worker threads used for inference (performance cores)' });
  } else {
    chips.push({ label: 'Engine unavailable', title: eng.load_error || 'Run scripts/setup.sh', cls: 'chip chip--bad' });
  }
  const installed = s.packs.filter(p => p.installed);
  if (installed.length) {
    chips.push({ label: installed.map(p => p.short).join(' + '), title: installed.map(p => `${p.name} (${p.download_mb} MB download)`).join(', '), cls: 'chip' });
  } else {
    chips.push({ label: 'No models', title: 'Run scripts/setup.sh to download models', cls: 'chip chip--bad' });
  }
  chips.push({ label: 'ffmpeg', title: s.tools.ffmpeg ? 'ffmpeg found — converts any audio/video to 16 kHz mono' : 'ffmpeg is missing (brew install ffmpeg)', cls: s.tools.ffmpeg ? 'chip' : 'chip chip--bad' });
  if (s.tools.yt_dlp) {
    chips.push({ label: 'yt-dlp', title: `yt-dlp ${s.tools.yt_dlp_version || ''} — downloads YouTube and other links` });
  } else {
    chips.push({ label: 'yt-dlp missing', title: 'Direct HTTP links work; install yt-dlp for YouTube (scripts/setup.sh)', cls: 'chip chip--warn' });
  }
  for (const c of chips) {
    wrap.append(el('span', { class: c.cls || 'chip', title: c.title || '' }, el('i'), c.label));
  }
}

function populateLanguageSelect() {
  const sel = $('#opt-language');
  const current = state.options.language;
  sel.innerHTML = '';
  const langs = state.status?.languages || [];
  sel.append(el('option', { value: 'auto' }, 'Auto-detect language (tinylid)'));
  const packs = state.status?.packs || [];
  for (const pack of packs) {
    if (!pack.installed) continue;
    const grp = el('optgroup', { label: pack.name });
    for (const l of pack.languages) {
      grp.append(el('option', { value: l.code }, `${l.label} · ${l.code}`));
    }
    sel.append(grp);
  }
  // restore selection if still present
  if (Array.from(sel.options).some(o => o.value === current)) sel.value = current;
  else { sel.value = langs.length ? 'auto' : ''; state.options.language = sel.value; }
}

function applyStatus(status) {
  state.status = status;
  renderStatusChips();
  populateLanguageSelect();
  $('#limit-upload').textContent = String(status.limits?.max_upload_mb || 500);
  // library language filter options
  const libLang = $('#lib-language');
  const cur = libLang.value;
  libLang.innerHTML = '';
  libLang.append(el('option', { value: '' }, 'All languages'));
  for (const l of status.languages || []) {
    libLang.append(el('option', { value: l.code }, `${l.label} (${l.code})`));
  }
  libLang.value = cur;
  refreshTranscribeState();
}

/* -------------------------------------------------------------- empty waves */

function decorateWave(container, n = 64) {
  if (!container) return;
  container.innerHTML = '';
  for (let i = 0; i < n; i++) {
    const env = Math.sin(Math.PI * (i + 0.5) / n);
    const h = 6 + env * (22 + 36 * Math.abs(Math.sin(i * 1.73) * Math.cos(i * 0.37 + 0.6)));
    const bar = el('span', { class: 'empty__bar' });
    const pos = i / n;
    if (pos > 0.43 && pos < 0.63) bar.classList.add('empty__bar--hot');
    else if (pos >= 0.34 && pos <= 0.43) bar.classList.add('empty__bar--rani');
    bar.style.height = `${Math.max(4, Math.round(h))}px`;
    container.append(bar);
  }
}

/* -------------------------------------------------------------- view switch */

function setView(view) {
  state.view = view;
  for (const btn of $$('.nav__tab')) {
    const active = btn.dataset.nav === view;
    btn.classList.toggle('is-active', active);
    if (active) btn.setAttribute('aria-current', 'page'); else btn.removeAttribute('aria-current');
  }
  $('#view-workspace').hidden = view !== 'workspace';
  $('#view-library').hidden = view !== 'library';
  document.body.dataset.view = view;
  if (view === 'library') refreshEntries({ silent: true });
  window.scrollTo({ top: 0, behavior: 'auto' });
}

/* ----------------------------------------------------------------- progress */

function setProgress({ show, stage, pct, msg }) {
  const card = $('#progress-card');
  card.hidden = !show;
  if (!show) return;
  if (stage !== undefined) $('#progress-stage').textContent = stage;
  if (pct !== undefined) {
    const p = Math.max(0, Math.min(100, Math.round(pct)));
    $('#progress-pct').textContent = `${p}%`;
    $('#progress-fill').style.width = `${p}%`;
    $('#progress-bar').setAttribute('aria-valuenow', String(p));
  }
  if (msg !== undefined) $('#progress-msg').textContent = msg;
}

function hideProgress() { $('#progress-card').hidden = true; }

function stageMessage(stage) {
  switch (stage) {
    case 'queued': return 'Waiting for the worker…';
    case 'downloading': return 'Fetching media with yt-dlp / HTTP…';
    case 'preparing': return 'Probing the file and pulling out a 16 kHz mono track with ffmpeg…';
    case 'detecting': return 'tinylid is listening for the spoken language…';
    case 'transcribing': return 'Full-context pass with tinyasr. Words appear as sentences finish.';
    case 'saving': return 'Writing the transcript and media to the library…';
    default: return '';
  }
}

function updateProgressFromJob(job) {
  setProgress({
    show: true,
    stage: STAGE_TEXT[job.stage] || STAGE_TEXT[job.status] || 'Working',
    pct: Math.round((job.progress || 0) * 100),
    msg: job.message || stageMessage(job.stage),
  });
}

/* ------------------------------------------------------------- transcribe UI */

function collectOptions() {
  const ctx = state.context;
  const hasCtx = [ctx.title, ctx.caption, ctx.description].some(v => v && v.trim());
  return {
    language: state.options.language || 'auto',
    beam: Number(state.options.beam) || 4,
    paragraph: !!state.options.paragraph,
    autosave: !!state.options.autosave,
    context: hasCtx ? { title: ctx.title.trim(), caption: ctx.caption.trim(), description: ctx.description.trim(), score: Number(ctx.score) || 0 } : null,
  };
}

function refreshTranscribeState() {
  const btn = $('#transcribe-btn');
  const label = $('#transcribe-label');
  const busy = !!state.activeJobId;
  const engOk = !!state.status?.engine?.available;
  let ready = false;
  if (!busy && engOk) {
    if (state.sourceTab === 'upload') ready = !!state.source.file;
    else if (state.sourceTab === 'link') ready = /^https?:\/\/[^\s/]+\.[^\s]+/i.test(state.source.url.trim());
    else ready = false; // record tab starts recording instead
  }
  btn.disabled = !ready;
  label.textContent = busy ? 'Working…' : state.sourceTab === 'link' ? 'Transcribe link' : 'Transcribe';
  $('#new-btn').disabled = busy;
}

/* ------------------------------------------------------------- source: files */

function setFile(file) {
  state.source.file = file || null;
  const box = $('#chosen-file');
  if (!file) {
    box.hidden = true;
    refreshTranscribeState();
    return;
  }
  const ext = (file.name.split('.').pop() || '').toLowerCase();
  const isVideo = ['mp4', 'mov', 'mkv', 'webm', 'avi', 'm4v', '3gp', 'ts', 'flv'].includes(ext) || (file.type || '').startsWith('video/');
  $('#chosen-icon').textContent = isVideo ? '▶' : '♪';
  $('#chosen-name').textContent = file.name;
  $('#chosen-meta').textContent = `${fmtBytes(file.size)}${file.type ? ' · ' + file.type : ''}`;
  box.hidden = false;
  refreshTranscribeState();
}

function switchSourceTab(tab) {
  state.sourceTab = tab;
  for (const btn of $$('.source-tab')) {
    const on = btn.dataset.sourceTab === tab;
    btn.classList.toggle('is-active', on);
    btn.setAttribute('aria-selected', on ? 'true' : 'false');
  }
  for (const pane of $$('.source-pane')) pane.hidden = pane.dataset.sourcePane !== tab;
  refreshTranscribeState();
}

/* --------------------------------------------------------------- recording */

function setRecordWarning(text) {
  const w = $('#rec-warn');
  w.hidden = !text;
  w.textContent = text || '';
}

function updateRecordUI() {
  const rec = state.recording;
  const btn = $('#record-btn');
  btn.classList.toggle('is-recording', rec.active);
  $('#record-label').textContent = rec.active ? 'Stop recording' : 'Start recording';
  $('#rec-level').classList.toggle('is-on', rec.active);
  if (!rec.active) {
    $('#rec-level').style.height = '';
    for (const bar of $$('#rec-level i')) bar.style.height = '4px';
  }
}

function pickRecorderMime() {
  const candidates = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg;codecs=opus'];
  if (!window.MediaRecorder) return '';
  for (const m of candidates) {
    try { if (MediaRecorder.isTypeSupported(m)) return m; } catch { /* ignore */ }
  }
  return '';
}

async function startRecording() {
  setRecordWarning('');
  if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) {
    setRecordWarning('This browser does not support microphone recording. Use Chrome, Safari or Firefox on localhost, or upload a file instead.');
    return;
  }
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
  } catch (e) {
    const msg = e.name === 'NotAllowedError' || e.name === 'SecurityError'
      ? 'Microphone permission was blocked. Allow microphone access for this page in your browser settings and try again.'
      : `Could not open the microphone: ${e.message || e}`;
    setRecordWarning(msg);
    return;
  }
  const mime = pickRecorderMime();
  let recorder;
  try {
    recorder = mime ? new MediaRecorder(stream, { mimeType: mime, audioBitsPerSecond: 128000 }) : new MediaRecorder(stream);
  } catch (e) {
    stream.getTracks().forEach(t => t.stop());
    setRecordWarning(`Could not start recording: ${e.message || e}`);
    return;
  }
  const rec = state.recording;
  rec.active = true;
  rec.recorder = recorder;
  rec.stream = stream;
  rec.chunks = [];
  rec.mime = recorder.mimeType || mime || 'audio/webm';
  rec.startTs = performance.now();

  recorder.addEventListener('dataavailable', (ev) => { if (ev.data && ev.data.size) rec.chunks.push(ev.data); });
  recorder.addEventListener('stop', onRecorderStop);
  recorder.addEventListener('error', (ev) => {
    setRecordWarning(`Recording error: ${ev.error?.message || 'unknown error'}`);
    stopRecording(true);
  });

  try {
    const AC = window.AudioContext || window.webkitAudioContext;
    rec.ctx = new AC();
    const src = rec.ctx.createMediaStreamSource(stream);
    rec.analyser = rec.ctx.createAnalyser();
    rec.analyser.fftSize = 512;
    src.connect(rec.analyser);
    const data = new Uint8Array(rec.analyser.fftSize);
    const bars = $$('#rec-level i');
    const loop = () => {
      if (!state.recording.active || !state.recording.analyser) return;
      state.recording.analyser.getByteTimeDomainData(data);
      let sum = 0;
      for (let i = 0; i < data.length; i++) { const v = (data[i] - 128) / 128; sum += v * v; }
      const rms = Math.sqrt(sum / data.length);
      const level = Math.min(1, rms * 5.5);
      bars.forEach((bar, i) => {
        const f = 0.35 + 0.65 * Math.abs(Math.sin(performance.now() / 140 + i * 0.9));
        bar.style.height = `${Math.round(4 + 22 * level * f)}px`;
      });
      state.recording.raf = requestAnimationFrame(loop);
    };
    rec.raf = requestAnimationFrame(loop);
  } catch { /* level meter is optional */ }

  rec.timer = setInterval(() => {
    const sec = (performance.now() - rec.startTs) / 1000;
    $('#rec-timer').textContent = fmtClock(sec);
    if (sec >= 600) stopRecording(); // 10 minute cap for mic clips
  }, 200);

  recorder.start(250);
  updateRecordUI();
}

function stopRecording(silent = false) {
  const rec = state.recording;
  if (!rec.active) return;
  rec.active = false;
  try { if (rec.recorder && rec.recorder.state !== 'inactive') rec.recorder.stop(); } catch { /* ignore */ }
  clearInterval(rec.timer);
  cancelAnimationFrame(rec.raf);
  if (rec.stream) rec.stream.getTracks().forEach(t => t.stop());
  if (rec.ctx) { try { rec.ctx.close(); } catch { /* ignore */ } }
  rec.analyser = null;
  rec.stream = null;
  updateRecordUI();
  if (silent) setRecordWarning('Recording stopped because of an error.');
}

function onRecorderStop() {
  const rec = state.recording;
  const mime = rec.mime || 'audio/webm';
  const blob = new Blob(rec.chunks, { type: mime });
  rec.chunks = [];
  rec.recorder = null;
  $('#rec-timer').textContent = '00:00';
  if (!blob.size) return;
  const ext = mime.includes('mp4') ? 'm4a' : mime.includes('ogg') ? 'ogg' : 'webm';
  const d = new Date();
  const stamp = `${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}-${pad(d.getHours())}${pad(d.getMinutes())}${pad(d.getSeconds())}`;
  const file = new File([blob], `recording-${stamp}.${ext}`, { type: mime.split(';')[0] });
  switchSourceTab('upload');
  setFile(file);
  toast('Recording ready — press Transcribe', 'ok');
}

/* -------------------------------------------------------------- live display */

function stopMedia() {
  const media = $('#player audio, #player video');
  if (media) { try { media.pause(); } catch { /* ignore */ } }
}

function clearCurrentWord() {
  if (state.currentWordEl) { state.currentWordEl.classList.remove('w--current'); state.currentWordEl = null; }
}

function resetToEmpty({ keepMedia = false } = {}) {
  stopMedia();
  const vm = state.vm;
  if (vm && vm.mode === 'job' && vm.jobId && !keepMedia) {
    // discard unsaved job + its media on the server
    api(`/api/jobs/${vm.jobId}`, { method: 'DELETE' }).catch(() => {});
  }
  state.vm = null;
  state.edit.dirty = false;
  state.words = [];
  clearCurrentWord();
  $('#player').innerHTML = '';
  $('#player').hidden = true;
  $('#result').hidden = true;
  $('#result-empty').hidden = false;
  $('#export-list').hidden = true;
  $('#export-btn').setAttribute('aria-expanded', 'false');
  $('#livebar').hidden = true;
  refreshTranscribeState();
}

function renderWaiting(text) {
  const t = $('#transcript');
  t.innerHTML = '';
  t.append(el('p', { class: 'transcript__waiting' }, text, el('span', { class: 'cursor' })));
}

function setLiveChrome(title, sourceText) {
  $('#result-empty').hidden = true;
  $('#result').hidden = false;
  const titleInput = $('#result-title');
  titleInput.value = title || 'Transcribing…';
  titleInput.disabled = true;
  titleInput.readOnly = true;
  const src = $('#result-source');
  src.innerHTML = '';
  src.textContent = sourceText || '';
  $('#player').hidden = true;
  $('#player').innerHTML = '';
  $('#labels-panel').hidden = true;
  $('#unsaved-panel').hidden = true;
  $('#result-meta').innerHTML = '';
  $('#transcript-paper').hidden = false;
  const live = $('#livebar');
  live.hidden = false;
  live.classList.remove('livebar--error');
  live.innerHTML = '';
  live.append(el('span', { class: 'livebar__pulse' }), el('span', { id: 'livebar-text' }, 'Starting…'));
  $('#new-btn').disabled = true;
  state.words = [];
  clearCurrentWord();
}

function resetDisplayForLive(title, sourceText, waitingText) {
  stopMedia();
  setLiveChrome(title, sourceText);
  renderWaiting(waitingText || 'Waiting for the worker…');
  state.liveKey = '';
}

function renderLiveJob(job) {
  const title = job.title || (job.source?.type === 'url' ? hostOf(job.source.url) : job.source?.name) || 'Transcribing…';
  if (!state.vm || state.vm.mode !== 'live' || state.vm.jobId !== job.id) {
    state.vm = { mode: 'live', jobId: job.id, title };
    resetDisplayForLive(title, job.source?.type === 'url' ? job.source.url : (job.source?.name || 'Uploaded file'), 'Starting…');
  }
  const liveText = stageMessage(job.stage) || job.message || 'Working…';
  if (job.title && $('#result-title').value !== job.title) $('#result-title').value = job.title;
  const live = $('#livebar');
  live.hidden = false;
  live.classList.remove('livebar--error');
  let textNode = $('#livebar-text');
  if (!textNode) {
    live.innerHTML = '';
    textNode = el('span', { id: 'livebar-text' });
    live.append(el('span', { class: 'livebar__pulse' }), textNode);
  }
  textNode.textContent = job.status === 'queued' && job.queue_position > 0
    ? `Waiting in queue — ${job.queue_position} job${job.queue_position > 1 ? 's' : ''} ahead.`
    : liveText;

  // Chips for what is already known
  renderMeta(jobToLiveMetaVM(job));

  // Partial transcript
  const partial = job.partial;
  const pSegs = partial && partial.segments ? partial.segments : [];
  const key = `${pSegs.length}:${partial?.word_count || 0}:${job.stage}`;
  const transcript = $('#transcript');
  if (pSegs.length) {
    if (key !== state.liveKey) {
      state.liveKey = key;
      renderSegments(transcript, pSegs, { interactive: false, live: true, appendCursor: true });
      transcript.scrollTop = transcript.scrollHeight;
    }
  } else if (!transcript.querySelector('.transcript__waiting') || state.liveKey !== `waiting:${job.stage}`) {
    state.liveKey = `waiting:${job.stage}`;
    const waiting = {
      queued: 'Waiting for a worker…',
      downloading: 'Fetching the media from the link…',
      preparing: 'Reading the media and extracting audio…',
      detecting: 'Listening for speech to detect the language…',
      loading_model: 'Loading the model…',
      transcribing: 'Listening for speech…',
      saving: 'Saving…',
    }[job.stage] || 'Waiting for speech…';
    renderWaiting(waiting);
  }
}

function jobToLiveMetaVM(job) {
  return {
    mode: 'live',
    language: job.resolved_language || null,
    languageLabel: job.language_label || null,
    pack: job.pack || null,
    packName: job.pack_name || null,
    duration: job.duration || null,
    beam: job.options?.beam || 4,
    paragraphs: job.options?.paragraph !== false,
    stats: job.partial ? { words: job.partial.word_count } : {},
    detected: null,
    mediaId: null,
  };
}

/* ------------------------------------------------------------------ result */

function entryToVM(entry) {
  const sm = entry.source_meta || {};
  return {
    mode: 'entry',
    id: entry.id,
    jobId: null,
    title: entry.title || 'Untitled transcript',
    sourceType: entry.source_type || '',
    sourceUrl: entry.source_url || '',
    sourceName: entry.source_name || '',
    createdAt: entry.created_at,
    updatedAt: entry.updated_at,
    language: entry.language || '',
    languageLabel: entry.language_label || '',
    pack: entry.model_pack || '',
    packName: entry.model_name || '',
    duration: entry.duration,
    beam: entry.beam,
    paragraphs: !!entry.paragraphs,
    text: entry.transcript || '',
    segments: entry.segments || [],
    words: entry.words || [],
    stats: entry.stats || {},
    detected: sm.detected || null,
    mediaId: entry.media_id || null,
    mediaMime: entry.media_mime || '',
    isVideo: (entry.media_mime || '').startsWith('video/'),
    reaction: entry.reaction || '',
    tags: entry.tags || [],
    notes: entry.notes || '',
  };
}

function jobToVM(job) {
  const r = job.result || {};
  const o = job.options || {};
  const media = job.media || {};
  return {
    mode: 'job',
    id: null,
    jobId: job.id,
    title: job.title || 'Untitled transcript',
    sourceType: job.source?.type || '',
    sourceUrl: job.source?.url || '',
    sourceName: job.source?.name || '',
    createdAt: job.created_at,
    language: r.language || job.resolved_language || '',
    languageLabel: r.language_label || job.language_label || '',
    pack: r.pack || job.pack || '',
    packName: r.pack_name || job.pack_name || '',
    duration: job.duration,
    beam: r.beam || o.beam || 4,
    paragraphs: r.paragraphs !== undefined ? r.paragraphs : o.paragraph !== false,
    text: r.text || '',
    segments: r.segments || [],
    words: r.words || [],
    stats: job.stats || {},
    detected: job.detected || null,
    mediaId: media.media_id || null,
    mediaMime: media.mime || '',
    isVideo: !!media.is_video,
    reaction: '',
    tags: [],
    notes: '',
  };
}

function buildSourceLine(vm) {
  const src = $('#result-source');
  src.innerHTML = '';
  const parts = [];
  if (vm.sourceType === 'url') {
    parts.push(document.createTextNode('Link · '));
    if (vm.sourceUrl && /^https?:\/\//i.test(vm.sourceUrl)) {
      const a = el('a', { href: vm.sourceUrl, target: '_blank', rel: 'noopener noreferrer', title: vm.sourceUrl }, vm.sourceName || hostOf(vm.sourceUrl));
      parts.push(a);
    } else parts.push(document.createTextNode(vm.sourceName || 'link'));
  } else {
    parts.push(document.createTextNode(`File · ${vm.sourceName || 'uploaded media'}`));
  }
  if (vm.createdAt) parts.push(document.createTextNode(` · ${fmtDateLong(vm.createdAt)}`));
  for (const p of parts) src.append(p);
}

function renderMeta(vm) {
  const wrap = $('#result-meta');
  wrap.innerHTML = '';
  const add = (cls, ...kids) => wrap.append(el('span', { class: `meta__chip ${cls}` }, ...kids));
  if (vm.language) {
    add('meta__chip--lang', el('b', { text: vm.language }), vm.languageLabel || '');
  }
  if (vm.packName || vm.pack) {
    add('', 'Model ', el('b', { text: vm.pack || '' }), vm.packName && vm.packName !== vm.pack ? ` · ${vm.packName}` : '');
  }
  if (vm.duration) {
    add('', el('b', { text: fmtClock(vm.duration) }), 'audio');
  }
  const st = vm.stats || {};
  if (st.speed_x) {
    add('meta__chip--hot', el('b', { text: `${st.speed_x}×` }), 'realtime');
  }
  if (st.transcribe_sec) {
    add('', 'took ', el('b', { text: `${st.transcribe_sec}s` }));
  }
  if (st.words) {
    add('', el('b', { text: String(st.words) }), 'words');
  }
  if (vm.beam) add('', 'Beam ', el('b', { text: vm.beam }));
  if (vm.paragraphs) add('meta__chip--teal', 'Paragraphs on');
  if (st.context_used) add('meta__chip--hot', 'Context bias on');
  const det = vm.detected || (st.detected_language ? { lang: st.detected_language, p: st.detected_p } : null);
  if (det && det.lang) {
    add('meta__chip--teal', 'tinylid ', el('b', { text: `${det.lang} ${Math.round((det.p || 0) * 100)}%` }));
  } else if (det && det.fallback) {
    add('meta__chip--warn', 'No speech detected · default language');
  } else if (det && det.error) {
    add('meta__chip--warn', 'Language detection failed');
  }
  wrap.hidden = wrap.children.length === 0;
}

function buildPlayer(vm) {
  const player = $('#player');
  player.innerHTML = '';
  if (!vm.mediaId) {
    player.hidden = true;
    return;
  }
  player.hidden = false;
  const media = document.createElement(vm.isVideo ? 'video' : 'audio');
  media.controls = true;
  media.preload = 'metadata';
  media.src = `/api/media/${encodeURIComponent(vm.mediaId)}`;
  if (vm.isVideo) {
    media.playsInline = true;
    media.setAttribute('playsinline', '');
  }
  const onTime = () => onMediaTime();
  media.addEventListener('timeupdate', onTime);
  media.addEventListener('seeked', onTime);
  media.addEventListener('loadedmetadata', onTime);
  media.addEventListener('ended', () => { clearCurrentWord(); });
  player.append(media);
}

function renderSegments(container, segments, { interactive = false, live = false, appendCursor = false } = {}) {
  container.innerHTML = '';
  if (!segments || !segments.length) {
    if (live) renderWaiting('Listening for speech…');
    else container.append(el('p', { class: 'transcript__waiting' }, 'No speech was recognised in this audio.'));
    return;
  }
  let wordCount = 0;
  segments.forEach((seg, si) => {
    const words = seg.words || [];
    const textWrap = el('span', { class: 'seg__text' });
    words.forEach((w, wi) => {
      if (wi > 0 && !w.join) textWrap.append(document.createTextNode(' '));
      const span = el('span', { class: 'w', text: w.text });
      if (interactive) {
        span.setAttribute('tabindex', '0');
        span.setAttribute('role', 'button');
        span.setAttribute('title', `Play from ${fmtClock(w.start)}`);
        span.addEventListener('click', () => seekTo(w.start));
        span.addEventListener('keydown', (ev) => {
          if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); seekTo(w.start); }
        });
      } else {
        span.classList.add('w--static');
      }
      textWrap.append(span);
      if (interactive) state.words.push({ el: span, start: Number(w.start) || 0, end: Number(w.end) || 0 });
      wordCount++;
    });
    const segEl = el('div', { class: `seg${seg.para_start && si > 0 ? ' seg--para-start' : ''}` },
      el('span', { class: 'seg__time', text: fmtClock(seg.start) }),
      textWrap,
    );
    container.append(segEl);
  });
  if (appendCursor && container.lastElementChild) {
    container.lastElementChild.querySelector('.seg__text')?.append(el('span', { class: 'cursor' }));
  }
  return wordCount;
}

function renderResult(vm) {
  stopMedia();
  state.vm = vm;
  state.words = [];
  clearCurrentWord();
  $('#result-empty').hidden = true;
  $('#result').hidden = false;
  $('#livebar').hidden = true;
  $('#livebar').classList.remove('livebar--error');
  $('#livebar').innerHTML = '';

  const title = $('#result-title');
  title.value = vm.title || 'Untitled transcript';
  title.disabled = vm.mode !== 'entry';
  title.readOnly = vm.mode !== 'entry';
  title.title = vm.mode === 'entry' ? 'Edit the title' : 'Save to library to edit the title';
  buildSourceLine(vm);

  buildPlayer(vm);
  renderMeta(vm);
  $('#transcript-paper').hidden = false;
  $('#transcript').setAttribute('lang', vm.language || 'en');
  renderSegments($('#transcript'), vm.segments, { interactive: !!vm.mediaId });
  $('#transcript').scrollTop = 0;

  if (vm.mode === 'entry') {
    $('#labels-panel').hidden = false;
    $('#unsaved-panel').hidden = true;
    populateEditor(vm);
  } else {
    $('#labels-panel').hidden = true;
    $('#unsaved-panel').hidden = false;
    $('#saved-badge').hidden = true;
    $('#save-state').textContent = '';
  }
  $('#new-btn').disabled = false;
  refreshTranscribeState();
}

/* ------------------------------------------------------------- player sync */

function onMediaTime() {
  const media = $('#player audio, #player video');
  if (!media || !state.words.length) { clearCurrentWord(); return; }
  if (media.paused && media.currentTime < 0.02) { clearCurrentWord(); return; } // stay quiet until play/seek
  const t = media.currentTime;
  // binary search for last word with start <= t + 0.04
  let lo = 0, hi = state.words.length - 1, idx = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (state.words[mid].start <= t + 0.04) { idx = mid; lo = mid + 1; } else hi = mid - 1;
  }
  let cur = null;
  if (idx >= 0) {
    const w = state.words[idx];
    if (t <= w.end + 0.18) cur = w.el;
  }
  if (cur !== state.currentWordEl) {
    if (state.currentWordEl) state.currentWordEl.classList.remove('w--current');
    state.currentWordEl = cur;
    if (cur) {
      cur.classList.add('w--current');
      if (!media.paused) {
        const box = $('#transcript');
        const r = cur.getBoundingClientRect(), br = box.getBoundingClientRect();
        if (r.top < br.top + 8 || r.bottom > br.bottom - 8) {
          cur.scrollIntoView({ block: 'nearest', inline: 'nearest', behavior: isReducedMotion() ? 'auto' : 'smooth' });
        }
      }
    }
  }
}

function seekTo(seconds) {
  const media = $('#player audio, #player video');
  if (!media) return;
  const t = Math.max(0, Number(seconds) || 0);
  try { media.currentTime = Math.min(t + 0.01, Math.max(0, (media.duration || t + 1) - 0.02)); } catch { /* ignore */ }
  media.play().catch(() => {});
}

/* ------------------------------------------------------------- label editor */

function syncReactionButtons() {
  for (const btn of $$('#reaction-buttons .reaction')) {
    btn.setAttribute('aria-pressed', btn.dataset.reaction === state.edit.reaction ? 'true' : 'false');
  }
}

function renderTagChips() {
  const wrap = $('#tag-chips');
  wrap.innerHTML = '';
  for (const tag of state.edit.tags) {
    const chip = el('span', { class: 'tag-chip' }, el('span', { text: tag }),
      el('button', { type: 'button', 'aria-label': `Remove tag ${tag}`, title: 'Remove tag', onclick: () => removeTag(tag) }, '×'));
    wrap.append(chip);
  }
}

function markDirty() {
  if (!state.vm || state.vm.mode !== 'entry') return;
  state.edit.dirty = true;
  $('#save-entry-btn').disabled = false;
  $('#save-state').textContent = 'Unsaved changes';
  $('#saved-badge').hidden = true;
}

function populateEditor(vm) {
  state.edit = {
    title: vm.title || '',
    reaction: vm.reaction || '',
    tags: Array.isArray(vm.tags) ? [...vm.tags] : [],
    notes: vm.notes || '',
    dirty: false,
  };
  $('#result-title').value = state.edit.title;
  $('#result-notes').value = state.edit.notes;
  $('#tag-input').value = '';
  syncReactionButtons();
  renderTagChips();
  $('#save-entry-btn').disabled = true;
  $('#save-state').textContent = 'All changes saved';
  $('#saved-badge').hidden = false;
}

function addTag(raw) {
  const tag = String(raw || '').replace(/[,]/g, '').trim().slice(0, 40);
  if (!tag) return;
  if (state.edit.tags.length >= 20) { toast('Up to 20 tags per transcript', 'info'); return; }
  if (state.edit.tags.includes(tag)) return;
  state.edit.tags.push(tag);
  renderTagChips();
  markDirty();
}

function removeTag(tag) {
  state.edit.tags = state.edit.tags.filter(t => t !== tag);
  renderTagChips();
  markDirty();
}

async function saveEdits() {
  const vm = state.vm;
  if (!vm || vm.mode !== 'entry' || !state.edit.dirty) return;
  const btn = $('#save-entry-btn');
  btn.disabled = true;
  $('#save-state').textContent = 'Saving…';
  try {
    const payload = {
      title: state.edit.title,
      reaction: state.edit.reaction,
      tags: state.edit.tags,
      notes: state.edit.notes,
    };
    const { entry } = await api(`/api/entries/${encodeURIComponent(vm.id)}`, { method: 'PATCH', body: payload });
    const updated = entryToVM(entry);
    updated.mediaId = vm.mediaId; updated.mediaMime = vm.mediaMime; updated.isVideo = vm.isVideo; // keep player intact
    state.vm = updated;
    state.edit.dirty = false;
    $('#save-state').textContent = 'All changes saved';
    $('#saved-badge').hidden = false;
    btn.disabled = true;
    toast('Changes saved', 'ok');
    refreshEntries({ silent: true });
  } catch (e) {
    $('#save-state').textContent = 'Could not save';
    btn.disabled = false;
    toast(e.message, 'err');
  }
}

async function deleteEntry(entryId, title) {
  const ok = window.confirm(`Delete “${title || 'this transcript'}”?\n\nThis removes the saved transcript and its stored media file.`);
  if (!ok) return;
  try {
    await api(`/api/entries/${encodeURIComponent(entryId)}`, { method: 'DELETE' });
    if (state.vm && state.vm.mode === 'entry' && state.vm.id === entryId) resetToEmpty();
    toast('Transcript deleted', 'ok');
    refreshEntries({ silent: true });
  } catch (e) {
    toast(e.message, 'err');
  }
}

/* ------------------------------------------------------------------- library */

function syncLibraryFilters() {
  const { q, language, tag, reaction, tags, languages } = state.library;
  $('#lib-search').value = q;
  const langSel = $('#lib-language');
  const knownLangs = new Set(Array.from(langSel.options).map(o => o.value));
  for (const code of languages) {
    if (code && !knownLangs.has(code)) langSel.append(el('option', { value: code }, code));
  }
  langSel.value = language || '';
  const tagSel = $('#lib-tag');
  tagSel.innerHTML = '';
  tagSel.append(el('option', { value: '' }, 'All tags'));
  for (const t of tags) tagSel.append(el('option', { value: t }, `#${t}`));
  tagSel.value = tag || '';
  $('#lib-reaction').value = reaction || '';
}

async function refreshEntries({ silent = false } = {}) {
  const f = state.library;
  const qs = new URLSearchParams();
  if (f.q) qs.set('q', f.q);
  if (f.language) qs.set('language', f.language);
  if (f.tag) qs.set('tag', f.tag);
  if (f.reaction) qs.set('reaction', f.reaction);
  qs.set('limit', '100');
  try {
    const res = await api(`/api/entries?${qs.toString()}`);
    state.entries = res.items || [];
    state.library.total = res.total || 0;
    state.library.tags = res.tags || [];
    state.library.languages = res.languages || [];
    const stats = res.stats || null;
    if (stats && state.status) state.status.library = stats;
    syncLibraryFilters();
    renderLibrary();
    updateCounts();
  } catch (e) {
    if (!silent) toast(e.message, 'err');
  }
}

function updateCounts() {
  const n = state.status?.library?.entries ?? state.entries.length;
  $('#nav-count').textContent = String(n);
  const st = state.status?.library;
  const sub = $('#library-sub');
  if (st) {
    sub.innerHTML = '';
    sub.append(
      `${st.entries} transcript${st.entries === 1 ? '' : 's'} · ${fmtClock(st.total_duration)} of audio, stored in `,
      el('code', { text: 'data/library.db' }),
      ' on this Mac.',
    );
  }
}

function renderLibrary() {
  const list = $('#library-list');
  const empty = $('#library-empty');
  list.innerHTML = '';
  const f = state.library;
  const filtered = !!(f.q || f.language || f.tag || f.reaction);
  if (!state.entries.length) {
    list.hidden = true;
    empty.hidden = false;
    empty.innerHTML = '';
    if (filtered) {
      empty.append(
        el('h3', { text: 'Nothing matches those filters.' }),
        el('p', { text: 'Try a different search word or clear the filters.' }),
        el('button', { class: 'btn btn--primary btn--sm', type: 'button', onclick: clearLibraryFilters }, 'Clear filters'),
      );
    } else {
      empty.append(
        el('div', { class: 'empty__tape empty__tape--small', 'aria-hidden': 'true' }, el('div', { class: 'empty__wave', id: 'empty-wave-2' })),
        el('h3', { text: 'No saved transcripts yet.' }),
        el('p', { text: 'Transcribe a file, link or recording in the workspace and it will land here.' }),
        el('button', { class: 'btn btn--primary btn--sm', type: 'button', onclick: () => setView('workspace') }, 'Go to workspace'),
      );
      decorateWave($('#empty-wave-2'), 44);
    }
    return;
  }
  empty.hidden = true;
  list.hidden = false;
  for (const entry of state.entries) {
    const d = new Date(entry.created_at);
    const day = pad(d.getDate());
    const month = d.toLocaleString(undefined, { month: 'short' }).toUpperCase();
    const time = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
    const stats = entry.stats || {};
    const meta = [];
    if (entry.language) meta.push(el('span', { class: 'entry__chip entry__chip--lang' }, `${entry.language}${entry.language_label ? ' · ' + entry.language_label : ''}`));
    if (entry.duration) meta.push(el('span', { class: 'entry__chip' }, fmtClock(entry.duration)));
    if (stats.speed_x) meta.push(el('span', { class: 'entry__chip entry__chip--hot' }, `${stats.speed_x}× realtime`));
    if (entry.word_count) meta.push(el('span', { class: 'entry__chip' }, `${entry.word_count} words`));
    if (entry.has_media) meta.push(el('span', { class: 'entry__chip entry__chip--teal' }, entry.media_mime?.startsWith('video/') ? 'video' : 'audio'));
    if (entry.source_type === 'url' && entry.source_url) meta.push(el('span', { class: 'entry__chip', title: entry.source_url }, hostOf(entry.source_url)));
    for (const tag of entry.tags || []) meta.push(el('span', { class: 'entry__tag' }, `#${tag}`));

    const card = el('article', { class: 'entry' },
      el('div', { class: 'entry__date', 'aria-hidden': 'true' },
        el('span', { class: 'entry__day', text: day }),
        el('span', { class: 'entry__month', text: month }),
        el('span', { class: 'entry__time', text: time }),
      ),
      el('div', { class: 'entry__body' },
        el('div', { class: 'entry__top' },
          el('h3', { class: 'entry__title', text: entry.title || 'Untitled transcript' }),
          entry.reaction ? el('span', { class: 'entry__reaction', text: entry.reaction }) : null,
        ),
        el('p', { class: 'entry__snippet', text: entry.snippet || entry.transcript || '' }),
        el('div', { class: 'entry__meta' }, ...meta),
      ),
      el('div', { class: 'entry__actions' },
        el('button', { class: 'entry__btn', type: 'button', onclick: () => openEntry(entry.id) }, 'Open'),
        el('button', { class: 'entry__btn entry__btn--danger', type: 'button', 'aria-label': `Delete ${entry.title || 'transcript'}`, onclick: () => deleteEntry(entry.id, entry.title) }, 'Delete'),
      ),
    );
    list.append(card);
  }
}

function clearLibraryFilters() {
  state.library.q = '';
  state.library.language = '';
  state.library.tag = '';
  state.library.reaction = '';
  syncLibraryFilters();
  refreshEntries();
}

async function openEntry(id) {
  try {
    const { entry } = await api(`/api/entries/${encodeURIComponent(id)}`);
    setView('workspace');
    renderResult(entryToVM(entry));
    window.scrollTo({ top: 0, behavior: 'auto' });
  } catch (e) {
    toast(e.message, 'err');
    refreshEntries({ silent: true });
  }
}

/* ------------------------------------------------------------- job lifecycle */

function stopPolling() {
  if (state.pollTimer) { clearTimeout(state.pollTimer); state.pollTimer = null; }
}

function beginPolling(jobId) {
  stopPolling();
  state.pollFails = 0;
  const tick = async () => {
    if (state.activeJobId !== jobId) return;
    try {
      const { job } = await api(`/api/jobs/${encodeURIComponent(jobId)}`);
      if (state.activeJobId !== jobId) return;
      state.pollFails = 0;
      applyJob(job);
      if (job.status === 'queued' || job.status === 'processing') {
        state.pollTimer = setTimeout(tick, 280);
      }
    } catch (e) {
      if (state.activeJobId !== jobId) return;
      state.pollFails++;
      if (state.pollFails > 8) {
        state.activeJobId = null;
        stopPolling();
        hideProgress();
        refreshTranscribeState();
        showJobError({ error: `Lost contact with the local server: ${e.message}` });
        return;
      }
      state.pollTimer = setTimeout(tick, 800);
    }
  };
  state.pollTimer = setTimeout(tick, 150);
}

function applyJob(job) {
  state.job = job;
  if (job.status === 'queued' || job.status === 'processing') {
    renderLiveJob(job);
    updateProgressFromJob(job);
  } else if (job.status === 'done') {
    finishDone(job);
  } else if (job.status === 'error') {
    finishError(job);
  } else if (job.status === 'cancelled') {
    finishCancelled();
  }
}

async function finishDone(job) {
  stopPolling();
  state.activeJobId = null;
  hideProgress();
  let vm = null;
  if (job.entry_id) {
    try {
      const { entry } = await api(`/api/entries/${encodeURIComponent(job.entry_id)}`);
      vm = entryToVM(entry);
    } catch { /* fall through to job view model */ }
  }
  if (!vm) vm = jobToVM(job);
  renderResult(vm);
  await refreshEntries({ silent: true });
  refreshTranscribeState();
  const st = job.stats || {};
  if (st.total_sec) toast(`Done in ${st.total_sec}s · ${st.speed_x || '—'}× realtime`, 'ok', 4200);
  else toast('Transcription complete', 'ok');
}

function finishError(job) {
  stopPolling();
  state.activeJobId = null;
  hideProgress();
  refreshTranscribeState();
  showJobError(job);
  refreshEntries({ silent: true });
}

function finishCancelled() {
  stopPolling();
  state.activeJobId = null;
  hideProgress();
  resetToEmpty();
  refreshEntries({ silent: true });
  refreshTranscribeState();
  toast('Job cancelled');
}

function showJobError(job) {
  stopMedia();
  state.vm = { mode: 'error' };
  state.words = [];
  clearCurrentWord();
  $('#result-empty').hidden = true;
  $('#result').hidden = false;
  const title = $('#result-title');
  title.disabled = true;
  title.readOnly = true;
  title.value = job.title || (job.source?.type === 'url' ? 'Link transcription' : job.source?.name || 'Transcription');
  const src = $('#result-source');
  src.textContent = job.source?.type === 'url' ? (job.source.url || '') : (job.source?.name || '');
  $('#player').hidden = true;
  $('#player').innerHTML = '';
  $('#result-meta').innerHTML = '';
  $('#result-meta').hidden = true;
  $('#transcript-paper').hidden = true;
  $('#labels-panel').hidden = true;
  $('#unsaved-panel').hidden = true;
  $('#new-btn').disabled = false;
  const live = $('#livebar');
  live.hidden = false;
  live.classList.add('livebar--error');
  live.innerHTML = '';
  const isUrl = job.source?.type === 'url' || /^https?:\/\//i.test(src.textContent || '');
  const hints = isUrl
    ? ['Check that the link opens in a browser without signing in and contains speech.', 'YouTube sometimes needs yt-dlp to be up to date — run scripts/setup.sh again.', 'Direct MP3 / MP4 links work even when yt-dlp cannot handle a site.']
    : ['Check that the file really has an audio track and is one of MP3, WAV, M4A, MP4, MOV, WebM…', `Files must be under the size and duration limits shown on the left.`];
  const errorBox = el('div', { class: 'result-error' },
    el('strong', { text: 'That didn’t work.' }),
    el('p', { text: job.error || 'Unknown error' }),
    el('ul', { class: 'result-error__hints' }, ...hints.map(h => el('li', { text: h }))),
    el('button', { class: 'link-btn', type: 'button', onclick: () => resetToEmpty() }, 'Back to start'),
  );
  live.append(errorBox);
}

async function startUrlFlow(url) {
  state.activeJobId = 'creating';
  refreshTranscribeState();
  state.vm = { mode: 'live', jobId: 'creating', title: hostOf(url) };
  resetDisplayForLive(hostOf(url), url, 'Sending the link to the local server…');
  setProgress({ show: true, stage: 'Queued', pct: 2, msg: 'Creating the job…' });
  let created;
  try {
    created = await api('/api/jobs', { method: 'POST', body: { source: { type: 'url', url }, options: collectOptions() } });
  } catch (e) {
    state.activeJobId = null;
    hideProgress();
    showJobError({ error: e.message, source: { type: 'url', url } });
    refreshTranscribeState();
    return;
  }
  if (state.activeJobId !== 'creating') { // cancelled while creating
    api(`/api/jobs/${created.job.id}`, { method: 'DELETE' }).catch(() => {});
    return;
  }
  state.activeJobId = created.job.id;
  refreshTranscribeState();
  applyJob(created.job);
  beginPolling(created.job.id);
}

function uploadWithProgress(url, file, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    state.uploadXhr = xhr;
    xhr.open('PUT', url);
    xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.upload.onprogress = (ev) => { if (ev.lengthComputable) onProgress(ev.loaded / ev.total); };
    xhr.onload = () => {
      if (state.uploadXhr === xhr) state.uploadXhr = null;
      let data = null;
      try { data = JSON.parse(xhr.responseText); } catch { /* ignore */ }
      if (xhr.status >= 200 && xhr.status < 300 && data && data.ok) resolve(data);
      else reject(new Error((data && data.error) || `Upload failed (HTTP ${xhr.status})`));
    };
    xhr.onerror = () => { if (state.uploadXhr === xhr) state.uploadXhr = null; reject(new Error('Upload failed — is the local server still running?')); };
    xhr.onabort = () => { if (state.uploadXhr === xhr) state.uploadXhr = null; reject(Object.assign(new Error('Upload cancelled'), { cancelled: true })); };
    xhr.send(file);
  });
}

async function startUploadFlow(file) {
  state.activeJobId = 'creating';
  refreshTranscribeState();
  state.vm = { mode: 'live', jobId: 'creating', title: file.name };
  resetDisplayForLive(file.name, `File · ${file.name} (${fmtBytes(file.size)})`, 'Uploading file…');
  setProgress({ show: true, stage: 'Uploading', pct: 0, msg: `${file.name} · ${fmtBytes(file.size)}` });
  let created;
  try {
    created = await api('/api/jobs', { method: 'POST', body: { source: { type: 'upload', filename: file.name }, options: collectOptions() } });
  } catch (e) {
    state.activeJobId = null;
    hideProgress();
    showJobError({ error: e.message, source: { type: 'upload', name: file.name } });
    refreshTranscribeState();
    return;
  }
  if (state.activeJobId !== 'creating') {
    api(`/api/jobs/${created.job.id}`, { method: 'DELETE' }).catch(() => {});
    return;
  }
  state.activeJobId = created.job.id;
  refreshTranscribeState();
  try {
    const res = await uploadWithProgress(created.upload_url, file, (p) => {
      setProgress({ show: true, stage: 'Uploading', pct: 3 + p * 37, msg: `Sending ${file.name} to the local server… ${Math.round(p * 100)}%` });
    });
    if (state.activeJobId !== created.job.id) return;
    applyJob(res.job);
    beginPolling(created.job.id);
  } catch (e) {
    if (e.cancelled) return;
    if (state.activeJobId !== created.job.id) return;
    state.activeJobId = null;
    hideProgress();
    refreshTranscribeState();
    api(`/api/jobs/${created.job.id}`, { method: 'DELETE' }).catch(() => {});
    showJobError({ error: e.message, source: { type: 'upload', name: file.name } });
  }
}

async function startTranscribe() {
  if (state.activeJobId) return;
  const tab = state.sourceTab;
  if (tab === 'upload') {
    if (!state.source.file) { toast('Choose or drop a file first', 'info'); return; }
    await startUploadFlow(state.source.file);
  } else if (tab === 'link') {
    const url = state.source.url.trim();
    if (!/^https?:\/\/[^\s/]+\.[^\s]+/i.test(url)) { toast('Paste a full http(s) link first', 'info'); return; }
    await startUrlFlow(url);
  }
}

async function cancelActiveJob() {
  const id = state.activeJobId;
  if (!id) return;
  state.activeJobId = null;
  stopPolling();
  if (state.uploadXhr) {
    try { state.uploadXhr.abort(); } catch { /* ignore */ }
    state.uploadXhr = null;
  }
  if (id !== 'creating') {
    try { await api(`/api/jobs/${encodeURIComponent(id)}`, { method: 'DELETE' }); } catch { /* ignore */ }
  }
  hideProgress();
  resetToEmpty();
  refreshTranscribeState();
  refreshEntries({ silent: true });
  toast('Job cancelled');
}

async function saveUnsavedJob() {
  const vm = state.vm;
  if (!vm || vm.mode !== 'job' || !vm.jobId) return;
  const btn = $('#save-unsaved-btn');
  btn.disabled = true;
  try {
    const { entry } = await api('/api/entries', { method: 'POST', body: { job_id: vm.jobId } });
    renderResult(entryToVM(entry));
    await refreshEntries({ silent: true });
    toast('Saved to library', 'ok');
  } catch (e) {
    btn.disabled = false;
    toast(e.message, 'err');
  }
}

/* ------------------------------------------------------------ exports / copy */

function currentExportData() {
  const vm = state.vm;
  if (!vm || !vm.text && !(vm.segments && vm.segments.length)) return null;
  return vm;
}

function exportPayload(format) {
  const vm = currentExportData();
  if (!vm) return null;
  const title = vm.title || 'Untitled transcript';
  const segs = vm.segments || [];
  if (format === 'txt') {
    return {
      filename: `${safeFilename(title)}.txt`,
      mime: 'text/plain;charset=utf-8',
      content: `${title}\n${'='.repeat(Math.min(72, Math.max(12, title.length)))}\n\n${vm.text || ''}\n`,
    };
  }
  if (format === 'srt') {
    const blocks = segs.map((s, i) => `${i + 1}\n${fmtSubtitleTime(s.start, ',')} --> ${fmtSubtitleTime(s.end, ',')}\n${s.text || ''}\n`);
    return { filename: `${safeFilename(title)}.srt`, mime: 'application/x-subrip;charset=utf-8', content: blocks.join('\n') };
  }
  if (format === 'vtt') {
    const blocks = segs.map((s) => `${fmtSubtitleTime(s.start, '.')} --> ${fmtSubtitleTime(s.end, '.')}\n${s.text || ''}\n`);
    return { filename: `${safeFilename(title)}.vtt`, mime: 'text/vtt;charset=utf-8', content: `WEBVTT\n\n${blocks.join('\n')}` };
  }
  if (format === 'json') {
    const data = {
      title,
      source: { type: vm.sourceType, url: vm.sourceUrl || null, name: vm.sourceName || null },
      language: vm.language, language_label: vm.languageLabel,
      model: { pack: vm.pack, name: vm.packName },
      duration_sec: vm.duration, beam: vm.beam, paragraphs: vm.paragraphs,
      text: vm.text || '',
      segments: segs.map(s => ({ start: s.start, end: s.end, text: s.text, para_start: !!s.para_start })),
      words: vm.words || [],
      stats: vm.stats || {},
      detected_language: vm.detected || null,
      exported_at: new Date().toISOString(),
    };
    return { filename: `${safeFilename(title)}.json`, mime: 'application/json;charset=utf-8', content: JSON.stringify(data, null, 2) };
  }
  return null;
}

function downloadText(filename, content, mime) {
  const blob = new Blob([content], { type: mime || 'text/plain;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = el('a', { href: url, download: filename, style: 'display:none' });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1500);
}

async function copyTranscript() {
  const vm = currentExportData();
  if (!vm) return;
  const text = vm.text || '';
  try {
    if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(text);
    else throw new Error('no clipboard');
    toast('Transcript copied', 'ok');
  } catch {
    const ta = el('textarea', { style: 'position:fixed;left:-9999px;top:0' });
    ta.value = text;
    document.body.append(ta);
    ta.select();
    let ok = false;
    try { ok = document.execCommand('copy'); } catch { ok = false; }
    ta.remove();
    toast(ok ? 'Transcript copied' : 'Could not copy — select the text manually', ok ? 'ok' : 'err');
  }
}

/* ---------------------------------------------------------------- event wiring */

function bindEvents() {
  // navigation
  for (const btn of $$('[data-nav]')) {
    btn.addEventListener('click', (ev) => {
      if (btn.tagName === 'A') ev.preventDefault();
      setView(btn.dataset.nav);
    });
  }

  // source tabs
  for (const btn of $$('.source-tab')) btn.addEventListener('click', () => switchSourceTab(btn.dataset.sourceTab));

  // upload: file input + dropzone
  const fileInput = $('#file-input');
  const dropzone = $('#dropzone');
  dropzone.addEventListener('click', () => fileInput.click());
  dropzone.addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); fileInput.click(); }
  });
  fileInput.addEventListener('change', () => {
    const f = fileInput.files && fileInput.files[0];
    if (f) setFile(f);
    fileInput.value = '';
  });
  for (const evName of ['dragenter', 'dragover']) {
    dropzone.addEventListener(evName, (ev) => { ev.preventDefault(); ev.stopPropagation(); dropzone.classList.add('is-drag'); });
  }
  for (const evName of ['dragleave', 'dragend']) {
    dropzone.addEventListener(evName, (ev) => { ev.preventDefault(); dropzone.classList.remove('is-drag'); });
  }
  dropzone.addEventListener('drop', (ev) => {
    ev.preventDefault();
    ev.stopPropagation();
    dropzone.classList.remove('is-drag');
    const f = ev.dataTransfer?.files?.[0];
    if (f) setFile(f);
  });
  window.addEventListener('dragover', (ev) => { if (ev.dataTransfer?.types?.includes('Files')) ev.preventDefault(); });
  window.addEventListener('drop', (ev) => { if (ev.dataTransfer?.files?.length) ev.preventDefault(); });
  $('#chosen-remove').addEventListener('click', () => setFile(null));

  for (const btn of $$('[data-sample]')) {
    btn.addEventListener('click', async () => {
      try {
        const url = btn.dataset.sample;
        const res = await fetch(url.startsWith('/') ? url : `/${url}`);
        if (!res.ok) throw new Error('Sample not found');
        const blob = await res.blob();
        const name = url.split('/').pop();
        switchSourceTab('upload');
        setFile(new File([blob], name, { type: 'audio/wav' }));
        toast('Sample loaded — press Transcribe', 'ok');
      } catch (e) {
        toast(`Could not load the sample: ${e.message}`, 'err');
      }
    });
  }

  // link
  const urlInput = $('#url-input');
  const syncUrl = () => {
    state.source.url = urlInput.value;
    const v = urlInput.value.trim();
    const box = $('#chosen-url');
    if (v) {
      box.hidden = false;
      $('#chosen-url-text').textContent = v.length > 68 ? `${v.slice(0, 65)}…` : v;
    } else box.hidden = true;
    refreshTranscribeState();
  };
  urlInput.addEventListener('input', syncUrl);
  urlInput.addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter' && !$('#transcribe-btn').disabled) { ev.preventDefault(); startTranscribe(); }
  });
  $('#url-paste').addEventListener('click', async () => {
    try {
      const text = await navigator.clipboard.readText();
      if (text) { urlInput.value = text.trim(); syncUrl(); }
      else toast('Clipboard is empty', 'info');
    } catch {
      urlInput.focus();
      toast('Paste with ⌘V / Ctrl+V — the browser blocked clipboard access', 'info', 4200);
    }
  });
  for (const chip of $$('[data-example-url]')) {
    chip.addEventListener('click', () => { urlInput.value = chip.dataset.exampleUrl; syncUrl(); urlInput.focus(); });
  }
  $('#chosen-url-remove').addEventListener('click', () => { urlInput.value = ''; syncUrl(); urlInput.focus(); });

  // record
  $('#record-btn').addEventListener('click', () => {
    if (state.recording.active) stopRecording(); else startRecording();
  });

  // options
  $('#opt-language').addEventListener('change', (ev) => { state.options.language = ev.target.value; });
  $('#opt-beam').addEventListener('change', (ev) => { state.options.beam = Number(ev.target.value) || 4; });
  $('#opt-paragraph').addEventListener('change', (ev) => { state.options.paragraph = ev.target.checked; });
  $('#opt-autosave').addEventListener('change', (ev) => { state.options.autosave = ev.target.checked; });
  const bindCtx = (id, key) => $(id).addEventListener('input', (ev) => { state.context[key] = ev.target.value; });
  bindCtx('#ctx-title', 'title');
  bindCtx('#ctx-caption', 'caption');
  bindCtx('#ctx-description', 'description');
  $('#ctx-score').addEventListener('input', (ev) => {
    state.context.score = Number(ev.target.value);
    $('#ctx-score-out').textContent = Number(ev.target.value).toFixed(1);
  });

  // transcribe / cancel
  $('#transcribe-btn').addEventListener('click', startTranscribe);
  $('#cancel-btn').addEventListener('click', cancelActiveJob);

  // result actions
  $('#copy-btn').addEventListener('click', copyTranscript);
  $('#new-btn').addEventListener('click', () => { if (!state.activeJobId) resetToEmpty(); });
  const exportBtn = $('#export-btn');
  const exportList = $('#export-list');
  const closeMenu = () => { exportList.hidden = true; exportBtn.setAttribute('aria-expanded', 'false'); };
  exportBtn.addEventListener('click', (ev) => {
    ev.stopPropagation();
    const open = exportList.hidden;
    exportList.hidden = !open;
    exportBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
  });
  document.addEventListener('click', (ev) => {
    if (!exportList.hidden && !ev.target.closest('#export-menu')) closeMenu();
  });
  document.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape') closeMenu();
  });
  for (const btn of $$('#export-list [data-export]')) {
    btn.addEventListener('click', () => {
      const payload = exportPayload(btn.dataset.export);
      closeMenu();
      if (!payload) { toast('Nothing to export yet', 'info'); return; }
      downloadText(payload.filename, payload.content, payload.mime);
      toast(`Exported ${payload.filename}`, 'ok');
    });
  }

  // title / labels editor
  $('#result-title').addEventListener('input', (ev) => {
    if (!state.vm || state.vm.mode !== 'entry') return;
    state.edit.title = ev.target.value;
    markDirty();
  });
  $('#result-notes').addEventListener('input', (ev) => {
    state.edit.notes = ev.target.value;
    markDirty();
  });
  for (const btn of $$('#reaction-buttons .reaction')) {
    btn.addEventListener('click', () => {
      if (!state.vm || state.vm.mode !== 'entry') return;
      const r = btn.dataset.reaction;
      state.edit.reaction = state.edit.reaction === r ? '' : r;
      syncReactionButtons();
      markDirty();
    });
  }
  const tagInput = $('#tag-input');
  tagInput.addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter' || ev.key === ',') {
      ev.preventDefault();
      addTag(tagInput.value);
      tagInput.value = '';
    } else if (ev.key === 'Backspace' && !tagInput.value && state.edit.tags.length) {
      state.edit.tags.pop();
      renderTagChips();
      markDirty();
    }
  });
  tagInput.addEventListener('blur', () => {
    if (tagInput.value.trim()) { addTag(tagInput.value); tagInput.value = ''; }
  });
  $('#save-entry-btn').addEventListener('click', saveEdits);
  $('#delete-entry-btn').addEventListener('click', () => {
    if (state.vm && state.vm.mode === 'entry') deleteEntry(state.vm.id, state.edit.title || state.vm.title);
  });
  $('#save-unsaved-btn').addEventListener('click', saveUnsavedJob);
  $('#discard-btn').addEventListener('click', () => { if (!state.activeJobId) resetToEmpty(); });

  // library filters
  const libSearch = $('#lib-search');
  libSearch.addEventListener('input', () => {
    clearTimeout(state.debounce.search);
    state.debounce.search = setTimeout(() => {
      state.library.q = libSearch.value.trim();
      refreshEntries();
    }, 240);
  });
  $('#lib-language').addEventListener('change', (ev) => { state.library.language = ev.target.value; refreshEntries(); });
  $('#lib-tag').addEventListener('change', (ev) => { state.library.tag = ev.target.value; refreshEntries(); });
  $('#lib-reaction').addEventListener('change', (ev) => { state.library.reaction = ev.target.value; refreshEntries(); });

  // keyboard shortcut: Cmd/Ctrl+Enter triggers transcribe when ready
  document.addEventListener('keydown', (ev) => {
    if ((ev.metaKey || ev.ctrlKey) && ev.key === 'Enter') {
      const btn = $('#transcribe-btn');
      if (!btn.disabled) { ev.preventDefault(); startTranscribe(); }
    }
  });
}

/* ----------------------------------------------------------------------- init */

async function init() {
  decorateWave($('#empty-wave'), 64);
  decorateWave($('#empty-wave-2'), 44);
  bindEvents();
  updateRecordUI();
  try {
    const status = await api('/api/status');
    applyStatus(status);
  } catch (e) {
    toast(e.message, 'err', 6000);
  }
  await refreshEntries({ silent: true });
  state.initDone = true;
}

init();
