'use strict';

const $ = id => document.getElementById(id);

const STATUS_REFRESH_MS = 2000;
const HISTORY_REFRESH_MS = 10000;
const TABLES_REFRESH_MS = 60000;
const GRAPH_PREFS_KEY = 'internetUsageGraphSettings';
const APPEARANCE_DEFAULTS = {
  primary_color: '#34d399', accent_color: '#60a5fa', background_color: '#0b1220',
  card_color: '#172438', text_color: '#e5edf7', title_alignment: 'center',
  logo_data: '', logo_width: '120',
};
const LOGO_TYPES = ['image/png', 'image/jpeg', 'image/webp', 'image/svg+xml'];

const state = {
  graph: { samples: [], start: 0, end: 0, bucketSeconds: 2 },
  graphUnit: 'Mbps',
  graphStyle: 'area',
  graphScale: 'auto',
  rangeSeconds: 300,
  usageSeconds: 0,
  downloadCounter: 'rx',
  uploadCounter: 'tx',
  logoData: '',
  savedAppearance: null,
  pollSeconds: Number(document.querySelector('main').dataset.pollSeconds) || 2,
  pollTimers: [],
};

/* ---------- Formatting ---------- */

function fmtBytes(n) {
  n = Number(n) || 0;
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return n.toFixed(i === 0 ? 0 : 2) + ' ' + units[i];
}
const fmtMbps = bps => ((Number(bps) || 0) * 8 / 1e6).toFixed(2) + ' Mbps';
const fmtMBps = bps => ((Number(bps) || 0) / 1e6).toFixed(2) + ' MB/s';
const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;

function describeDuration(seconds) {
  if (seconds >= 3600) return plural(Number((seconds / 3600).toFixed(1)), 'hour');
  if (seconds >= 60) return plural(Number((seconds / 60).toFixed(1)), 'minute');
  return plural(Math.round(seconds), 'second');
}

function timeAgo(value) {
  const then = new Date(value).getTime();
  if (!Number.isFinite(then)) return 'time unavailable';
  const seconds = Math.max(0, Math.floor((Date.now() - then) / 1000));
  if (seconds < 10) return 'just now';
  if (seconds < 60) return plural(seconds, 'second') + ' ago';
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return plural(minutes, 'minute') + ' ago';
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return plural(hours, 'hour') + ' ago';
  const days = Math.floor(hours / 24);
  if (days < 30) return plural(days, 'day') + ' ago';
  if (days < 365) return plural(Math.floor(days / 30), 'month') + ' ago';
  return plural(Math.floor(days / 365), 'year') + ' ago';
}

/** Map the server's rx/tx values onto download/upload using the user's direction settings. */
function directional(rx, tx) {
  return {
    download: state.downloadCounter === 'rx' ? rx : tx,
    upload: state.uploadCounter === 'rx' ? rx : tx,
  };
}

function currentMonthKey() {
  const now = new Date();
  return now.getFullYear() + '-' + String(now.getMonth() + 1).padStart(2, '0');
}

/* ---------- Network ---------- */

async function getJson(url, options = {}) {
  const response = await fetch(url, { cache: 'no-store', ...options });
  let data = {};
  try { data = await response.json(); } catch (e) { /* non-JSON error page */ }
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}

function postJson(url, body = {}) {
  return getJson(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}

/* ---------- Speed graph ---------- */

function drawSpeedGraph() {
  const canvas = $('speedGraph');
  const rect = canvas.getBoundingClientRect();
  if (!rect.width || !rect.height) return;
  const dpr = window.devicePixelRatio || 1;
  canvas.width = Math.round(rect.width * dpr);
  canvas.height = Math.round(rect.height * dpr);
  const ctx = canvas.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

  const w = rect.width, h = rect.height;
  const pad = { left: 52, right: 12, top: 12, bottom: 25 };
  const plotW = w - pad.left - pad.right, plotH = h - pad.top - pad.bottom;
  ctx.clearRect(0, 0, w, h);

  const { samples, start, end, bucketSeconds } = state.graph;
  const span = Math.max(1, end - start);
  const convert = v => state.graphUnit === 'Mbps' ? v * 8 / 1e6 : v / 1e6;
  const peak = samples.reduce((m, p) => Math.max(m, convert(p.download), convert(p.upload)), 0);
  const maxValue = state.graphScale === 'fixed'
    ? (state.graphUnit === 'Mbps' ? 100 : 12.5)
    : Math.max(1, peak) * 1.15;

  // Grid and y-axis labels
  ctx.font = '11px system-ui';
  ctx.fillStyle = '#94a3b8';
  ctx.strokeStyle = '#2b3a50';
  ctx.lineWidth = 1;
  for (let i = 0; i <= 4; i++) {
    const y = pad.top + plotH * i / 4;
    ctx.beginPath();
    ctx.moveTo(pad.left, y);
    ctx.lineTo(w - pad.right, y);
    ctx.stroke();
    ctx.fillText((maxValue * (1 - i / 4)).toFixed(1), 5, y + 4);
  }

  // Points are placed by timestamp, so periods with no samples (app stopped)
  // show as gaps instead of being squeezed out of the x-axis.
  const xFor = t => pad.left + Math.min(1, Math.max(0, (t - start) / span)) * plotW;
  const yFor = v => pad.top + plotH - Math.min(1, convert(v) / maxValue) * plotH;
  const gapLimit = Math.max(bucketSeconds * 2.5, state.pollSeconds * 3);
  const segments = [];
  let current = [];
  for (const p of samples) {
    if (current.length && p.time - current[current.length - 1].time > gapLimit) {
      segments.push(current);
      current = [];
    }
    current.push(p);
  }
  if (current.length) segments.push(current);

  function drawSeries(key, color) {
    for (const segment of segments) {
      const pts = segment.map(p => ({ x: xFor(p.time), y: yFor(p[key]) }));
      if (pts.length === 1) {
        ctx.fillStyle = color;
        ctx.beginPath();
        ctx.arc(pts[0].x, pts[0].y, 2, 0, Math.PI * 2);
        ctx.fill();
        continue;
      }
      const tracePath = () => {
        ctx.beginPath();
        pts.forEach((p, i) => i ? ctx.lineTo(p.x, p.y) : ctx.moveTo(p.x, p.y));
      };
      if (state.graphStyle === 'area') {
        tracePath();
        ctx.lineTo(pts[pts.length - 1].x, pad.top + plotH);
        ctx.lineTo(pts[0].x, pad.top + plotH);
        ctx.closePath();
        ctx.globalAlpha = 0.16;
        ctx.fillStyle = color;
        ctx.fill();
        ctx.globalAlpha = 1;
      }
      tracePath();
      ctx.strokeStyle = color;
      ctx.lineWidth = 2.2;
      ctx.lineJoin = 'round';
      ctx.lineCap = 'round';
      ctx.stroke();
    }
  }

  const css = getComputedStyle(document.documentElement);
  drawSeries('download', css.getPropertyValue('--green').trim() || '#34d399');
  drawSeries('upload', css.getPropertyValue('--blue').trim() || '#60a5fa');

  ctx.fillStyle = '#94a3b8';
  ctx.fillText(describeDuration(state.rangeSeconds) + ' ago', pad.left, h - 6);
  const midLabel = describeDuration(state.rangeSeconds / 2) + ' ago';
  ctx.fillText(midLabel, pad.left + plotW / 2 - ctx.measureText(midLabel).width / 2, h - 6);
  ctx.fillText('Now', w - pad.right - ctx.measureText('Now').width, h - 6);
}

/* ---------- Appearance ---------- */

function setLogoPreview(data) {
  state.logoData = data || '';
  const img = $('logoPreview');
  if (state.logoData) { img.src = state.logoData; img.hidden = false; }
  else { img.removeAttribute('src'); img.hidden = true; }
}

function collectAppearance() {
  return {
    primary_color: $('primaryColor').value,
    accent_color: $('accentColor').value,
    background_color: $('backgroundColor').value,
    card_color: $('cardColor').value,
    text_color: $('textColor').value,
    title_alignment: $('titleAlignment').value,
    logo_width: $('logoWidth').value,
    logo_data: state.logoData,
  };
}

function fillAppearance(appearance = {}) {
  const v = { ...APPEARANCE_DEFAULTS, ...appearance };
  $('primaryColor').value = v.primary_color;
  $('accentColor').value = v.accent_color;
  $('backgroundColor').value = v.background_color;
  $('cardColor').value = v.card_color;
  $('textColor').value = v.text_color;
  $('titleAlignment').value = v.title_alignment;
  $('logoWidth').value = v.logo_width;
  $('logoWidthValue').textContent = v.logo_width;
  setLogoPreview(v.logo_data);
  applyAppearance(v);
}

function applyAppearance(appearance = {}) {
  const v = { ...APPEARANCE_DEFAULTS, ...appearance };
  const root = document.documentElement;
  root.style.setProperty('--green', v.primary_color);
  root.style.setProperty('--blue', v.accent_color);
  root.style.setProperty('--bg', v.background_color);
  root.style.setProperty('--card', v.card_color);
  root.style.setProperty('--text', v.text_color);
  root.style.setProperty('--logo-width', v.logo_width + 'px');
  const title = $('brandTitle');
  title.style.justifyContent = { left: 'flex-start', right: 'flex-end' }[v.title_alignment] || 'center';
  title.style.textAlign = v.title_alignment;
  const logo = $('brandLogo');
  if (v.logo_data) {
    logo.src = v.logo_data;
    logo.style.width = v.logo_width + 'px';
    logo.hidden = false;
  } else {
    logo.removeAttribute('src');
    logo.hidden = true;
  }
  drawSpeedGraph();
}

function loadGraphPreferences() {
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem(GRAPH_PREFS_KEY) || '{}'); } catch (e) { /* ignore */ }
  state.graphStyle = saved.style === 'line' ? 'line' : 'area';
  state.graphScale = saved.scale === 'fixed' ? 'fixed' : 'auto';
  $('chartStyle').value = state.graphStyle;
  $('chartScale').value = state.graphScale;
}

function saveGraphPreferences() {
  try {
    localStorage.setItem(GRAPH_PREFS_KEY, JSON.stringify({ style: state.graphStyle, scale: state.graphScale }));
  } catch (e) { /* storage unavailable */ }
}

/* ---------- Settings ---------- */

async function loadSettings() {
  try {
    const settings = await getJson('/api/interfaces');
    const select = $('interfaceSelect');
    select.replaceChildren(...settings.interfaces.map(name => new Option(name, name)));
    select.value = settings.selected;
    $('deviceName').value = settings.display_name || 'Internet Usage';
    state.downloadCounter = settings.download_counter || 'rx';
    state.uploadCounter = settings.upload_counter || 'tx';
    $('downloadCounter').value = state.downloadCounter;
    $('uploadCounter').value = state.uploadCounter;
    state.savedAppearance = settings.appearance || {};
    fillAppearance(state.savedAppearance);
  } catch (e) {
    console.error(e);
  }
}

/** Close without saving: put back the saved colours, title alignment and logo. */
function closeSettings() {
  $('settingsPanel').classList.remove('open');
  $('logoUpload').value = '';
  if (state.savedAppearance) fillAppearance(state.savedAppearance);
}

async function saveSettings() {
  const button = $('saveSettings');
  button.disabled = true;
  button.textContent = 'Saving…';
  try {
    const saved = await postJson('/api/settings', {
      interface: $('interfaceSelect').value,
      display_name: $('deviceName').value,
      download_counter: $('downloadCounter').value,
      upload_counter: $('uploadCounter').value,
      ...collectAppearance(),
    });
    $('pageTitle').textContent = saved.display_name;
    $('activeInterface').textContent = saved.interface;
    state.downloadCounter = saved.download_counter;
    state.uploadCounter = saved.upload_counter;
    state.savedAppearance = saved.appearance;
    applyAppearance(saved.appearance);
    $('settingsPanel').classList.remove('open');
    await refreshAll();
  } catch (e) {
    alert(e.message);
  } finally {
    button.disabled = false;
    button.textContent = 'Save settings';
  }
}

/* ---------- Data refresh ---------- */

async function refreshStatus() {
  const connection = $('connection');
  try {
    const d = await getJson('/api/status');
    connection.textContent = '● Connected';
    connection.classList.remove('offline');
    $('pageTitle').textContent = d.display_name || 'Internet Usage';
    $('activeInterface').textContent = d.interface;
    state.pollSeconds = d.poll_seconds || state.pollSeconds;

    const rate = directional(d.rx_bps, d.tx_bps);
    const average = directional(d.average_rx_bps, d.average_tx_bps);
    $('downSpeed').textContent = fmtMbps(rate.download);
    $('upSpeed').textContent = fmtMbps(rate.upload);
    $('downSpeedAlt').textContent = fmtMBps(rate.download);
    $('upSpeedAlt').textContent = fmtMBps(rate.upload);
    $('downAverage').textContent = `Average: ${fmtMbps(average.download)} · ${fmtMBps(average.download)}`;
    $('upAverage').textContent = `Average: ${fmtMbps(average.upload)} · ${fmtMBps(average.upload)}`;
    $('lastReset').textContent = d.reset_at ? new Date(d.reset_at).toLocaleString() : 'Not available';
    $('resetElapsed').textContent = d.reset_at ? 'Reset ' + timeAgo(d.reset_at) : 'Reset time unavailable';

    if (state.usageSeconds === 0) {
      const total = directional(d.rx_since_reset, d.tx_since_reset);
      $('downTotal').textContent = fmtBytes(total.download);
      $('upTotal').textContent = fmtBytes(total.upload);
    }
    const updated = d.updated_at ? new Date(d.updated_at).toLocaleTimeString() : '—';
    const warning = d.counter_error ? ` · ⚠ cannot read counters: ${d.counter_error}` : '';
    $('updated').textContent = `Last sample: ${updated} · server samples every ${state.pollSeconds} s · ` +
      `page refreshes every ${STATUS_REFRESH_MS / 1000} s${warning}`;
  } catch (e) {
    connection.textContent = '● Offline';
    connection.classList.add('offline');
    $('updated').textContent = 'Unable to load metrics: ' + e.message;
  }
}

async function refreshHistory() {
  const seconds = state.rangeSeconds;
  try {
    const d = await getJson('/api/usage?seconds=' + seconds);
    if (seconds !== state.rangeSeconds) return; // range changed while loading
    const total = directional(d.rx_bytes, d.tx_bytes);
    $('graphCaption').textContent = `Last ${describeDuration(seconds)}: ` +
      `${fmtBytes(total.download)} downloaded · ${fmtBytes(total.upload)} uploaded`;
    state.graph = {
      start: d.start,
      end: d.end,
      bucketSeconds: d.bucket_seconds,
      samples: d.samples.map(p => ({ time: p.time, ...directional(p.rx, p.tx) })),
    };
    drawSpeedGraph();
  } catch (e) {
    console.error(e);
  }
}

async function refreshUsage() {
  try {
    const d = await getJson('/api/usage?seconds=' + state.usageSeconds);
    const total = directional(d.rx_bytes, d.tx_bytes);
    $('downTotal').textContent = fmtBytes(total.download);
    $('upTotal').textContent = fmtBytes(total.upload);
    const label = state.usageSeconds === 0 ? 'Since reset' : 'Last ' + describeDuration(state.usageSeconds);
    $('downRangeLabel').textContent = label;
    $('upRangeLabel').textContent = label;
    $('usageRangeNote').textContent = `${label}: ${fmtBytes(total.download)} downloaded and ${fmtBytes(total.upload)} uploaded.`;
  } catch (e) {
    $('usageRangeNote').textContent = 'Unable to load usage history: ' + e.message;
  }
}

function renderUsageRows(tbody, rows, emptyText) {
  if (!rows.length) {
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = 3;
    td.className = 'empty';
    td.textContent = emptyText;
    tr.append(td);
    tbody.replaceChildren(tr);
    return;
  }
  tbody.replaceChildren(...rows.map(({ label, rx, tx }) => {
    const usage = directional(rx, tx);
    const tr = document.createElement('tr');
    const cells = [[label, ''], [fmtBytes(usage.download), 'green'], [fmtBytes(usage.upload), 'blue']];
    for (const [text, cls] of cells) {
      const td = document.createElement('td');
      td.textContent = text;
      if (cls) td.className = cls;
      tr.append(td);
    }
    return tr;
  }));
}

async function refreshDaily() {
  const tbody = $('dailyUsage');
  try {
    const month = $('dailyMonth').value || currentMonthKey();
    const d = await getJson('/api/daily?month=' + encodeURIComponent(month));
    const rows = d.days.slice().reverse().map(day => ({
      label: new Date(day.date + 'T00:00:00').toLocaleDateString(undefined, { day: '2-digit', month: 'short', year: 'numeric' }),
      rx: day.rx_bytes,
      tx: day.tx_bytes,
    }));
    renderUsageRows(tbody, rows, 'No usage recorded for this month.');
  } catch (e) {
    renderUsageRows(tbody, [], 'Unable to load daily usage: ' + e.message);
  }
}

async function refreshMonthly() {
  const tbody = $('monthlyUsage');
  try {
    const d = await getJson('/api/monthly');
    const rows = d.months.map(m => ({
      label: new Date(m.month + '-01T00:00:00').toLocaleDateString(undefined, { month: 'long', year: 'numeric' }),
      rx: m.rx_bytes,
      tx: m.tx_bytes,
    }));
    renderUsageRows(tbody, rows, 'No monthly usage recorded yet.');
  } catch (e) {
    renderUsageRows(tbody, [], 'Unable to load monthly usage: ' + e.message);
  }
}

function refreshTables() {
  return Promise.all([refreshDaily(), refreshMonthly()]);
}

function refreshAll() {
  return Promise.all([refreshStatus(), refreshHistory(), refreshUsage(), refreshTables()]);
}

async function runReset(endpoint, message) {
  if (!confirm(message)) return;
  try {
    await postJson(endpoint);
    await refreshAll();
  } catch (e) {
    alert('Could not reset: ' + e.message);
  }
}

/* ---------- Polling ---------- */

function startPolling() {
  if (state.pollTimers.length || document.hidden) return;
  state.pollTimers = [
    setInterval(refreshStatus, STATUS_REFRESH_MS),
    setInterval(refreshHistory, HISTORY_REFRESH_MS),
    setInterval(refreshUsage, HISTORY_REFRESH_MS),
    setInterval(refreshTables, TABLES_REFRESH_MS),
  ];
}

function stopPolling() {
  state.pollTimers.forEach(clearInterval);
  state.pollTimers = [];
}

/* ---------- Event wiring ---------- */

$('chartUnit').addEventListener('change', e => { state.graphUnit = e.target.value; drawSpeedGraph(); });
$('chartRange').addEventListener('change', e => {
  state.rangeSeconds = Number(e.target.value);
  // Show the same period in the Data usage section and the usage cards.
  state.usageSeconds = state.rangeSeconds;
  $('usageRange').value = String(state.rangeSeconds);
  refreshHistory();
  refreshUsage();
});
$('usageRange').addEventListener('change', e => { state.usageSeconds = Number(e.target.value); refreshUsage(); });
$('dailyMonth').value = currentMonthKey();
$('dailyMonth').addEventListener('change', refreshDaily);

// Keep download and upload on different counters.
const otherCounter = value => value === 'rx' ? 'tx' : 'rx';
$('downloadCounter').addEventListener('change', e => {
  if (e.target.value === $('uploadCounter').value) $('uploadCounter').value = otherCounter(e.target.value);
});
$('uploadCounter').addEventListener('change', e => {
  if (e.target.value === $('downloadCounter').value) $('downloadCounter').value = otherCounter(e.target.value);
});

$('chartStyle').addEventListener('change', e => { state.graphStyle = e.target.value; saveGraphPreferences(); drawSpeedGraph(); });
$('chartScale').addEventListener('change', e => { state.graphScale = e.target.value; saveGraphPreferences(); drawSpeedGraph(); });
window.addEventListener('resize', drawSpeedGraph);

$('settingsToggle').addEventListener('click', () => {
  const panel = $('settingsPanel');
  if (panel.classList.contains('open')) { closeSettings(); return; }
  panel.classList.add('open');
  loadSettings();
});
$('cancelSettings').addEventListener('click', closeSettings);
$('saveSettings').addEventListener('click', saveSettings);

['primaryColor', 'accentColor', 'backgroundColor', 'cardColor', 'textColor', 'titleAlignment']
  .forEach(id => $(id).addEventListener('input', () => applyAppearance(collectAppearance())));
$('logoWidth').addEventListener('input', e => {
  $('logoWidthValue').textContent = e.target.value;
  document.documentElement.style.setProperty('--logo-width', e.target.value + 'px');
  $('brandLogo').style.width = e.target.value + 'px';
});
$('logoUpload').addEventListener('change', e => {
  const file = e.target.files[0];
  if (!file) return;
  if (file.size > 500 * 1024) { alert('Please choose a logo smaller than 500 KB.'); e.target.value = ''; return; }
  if (!LOGO_TYPES.includes(file.type)) { alert('Please choose PNG, JPG, WEBP or SVG.'); e.target.value = ''; return; }
  const reader = new FileReader();
  reader.onload = () => { setLogoPreview(reader.result); applyAppearance(collectAppearance()); };
  reader.readAsDataURL(file);
});
$('removeLogo').addEventListener('click', () => {
  setLogoPreview('');
  $('logoUpload').value = '';
  applyAppearance(collectAppearance());
});
$('resetAppearance').addEventListener('click', () => { fillAppearance(APPEARANCE_DEFAULTS); $('logoUpload').value = ''; });

$('resetUsage').addEventListener('click', () => runReset('/api/reset',
  'Reset download and upload totals? Daily and monthly history will be kept.'));
$('resetEverything').addEventListener('click', () => runReset('/api/reset-all',
  'Clear ALL saved usage for this interface, including graph samples, daily records and monthly totals? This cannot be undone.'));

document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    stopPolling();
  } else {
    refreshAll();
    startPolling();
  }
});

/* ---------- Start ---------- */

loadGraphPreferences();
// Load settings first so the RX/TX mapping is known before values are shown.
loadSettings().then(refreshAll);
startPolling();
