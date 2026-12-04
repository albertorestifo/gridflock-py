import { ApiError, getSchema, postPlan, postMesh, postExport } from './api.js';
import { createParamPanel, defaultsOf, sanitizeConfig, describe, humanize } from './params.js';
import { createViewer, parseGlb, COLORS, hex } from './viewer.js';
import { renderSummary, dims, mm, DEFAULT_HEIGHT_LIMIT } from './summary.js';

const $ = (id) => document.getElementById(id);
const DEBOUNCE_MS = 280;
const DEFAULT_BED = [256, 256];
const LS_CURRENT = 'gridflock.current';
const LS_SAVED = 'gridflock.saved';

const app = $('app');
const viewportEl = $('viewport');

const state = {
  schema: null,
  defaults: {},
  config: {},
  name: 'Defaults',
  plan: null,
  view: { mode: 'layout', stack: 0, plate: 0 },
  explode: 0,
  section: 0,
  axis: 'y',
  projection: 'persp',
  planValid: false,
};

let panel = null;
let viewer = null;
let seq = 0;
let controller = null;
let debounceTimer = 0;
let pendingFit = true;
let planDirty = true; // config changed since the last successful plan

// ---------------------------------------------------------------- storage
const store = {
  read(key, fallback) {
    try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; }
  },
  write(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* private mode or quota */ }
  },
};

// ---------------------------------------------------------------- status
function setStatus(kind, text) {
  $('status').dataset.kind = kind;
  $('statusText').textContent = text;
}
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
  for (const s of plan.segments) { const k = sizeKey(s.size); if (!keys.includes(k)) keys.push(k); }
  for (const s of plan.stacks) { const k = sizeKey(s.size); if (!keys.includes(k)) keys.push(k); }
  return keys;
}
function colorOfSizeNum(size) {
  const i = state.plan ? sizeOrder(state.plan).indexOf(sizeKey(size)) : 0;
  return COLORS.sizes[Math.max(0, i) % COLORS.sizes.length];
}
const colorOfSize = (size) => hex(colorOfSizeNum(size));

// ---------------------------------------------------------------- URL hash (view state only)
function readHash() {
  const q = new URLSearchParams(location.hash.slice(1));
  if (q.get('view') === 'stack') state.view = { mode: 'stack', stack: Math.max(0, parseInt(q.get('stack'), 10) || 0), plate: 0 };
  if (q.get('view') === 'plate') state.view = { mode: 'plate', plate: Math.max(0, parseInt(q.get('plate'), 10) || 0), stack: 0 };
  const num = (k) => (q.has(k) ? Math.min(1, Math.max(0, parseFloat(q.get(k)) || 0)) : 0);
  state.explode = num('explode');
  state.section = num('section');
  if (q.get('axis') === 'x') state.axis = 'x';
  if (q.get('cam') === 'ortho') state.projection = 'ortho';
  return q;
}
function writeHash() {
  const q = new URLSearchParams();
  q.set('view', state.view.mode);
  if (state.view.mode === 'stack') q.set('stack', String(state.view.stack));
  if (state.view.mode === 'plate') q.set('plate', String(state.view.plate));
  if (state.explode) q.set('explode', String(state.explode));
  if (state.section) q.set('section', String(state.section));
  if (state.axis !== 'y') q.set('axis', state.axis);
  if (state.projection !== 'persp') q.set('cam', state.projection);
  history.replaceState(null, '', `#${q}`);
}

// ---------------------------------------------------------------- regeneration
function scheduleRegenerate() {
  clearTimeout(debounceTimer);
  setBusy(true);
  setStatus('busy', 'Waiting for input to settle');
  debounceTimer = setTimeout(() => regenerate({ plan: true }), DEBOUNCE_MS);
}

async function regenerate({ plan: needPlan, viewSwitch = false }) {
  clearTimeout(debounceTimer);
  // state.config only ever holds valid values, so a view switch may proceed while a
  // field is half-typed; it then shows the last valid configuration.
  if (panel.hasLocalErrors() && !viewSwitch) {
    setBusy(false);
    setStatus('warn', 'Fix the highlighted field to regenerate');
    return;
  }
  const mine = ++seq;
  if (controller) controller.abort();
  controller = new AbortController();
  const { signal } = controller;
  const t0 = performance.now();
  setBusy(true);
  setStatus('busy', needPlan ? 'Planning' : 'Loading mesh');

  try {
    if (needPlan || !state.plan) {
      const plan = await postPlan(state.config, signal);
      if (mine !== seq) return;
      state.plan = plan;
      state.planValid = true;
      planDirty = false;
      panel.clearServerErrors();
      const nPlates = (plan.build_plates || []).length;
      const badStack = state.view.mode === 'stack' && state.view.stack >= plan.stacks.length;
      const badPlate = state.view.mode === 'plate' && state.view.plate >= nPlates;
      if (badStack || badPlate) {
        state.view = badPlate && nPlates ? { mode: 'plate', plate: nPlates - 1, stack: 0 }
          : badStack && plan.stacks.length ? { mode: 'stack', stack: plan.stacks.length - 1, plate: 0 }
            : { mode: 'layout', stack: 0, plate: 0 };
        pendingFit = true;
        writeHash();
      }
      renderPlanUi();
      setStatus('busy', 'Meshing');
    }
    const view = { ...state.view };
    const buffer = await postMesh(state.config, view, signal);
    if (mine !== seq) return;
    const gltf = await parseGlb(buffer);
    if (mine !== seq) return;
    showModel(gltf.scene, view);
    showMessage('');
    setStale(false);
    setExportEnabled(true);
    const ms = Math.round(performance.now() - t0);
    if (panel.hasLocalErrors()) setStatus('warn', 'Showing the last valid values. Fix the highlighted field.');
    else setStatus('ok', `Up to date · ${viewer.nodeCount()} parts · ${(buffer.byteLength / 1024).toFixed(0)} kB · ${ms} ms`);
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
    setExportEnabled(false);
    const shown = err.field && panel.setServerError(err.field, err.message);
    setStatus('error', shown ? 'Configuration rejected. See the highlighted field.' : `Configuration rejected: ${err.message}`);
    if (viewer.hasModel()) setStale(true);
    else showMessage(err.message);
    return;
  }
  console.error(err);
  setStatus('error', err.message || 'Something went wrong');
  if (viewer.hasModel()) setStale(true);
  else showMessage(err.message || 'Could not load the preview.');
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
    // 'plate': every stack of a build plate; 'stack': one stack isolated. Both in bed coords.
    const holder = view.mode === 'plate'
      ? (plan.build_plates || [])[view.plate]
      : plan.stacks.find((s) => s.index === view.stack) || plan.stacks[view.stack];
    viewer.setModel(scene, {
      mode: 'stack',
      bed: (plan.bed && plan.bed.size) || DEFAULT_BED,
      tower: holder ? holder.prime_tower : null,
      limit: holder ? (holder.height_limit_mm ?? DEFAULT_HEIGHT_LIMIT) : DEFAULT_HEIGHT_LIMIT,
    });
  }
  if (pendingFit) { viewer.setViewDir('iso'); pendingFit = false; }
  updateSliderOutputs();
}

// ---------------------------------------------------------------- plan-driven UI
function renderPlanUi() {
  renderSummary($('summary'), state.plan, {
    colorOfSize,
    active: state.view,
    onSelectStack: (i) => selectView({ mode: 'stack', stack: i, plate: 0 }),
    onSelectPlate: (i) => selectView({ mode: 'plate', plate: i, stack: 0 }),
  });
  renderTabs();
  renderLegend();
}

function renderTabs() {
  const tabs = $('viewTabs');
  tabs.textContent = '';
  const add = (label, view, title) => {
    const selected = sameView(view, state.view);
    const b = document.createElement('button');
    b.type = 'button';
    b.role = 'tab';
    b.textContent = label;
    b.title = title;
    b.setAttribute('aria-selected', String(selected));
    b.addEventListener('click', () => selectView(view));
    tabs.append(b);
  };
  add('Drawer layout', { mode: 'layout', stack: 0, plate: 0 }, 'One set of segments assembled in the drawer');
  const plan = state.plan;
  if (plan && plan.build_plates) {
    for (const bp of plan.build_plates) {
      const n = bp.stacks.length;
      add(`Plate ${bp.index + 1} · ${n} ${n === 1 ? 'stack' : 'stacks'}`, { mode: 'plate', plate: bp.index, stack: 0 },
        `Build plate ${bp.index + 1} as printed: ${bp.stacks.map((i) => `stack ${i + 1}`).join(', ')}, ${mm(bp.height_mm)} mm`);
    }
    // an isolated stack (picked in the summary) gets its own temporary tab
    if (state.view.mode === 'stack' && plan.stacks[state.view.stack]) {
      const s = plan.stacks[state.view.stack];
      add(`Stack ${s.index + 1} only`, { ...state.view }, `${dims(s.size)} mm, ${s.plates} plates, isolated on build plate ${s.build_plate + 1}`);
    }
  } else {
    for (const s of plan ? plan.stacks : []) {
      add(`Stack ${s.index + 1}`, { mode: 'stack', stack: s.index, plate: 0 }, `${dims(s.size)} mm, ${s.plates} plates, as printed`);
    }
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
      if (!segs.length) continue;
      item(colorOfSize(segs[0].size), `${dims(segs[0].size)} mm · ${segs.map((s) => s.id).join(', ')}`);
    }
  } else {
    item(hex(COLORS.pla), 'Plate, PLA');
    item(hex(COLORS.petg), 'Separator, PETG');
    const holder = state.view.mode === 'plate' ? (state.plan.build_plates || [])[state.view.plate] : state.plan.stacks[state.view.stack];
    if (holder && holder.prime_tower) item(hex(COLORS.tower), 'Prime tower', 'swatch-hatch');
  }
}

function sameView(a, b) {
  return a.mode === b.mode && (a.mode === 'layout' || (a.mode === 'plate' ? a.plate === b.plate : a.stack === b.stack));
}

function selectView(view) {
  if (sameView(view, state.view)) return;
  if (!state.planValid && !planDirty) {
    setStatus('error', 'Fix the rejected field before switching views');
    return;
  }
  state.view = view;
  pendingFit = true;
  writeHash();
  if (state.plan) renderPlanUi();
  regenerate({ plan: planDirty || !state.planValid, viewSwitch: true });
}

// ---------------------------------------------------------------- viewport controls
function updateSliderOutputs() {
  const gap = viewer.explodeGap();
  $('explodeOut').textContent = state.explode > 0 ? `${gap.toFixed(1)} mm` : 'off';
  const pos = viewer.sectionPosition();
  $('sectionOut').textContent = pos == null ? 'off' : `${state.axis} ${pos.toFixed(1)}`;
}

function pressGroup(selector, attr, value) {
  document.querySelectorAll(selector).forEach((b) => b.setAttribute('aria-pressed', String(b.dataset[attr] === value)));
}

function bindViewportControls() {
  const explode = $('explode');
  const section = $('section');
  explode.value = state.explode;
  section.value = state.section;
  explode.addEventListener('input', () => {
    state.explode = +explode.value;
    viewer.setExplode(state.explode);
    updateSliderOutputs();
    writeHash();
  });
  section.addEventListener('input', () => {
    state.section = +section.value;
    viewer.setSection(state.section, state.axis);
    updateSliderOutputs();
    writeHash();
  });
  for (const el of [explode, section]) {
    el.addEventListener('dblclick', () => { el.value = 0; el.dispatchEvent(new Event('input')); });
  }
  document.querySelectorAll('[data-axis]').forEach((b) => b.addEventListener('click', () => {
    state.axis = b.dataset.axis;
    pressGroup('[data-axis]', 'axis', state.axis);
    viewer.setSection(state.section, state.axis);
    updateSliderOutputs();
    writeHash();
  }));
  document.querySelectorAll('[data-proj]').forEach((b) => b.addEventListener('click', () => {
    state.projection = b.dataset.proj;
    pressGroup('[data-proj]', 'proj', state.projection);
    viewer.setProjection(state.projection);
    writeHash();
  }));
  document.querySelectorAll('[data-dir]').forEach((b) => b.addEventListener('click', () => viewer.setViewDir(b.dataset.dir)));
  $('fitBtn').addEventListener('click', () => viewer.fit());
  window.addEventListener('keydown', (e) => {
    if (e.key.toLowerCase() !== 'f' || e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.target.closest('input, select, textarea, [contenteditable]')) return;
    viewer.fit();
  });
  pressGroup('[data-axis]', 'axis', state.axis);
  pressGroup('[data-proj]', 'proj', state.projection);
}

function onHover(info, event) {
  const tip = $('tip');
  if (!info || !state.plan) { tip.hidden = true; $('statusRight').textContent = ''; return; }
  let title, detail;
  if (state.view.mode === 'layout') {
    const seg = state.plan.segments.find((s) => s.id === info.segment);
    title = `Segment ${info.segment}`;
    detail = seg ? `${dims(seg.size)} mm · ${seg.cells[0]} × ${seg.cells[1]} cells · ${seg.count} to print · stack ${seg.stack + 1}` : '';
  } else {
    const si = info.stack ?? state.view.stack;
    const stack = state.plan.stacks[si];
    const sTag = state.view.mode === 'plate' && stack ? ` · stack ${si + 1}` : '';
    const z = info.z1 != null ? `z ${mm(info.z0)} to ${mm(info.z1)} mm` : `z ${mm(info.z0)} mm`;
    if (info.kind === 'plate') {
      title = `Plate ${info.level + 1}${stack ? ` of ${stack.plates}` : ''}`;
      detail = `segment ${info.segment}${sTag} · PLA · ${z}`;
    } else if (info.kind === 'prop') {
      title = `Prop ${info.level + 1}`;
      detail = `between plates ${info.level + 1} and ${info.level + 2}${sTag} · PLA · ${z}`;
    } else {
      title = `Separator ${info.level + 1}`;
      detail = `between plates ${info.level + 1} and ${info.level + 2}${sTag} · PETG · ${z}`;
    }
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
  $('statusRight').textContent = `${title} · ${detail}`;
}

// ---------------------------------------------------------------- config management
function persistCurrent() { store.write(LS_CURRENT, { name: state.name, config: state.config }); }

function setName(name) {
  state.name = name;
  $('configName').textContent = name;
}

function applyConfig(partial, name, { fit = true } = {}) {
  const { config, dropped } = sanitizeConfig(state.schema, partial);
  state.config = { ...defaultsOf(state.schema), ...config };
  panel.setConfig(state.config);
  panel.clearServerErrors();
  setName(name);
  persistCurrent();
  if (fit) pendingFit = true;
  planDirty = true;
  regenerate({ plan: true });
  return dropped;
}

function onParamChange(name, value) {
  state.config[name] = value;
  planDirty = true;
  if (!state.name.endsWith(' (edited)')) setName(`${state.name} (edited)`);
  persistCurrent();
  scheduleRegenerate();
}

function renderPresets() {
  const box = $('presets');
  box.textContent = '';
  const presets = state.schema.presets || [];
  if (!presets.length) { box.hidden = true; return; }
  const label = document.createElement('div');
  label.className = 'presets-label';
  label.textContent = 'Presets';
  box.append(label);
  presets.forEach((p, i) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = i === 0 ? 'preset preset-main' : 'preset';
    b.textContent = p.name;
    b.title = 'Replace all parameters with this preset';
    b.addEventListener('click', () => applyConfig(p.config, p.name));
    box.append(b);
  });
}

function renderSaved() {
  const list = $('savedList');
  const saved = store.read(LS_SAVED, []);
  list.textContent = '';
  if (!saved.length) {
    const li = document.createElement('li');
    li.className = 'saved-empty';
    li.textContent = 'Nothing saved yet. Name the current config below to keep it.';
    list.append(li);
    return;
  }
  saved.forEach((entry, i) => {
    const li = document.createElement('li');
    const load = document.createElement('button');
    load.type = 'button';
    load.className = 'menu-item';
    load.textContent = entry.name;
    load.addEventListener('click', () => { applyConfig(entry.config, entry.name); $('configMenu').open = false; });
    const del = document.createElement('button');
    del.type = 'button';
    del.className = 'saved-del';
    del.setAttribute('aria-label', `Delete ${entry.name}`);
    del.title = 'Delete';
    del.textContent = '×';
    del.addEventListener('click', () => {
      const next = store.read(LS_SAVED, []);
      next.splice(i, 1);
      store.write(LS_SAVED, next);
      renderSaved();
    });
    li.append(load, del);
    list.append(li);
  });
}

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

function bindConfigMenu() {
  const menu = $('configMenu');
  document.addEventListener('pointerdown', (e) => { if (menu.open && !menu.contains(e.target)) menu.open = false; });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') menu.open = false; });
  menu.addEventListener('toggle', () => { if (menu.open) { renderSaved(); $('saveName').value = state.name.replace(/ \(edited\)$/, ''); } });

  $('saveForm').addEventListener('submit', (e) => {
    e.preventDefault();
    const name = $('saveName').value.trim();
    if (!name) { $('saveName').focus(); return; }
    const saved = store.read(LS_SAVED, []).filter((s) => s.name !== name);
    saved.unshift({ name, config: state.config, savedAt: new Date().toISOString() });
    store.write(LS_SAVED, saved);
    setName(name);
    persistCurrent();
    renderSaved();
    setStatus('ok', `Saved "${name}" in this browser`);
  });

  $('downloadConfig').addEventListener('click', () => {
    const name = state.name.replace(/ \(edited\)$/, '');
    const body = JSON.stringify({ gridflock_config: 1, name, config: state.config }, null, 2);
    const file = `${name.replace(/[^\w.-]+/g, '_').replace(/^_+|_+$/g, '') || 'gridflock'}.json`;
    download(new Blob([body], { type: 'application/json' }), file);
    menu.open = false;
  });

  $('uploadConfig').addEventListener('click', () => $('uploadInput').click());
  $('uploadInput').addEventListener('change', async (e) => {
    const file = e.target.files[0];
    e.target.value = '';
    if (!file) return;
    try {
      const data = JSON.parse(await file.text());
      const cfg = data && typeof data.config === 'object' && data.config ? data.config : data;
      if (!cfg || typeof cfg !== 'object' || Array.isArray(cfg)) throw new Error('not a config object');
      const dropped = applyConfig(cfg, data.name || file.name.replace(/\.json$/i, ''));
      if (dropped.length) setStatus('warn', `Loaded, ignoring unknown or invalid keys: ${dropped.join(', ')}`);
    } catch (err) {
      setStatus('error', `Could not read ${file.name}: ${err.message}`);
    }
    menu.open = false;
  });

  $('resetConfig').addEventListener('click', () => { applyConfig({}, 'Defaults'); menu.open = false; });
}

// ---------------------------------------------------------------- export
function setExportEnabled(on) {
  $('export3mf').disabled = !on;
  $('exportStl').disabled = !on;
}

function bindExport() {
  const run = async (btn, format) => {
    if (btn.dataset.busy === 'true') return;
    btn.dataset.busy = 'true';
    const label = btn.querySelector('.btn-label');
    const text = label.textContent;
    label.textContent = 'Exporting';
    try {
      const { blob, filename } = await postExport(state.config, format);
      download(blob, filename);
      setStatus('ok', `Exported ${filename} · ${(blob.size / 1024).toFixed(0)} kB`);
    } catch (err) {
      if (err instanceof ApiError && err.status === 422 && err.field && panel.setServerError(err.field, err.message)) {
        setStatus('error', 'Export rejected. See the highlighted field.');
      } else {
        setStatus('error', `Export failed: ${err.message}`);
      }
    } finally {
      btn.dataset.busy = 'false';
      label.textContent = text;
    }
  };
  $('export3mf').addEventListener('click', (e) => run(e.currentTarget, '3mf'));
  $('exportStl').addEventListener('click', (e) => run(e.currentTarget, 'stl-zip'));
}

// ---------------------------------------------------------------- hint
function showHint(param) {
  const box = $('hint');
  box.textContent = '';
  const name = document.createElement('strong');
  name.textContent = param.label || humanize(param.name);
  const meta = document.createElement('span');
  meta.className = 'hint-meta';
  const range = param.min != null && param.max != null ? ` · ${param.min} to ${param.max}${param.unit ? ` ${param.unit}` : ''}` : '';
  meta.textContent = `default ${describe(param, param.default)}${range}`;
  const text = document.createElement('p');
  text.textContent = param.help || 'No description.';
  box.append(name, meta, text);
}

// ---------------------------------------------------------------- boot
async function boot() {
  const query = readHash();
  setExportEnabled(false);
  try {
    state.schema = await getSchema();
  } catch (err) {
    setStatus('error', err.message);
    showMessage(`Could not load the parameter schema. ${err.message}`);
    return;
  }
  state.defaults = defaultsOf(state.schema);

  viewer = createViewer({ canvas: $('canvas'), container: viewportEl, labelsEl: $('labels'), onHover });
  viewer.setProjection(state.projection);
  viewer.setExplode(state.explode);
  viewer.setSection(state.section, state.axis);

  panel = createParamPanel($('paramForm'), state.schema, {
    onChange: onParamChange,
    onHint: showHint,
    onInvalid: () => {
      // Half-typed input: hold the last good result instead of sending garbage.
      clearTimeout(debounceTimer);
      if (controller) controller.abort();
      seq++;
      setBusy(false);
      setStatus('warn', 'Fix the highlighted field to regenerate');
      if (viewer.hasModel()) setStale(true);
    },
  });
  renderPresets();
  renderTabs();
  bindViewportControls();
  bindConfigMenu();
  bindExport();
  renderSummary($('summary'), null, {});

  // ?preset=<index> in the hash applies a schema preset on load (handy for screenshots).
  const presetIndex = query.has('preset') ? parseInt(query.get('preset'), 10) : NaN;
  const preset = (state.schema.presets || [])[presetIndex];
  const saved = store.read(LS_CURRENT, null);
  if (preset) {
    applyConfig(preset.config, preset.name);
  } else if (saved && saved.config) {
    applyConfig(saved.config, saved.name || 'Restored');
  } else {
    applyConfig({}, 'Defaults');
  }
  writeHash();
  window.gridflock = { state, viewer };
}

boot();
