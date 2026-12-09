'use strict';
/* ------------------------------------------------------------------ utils */
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
async function api(path, opts = {}) {
  const o = { ...opts, headers: { ...(opts.headers || {}) } };
  if (o.body && typeof o.body !== 'string') { o.body = JSON.stringify(o.body); o.headers['Content-Type'] = 'application/json'; }
  const r = await fetch(path, o);
  const ct = r.headers.get('content-type') || '';
  const data = ct.includes('json') ? await r.json() : await r.text();
  if (!r.ok) throw new Error((data && data.detail) ? (typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail)) : `HTTP ${r.status}`);
  return data;
}
const fmtSize = n => { if (n == null) return ''; n = +n; const u = ['B', 'KB', 'MB', 'GB', 'TB']; let i = 0; while (Math.abs(n) >= 1024 && i < 4) { n /= 1024; i++; } return (i ? n.toFixed(n < 10 ? 2 : 1) : n) + ' ' + u[i]; };
const fmtDur = s => { if (!s && s !== 0) return ''; s = Math.round(s); const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = s % 60; return h ? `${h}:${String(m).padStart(2, '0')}:${String(x).padStart(2, '0')}` : `${m}:${String(x).padStart(2, '0')}`; };
const fmtKbps = k => k == null ? '' : k >= 1000 ? (k / 1000).toFixed(k >= 10000 ? 0 : 1) + ' Mb/s' : k + ' kb/s';
const fmtTime = t => t ? new Date(t * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : '';
const fmtPct = (a, b) => b ? (100 * (1 - a / b)).toFixed(1) + '%' : '';
const base = p => p.split('/').pop();
const dirn = p => p.slice(0, p.lastIndexOf('/'));
const res = f => f.height ? (f.height >= 2000 ? '4K' : f.height >= 1400 ? '1440p' : f.height >= 1000 ? '1080p' : f.height >= 700 ? '720p' : f.height + 'p') : '';
const STATUS_LABEL = { convert: 'To convert', converted: 'Converted', skip: 'Skip', unknown: 'Probing…', failed: 'Failed', error: 'Error', queued: 'Queued', running: 'Converting', protected: '🔒 Protected', active: 'Already queued', no_gain: 'Kept original', done: 'Done', skipped: 'Skipped', cancelled: 'Cancelled' };
const badge = (s, title = '') => `<span class="badge b-${esc(s)}" title="${esc(title)}">${esc(STATUS_LABEL[s] || s)}</span>`;
function toast(msg, kind = '') { const d = document.createElement('div'); d.className = kind; d.textContent = msg; $('#toast').append(d); setTimeout(() => d.remove(), kind === 'err' ? 8000 : 4000); }
const fail = e => toast(e.message || String(e), 'err');
function modal(html, wide = false) { $('#modalBox').className = 'box' + (wide ? ' wide' : ''); $('#modalBox').innerHTML = html; $('#modal').classList.remove('hidden'); return $('#modalBox'); }
function closeModal() { $('#modal').classList.add('hidden'); $('#modalBox').innerHTML = ''; }
$('#modal').addEventListener('mousedown', e => { if (e.target.id === 'modal') closeModal(); });
const debounce = (fn, ms = 250) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };
const CODEC_COLORS = { hevc: '#22c55e', h264: '#3b82f6', mpeg4: '#f59e0b', vc1: '#ef4444', wmv3: '#ef4444', mpeg2video: '#a78bfa', av1: '#14b8a6', vp9: '#ec4899', unknown: '#475569', error: '#7f1d1d' };

/* ------------------------------------------------------------------ state */
const S = { presets: [], defaults: null, defaultPreset: null, settings: null, roots: [], status: null, tab: 'dash' };
const presetName = id => (S.presets.find(p => p.id === id) || {}).name || id;
function fillPresetSelect(sel, value) {
  sel.innerHTML = S.presets.map(p => `<option value="${esc(p.id)}">${esc(p.name)}${p.id === S.defaultPreset ? ' ★' : ''}</option>`).join('');
  sel.value = value || S.defaultPreset;
}
async function loadPresets() {
  const r = await api('/api/presets');
  S.presets = r.presets; S.defaults = r.defaults; S.defaultPreset = r.default;
  for (const id of ['#dashPreset', '#libPreset', '#sDefault']) fillPresetSelect($(id), $(id).value && S.presets.some(p => p.id === $(id).value) ? $(id).value : S.defaultPreset);
}

/* ------------------------------------------------------------------ tabs */
function showTab(t, push = true) {
  S.tab = t;
  $$('#tabs button').forEach(b => b.classList.toggle('active', b.dataset.tab === t));
  $$('.tab').forEach(s => s.classList.toggle('active', s.id === 'tab-' + t));
  if (push) history.replaceState(null, '', '#' + t + (t === 'lib' && L.path ? '?' + encodeURIComponent(L.path) : ''));
  $('#selbar').classList.toggle('hidden', t !== 'lib' || !L.sel.size);
  ({ dash: loadDash, lib: () => L.path ? libLoad(L.path) : null, queue: loadQueue, hist: () => loadHist(true), presets: renderPresets, logs: loadLogs, settings: loadSettings }[t] || (() => { }))();
}
$('#tabs').addEventListener('click', e => { const b = e.target.closest('button'); if (b) showTab(b.dataset.tab); });

/* ------------------------------------------------------------------ live status */
let lastCounts = '';
async function pollStatus() {
  try {
    const s = await api('/api/status');
    S.status = s;
    const c = s.counts || {};
    $('#qcount').textContent = (c.queued || 0) + (c.running || 0); $('#qcount').classList.toggle('hidden', !((c.queued || 0) + (c.running || 0)));
    $('#fcount').textContent = c.failed || 0; $('#fcount').classList.toggle('hidden', !c.failed);
    const dot = $('#livedot'); dot.className = 'dot';
    const r = s.running[0];
    let txt;
    if (r) { dot.classList.add('running'); txt = `${(r.live && r.live.percent) || 0}% · ${base(r.path)}${s.running.length > 1 ? ` (+${s.running.length - 1})` : ''}`; }
    else if (s.state === 'paused') { dot.classList.add('paused'); txt = `Paused · ${c.queued || 0} queued`; }
    else if (s.state.startsWith('waiting')) { dot.classList.add('waiting'); txt = `${s.state} · ${c.queued || 0} queued`; }
    else txt = c.queued ? `${c.queued} queued` : 'Idle';
    if (s.scan.active) txt += ` · scanning ${s.scan.seen}`;
    $('#livetext').textContent = txt;
    $('#livebar').classList.toggle('hidden', !r);
    if (r) $('#livebar i').style.width = ((r.live && r.live.percent) || 0) + '%';
    $('#pausebtn').textContent = s.paused ? 'Resume' : 'Pause';
    $('#pausebtn').classList.toggle('primary', !!s.paused);
    if (S.tab === 'queue') renderRunning();
    if (S.tab === 'dash') renderDashQueue();
    if (S.tab === 'lib') libStatusTick(s);
    const key = JSON.stringify([c, s.running.map(x => x.id)]);
    if (key !== lastCounts) { if (lastCounts && S.tab === 'queue') loadQueue(); if (lastCounts && S.tab === 'lib' && L.path) libLoad(L.path, true); lastCounts = key; }
  } catch (e) { $('#livetext').textContent = 'offline'; }
  setTimeout(pollStatus, S.status && S.status.running.length ? 1500 : 3000);
}
$('#pausebtn').addEventListener('click', async e => { e.stopPropagation(); await api('/api/queue/' + (S.status && S.status.paused ? 'resume' : 'pause'), { method: 'POST' }).catch(fail); });
$('#livechip').addEventListener('click', () => showTab('queue'));

/* ------------------------------------------------------------------ dashboard */
async function loadDash(refresh = 0) {
  try {
    const [st, sys] = await Promise.all([api(`/api/stats?preset=${encodeURIComponent($('#dashPreset').value)}&refresh=${refresh}`), api('/api/system')]);
    $('#dashUpdated').textContent = 'updated ' + new Date(st.time * 1000).toLocaleTimeString();
    $('#dashRoots').innerHTML = st.roots.map(r => {
      const codecs = Object.entries(r.codecs).sort((a, b) => b[1] - a[1]);
      const stack = codecs.map(([k, n]) => `<i style="width:${100 * n / (r.files || 1)}%;background:${CODEC_COLORS[k] || '#64748b'}" title="${esc(k)}: ${n}"></i>`).join('');
      const used = r.total ? 100 * (1 - r.free / r.total) : 0;
      return `<div class="card">
        <div class="row between"><h3>${esc(r.name)} <span class="muted small mono">${esc(r.path)}</span></h3>
          <div class="row gap"><button class="btn sm" data-open="${esc(r.path)}">Browse</button><button class="btn sm" data-scan="${esc(r.path)}">🔍 Scan</button></div></div>
        <div class="kpis">
          <div class="kpi"><b>${r.files.toLocaleString()}</b><span>videos (${fmtSize(r.bytes)})</span></div>
          <div class="kpi"><b>${r.files ? Math.round(100 * r.hevc / r.files) : 0}%</b><span>already H.265</span></div>
          <div class="kpi"><b class="${r.todo ? 'warn' : 'ok'}">${r.todo.toLocaleString()}</b><span>to convert (${fmtSize(r.todo_bytes)})</span></div>
          <div class="kpi"><b>~${fmtSize(Math.max(0, r.todo_bytes - r.est_out))}</b><span>estimated savings</span></div>
          <div class="kpi"><b>${r.converted.toLocaleString()}</b><span>converted by Xcode</span></div>
          <div class="kpi" title="${r.saved_n.toLocaleString()} conversions: ${fmtSize(r.saved_src)} before → ${fmtSize(r.saved_out)} after"><b class="ok">${fmtSize(r.saved_src - r.saved_out)}</b><span>saved${r.saved_src ? ` (${fmtPct(r.saved_out, r.saved_src)}) · ${fmtSize(r.saved_src)} → ${fmtSize(r.saved_out)}` : ''}</span></div>
          ${r.errors ? `<div class="kpi"><b class="err">${r.errors}</b><span>unreadable files</span></div>` : ''}
        </div>
        <div class="stack">${stack}</div>
        <div class="legend">${codecs.slice(0, 8).map(([k, n]) => `<span><i style="background:${CODEC_COLORS[k] || '#64748b'}"></i>${esc(k)} ${n}</span>`).join('')}</div>
        ${r.total ? `<div class="row gap mt small"><span class="muted">Disk</span><div class="bar disk grow"><i style="width:${used}%;${used > 92 ? 'background:var(--err)' : ''}"></i></div><span class="muted">${fmtSize(r.free)} free of ${fmtSize(r.total)}</span></div>` : ''}
        ${!r.files ? `<div class="hint mt">No files probed yet. Press Scan to read the whole library (it runs in the background).</div>` : ''}
        ${r.todo ? `<button class="btn sm primary mt" data-queueall="${esc(r.path)}">Queue all ${r.todo.toLocaleString()} to convert…</button>` : ''}
      </div>`;
    }).join('') || '<div class="card empty">No media folders mounted. Mount them at /media, /media0 …</div>';
    const h = st.converted;
    $('#dashConv').innerHTML = `<div class="kpi"><b>${h.n.toLocaleString()}</b><span>files</span></div>
      <div class="kpi"><b class="ok">${fmtSize(h.s - h.o)}</b><span>space saved</span></div>
      <div class="kpi"><b>${h.s ? fmtPct(h.o, h.s) : '–'}</b><span>average reduction</span></div>
      <div class="kpi"><b>${h.e && h.d ? (h.d / h.e).toFixed(1) + '×' : '–'}</b><span>avg speed (realtime)</span></div>
      <div class="kpi"><b class="${st.failed ? 'err' : ''}">${st.failed}</b><span>failed jobs</span></div>`;
    const days = {}; st.daily.forEach(d => days[d.day] = d);
    const arr = []; for (let i = 29; i >= 0; i--) { const d = new Date(Date.now() - i * 864e5); const k = d.toLocaleDateString('en-CA'); arr.push([k, days[k]]); }
    const max = Math.max(1, ...arr.map(([, d]) => d ? d.saved : 0));
    $('#dashSpark').innerHTML = arr.map(([k, d]) => `<i style="height:${d ? Math.max(3, 100 * d.saved / max) : 0}%" title="${k}: ${d ? d.n + ' files, ' + fmtSize(d.saved) + ' saved' : 'nothing'}"></i>`).join('');
    $('#dashSparkHint').textContent = st.daily.length ? `Best day: ${fmtSize(max)}` : 'Nothing converted in the last 30 days.';
    const hwi = sys.hardware, act = hwInUse(hwi);
    const bad = !hwi.time ? '' : !act.length ? 'No encoder is working, so conversions will fail. See Settings → Hardware.'
      : act.every(e => e.kind === 'cpu') ? `No working GPU was found, so Xcode encodes in software on the CPU (much slower). To use a GPU, pass it into the container (<code>/dev/dri</code> for Intel/AMD, the NVIDIA runtime for NVIDIA), restart, and check Settings → Hardware.` : '';
    $('#sysWarn').innerHTML = bad ? '⚠️ ' + bad : ''; $('#sysWarn').classList.toggle('hidden', !bad);
    $('#dashSys').innerHTML = `<div>${esc(sys.ffmpeg)}</div>` + (!hwi.time ? '<div class="muted">Detecting hardware…</div>'
      : act.map(e => `<div>${e.kind === 'cpu' ? '🧠' : '⚡'} <span class="ok">${esc(e.name)}</span> <span class="muted">${esc(e.detail || '')}</span></div>`).join(''));
    renderDashQueue();
  } catch (e) { fail(e); }
}
function renderDashQueue() {
  const s = S.status; if (!s) return;
  const c = s.counts || {};
  const r = s.running.map(j => `<div class="mt"><div class="row between small"><span class="ellip">${esc(base(j.path))}</span><span>${(j.live && j.live.percent) || 0}%</span></div><div class="bar"><i style="width:${(j.live && j.live.percent) || 0}%"></i></div></div>`).join('');
  $('#dashQueue').innerHTML = `<div class="kpis" style="margin-top:0">
    <div class="kpi"><b>${c.queued || 0}</b><span>queued (${fmtSize(s.queued_bytes)})</span></div>
    <div class="kpi"><b>${c.done || 0}</b><span>done</span></div>
    <div class="kpi"><b class="${c.failed ? 'err' : ''}">${c.failed || 0}</b><span>failed</span></div>
    <div class="kpi"><b>${(c.skipped || 0) + (c.no_gain || 0)}</b><span>skipped / kept</span></div></div>
    <div class="small muted">State: ${esc(s.state)}${s.scan.active ? ` · scanning ${esc(s.scan.path)} (${s.scan.seen} found, ${s.scan.probed} probed)` : ''}</div>${r}`;
}
$('#dashPreset').addEventListener('change', () => loadDash(1));
$('#dashRefresh').addEventListener('click', () => loadDash(1));
$('#dashRoots').addEventListener('click', async e => {
  const b = e.target.closest('button'); if (!b) return;
  if (b.dataset.open) { L.path = b.dataset.open; showTab('lib'); }
  if (b.dataset.scan) startScan(b.dataset.scan);
  if (b.dataset.queueall) openQueueDialog([b.dataset.queueall], $('#dashPreset').value);
});
async function startScan(path) {
  try { await api('/api/scan', { method: 'POST', body: { path } }); toast('Scan started: ' + path + '. It runs in the background.', 'ok'); }
  catch (e) { fail(e); }
}

/* ------------------------------------------------------------------ library */
const L = { path: null, data: null, rows: [], sel: new Set(), anchor: null, sortK: 'name', sortDir: 1, focus: null };
async function libLoad(path, quiet = false) {
  try {
    const d = await api(`/api/browse?path=${encodeURIComponent(path)}&preset=${encodeURIComponent($('#libPreset').value)}`);
    if (L.path !== d.path) { L.sel.clear(); L.anchor = null; L.focus = null; }
    L.path = d.path; L.data = d;
    if (S.tab === 'lib') history.replaceState(null, '', '#lib?' + encodeURIComponent(d.path));
    localStorage.lastPath = d.path;
    renderRoots(); renderCrumbs(); renderFiles();
    $('#probeHint').textContent = d.probing ? `probing ${d.probing} file(s)…` : '';
    if (d.probing) { clearTimeout(L.reprobeT); L.reprobeT = setTimeout(() => S.tab === 'lib' && L.path === d.path && libLoad(d.path, true), 2500); }
    if (L.focus && !quiet) showDetail(L.focus);
  } catch (e) { if (!quiet) fail(e); }
}
function libStatusTick(s) {
  if (s.scan.active && L.path && s.scan.path && L.path.startsWith(s.scan.path)) $('#probeHint').textContent = `scanning… ${s.scan.seen} found, ${s.scan.probed} probed`;
}
function renderRoots() {
  $('#rootSeg').innerHTML = S.roots.map(r => `<button data-p="${esc(r.path)}" class="${L.data && L.data.root === r.path ? 'active' : ''}" title="${esc(r.path)}${r.free != null ? ' · ' + fmtSize(r.free) + ' free' : ''}">${esc(r.name)}</button>`).join('');
}
$('#rootSeg').addEventListener('click', e => { const b = e.target.closest('button'); if (b) libLoad(b.dataset.p); });
function renderCrumbs() {
  const d = L.data; const root = d.root; const rel = d.path.slice(root.length).split('/').filter(Boolean);
  let acc = root;
  const parts = [`<a data-p="${esc(root)}">${esc(root)}</a>`];
  for (const seg of rel) { acc += '/' + seg; parts.push(`<span class="sep">/</span><a data-p="${esc(acc)}">${esc(seg)}</a>`); }
  $('#crumbs').innerHTML = parts.join('');
}
$('#crumbs').addEventListener('click', e => { const a = e.target.closest('a'); if (a) libLoad(a.dataset.p); });

function visibleRows() {
  const d = L.data; if (!d) return [];
  const q = $('#libFilter').value.trim().toLowerCase();
  const st = $('#libStatus').value; const sts = st ? st.split(',') : null;
  let dirs = d.dirs.filter(x => !q || x.name.toLowerCase().includes(q));
  if (sts) dirs = dirs.filter(x => sts.includes('convert') ? x.todo : true);
  let files = d.files.filter(f => (!q || f.name.toLowerCase().includes(q)) && (!sts || sts.includes(f.status)));
  const k = L.sortK, dir = L.sortDir;
  const cmp = (a, b) => { let x = a[k], y = b[k]; if (k === 'name') return dir * x.localeCompare(y, undefined, { numeric: true, sensitivity: 'base' }); x = x ?? -1; y = y ?? -1; return dir * (x > y ? 1 : x < y ? -1 : 0); };
  files.sort(cmp);
  dirs.sort((a, b) => k === 'size' ? dir * ((a.bytes || 0) - (b.bytes || 0)) : a.name.localeCompare(b.name, undefined, { numeric: true, sensitivity: 'base' }));
  return [...dirs, ...files];
}
function renderFiles() {
  const rows = L.rows = visibleRows();
  const tb = $('#files tbody');
  tb.innerHTML = (L.data.parent ? `<tr data-up="1" title="Up one level"><td></td><td class="name"><div class="nm"><span class="ico">↰</span><span class="muted">..</span></div></td><td colspan="8"></td></tr>` : '') +
    rows.map((r, i) => {
      const s = L.sel.has(r.path) ? ' sel' : '';
      if (r.type === 'dir') {
        const sum = r.files ? `${r.files} probed · ${fmtSize(r.bytes)}` : '';
        return `<tr data-i="${i}" class="${s}"><td><input type="checkbox" ${s ? 'checked' : ''}></td>
          <td class="name"><div class="nm"><span class="ico">📁</span><span>${esc(r.name)}</span>${r.protected ? ' <span title="Protected: nothing in here is converted or replaced">🔒</span>' : ''}</div></td>
          <td class="num muted">${r.bytes ? fmtSize(r.bytes) : ''}</td><td colspan="6" class="muted small">${sum}${r.hevc ? ` · ${r.hevc} H.265` : ''}</td>
          <td>${r.protected ? badge('protected', 'Nothing in this folder is converted or replaced') : r.todo ? `<span class="badge b-convert">${r.todo} to convert</span>` : r.files ? '<span class="badge b-converted">✓ nothing to do</span>' : ''}</td></tr>`;
      }
      const tgt = r.target_kbps && r.status === 'convert' ? fmtKbps(r.target_kbps) : '';
      const job = r.status === 'running' && S.status ? (S.status.running.find(j => j.path === r.path) || {}).live : null;
      return `<tr data-i="${i}" class="${s}"><td><input type="checkbox" ${s ? 'checked' : ''}></td>
        <td class="name"><div class="nm"><span class="ico">🎬</span><span title="${esc(r.name)}">${esc(r.name)}</span></div></td>
        <td class="num">${fmtSize(r.size)}</td>
        <td>${esc(r.codec || '')}</td><td class="num" title="${r.width ? r.width + '×' + r.height : ''}">${res(r)}</td>
        <td class="num">${r.fps ? +r.fps.toFixed(2) : ''}</td><td class="num">${fmtKbps(r.bitrate_kbps)}</td>
        <td class="num">${fmtDur(r.duration)}</td><td class="num">${tgt}</td>
        <td>${badge(r.status, r.reason)}${job ? ` <span class="small">${job.percent}%</span>` : ''}</td></tr>`;
    }).join('');
  $('#libEmpty').classList.toggle('hidden', rows.length > 0);
  $$('#files th.sort').forEach(th => th.textContent = th.textContent.replace(/ [▲▼]$/, '') + (th.dataset.k === L.sortK ? (L.sortDir > 0 ? ' ▲' : ' ▼') : ''));
  updateSelBar();
}
function updateSelBar() {
  const n = L.sel.size;
  $('#selAll').checked = n > 0 && L.rows.length > 0 && L.rows.every(r => L.sel.has(r.path));
  $('#selbar').classList.toggle('hidden', !n || S.tab !== 'lib');
  if (!n) return;
  const map = new Map(L.rows.map(r => [r.path, r]));
  let files = 0, dirs = 0, bytes = 0, todo = 0;
  for (const p of L.sel) { const r = map.get(p); if (!r) continue; if (r.type === 'dir') { dirs++; bytes += r.bytes || 0; todo += r.todo || 0; } else { files++; bytes += r.size || 0; if (r.status === 'convert') todo++; } }
  $('#selInfo').innerHTML = `<b>${files ? files + ' file' + (files > 1 ? 's' : '') : ''}${files && dirs ? ' + ' : ''}${dirs ? dirs + ' folder' + (dirs > 1 ? 's' : '') : ''}</b> <span class="muted">${fmtSize(bytes)}${todo ? ` · ${todo} to convert` : ''}</span>`;
}
function setSel(paths, add = false) { if (!add) L.sel.clear(); paths.forEach(p => L.sel.add(p)); renderSelOnly(); }
function renderSelOnly() {
  $$('#files tbody tr[data-i]').forEach(tr => { const r = L.rows[+tr.dataset.i]; const on = L.sel.has(r.path); tr.classList.toggle('sel', on); tr.querySelector('input').checked = on; });
  updateSelBar();
  const files = L.rows.filter(r => r.type === 'file' && L.sel.has(r.path));
  if (L.sel.size === 1 && files.length === 1) showDetail(files[0].path); else hideDetail();
}
$('#files tbody').addEventListener('click', e => {
  const tr = e.target.closest('tr'); if (!tr) return;
  if (tr.dataset.up) return;
  const i = +tr.dataset.i; const r = L.rows[i];
  const isBox = e.target.matches('input[type=checkbox]');
  if (e.shiftKey && L.anchor != null) {
    const [a, b] = [Math.min(L.anchor, i), Math.max(L.anchor, i)];
    setSel(L.rows.slice(a, b + 1).map(x => x.path), e.ctrlKey || e.metaKey);
    document.getSelection().removeAllRanges();
  } else if (e.ctrlKey || e.metaKey || isBox) {
    L.sel.has(r.path) ? L.sel.delete(r.path) : L.sel.add(r.path); L.anchor = i; renderSelOnly();
  } else { L.anchor = i; setSel([r.path]); }
});
$('#files tbody').addEventListener('dblclick', e => {
  const tr = e.target.closest('tr'); if (!tr) return;
  if (tr.dataset.up) return libLoad(L.data.parent);
  const r = L.rows[+tr.dataset.i]; if (r.type === 'dir') libLoad(r.path);
});
$('#files thead').addEventListener('click', e => {
  const th = e.target.closest('th.sort'); if (!th) return;
  if (L.sortK === th.dataset.k) L.sortDir *= -1; else { L.sortK = th.dataset.k; L.sortDir = th.dataset.k === 'name' ? 1 : -1; }
  renderFiles();
});
$('#selAll').addEventListener('change', e => setSel(e.target.checked ? L.rows.map(r => r.path) : []));
$('#selClear').addEventListener('click', () => setSel([]));
$('#selTodo').addEventListener('click', () => { const t = L.rows.filter(r => r.type === 'file' ? r.status === 'convert' : r.todo > 0).map(r => r.path); setSel(t); if (!t.length) toast('Nothing to convert here (by the selected preset).'); });
$('#selQueue').addEventListener('click', () => openQueueDialog([...L.sel], $('#libPreset').value));
$('#selProbe').addEventListener('click', async () => { try { const r = await api('/api/probe', { method: 'POST', body: { paths: [...L.sel] } }); toast(`Re-probing ${r.probing} file(s)…`); setTimeout(() => libLoad(L.path, true), 1500); } catch (e) { fail(e); } });
async function setProtected(paths, on) {
  try {
    const r = await api('/api/protect', { method: 'POST', body: { paths, protect: on } });
    toast(on ? `Protected ${r.count} item(s). They won't be converted or replaced.` : `Removed protection from ${r.count} item(s).`, 'ok');
    if (L.path) { await libLoad(L.path, true); if (L.focus) showDetail(L.focus); }
    if (S.tab === 'settings') loadSettings();
  } catch (e) { fail(e); }
}
$('#selProtect').addEventListener('click', () => setProtected([...L.sel], true));
$('#selUnprotect').addEventListener('click', () => setProtected([...L.sel], false));
$('#libFilter').addEventListener('input', debounce(renderFiles, 120));
$('#libStatus').addEventListener('change', renderFiles);
$('#libPreset').addEventListener('change', () => libLoad(L.path));
$('#libRefresh').addEventListener('click', () => libLoad(L.path));
$('#scanHere').addEventListener('click', () => startScan(L.path));
document.addEventListener('keydown', e => {
  if (S.tab !== 'lib' || !$('#modal').classList.contains('hidden')) { if (e.key === 'Escape') closeModal(); return; }
  if (e.target.matches('input,textarea,select')) { if (e.key === 'Escape') e.target.blur(); return; }
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'a') { e.preventDefault(); setSel(L.rows.map(r => r.path)); }
  else if (e.key === 'Escape') setSel([]);
  else if (e.key === 'Backspace' && L.data && L.data.parent) { e.preventDefault(); libLoad(L.data.parent); }
  else if (e.key === '/') { e.preventDefault(); $('#libFilter').focus(); }
  else if (e.key === 'Enter' && L.sel.size) openQueueDialog([...L.sel], $('#libPreset').value);
});

function hideDetail() { L.focus = null; $('#detail').classList.add('hidden'); $('#libgrid').classList.add('nodetail'); }
async function showDetail(path) {
  L.focus = path;
  const el = $('#detail'); el.classList.remove('hidden'); $('#libgrid').classList.remove('nodetail');
  el.innerHTML = `<div class="muted">Loading…</div>`;
  try {
    const d = await api(`/api/file?path=${encodeURIComponent(path)}&preset=${encodeURIComponent($('#libPreset').value)}`);
    if (L.focus !== path) return;
    const i = d.info, p = d.plan;
    const row = L.rows.find(r => r.path === path);
    const st = row && row.status !== p.action ? row.status : p.action, why = row && row.status !== p.action ? row.reason : p.reason;
    const est = d.est_bytes ? `~${fmtSize(Math.min(d.est_bytes, i.size))} (${fmtPct(Math.min(d.est_bytes, i.size), i.size)} smaller)` : '';
    el.innerHTML = `<h3 style="word-break:break-all">${esc(i.name)}</h3>
      <div class="mt">${badge(st, why)} <span class="small muted">${esc(why)}</span></div>
      <h4>Source</h4><dl>
        <dt>Size</dt><dd>${fmtSize(i.size)}</dd>
        <dt>Video</dt><dd>${esc(i.codec || '?')} ${i.width ? i.width + '×' + i.height : ''} ${i.pix_fmt ? '· ' + esc(i.pix_fmt) : ''}</dd>
        <dt>Frame rate</dt><dd>${i.fps ? +i.fps.toFixed(3) + ' fps' : '?'}</dd>
        <dt>Bitrate</dt><dd>${fmtKbps(i.bitrate_kbps) || '?'}</dd>
        <dt>Length</dt><dd>${fmtDur(i.duration)}</dd>
        <dt>Audio</dt><dd>${esc(i.audio.join(', ') || 'none')}</dd>
        <dt>Subtitles</dt><dd>${esc(i.subs.join(', ') || 'none')}</dd>
        <dt>Modified</dt><dd>${fmtTime(i.mtime)}</dd>
        ${i.probe_error ? `<dt>Error</dt><dd class="err">${esc(i.probe_error)}</dd>` : ''}
      </dl>
      ${p.action === 'convert' ? `<h4>Plan (${esc(presetName($('#libPreset').value))})</h4><dl>
        <dt>Target</dt><dd>${fmtKbps(p.target_kbps)} (max ${fmtKbps(p.maxrate_kbps)}, buf ${fmtKbps(p.bufsize_kbps)})</dd>
        <dt>Output</dt><dd class="mono small">${esc(d.output)}</dd><dt>Estimate</dt><dd>${est}</dd></dl>
        <details class="mt"><summary class="small muted">ffmpeg command</summary>
        ${d.cmds.map((c, i) => `<div class="small muted mt">${d.cmds.length > 1 ? (i ? 'Fallback · ' : 'Try 1 · ') : ''}${esc(c.label)}</div><pre>${esc(c.cmd)}</pre>`).join('')}</details>` : ''}
      ${d.history.length ? `<h4>History</h4>${d.history.map(h => `<div class="small">${fmtTime(h.finished_at)} · ${badge(h.result === 'converted' ? 'converted' : 'no_gain')} ${fmtSize(h.src_size)} → ${fmtSize(h.out_size)}</div>`).join('')}` : ''}
      ${d.jobs.length ? `<h4>Jobs</h4>${d.jobs.map(j => `<div class="small">#${j.id} ${badge(j.status)} <span class="muted">${esc(j.message || '')}</span> <a href="#" data-log="${j.id}">log</a></div>`).join('')}` : ''}
      ${d.protected ? `<div class="hint mt">🔒 Protected${d.protected !== path ? ` by the folder <code>${esc(d.protected)}</code>` : ''}: never converted or replaced. Convert… lets you override it for this file.</div>` : ''}
      <div class="row gap mt2 wrap">
        <button class="btn primary sm" data-q="1">Convert…</button>
        <button class="btn sm" data-force="1" title="Queue even if the preset would skip it">Force convert</button>
        ${d.protected === path ? '<button class="btn sm" data-prot="0">Unprotect</button>' : d.protected ? '' : '<button class="btn sm" data-prot="1" title="Never convert or replace this file">🔒 Protect</button>'}
      </div>`;
    const pb = el.querySelector('[data-prot]'); if (pb) pb.onclick = () => setProtected([path], pb.dataset.prot === '1');
    el.querySelector('[data-q]').onclick = () => openQueueDialog([path], $('#libPreset').value);
    el.querySelector('[data-force]').onclick = () => openQueueDialog([path], $('#libPreset').value, true);
    $$('[data-log]', el).forEach(a => a.onclick = ev => { ev.preventDefault(); showJobLog(+a.dataset.log); });
  } catch (e) { el.innerHTML = `<div class="err">${esc(e.message)}</div>`; }
}

/* ------------------------------------------------------------------ queue dialog */
function openQueueDialog(paths, presetId, force = false, intro = '') {
  const box = modal(`<h3>Convert ${paths.length === 1 ? esc(base(paths[0])) : paths.length + ' items'}</h3>
    ${intro}
    <div class="row gap wrap">
      <label class="block grow">Preset <select id="qdPreset"></select></label>
    </div>
    <div class="row gap wrap mt">
      <label class="check"><input type="checkbox" id="qdRec" checked> Include sub-folders</label>
      <label class="check" title="Queue files the preset would skip (already H.265, below thresholds, sample files, already converted)"><input type="checkbox" id="qdForce" ${force ? 'checked' : ''}> Ignore skip rules (force)</label>
    </div>
    <label class="check hidden warn" id="qdOvrWrap"><input type="checkbox" id="qdOvr"> <span></span></label>
    <label class="block">Batch label (optional) <input type="text" id="qdBatch" placeholder="e.g. Season 3 cleanup"></label>
    <div id="qdPrev" class="mt"><div class="muted">Working out what will be converted…</div></div>
    <div class="row end gap mt2"><button class="btn" id="qdCancel">Cancel</button><button class="btn primary" id="qdGo" disabled>Queue</button></div>`, true);
  fillPresetSelect($('#qdPreset', box), presetId);
  const refresh = debounce(async () => {
    $('#qdGo').disabled = true;
    try {
      const pv = await api('/api/preview', { method: 'POST', body: { paths, preset_id: $('#qdPreset').value, recursive: $('#qdRec').checked, force: $('#qdForce').checked, override: $('#qdOvr').checked } });
      $('#qdOvrWrap').classList.toggle('hidden', !pv.protected_direct);
      $('#qdOvrWrap span').textContent = `Override protection: convert ${pv.protected_direct === 1 ? 'the protected file' : `the ${pv.protected_direct} protected files`} you picked (may replace the original)`;
      const n = pv.convert + pv.unknown;
      const reasons = Object.entries(pv.reasons).sort((a, b) => b[1] - a[1]).map(([k, v]) => `<span>${esc(k)}: <b>${v}</b></span>`).join(' · ');
      const shown = pv.files.slice().sort((a, b) => (a.action !== 'convert') - (b.action !== 'convert')).slice(0, 300);
      $('#qdPrev').innerHTML = `<div class="kpis">
          <div class="kpi"><b>${pv.total}</b><span>videos found</span></div>
          <div class="kpi"><b class="ok">${pv.convert}</b><span>will convert (${fmtSize(pv.convert_bytes)})</span></div>
          <div class="kpi"><b>${pv.unknown}</b><span>not probed yet (checked when they run)</span></div>
          <div class="kpi"><b>${pv.skip + (pv.converted || 0) + (pv.active || 0) + (pv.protected || 0)}</b><span>skipped</span></div>
          <div class="kpi"><b>~${fmtSize(Math.max(0, pv.convert_bytes - pv.est_out_bytes))}</b><span>estimated savings</span></div></div>
        ${reasons || pv.converted || pv.active || pv.protected ? `<div class="small muted">Skipping — ${reasons}${pv.converted ? ` · already converted: <b>${pv.converted}</b>` : ''}${pv.active ? ` · already queued: <b>${pv.active}</b>` : ''}${pv.protected ? ` · 🔒 protected: <b>${pv.protected}</b>` : ''}</div>` : ''}
        ${shown.length ? `<div class="tablewrap mt" style="max-height:300px"><table><thead><tr><th>File</th><th class="num">Size</th><th class="num">Target</th><th>Why</th></tr></thead><tbody>
          ${shown.map(f => `<tr><td class="ellip" style="max-width:420px" title="${esc(f.path)}">${esc(base(f.path))} <span class="muted small">${esc(dirn(f.path).slice(-40))}</span></td><td class="num">${fmtSize(f.size)}</td><td class="num">${f.action === 'convert' ? fmtKbps(f.target_kbps) : ''}</td><td>${badge(f.action)} <span class="small muted">${esc(f.reason)}</span></td></tr>`).join('')}
          </tbody></table></div>` : ''}`;
      $('#qdGo').textContent = n ? `Queue ${n} file${n > 1 ? 's' : ''}` : 'Nothing to queue';
      $('#qdGo').disabled = !n;
    } catch (e) { $('#qdPrev').innerHTML = `<div class="err">${esc(e.message)}</div>`; }
  }, 150);
  ['#qdPreset', '#qdRec', '#qdForce', '#qdOvr'].forEach(s => $(s).addEventListener('change', refresh));
  $('#qdCancel').onclick = closeModal;
  $('#qdGo').onclick = async () => {
    try {
      const r = await api('/api/enqueue', { method: 'POST', body: { paths, preset_id: $('#qdPreset').value, recursive: $('#qdRec').checked, force: $('#qdForce').checked, override: $('#qdOvr').checked, batch: $('#qdBatch').value || null } });
      toast(`Queued ${r.queued} file(s)${r.skipped ? `, skipped ${r.skipped}` : ''}.`, 'ok');
      closeModal(); setSel([]); if (L.path) libLoad(L.path, true);
    } catch (e) { fail(e); }
  };
  refresh();
}

/* ------------------------------------------------------------------ import: files sent from another app (POST /import) */
// The other app opens /#import=<token>; this shows the usual Convert dialog for them. Nothing is queued until Queue.
async function openImport(token) {
  history.replaceState(null, '', '#queue');
  const closeRow = '<div class="row end gap mt2"><button class="btn" id="imClose">Close</button></div>';
  const show = html => { modal(html, true); $('#imClose').onclick = closeModal; };
  let d;
  try { d = await api('/api/import/' + encodeURIComponent(token)); }
  catch (e) { return show(`<h3>Files sent to Xcode</h3><div class="err">${esc(e.message)}</div>${closeRow}`); }
  const from = d.source ? `<b>${esc(d.source)}</b>` : 'another app';
  const roots = d.roots.map(r => `<code>${esc(r.path)}</code>`).join(' ') || '<span class="err">none</span>';
  const missing = !d.missing.length ? '' : `<div class="card mt" style="border-color:var(--warn)">
      <div class="warn"><b>${d.missing.length}</b> file${d.missing.length > 1 ? 's' : ''} Xcode can't find:</div>
      <div class="tablewrap mt" style="max-height:160px"><table><tbody>${d.missing.slice(0, 200).map(p => `<tr><td class="ellip small" title="${esc(p)}">${esc(p)}</td></tr>`).join('')}</tbody></table></div>
      <div class="help mt">Xcode's media folders: ${roots}. The sending app has to give paths as Xcode sees them: the same files can be
        mounted at a different folder in each container (in lustr: Settings → Other apps → Xcode → Folders).</div></div>`;
  if (d.check) {
    return show(`<h3>Connection check from ${from}</h3>
      ${d.found.length ? `<div class="ok mt">✓ Xcode can see ${d.found.length === 1 ? 'this file' : `these ${d.found.length} files`}:</div>
        <div class="small mt">${d.found.slice(0, 20).map(p => `<div class="ellip"><code>${esc(p)}</code></div>`).join('')}</div>` : ''}
      ${missing}${closeRow}`);
  }
  if (!d.found.length) return show(`<h3>Files sent from ${from}</h3>${missing}${closeRow}`);
  openQueueDialog(d.found, null, false,
    `<div class="small muted">Sent from ${from}: ${d.found.length} file${d.found.length > 1 ? 's' : ''}. Check the preset, then Queue.</div>${missing}`);
}

/* ------------------------------------------------------------------ queue tab */
const Q = { status: 'queued', openLog: null };
function renderRunning() {
  const s = S.status; if (!s) return;
  const el = $('#runningCards');
  if (!s.running.length) {
    el.innerHTML = `<div class="card row between"><div><b>${s.state === 'paused' ? '⏸ Paused' : s.state.startsWith('waiting') ? '🕑 ' + esc(s.state) : '✓ Nothing converting'}</b>
      <span class="muted small"> · ${(s.counts.queued || 0)} queued</span></div>
      <button class="btn sm ${s.paused ? 'primary' : ''}" id="qPause2">${s.paused ? 'Resume queue' : 'Pause queue'}</button></div>`;
    $('#qPause2').onclick = () => $('#pausebtn').click();
    return;
  }
  const have = new Set($$('[data-run]', el).map(x => +x.dataset.run));
  if (s.running.length !== have.size || s.running.some(j => !have.has(j.id))) {
    el.innerHTML = s.running.map(j => `<div class="card" data-run="${j.id}">
      <div class="row between gap"><div class="grow"><h3 class="ellip" style="margin:0" title="${esc(j.path)}">${esc(base(j.path))}</h3><div class="small muted ellip">${esc(dirn(j.path))}</div></div>
        <div class="row gap"><button class="btn sm" data-a="suspend"></button><button class="btn sm danger" data-a="cancel">Cancel</button><button class="btn sm" data-a="log">Log</button></div></div>
      <div class="bar big mt"><i style="width:0"></i></div>
      <div class="row gap wrap small mt" data-stats></div>
      <div class="log mt hidden" data-logbox style="height:240px"></div></div>`).join('');
    $$('[data-run]', el).forEach(card => {
      const id = +card.dataset.run;
      card.addEventListener('click', async e => {
        const a = e.target.closest('[data-a]'); if (!a) return;
        if (a.dataset.a === 'cancel') { if (confirm('Cancel this conversion? The original is left untouched.')) api(`/api/jobs/${id}/cancel`, { method: 'POST' }).catch(fail); }
        if (a.dataset.a === 'suspend') api(`/api/jobs/${id}/${a.textContent.startsWith('Suspend') ? 'suspend' : 'resume'}`, { method: 'POST' }).catch(fail);
        if (a.dataset.a === 'log') { const lb = $('[data-logbox]', card); lb.classList.toggle('hidden'); Q.openLog = lb.classList.contains('hidden') ? null : id; tailRunLog(); }
      });
    });
  }
  for (const j of s.running) {
    const card = $(`[data-run="${j.id}"]`, el); if (!card) continue;
    const lv = j.live || {};
    $('.bar i', card).style.width = (lv.percent || 0) + '%';
    const proj = lv.size && lv.percent > 2 ? lv.size / (lv.percent / 100) : null;
    const el2 = lv.started ? (s.time - lv.started) : null;
    $('[data-stats]', card).innerHTML = [
      `<b>${lv.percent || 0}%</b>`, j.suspended ? '<span class="warn">⏸ suspended</span>' : '',
      esc(j.preset_name || ''), METHOD_LABEL[j.method] || '', j.encoder ? `on ${esc(j.encoder)}` : '',
      j.target_kbps ? `target ${fmtKbps(j.target_kbps)}` : '',
      lv.speed ? `${lv.speed.toFixed(2)}× speed` : '', lv.fps ? `${Math.round(lv.fps)} fps` : '',
      el2 ? `elapsed ${fmtDur(el2)}` : '', lv.eta ? `ETA ${fmtDur(lv.eta)}` : '',
      lv.size ? `${fmtSize(lv.size)} written` : '', proj && j.src_size ? `→ ~${fmtSize(proj)} final (${fmtPct(proj, j.src_size)} smaller than ${fmtSize(j.src_size)})` : '',
      j.message && !/^(GPU decode|CPU decode|software encode|VAAPI hardware decode|CPU software decode)/.test(j.message) ? `<span class="muted">${esc(j.message)}</span>` : ''
    ].filter(Boolean).map(x => `<span>${x}</span>`).join('<span class="muted">·</span>');
    $('[data-a=suspend]', card).textContent = j.suspended ? 'Resume' : 'Suspend';
  }
}
async function tailRunLog() {
  if (!Q.openLog || S.tab !== 'queue') return;
  const lb = $(`[data-run="${Q.openLog}"] [data-logbox]`); if (!lb || lb.classList.contains('hidden')) { Q.openLog = null; return; }
  try { const t = await api(`/api/jobs/${Q.openLog}/log?tail=300`); const atBottom = lb.scrollTop + lb.clientHeight >= lb.scrollHeight - 20; lb.innerHTML = colorLog(t); if (atBottom) lb.scrollTop = lb.scrollHeight; } catch (e) { }
  setTimeout(tailRunLog, 2000);
}
function colorLog(t) {
  return t.split('\n').map(l => {
    if (l.includes('] Command: ')) return `<span class="l-ff">${esc(l)}</span>`;
    const c = /RESULT: failed|ERROR|Error|error|failed/.test(l) ? 'l-err' : /WARN|warning|mismatch|⚠/.test(l) ? 'l-warn' : /RESULT: done|verified|Replaced/.test(l) ? 'l-ok' : l.includes('ffmpeg:') ? 'l-ff' : '';
    return c ? `<span class="${c}">${esc(l)}</span>` : esc(l);
  }).join('\n');
}
async function loadQueue() {
  renderRunning();
  try {
    const st = Q.status;
    const r = await api(`/api/jobs?status=${st}&q=${encodeURIComponent($('#qFilter').value)}&limit=500`);
    const queued = st === 'queued';
    $('#qTable thead').innerHTML = `<tr>${queued ? '<th style="width:40px">#</th>' : '<th>Finished</th>'}<th>File</th><th>Preset</th><th class="num">Size</th>${queued ? '<th>Codec</th><th class="num">Bitrate</th>' : '<th class="num">Result</th>'}<th>${queued ? 'Added' : 'Status'}</th><th></th></tr>`;
    $('#qTable tbody').innerHTML = r.jobs.map((j, i) => {
      const file = `<td class="ellip" style="max-width:520px" title="${esc(j.path)}">${esc(base(j.path))}<div class="small muted ellip">${esc(dirn(j.path))}${j.batch ? ` · <span class="badge b-skip">${esc(j.batch)}</span>` : ''}</div></td>`;
      if (queued) return `<tr data-id="${j.id}"><td class="muted">${i + 1}</td>${file}<td class="small">${esc(j.preset_name)}${j.force ? ' <span class="badge b-no_gain">force</span>' : ''}</td>
        <td class="num">${fmtSize(j.cur_size)}</td><td>${esc(j.cur_codec || '')}</td><td class="num">${fmtKbps(j.cur_kbps)}</td><td class="small muted">${fmtTime(j.created_at)}</td>
        <td class="num"><button class="btn sm icon" data-m="top" title="Move to top">⤒</button><button class="btn sm icon" data-m="up" title="Up">↑</button><button class="btn sm icon" data-m="down" title="Down">↓</button><button class="btn sm icon danger" data-x="cancel" title="Remove from queue">✕</button></td></tr>`;
      const result = j.status === 'done' && j.out_size ? `${fmtSize(j.src_size)} → ${fmtSize(j.out_size)} <b class="ok">${fmtPct(j.out_size, j.src_size)}</b>` : '';
      return `<tr data-id="${j.id}"><td class="small muted" style="white-space:nowrap">${fmtTime(j.finished_at)}</td>${file}<td class="small">${esc(j.preset_name)}</td>
        <td class="num">${fmtSize(j.src_size || j.cur_size)}</td><td class="num small">${result}</td>
        <td>${badge(j.status)} <div class="small muted" style="max-width:380px;white-space:normal">${esc(j.message || '')}</div></td>
        <td class="num" style="white-space:nowrap"><button class="btn sm" data-x="log">Log</button>${['failed', 'cancelled', 'skipped', 'no_gain'].includes(j.status) ? ` <button class="btn sm" data-x="retry">Retry</button>` : ''}${['skipped', 'no_gain'].includes(j.status) ? ` <button class="btn sm" data-x="force" title="Retry ignoring skip rules / savings">Force</button>` : ''} <button class="btn sm icon" data-x="delete" title="Remove from list">✕</button></td></tr>`;
    }).join('');
    $('#qEmpty').classList.toggle('hidden', r.jobs.length > 0);
    $('#qSummary').textContent = queued ? `${r.total} queued · ${fmtSize(S.status ? S.status.queued_bytes : 0)}${r.total > 500 ? ' (showing first 500)' : ''}` : `${r.total} job(s)`;
  } catch (e) { fail(e); }
}
$('#qSeg').addEventListener('click', e => { const b = e.target.closest('button'); if (!b) return; Q.status = b.dataset.s; $$('#qSeg button').forEach(x => x.classList.toggle('active', x === b)); loadQueue(); });
$('#qFilter').addEventListener('input', debounce(loadQueue, 250));
$('#qTable').addEventListener('click', async e => {
  const b = e.target.closest('button'); if (!b) return;
  const id = +b.closest('tr').dataset.id;
  try {
    if (b.dataset.m) await api(`/api/jobs/${id}/move`, { method: 'POST', body: { to: b.dataset.m } });
    if (b.dataset.x === 'log') return showJobLog(id);
    if (b.dataset.x === 'force') await api(`/api/jobs/${id}/retry`, { method: 'POST', body: { force: true } });
    else if (b.dataset.x) await api(`/api/jobs/${id}/${b.dataset.x}`, { method: 'POST' });
    loadQueue();
  } catch (err) { fail(err); }
});
$$('[data-qa]').forEach(b => b.addEventListener('click', async () => {
  if (b.dataset.qa === 'clear_queued' && !confirm('Remove every queued job?')) return;
  try { await api('/api/queue/' + b.dataset.qa, { method: 'POST' }); loadQueue(); } catch (e) { fail(e); }
}));
async function showJobLog(id) {
  const box = modal(`<div class="row between"><h3>Job #${id} log</h3><button class="btn sm" id="jlClose">Close</button></div><div class="log tall" id="jl">Loading…</div>`, true);
  $('#jlClose').onclick = closeModal;
  try { const t = await api(`/api/jobs/${id}/log?tail=2000`); $('#jl').innerHTML = colorLog(t) || 'No log.'; $('#jl').scrollTop = 1e9; } catch (e) { $('#jl').textContent = e.message; }
}

/* ------------------------------------------------------------------ history */
const H = { offset: 0 };
async function loadHist(reset) {
  if (reset) H.offset = 0;
  try {
    const r = await api(`/api/history?q=${encodeURIComponent($('#hFilter').value)}&result=${$('#hResult').value}&limit=200&offset=${H.offset}`);
    $('#hKpis').innerHTML = `<div class="kpi"><b>${r.total.toLocaleString()}</b><span>entries</span></div><div class="kpi"><b>${fmtSize(r.src_bytes)}</b><span>before</span></div>
      <div class="kpi"><b>${fmtSize(r.out_bytes)}</b><span>after</span></div><div class="kpi"><b class="ok">${fmtSize(r.src_bytes - r.out_bytes)}</b><span>saved (${fmtPct(r.out_bytes, r.src_bytes)})</span></div>`;
    const br = r.by_root || [];
    $('#hRoots').classList.toggle('hidden', br.length < 2);
    $('#hRoots tbody').innerHTML = br.map(b => `<tr${b.path ? ` data-path="${esc(b.path)}" style="cursor:pointer" title="Filter history to ${esc(b.path)}"` : ''}>
      <td><b>${esc(b.name)}</b> <span class="small muted mono">${esc(b.path)}</span></td><td class="num">${b.n.toLocaleString()}</td><td class="num">${b.converted.toLocaleString()}</td>
      <td class="num">${fmtSize(b.s)}</td><td class="num">${fmtSize(b.o)}</td>
      <td class="num"><b class="ok">${fmtSize(b.s - b.o)}</b> <span class="small muted">${b.s ? fmtPct(b.o, b.s) : ''}</span></td></tr>`).join('');
    const html = r.rows.map(h => `<tr data-id="${h.id}"><td class="small muted" style="white-space:nowrap">${fmtTime(h.finished_at)}</td>
      <td class="ellip" style="max-width:420px" title="${esc(h.output_path || h.source_path)}">${esc(base(h.output_path || h.source_path))}<div class="small muted ellip">${esc(dirn(h.source_path))}</div></td>
      <td class="small">${esc(h.src_codec || '')} ${fmtKbps(h.src_kbps)}</td><td class="num small">${fmtKbps(h.target_kbps)}</td>
      <td class="num">${fmtSize(h.src_size)}</td><td class="num">${fmtSize(h.out_size)}</td>
      <td class="num">${h.result === 'converted' ? `<b class="ok">${fmtPct(h.out_size, h.src_size)}</b>` : `<span class="badge b-no_gain" title="Result was ${fmtPct(h.out_size, h.src_size)} smaller; original kept">kept original</span>`}</td>
      <td class="num small">${fmtDur(h.elapsed)}${h.duration && h.elapsed ? ` <span class="muted">(${(h.duration / h.elapsed).toFixed(1)}×)</span>` : ''}</td>
      <td class="small">${{ hw: '⚡ HW', cpu: '⚡ HW enc', sw: '🧠 CPU' }[h.method] || ''}</td>
      <td>${h.can_undo ? '<button class="btn sm" data-undo="1" title="Restore the original from the trash and delete the conversion">Undo</button>' : ''}</td></tr>`).join('');
    if (reset) $('#hTable tbody').innerHTML = html; else $('#hTable tbody').insertAdjacentHTML('beforeend', html);
    H.offset += r.rows.length;
    $('#hEmpty').classList.toggle('hidden', H.offset > 0);
    $('#hMore').classList.toggle('hidden', H.offset >= r.total);
  } catch (e) { fail(e); }
}
$('#hFilter').addEventListener('input', debounce(() => loadHist(true), 250));
$('#hResult').addEventListener('change', () => loadHist(true));
$('#hRoots').addEventListener('click', e => { const tr = e.target.closest('tr[data-path]'); if (tr) { $('#hFilter').value = tr.dataset.path + '/'; loadHist(true); } });
$('#hMore').addEventListener('click', () => loadHist(false));
$('#hTable').addEventListener('click', async e => {
  const b = e.target.closest('[data-undo]'); if (!b) return;
  if (!confirm('Restore the original file from the trash and delete the converted file?')) return;
  try { await api(`/api/history/${b.closest('tr').dataset.id}/undo`, { method: 'POST' }); toast('Original restored.', 'ok'); loadHist(true); } catch (err) { fail(err); }
});

/* ------------------------------------------------------------------ presets */
const PF = [
  ['General', [['name', 'Name', 'text'], ['description', 'Description', 'textarea']]],
  ['Which files get converted', [
    ['match.extensions', 'File extensions', 'list', 'Comma-separated.'],
    ['match.skip_name_regex', 'Skip names matching (regex)', 'text', 'Case-insensitive. Default skips "…sample.mkv" files.'],
    ['match.skip_codecs', 'Never convert these source codecs', 'list', 'e.g. av1 — comma-separated ffprobe codec names.'],
    ['match.min_source_kbps', 'Skip sources at or below (kbps)', 'number', '0 = off. Tiny files rarely shrink further.'],
    ['match.hevc_mode', 'Sources already in H.265', 'select', '', [['skip', 'Always skip'], ['reencode_above', 'Re-encode if above the threshold']]],
    ['match.hevc_min_kbps', 'H.265 re-encode threshold (kbps)', 'number', 'Only used when re-encoding H.265.'],
  ]],
  ['Bitrate rules', [
    ['bitrate.mode', 'How the target bitrate is chosen', 'select', 'Relative suits films: it adapts to each source. Tiers use fixed caps.', [['relative', 'Relative to the source video bitrate'], ['tiers', 'Fixed tiers']]],
    ['bitrate.rel_factor_hevc', 'Relative: H.265/AV1/VP9 sources ×', 'number', 'Target = source video bitrate × this.', null, 0.05],
    ['bitrate.rel_factor_other', 'Relative: H.264 and older sources ×', 'number', 'H.265 needs roughly half the bitrate of H.264 for the same look.', null, 0.05],
    ['bitrate.rel_floor_2160', 'Relative 4K: never below (kbps)', 'number'], ['bitrate.rel_cap_2160', 'Relative 4K: never above (kbps)', 'number'],
    ['bitrate.rel_floor_1080', 'Relative 1080p: never below (kbps)', 'number'], ['bitrate.rel_cap_1080', 'Relative 1080p: never above (kbps)', 'number'],
    ['bitrate.rel_floor_720', 'Relative 720p: never below (kbps)', 'number'], ['bitrate.rel_cap_720', 'Relative 720p: never above (kbps)', 'number'],
    ['bitrate.rel_floor_sd', 'Relative SD: never below (kbps)', 'number'], ['bitrate.rel_cap_sd', 'Relative SD: never above (kbps)', 'number'],
    ['bitrate.rel_min_reduction_percent', 'Relative: skip unless the video shrinks by at least (%)', 'number', 'Leaves files alone that are already close to the target.'],
    ['bitrate.low_threshold_kbps', 'Low-bitrate cutoff (kbps)', 'number', 'Sources at or below this are scaled instead of capped.'],
    ['bitrate.low_factor', 'Low-bitrate multiplier', 'number', 'Target = source × this (standard: 0.7).', null, 0.05],
    ['bitrate.low_round_kbps', 'Round target to (kbps)', 'number'],
    ['bitrate.low_min_kbps', 'Minimum target (kbps)', 'number'],
    ['bitrate.maxrate_factor', 'Maxrate = target ×', 'number', '', null, 0.05],
    ['bitrate.bufsize_factor', 'Bufsize = target ×', 'number', '', null, 0.05],
    ['bitrate.default_target_kbps', 'Standard target (kbps)', 'number', 'Sources above the cutoff, or with unknown bitrate.'],
    ['bitrate.default_maxrate_kbps', 'Standard maxrate (kbps)', 'number'],
    ['bitrate.default_bufsize_kbps', 'Standard bufsize (kbps)', 'number'],
    ['bitrate.hevc_target_kbps', 'H.265 re-encode target (kbps)', 'number'],
    ['bitrate.hevc_maxrate_kbps', 'H.265 re-encode maxrate (kbps)', 'number'],
    ['bitrate.hevc_bufsize_kbps', 'H.265 re-encode bufsize (kbps)', 'number'],
  ]],
  ['Video', [
    ['video.encoder', 'Codec', 'select', 'Encoded on whichever GPU Settings → Hardware uses (or the CPU without one).', [['hevc_vaapi', 'H.265 / HEVC'], ['av1_vaapi', 'AV1 (newer GPUs: Intel Arc / Meteor Lake+, RTX 40+, RDNA3+)'], ['h264_vaapi', 'H.264']]],
    ['video.compression_level', 'Compression level', 'number', 'Intel/AMD (VAAPI) quality/speed: lower = slower/better (standard: 3). Ignored by NVIDIA and the CPU.'],
    ['video.bf', 'B-frames', 'number', 'Standard: 0.'],
    ['video.max_fps', 'Max frame rate', 'number', '0 = keep. Higher sources are reduced to this.'],
    ['video.max_height', 'Max height (px)', 'number', '0 = keep. e.g. 1080 downscales 4K.'],
    ['video.bit_depth', 'Bit depth (SDR sources)', 'select', 'HDR that is kept is always 10-bit.', [['8', '8-bit'], ['auto', '10-bit when the source is 10-bit']]],
    ['video.hdr', 'HDR sources (HDR10, HLG, Dolby Vision)', 'select', 'Tone-mapping runs on the GPU (OpenCL), with a fast CPU fallback. Dolby Vision, including profile 5, is tone-mapped using its metadata.', [['keep', 'Keep HDR'], ['tonemap', 'Tone-map to SDR'], ['skip', 'Skip them']]],
    ['video.tonemap_algo', 'Tone-mapping curve', 'select', '', [['bt2390', 'BT.2390 (Jellyfin default)'], ['hable', 'Hable (filmic)'], ['mobius', 'Mobius (keeps more colour)'], ['reinhard', 'Reinhard'], ['clip', 'Clip']]],
    ['video.dolby_vision', 'Dolby Vision (when keeping HDR)', 'select', 'Keep needs mkv output and no frame-rate change or downscale; otherwise the HDR10 base is kept. Profile 5 has no HDR10 base.', [['keep', 'Keep Dolby Vision'], ['drop', 'Drop it, keep HDR10'], ['skip', 'Skip Dolby Vision files']]],
    ['video.hw_decode', 'Try GPU decoding first', 'bool'],
    ['video.hw_decode_codecs', 'Codecs to hardware-decode', 'list'],
    ['video.cpu_fallback', 'Retry with CPU decode if that fails', 'bool'],
    ['video.extra_args', 'Extra ffmpeg output args', 'text', 'Advanced. Added before the output file.'],
  ]],
  ['Audio & subtitles', [
    ['audio.streams', 'Audio tracks', 'select', '', [['first', 'First track only'], ['all', 'All tracks']]],
    ['audio.copy_codecs', 'Copy these audio codecs as-is', 'list', '* copies every codec (TrueHD, DTS-HD…).'],
    ['audio.fallback_codec', 'Otherwise encode to', 'select', '', [['aac', 'AAC'], ['ac3', 'AC3'], ['libopus', 'Opus (mkv)']]],
    ['audio.fallback_bitrate', 'at bitrate', 'text'],
    ['subtitles', 'Subtitles', 'select', 'Image subs (PGS/VobSub) cannot go in mp4.', [['drop', 'Drop all'], ['text', 'Keep text subs (SRT/ASS)'], ['all', 'Keep all (mkv only)']]],
  ]],
  ['Output & replacement', [
    ['output.container', 'Container', 'select', '', [['mp4', 'mp4'], ['mkv', 'mkv']]],
    ['output.faststart', 'mp4 faststart (stream-friendly)', 'bool'],
    ['output.keep_metadata', 'Copy metadata & chapters', 'bool'],
    ['output.tag', 'Tag output as converted', 'bool', 'Writes an XCODE tag so files are recognised even without history (older CONVERTUI tags still count).'],
    ['replace.mode', 'Where the result goes', 'select', '', [['replace', 'Replace the original'], ['sidecar', 'Next to the original (with suffix)'], ['subfolder', 'Into a sub-folder']]],
    ['replace.sidecar_suffix', 'Sidecar suffix', 'text'],
    ['replace.subfolder', 'Sub-folder name', 'text'],
    ['replace.min_savings_percent', 'Keep original unless at least this much smaller (%)', 'number', 'Avoids replacing files with a conversion that is bigger or barely smaller.'],
    ['replace.duration_tolerance_s', 'Duration check tolerance (s)', 'number', 'Output must be this close to the source length (or 1%).', null, 0.5],
    ['replace.preserve_mtime', 'Keep the original modified date', 'bool'],
  ]],
];
const getK = (o, k) => k.split('.').reduce((a, x) => a == null ? a : a[x], o);
const setK = (o, k, v) => { const ks = k.split('.'); let a = o; ks.slice(0, -1).forEach(x => a = a[x] = a[x] || {}); a[ks.at(-1)] = v; };
const P = { cur: null, draft: null, raw: false };
function renderPresets() {
  $('#plist').innerHTML = S.presets.map(p => `<div class="item ${P.cur === p.id ? 'active' : ''}" data-id="${esc(p.id)}">
    <div><b>${esc(p.name)}</b>${p.id === S.defaultPreset ? ' <span class="badge b-convert">default</span>' : ''}${p.builtin ? ` <span class="badge b-skip">${p.modified ? 'built-in, edited' : 'built-in'}</span>` : ''}</div>
    <div class="small muted ellip">${esc(p.description || p.id)}</div></div>`).join('');
  if (!P.cur || !S.presets.some(p => p.id === P.cur)) P.cur = S.defaultPreset;
  editPreset(P.cur);
}
$('#plist').addEventListener('click', e => { const it = e.target.closest('.item'); if (it) { P.cur = it.dataset.id; renderPresets(); } });
function editPreset(id, draft) {
  const p = S.presets.find(x => x.id === id);
  P.draft = draft || JSON.parse(JSON.stringify(p));
  delete P.draft.builtin; delete P.draft.modified;
  const isNew = !p;
  const el = $('#peditor');
  const field = ([k, label, type, help, opts, step]) => {
    const v = getK(P.draft, k); const id = 'pf_' + k.replace(/\./g, '_');
    const h = help ? `<div class="help">${esc(help)}</div>` : '';
    if (type === 'bool') return `<label class="check" style="margin-top:14px"><input type="checkbox" id="${id}" data-k="${k}" data-t="bool" ${v ? 'checked' : ''}> ${esc(label)}</label>${h}`;
    if (type === 'select') return `<label class="block">${esc(label)}<select id="${id}" data-k="${k}">${opts.map(([o, l]) => `<option value="${esc(o)}" ${o === v ? 'selected' : ''}>${esc(l)}</option>`).join('')}</select>${h}</label>`;
    if (type === 'textarea') return `<label class="block" style="grid-column:1/-1">${esc(label)}<textarea id="${id}" data-k="${k}" rows="2" style="font-family:inherit">${esc(v)}</textarea></label>`;
    const val = type === 'list' ? (v || []).join(', ') : v ?? '';
    return `<label class="block">${esc(label)}<input type="${type === 'number' ? 'number' : 'text'}" ${step ? `step="${step}"` : type === 'number' ? 'step="any"' : ''} id="${id}" data-k="${k}" data-t="${type}" value="${esc(val)}">${h}</label>`;
  };
  el.innerHTML = `<div class="row between wrap gap"><h3 style="margin:0">${isNew ? 'New preset' : esc(P.draft.name)} <span class="muted small mono">${esc(P.draft.id || '')}</span></h3>
    <div class="row gap wrap">
      <button class="btn sm" id="peRaw">${P.raw ? 'Form' : 'JSON'}</button>
      ${isNew ? '' : `<button class="btn sm" id="peDup">Duplicate</button><a class="btn sm" href="/api/presets/${encodeURIComponent(id)}/export">Export</a>
      ${id !== S.defaultPreset ? '<button class="btn sm" id="peDefault">Make default</button>' : ''}
      ${(!p.builtin || p.modified) ? `<button class="btn sm danger" id="peDel">${p.builtin ? 'Reset to built-in' : 'Delete'}</button>` : ''}`}
      ${isNew ? '' : '<button class="btn sm" id="peSaveAs" title="Save these settings, with any unsaved changes, as a new preset">Save as…</button>'}
      <button class="btn primary sm" id="peSave">Save</button></div></div>
    ${p && p.builtin && !p.modified ? '<div class="hint mt">Built-in preset. Saving your changes keeps an edited copy; "Reset to built-in" undoes it.</div>' : ''}
    <div class="card mt" style="background:var(--panel2)"><div class="row between"><b>What this preset does with typical sources</b><span class="hint">updates as you edit</span></div><div id="peTest" class="mt small"></div></div>
    <div id="peBody" class="mt"></div>`;
  const body = $('#peBody');
  if (P.raw) {
    body.innerHTML = `<textarea id="peJson" rows="30">${esc(JSON.stringify(P.draft, null, 2))}</textarea>`;
    $('#peJson').addEventListener('input', debounce(() => { try { P.draft = JSON.parse($('#peJson').value); presetTest(); } catch (e) { } }, 300));
  } else {
    body.innerHTML = PF.map(([title, fs]) => `<fieldset><legend>${esc(title)}</legend><div class="fgrid">${fs.map(field).join('')}</div></fieldset>`).join('');
    body.addEventListener('input', e => {
      const t = e.target; const k = t.dataset.k; if (!k) return;
      let v = t.dataset.t === 'bool' ? t.checked : t.value;
      if (t.dataset.t === 'number') v = v === '' ? 0 : +v;
      if (t.dataset.t === 'list') v = v.split(',').map(x => x.trim()).filter(Boolean);
      setK(P.draft, k, v); presetTestD();
    });
  }
  $('#peRaw').onclick = () => { P.raw = !P.raw; editPreset(id, P.draft); };
  $('#peSave').onclick = async () => {
    try {
      if (P.raw) P.draft = JSON.parse($('#peJson').value);
      const sid = isNew ? (P.draft.name || 'preset') : id;
      const r = await api(`/api/presets/${encodeURIComponent(sid.toLowerCase().replace(/[^a-z0-9]+/g, '-'))}`, { method: 'PUT', body: P.draft });
      toast('Preset saved.', 'ok'); P.cur = r.id; await loadPresets(); renderPresets();
    } catch (e) { fail(e); }
  };
  if (!isNew) {
    $('#peSaveAs').onclick = async () => {
      try {
        if (P.raw) P.draft = JSON.parse($('#peJson').value);
        const name = (prompt('Save as a new preset named:', P.draft.name + ' (copy)') || '').trim();
        if (!name) return;
        const sid = name.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
        const body = { ...JSON.parse(JSON.stringify(P.draft)), name, id: '' };
        let r;
        try { r = await api(`/api/presets/${encodeURIComponent(sid)}?create=1`, { method: 'PUT', body }); }
        catch (e) {
          if (!/already exists/.test(e.message || '') || !confirm(`A preset "${sid}" already exists. Replace it?`)) throw e;
          r = await api(`/api/presets/${encodeURIComponent(sid)}`, { method: 'PUT', body });
        }
        toast(`Saved as "${name}".`, 'ok'); P.cur = r.id; await loadPresets(); renderPresets();
      } catch (e) { fail(e); }
    };
    $('#peDup').onclick = () => { const d = JSON.parse(JSON.stringify(P.draft)); d.name += ' (copy)'; d.id = ''; P.cur = null; editPreset('__new__', d); };
    if ($('#peDefault')) $('#peDefault').onclick = async () => { try { await api('/api/settings', { method: 'PUT', body: { default_preset: id } }); await loadPresets(); renderPresets(); } catch (e) { fail(e); } };
    if ($('#peDel')) $('#peDel').onclick = async () => { if (!confirm(p.builtin ? 'Discard your edits to this built-in preset?' : 'Delete this preset?')) return; try { await api(`/api/presets/${encodeURIComponent(id)}`, { method: 'DELETE' }); await loadPresets(); renderPresets(); } catch (e) { fail(e); } };
  }
  presetTest();
}
// [codec, video kbps, height, hdr, dv profile]
const SAMPLES = [['mpeg4', 1200, 480], ['h264', 2500, 720], ['h264', 4500, 1080], ['h264', 12000, 1080], ['h264', 30000, 1080], ['hevc', 3500, 1080], ['hevc', 10000, 1080],
  ['hevc', 9000, 2160], ['hevc', 18000, 2160, 'hdr10'], ['hevc', 55000, 2160, 'hdr10'], ['hevc', 40000, 2160, 'dv', 8], ['hevc', 60000, 2160, 'dv', 7], ['hevc', 16000, 2160, 'dv', 5], ['vc1', 18000, 1080]];
const sampleLabel = ([c, k, h, hdr, dv]) => `${c} ${h === 2160 ? '4K' : h + 'p'}${hdr === 'dv' ? ` DV P${dv}` : hdr ? ' ' + hdr.toUpperCase() : ''}`;
async function presetTest() {
  try {
    const r = await api('/api/presets/test', { method: 'POST', body: { preset: P.draft, samples: SAMPLES.map(([codec, kbps, h, hdr, dv]) => ({ codec, bitrate_kbps: kbps, height: h, hdr, dv_profile: dv })) } });
    $('#peTest').innerHTML = `<table><thead><tr><th>Source</th><th>Bitrate</th><th>Result</th><th class="num">Target</th><th class="num">Max</th><th class="num">Est. saving</th></tr></thead><tbody>` +
      r.plans.map((p, i) => { const [c, k, h] = SAMPLES[i]; return `<tr><td>${esc(sampleLabel(SAMPLES[i]))}</td><td>${fmtKbps(k)}</td><td>${badge(p.action === 'convert' ? 'convert' : 'skip')} <span class="muted">${esc(p.reason)}</span></td><td class="num">${fmtKbps(p.target_kbps)}</td><td class="num">${fmtKbps(p.maxrate_kbps)}</td><td class="num">${p.target_kbps ? Math.max(0, Math.round(100 * (1 - (p.target_kbps + 192) / k))) + '%' : ''}</td></tr>`; }).join('') + '</tbody></table>';
  } catch (e) { $('#peTest').innerHTML = `<span class="err">${esc(e.message)}</span>`; }
}
const presetTestD = debounce(presetTest, 250);
$('#pImport').addEventListener('click', () => {
  modal(`<h3>Import presets</h3><div class="help">Paste one preset as JSON, a list of presets, or choose .json files. Only the keys you want to change are needed; everything else falls back to the defaults.</div>
    <input type="file" id="piFile" accept=".json,application/json" multiple class="mt">
    <textarea id="piText" rows="14" class="mt" placeholder='{"name": "1080p cap 3M", "bitrate": {"default_target_kbps": 3000, "default_maxrate_kbps": 4000}, "video": {"max_height": 1080}}'></textarea>
    <label class="check"><input type="checkbox" id="piOver"> Overwrite presets with the same id</label>
    <div class="row end gap mt"><button class="btn" id="piCancel">Cancel</button><button class="btn primary" id="piGo">Import</button></div>`);
  $('#piCancel').onclick = closeModal;
  $('#piGo').onclick = async () => {
    try {
      let items = [];
      for (const f of $('#piFile').files) { const j = JSON.parse(await f.text()); items = items.concat(Array.isArray(j) ? j : [j]); }
      if ($('#piText').value.trim()) { const j = JSON.parse($('#piText').value); items = items.concat(Array.isArray(j) ? j : [j]); }
      if (!items.length) return toast('Nothing to import.', 'err');
      if ($('#piOver').checked) items.forEach(i => i.overwrite = true);
      const r = await api('/api/presets/import', { method: 'POST', body: items });
      toast(`Imported: ${r.imported.join(', ')}`, 'ok'); closeModal(); await loadPresets(); P.cur = r.imported[0]; renderPresets();
    } catch (e) { fail(e); }
  };
});

/* ------------------------------------------------------------------ logs */
let logT = null;
async function loadLogs() {
  clearTimeout(logT);
  if (S.tab !== 'logs') return;
  const lvl = $('#logLevel .active').dataset.l;
  try {
    const t = await api('/api/logs/app?tail=1000' + (lvl ? '&level=' + lvl : ''));
    const el = $('#appLog'); el.innerHTML = colorLog(t) || '<span class="muted">Empty.</span>';
    if ($('#logFollow').checked) el.scrollTop = el.scrollHeight;
  } catch (e) { }
  if ($('#logFollow').checked) logT = setTimeout(loadLogs, 3000);
}
$('#logLevel').addEventListener('click', e => { const b = e.target.closest('button'); if (!b) return; $$('#logLevel button').forEach(x => x.classList.toggle('active', x === b)); loadLogs(); });
$('#logFollow').addEventListener('change', loadLogs);

/* ------------------------------------------------------------------ settings */
async function loadSettings() {
  try {
    const [s, t] = await Promise.all([api('/api/settings'), api('/api/trash')]);
    S.settings = s;
    fillPresetSelect($('#sDefault'), s.default_preset);
    $('#sConc').value = s.concurrency; $('#sSchedOn').checked = s.schedule.enabled; $('#sSchedStart').value = s.schedule.start; $('#sSchedEnd').value = s.schedule.end;
    $('#sTrash').value = s.trash_mode; $('#sTrashDays').value = s.trash_retention_days; $('#sScanHrs').value = s.scan_interval_hours;
    $('#sLogDays').value = s.job_log_retention_days;
    renderHw(await api('/api/hardware'), s.encoders);
    $('#trashInfo').innerHTML = t.roots.map(r => `<div><code>${esc(r.path)}</code>: ${r.files} file(s), ${fmtSize(r.bytes)}</div>`).join('');
    renderWatches(s.watch_folders || []);
    const prot = await api('/api/protected');
    $('#protList').innerHTML = prot.map(x => `<div class="row gap" style="margin:3px 0"><span>${x.dir ? '📁' : '🎬'}</span>
      <code class="grow ellip" title="${esc(x.path)}">${esc(x.path)}</code>${x.exists ? '' : '<span class="muted">(missing)</span>'}
      <button class="btn sm icon" data-unprot="${esc(x.path)}" title="Remove protection">✕</button></div>`).join('') || '<div class="hint">Nothing protected.</div>';
  } catch (e) { fail(e); }
}
function renderWatches(ws) {
  $('#watchList').innerHTML = ws.map((w, i) => `<div class="row gap mt" data-w="${i}">
    <input type="checkbox" data-f="enabled" ${w.enabled ? 'checked' : ''} title="Enabled">
    <input type="text" data-f="path" value="${esc(w.path)}" placeholder="/media/Movies" class="grow">
    <select data-f="preset_id" class="inline">${S.presets.map(p => `<option value="${esc(p.id)}" ${p.id === w.preset_id ? 'selected' : ''}>${esc(p.name)}</option>`).join('')}</select>
    <button class="btn sm icon danger" data-del="${i}">✕</button></div>`).join('') || '<div class="hint mt">None.</div>';
}
const readWatches = () => $$('#watchList [data-w]').map(r => ({ enabled: $('[data-f=enabled]', r).checked, path: $('[data-f=path]', r).value.trim(), preset_id: $('[data-f=preset_id]', r).value })).filter(w => w.path);
$('#watchAdd').addEventListener('click', () => renderWatches([...readWatches(), { enabled: true, path: L.path || (S.roots[0] || {}).path || '', preset_id: S.defaultPreset }]));
$('#protList').addEventListener('click', e => { const b = e.target.closest('[data-unprot]'); if (b) setProtected([b.dataset.unprot], false); });
$('#watchList').addEventListener('click', e => { const b = e.target.closest('[data-del]'); if (b) { const w = readWatches(); w.splice(+b.dataset.del, 1); renderWatches(w); } });
$('#sSave').addEventListener('click', async () => {
  try {
    await api('/api/settings', {
      method: 'PUT', body: {
        default_preset: $('#sDefault').value, concurrency: +$('#sConc').value,
        schedule: { enabled: $('#sSchedOn').checked, start: $('#sSchedStart').value || '01:00', end: $('#sSchedEnd').value || '08:00' },
        trash_mode: $('#sTrash').value, trash_retention_days: +$('#sTrashDays').value, scan_interval_hours: +$('#sScanHrs').value,
        encoders: $('#hwAuto').checked ? 'auto' : $$('#hwList [data-enc]:checked').map(c => c.dataset.enc),
        job_log_retention_days: +$('#sLogDays').value, watch_folders: readWatches()
      }
    });
    toast('Settings saved.', 'ok'); await loadPresets(); loadSettings();
  } catch (e) { fail(e); }
});
const METHOD_LABEL = { hw: '⚡ GPU decode + encode', cpu: '🧠 CPU decode, ⚡ GPU encode', sw: '🧠 software encode (CPU)' };
const hwInUse = h => (h.detected || []).filter(e => (h.active || []).includes(e.id));
function renderHw(h, setting) {
  const auto = setting === 'auto' || setting == null;
  $('#hwAuto').checked = auto;
  $('#hwTime').textContent = h.running ? 'Detecting…' : h.time ? 'Last checked ' + fmtTime(h.time) : '';
  $('#hwList').innerHTML = (h.detected || []).map(e => {
    const on = (h.active || []).includes(e.id);
    const feats = e.ok ? [(e.codecs || []).map(c => c.toUpperCase()).join(' · '), e.hevc10 ? '10-bit' : '',
      e.kind === 'vaapi' ? (e.opencl ? 'GPU tone-mapping' : 'CPU tone-mapping') : ''].filter(Boolean).join(' · ') : '';
    return `<label class="row gap" style="align-items:flex-start;margin:6px 0">
      <input type="checkbox" data-enc="${esc(e.id)}" ${on ? 'checked' : ''} ${auto || !e.ok ? 'disabled' : ''}>
      <div><b>${esc(e.name)}</b> ${e.ok ? (on ? '<span class="ok small">✓ in use</span>' : '<span class="muted small">available</span>') : '<span class="err small">✗ not usable</span>'}
        <div class="small muted">${esc(e.detail || '')}${feats ? ' — ' + esc(feats) : ''}</div>
        ${e.error ? `<div class="small err">${esc(e.error)}</div>` : ''}</div></label>`;
  }).join('') || '<div class="hint">Not detected yet.</div>';
  const gpus = hwInUse(h).filter(e => e.kind !== 'cpu').length;
  $('#sConcHint').textContent = gpus > 1 && +$('#sConc').value < gpus ? `${gpus} GPUs are in use: set this to ${gpus} or more so they all work at once.` : '';
  S.hw = h;
}
$('#hwAuto').addEventListener('change', () => $$('#hwList [data-enc]').forEach(c => {
  const e = (S.hw.detected || []).find(x => x.id === c.dataset.enc); c.disabled = $('#hwAuto').checked || !e || !e.ok;
}));
$('#hwDetect').addEventListener('click', async () => {
  $('#hwTime').textContent = 'Detecting… (a few seconds per GPU)'; $('#hwDetect').disabled = true;
  try {
    const h = await api('/api/hardware/detect', { method: 'POST' });
    renderHw(h, $('#hwAuto').checked ? 'auto' : S.settings.encoders);
    const n = hwInUse(h).filter(e => e.kind !== 'cpu').length;
    toast(n ? `Found ${n} working GPU${n > 1 ? 's' : ''}.` : 'No working GPU found; encoding will use the CPU.', n ? 'ok' : '');
  } catch (e) { fail(e); } finally { $('#hwDetect').disabled = false; }
});
$('#trashEmpty').addEventListener('click', async () => {
  if (!confirm('Permanently delete everything in the trash folders? History → Undo will no longer work for those files.')) return;
  try { const r = await api('/api/trash/empty', { method: 'POST' }); toast(`Emptied ${r.removed} day folder(s).`, 'ok'); loadSettings(); } catch (e) { fail(e); }
});

/* ------------------------------------------------------------------ boot */
(async function boot() {
  try {
    await loadPresets();
    S.roots = await api('/api/roots');
  } catch (e) { fail(e); }
  const imp = location.hash.match(/^#import=([\w-]+)/);
  const [tab, q] = imp ? ['queue'] : location.hash.slice(1).split('?');
  L.path = q ? decodeURIComponent(q) : localStorage.lastPath || (S.roots[0] || {}).path || null;
  if (L.path && !S.roots.some(r => L.path === r.path || L.path.startsWith(r.path + '/'))) L.path = (S.roots[0] || {}).path || null;
  showTab(['dash', 'lib', 'queue', 'hist', 'presets', 'logs', 'settings'].includes(tab) ? tab : 'dash', false);
  pollStatus();
  if (imp) openImport(imp[1]);
})();
