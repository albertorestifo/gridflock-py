import { ApiError, getSchema, postPlan, postMesh, postExport } from './api.js';
import { createParamPanel, sanitizeConfig, fmtNum } from './params.js';
import { createViewer, parseGlb, COLORS, hex } from './viewer.js';
import { renderSummary, dims, mm, DEFAULT_HEIGHT_LIMIT } from './summary.js';
import { createBinsSection, getBinSchema } from './bins.js';

const $ = (id) => document.getElementById(id);
const DEBOUNCE_MS = 350;
const DEFAULT_BED = [256, 256];
// Short names for the config in the URL hash, so a configured page can be shared or reloaded.
const HASH_KEYS = { width: 'w', depth: 'd', sets: 'n', style: 'style', printer: 'printer' };

const app = $('app');
const viewportEl = $('viewport');

const state = {
  schema: null,
  config: {},
  plan: null,
  view: { mode: 'layout', plate: 0 },
  explode: 0,
  section: 0,
  planValid: false,
  exportState: { disabled: true, busy: null, error: null },
  tool: 'grid', // section of the page: 'grid' (base grid) | 'bins'
};
let bins = null;
const SUBTITLES = { grid: 'Gridfinity baseplates sized to your drawer', bins: 'Lightweight Gridfinity bins, split to fit your printer' };

let panel = null;
let viewer = null;
let seq = 0;
let controller = null;
let debounceTimer = 0;
let pendingFit = true;
let planDirty = true; // config changed since the last successful plan

// ---------------------------------------------------------------- feedback
function setBusy(busy) { app.dataset.busy = String(busy); }
function setStale(stale) { viewportEl.toggleAttribute('data-stale', stale); $('summary').toggleAttribute('data-stale', stale); }

function showMessage(text) {
  const box = $('vpMessage');
  box.hidden = !text;
  box.textContent = text || '';
}

// ---------------------------------------------------------------- colours
function sizeKey(size) { return `${mm(size[0])}x${mm(size[1])}`; }
function sizeOrder(plan) {
  const keys = [];
  for (const s of [...plan.segments, ...plan.stacks]) { const k = sizeKey(s.size); if (!keys.includes(k)) keys.push(k); }
  return keys;
}
function colorOfSizeNum(size) {
  const i = state.plan ? sizeOrder(state.plan).indexOf(sizeKey(size)) : 0;
  return COLORS.sizes[Math.max(0, i) % COLORS.sizes.length];
}
const colorOfSize = (size) => hex(colorOfSizeNum(size));

// ---------------------------------------------------------------- URL hash: config + view
function readHash() {
  const q = new URLSearchParams(location.hash.slice(1));
  state.tool = q.get('s') === 'bins' && bins ? 'bins' : 'grid';
  if (bins) bins.readHash(q);
  const raw = {};
  for (const [name, key] of Object.entries(HASH_KEYS)) if (q.has(key)) raw[name] = q.get(key);
  state.config = sanitizeConfig(state.schema, raw);
  if (q.get('view') === 'plate' && state.tool === 'grid') state.view = { mode: 'plate', plate: Math.max(0, parseInt(q.get('plate'), 10) || 0) };
  const num = (k) => (q.has(k) ? Math.min(1, Math.max(0, parseFloat(q.get(k)) || 0)) : 0);
  state.explode = num('explode');
  state.section = num('section');
}
function writeHash() {
  const q = new URLSearchParams();
  if (state.tool === 'bins') {
    bins.writeHash(q);
    history.replaceState(null, '', `#${q}`);
    return;
  }
  for (const [name, key] of Object.entries(HASH_KEYS)) {
    const v = state.config[name];
    q.set(key, typeof v === 'number' ? fmtNum(v) : v);
  }
  if (state.view.mode === 'plate') {
    q.set('view', 'plate');
    q.set('plate', String(state.view.plate));
    if (state.explode) q.set('explode', String(state.explode));
    if (state.section) q.set('section', String(state.section));
  }
  history.replaceState(null, '', `#${q}`);
}

// ---------------------------------------------------------------- regeneration
function scheduleRegenerate() {
  clearTimeout(debounceTimer);
  if (state.tool !== 'grid') return;
  setBusy(true);
  debounceTimer = setTimeout(() => regenerate({ plan: true }), DEBOUNCE_MS);
}

async function regenerate({ plan: needPlan, viewSwitch = false }) {
  clearTimeout(debounceTimer);
  if (state.tool !== 'grid') return;
  // state.config only ever holds valid values, so a view switch may proceed while a
  // field is half-typed; it then shows the last valid drawer.
  if (panel.hasLocalErrors() && !viewSwitch) { setBusy(false); return; }
  const mine = ++seq;
  if (controller) controller.abort();
  controller = new AbortController();
  const { signal } = controller;
  setBusy(true);

  try {
    if (needPlan || !state.plan) {
      const plan = await postPlan(state.config, signal);
      if (mine !== seq) return;
      state.plan = plan;
      state.planValid = true;
      planDirty = false;
      panel.clearServerErrors();
      if (state.view.mode === 'plate' && state.view.plate >= plan.build_plates.length) {
        state.view = { mode: 'layout', plate: 0 };
        pendingFit = true;
        writeHash();
      }
      state.exportState = { disabled: false, busy: null, error: null };
      renderPlanUi();
    }
    const view = { ...state.view };
    const buffer = await postMesh(state.config, view, signal);
    if (mine !== seq) return;
    const gltf = await parseGlb(buffer);
    if (mine !== seq) return;
    showModel(gltf.scene, view);
    showMessage('');
    setStale(false);
  } catch (err) {
    if (err.name === 'AbortError' || mine !== seq) return;
    handleError(err);
  } finally {
    if (mine === seq) setBusy(false);
  }
}

function handleError(err) {
  const rejected = err instanceof ApiError && err.status === 422;
  if (rejected) {
    state.planValid = false;
    panel.setServerError(err.field, err.message);
  } else {
    console.error(err);
  }
  state.exportState = { ...state.exportState, disabled: true };
  if (state.plan) renderPlanUi();
  const text = err.message || 'Could not load the preview.';
  if (viewer.hasModel()) { setStale(true); if (!rejected) showMessage(text); } else showMessage(text);
}

function showModel(scene, view) {
  const plan = state.plan;
  viewportEl.dataset.mode = view.mode;
  if (view.mode === 'layout') {
    const bySegment = new Map(plan.segments.map((s) => [s.id, colorOfSizeNum(s.size)]));
    viewer.setModel(scene, {
      mode: 'layout',
      drawer: plan.drawer.size,
      colorOf: (id) => bySegment.get(id) ?? COLORS.sizes[COLORS.sizes.length - 1],
    });
  } else {
    const bp = plan.build_plates[view.plate];
    viewer.setModel(scene, {
      mode: 'stack', // every stack of one build plate, in bed coordinates
      bed: (plan.bed && plan.bed.size) || DEFAULT_BED,
      tower: bp && bp.swaps ? bp.prime_tower : null, // one filament only: the slicer prints no tower
      keepouts: (plan.bed && plan.bed.keepouts) || [],
      limit: bp ? (bp.height_limit_mm ?? DEFAULT_HEIGHT_LIMIT) : DEFAULT_HEIGHT_LIMIT,
    });
  }
  if (pendingFit) { viewer.setViewDir('iso'); pendingFit = false; }
}

// ---------------------------------------------------------------- plan-driven UI
function renderPlanUi() {
  if (state.tool !== 'grid') return;
  renderSummary($('summary'), state.plan, {
    colorOfSize,
    active: state.view,
    onSelectPlate: (i) => selectView({ mode: 'plate', plate: i }),
    onExport: runExport,
    exportState: state.exportState,
  });
  renderTabs();
  renderLegend();
}

function renderTabs() {
  const tabs = $('viewTabs');
  tabs.textContent = '';
  const add = (label, view, title) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.role = 'tab';
    b.textContent = label;
    b.title = title;
    b.setAttribute('aria-selected', String(sameView(view, state.view)));
    b.addEventListener('click', () => selectView(view));
    tabs.append(b);
  };
  add('In the drawer', { mode: 'layout', plate: 0 }, 'How the pieces fit together in one drawer');
  for (const bp of state.plan ? state.plan.build_plates : []) {
    add(`Build plate ${bp.index + 1}`, { mode: 'plate', plate: bp.index }, `Build plate ${bp.index + 1} as it prints, ${mm(bp.height_mm)} mm tall`);
  }
}

function renderLegend() {
  const legend = $('legend');
  legend.textContent = '';
  const item = (color, text, cls = '') => {
    const row = document.createElement('span');
    row.className = 'legend-item';
    const sw = document.createElement('span');
    sw.className = `swatch ${cls}`;
    sw.style.background = color;
    row.append(sw, text);
    legend.append(row);
  };
  if (!state.plan) return;
  if (state.view.mode === 'layout') {
    for (const key of sizeOrder(state.plan)) {
      const segs = state.plan.segments.filter((s) => sizeKey(s.size) === key);
      if (segs.length) item(colorOfSize(segs[0].size), `${segs.length} × ${dims(segs[0].size)} mm`);
    }
  } else {
    const bp = state.plan.build_plates[state.view.plate];
    item(hex(COLORS.pla), 'Plates, PLA');
    if (bp && bp.swaps) {
      item(hex(COLORS.petg), 'Separators, PETG');
      if (bp.prime_tower) item(hex(COLORS.tower), 'Prime tower', 'swatch-hatch');
    }
  }
}

function sameView(a, b) {
  return a.mode === b.mode && (a.mode === 'layout' || a.plate === b.plate);
}

function selectView(view) {
  if (sameView(view, state.view)) return;
  if (!state.planValid && !planDirty) return; // the drawer was rejected: nothing to show yet
  state.view = view;
  pendingFit = true;
  writeHash();
  if (state.plan) renderPlanUi();
  regenerate({ plan: planDirty || !state.planValid, viewSwitch: true });
}

// ---------------------------------------------------------------- viewport controls
function bindViewportControls() {
  const explode = $('explode');
  const section = $('section');
  explode.value = state.explode;
  section.value = state.section;
  explode.addEventListener('input', () => {
    state.explode = +explode.value;
    viewer.setExplode(state.explode);
    writeHash();
  });
  section.addEventListener('input', () => {
    state.section = +section.value;
    viewer.setSection(state.section, 'y');
    writeHash();
  });
  for (const el of [explode, section]) {
    el.addEventListener('dblclick', () => { el.value = 0; el.dispatchEvent(new Event('input')); });
  }
  $('topBtn').addEventListener('click', () => viewer.setViewDir('top'));
  $('resetBtn').addEventListener('click', () => viewer.setViewDir('iso'));
}

function onHover(info, event) {
  const tip = $('tip');
  if (!info || (state.tool === 'grid' && !state.plan)) { tip.hidden = true; return; }
  let title;
  let detail;
  if (state.tool === 'bins') {
    const t = bins.hover(info);
    if (!t) { tip.hidden = true; return; }
    ({ title, detail } = t);
  } else if (state.view.mode === 'layout') {
    const seg = state.plan.segments.find((s) => s.id === info.segment);
    title = seg ? `${dims(seg.size)} mm` : 'Piece';
    detail = seg ? `${seg.cells[0]} × ${seg.cells[1]} grid cells · printed on build plate ${seg.build_plate + 1}` : '';
  } else if (info.kind === 'separator') {
    title = 'Separator sheet';
    detail = 'PETG · peels off after printing';
  } else if (info.kind === 'prop') {
    // PLA between two plates: breakaway anchor pegs through the separator (and support props, if any)
    title = 'Anchor pegs';
    detail = 'PLA · hold the plates down while printing, snap off by hand';
  } else {
    const stack = state.plan.stacks[info.stack];
    title = `Plate ${info.level + 1}${stack ? ` of ${stack.plates}` : ''}`;
    detail = stack ? `${dims(stack.size)} mm · PLA` : 'PLA';
  }
  tip.textContent = '';
  const b = document.createElement('strong');
  b.textContent = title;
  const s = document.createElement('span');
  s.textContent = detail;
  tip.append(b, s);
  tip.hidden = false;
  const r = viewportEl.getBoundingClientRect();
  const x = Math.min(event.clientX - r.left + 14, r.width - tip.offsetWidth - 8);
  const y = Math.min(event.clientY - r.top + 16, r.height - tip.offsetHeight - 8);
  tip.style.transform = `translate(${Math.max(8, x)}px, ${Math.max(8, y)}px)`;
}

// ---------------------------------------------------------------- config
function onParamChange(name, value) {
  if (state.config[name] === value && !planDirty) {
    // back to the value already shown (a typo was fixed): nothing to recompute
    if (!panel.hasLocalErrors()) { clearTimeout(debounceTimer); setBusy(false); setStale(!state.planValid); }
    return;
  }
  state.config[name] = value;
  planDirty = true;
  writeHash();
  scheduleRegenerate();
}

// ---------------------------------------------------------------- export
function download(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

async function runExport(format) {
  if (state.exportState.busy || state.exportState.disabled) return;
  const setExport = (patch) => { state.exportState = { ...state.exportState, ...patch }; if (state.plan) renderPlanUi(); };
  setExport({ busy: format, error: null });
  try {
    const { blob, filename } = await postExport(state.plan.config, format);
    download(blob, filename);
    setExport({ busy: null });
  } catch (err) {
    setExport({ busy: null, error: `The download failed. ${err.message}` });
  }
}

// ---------------------------------------------------------------- section switch: base grid | bins
function showSection(section, { initial = false } = {}) {
  const prev = state.tool;
  state.tool = section;
  for (const b of document.querySelectorAll('.section-switch [role="tab"]')) b.setAttribute('aria-selected', String(b.dataset.section === section));
  $('paramForm').hidden = section !== 'grid';
  $('brandSub').textContent = SUBTITLES[section];
  $('tip').hidden = true;
  showMessage('');
  setStale(false);
  if (section === 'bins') {
    if (!initial && prev === 'grid') bins.setPrinter(state.config.printer);
    bins.activate();
  } else {
    bins.deactivate();
    if (!initial && prev === 'bins' && bins.printer !== state.config.printer) {
      state.config.printer = bins.printer;
      panel.setConfig(state.config);
      planDirty = true;
    }
    pendingFit = true;
    renderTabs();
    if (state.plan) renderPlanUi(); else renderSummary($('summary'), null, {});
    regenerate({ plan: planDirty || !state.plan, viewSwitch: true });
  }
  writeHash();
}

// ---------------------------------------------------------------- boot
async function boot() {
  renderSummary($('summary'), null, {});
  setBusy(true);
  let binSchema = null;
  try {
    [state.schema, binSchema] = await Promise.all([getSchema(), getBinSchema()]);
  } catch (err) {
    setBusy(false);
    showMessage(err.message);
    return;
  }
  viewer = createViewer({ canvas: $('canvas'), container: viewportEl, labelsEl: $('labels'), onHover });
  viewer.setExplode(state.explode);
  viewer.setSection(state.section, 'y');

  panel = createParamPanel($('paramForm'), state.schema, {
    onChange: onParamChange,
    onInvalid: () => {
      // Half-typed input: hold the last good result instead of sending garbage.
      clearTimeout(debounceTimer);
      if (controller) controller.abort();
      seq++;
      setBusy(false);
      if (viewer.hasModel()) setStale(true);
    },
  });
  bins = createBinsSection({
    schema: binSchema,
    printerField: state.schema.fields.find((f) => f.name === 'printer'),
    viewer,
    viewportEl,
    setBusy,
    setStale,
    showMessage,
    onHash: writeHash,
  });
  readHash();
  viewer.setExplode(state.explode);
  viewer.setSection(state.section, 'y');
  panel.setConfig(state.config);
  bindViewportControls();
  for (const b of document.querySelectorAll('.section-switch [role="tab"]')) {
    b.addEventListener('click', () => { if (b.dataset.section !== state.tool) showSection(b.dataset.section); });
  }
  window.gridstack = { state, viewer, bins };
  if (state.tool === 'bins') showSection('bins', { initial: true });
  else { renderTabs(); writeHash(); regenerate({ plan: true }); }
}

boot();
