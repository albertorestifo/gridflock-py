// The "Bins" section: form, preview and "Your bins" panel, driven by /api/bins/*.
// main.js owns the shared viewer, tabs, legend and summary elements and hands them over while
// this section is active.

import { ApiError } from './api.js';
import { parseGlb, COLORS, hex } from './viewer.js';
import { mm, dims } from './summary.js';
import { fmtNum, parseField } from './params.js';

const $ = (id) => document.getElementById(id);
const DEBOUNCE_MS = 300;
const PITCH = 42;
const UNIT = 7;
const HASH_KEYS = { w: 'bw', d: 'bd', u: 'bu', cols: 'bc', rows: 'br', drawer_height: 'bh', label: 'bl', scoop: 'bs', lip: 'bp', count: 'bn', printer: 'printer' };
const PIECE_COLORS = COLORS.sizes;
const CLIP_COLOR = 0xcf6b62;

const h = (tag, attrs = {}, ...children) => {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === false || v == null) continue;
    if (k === 'class') node.className = v;
    else if (k === 'text') node.textContent = v;
    else if (k === 'style') node.style.cssText = v;
    else if (k.startsWith('on')) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? '' : v);
  }
  for (const c of children) if (c != null) node.append(c);
  return node;
};
const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

async function post(path, body, signal) {
  let res;
  try {
    res = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal });
  } catch (err) {
    if (err.name === 'AbortError') throw err;
    throw new ApiError('Could not reach GridStack. Check your connection and try again.');
  }
  if (!res.ok) {
    let message = res.status >= 500 ? 'Something went wrong on our side. Please try again.' : `${res.status} ${res.statusText}`;
    let field = null;
    try { const b = await res.json(); if (b.error && res.status < 500) message = b.error; field = b.field || null; } catch { /* not JSON */ }
    throw new ApiError(message, { status: res.status, field });
  }
  return res;
}

export async function getBinSchema() {
  const res = await fetch('/api/bins/schema');
  if (!res.ok) throw new ApiError('Could not load the bin options.');
  return res.json();
}

export function createBinsSection({ schema, printerField, viewer, viewportEl, setBusy, setStale, showMessage, onHash }) {
  const fields = new Map(schema.fields.map((f) => [f.name, f]));
  const form = $('binForm');
  const state = {
    config: { ...Object.fromEntries(schema.fields.map((f) => [f.name, f.default])), printer: printerField.default },
    heightMode: 'units',
    plan: null,
    view: { mode: 'layout', plate: 0 },
    exportState: { disabled: true, busy: null, error: null },
    active: false,
  };
  const local = new Set();
  let seq = 0;
  let controller = null;
  let timer = 0;
  let pendingFit = true;

  // ------------------------------------------------------------ form
  const input = (name) => $(`b-${name}`);
  function showError(name, msg) {
    const el = $(`e-b-${name}`);
    if (el) el.textContent = msg || '';
    const holder = form.querySelector(`[data-bfield="${name}"]`);
    if (holder) holder.toggleAttribute('data-invalid', Boolean(msg));
  }
  function readNum(name) {
    const f = fields.get(name);
    const r = parseField(input(name).value, f);
    if ('error' in r) { local.add(name); showError(name, r.error); abortPending(); return; }
    local.delete(name);
    showError(name, '');
    change(name, r.value);
  }
  for (const name of ['w', 'd', 'u', 'cols', 'rows', 'count', 'drawer_height']) {
    const el = input(name);
    el.addEventListener('input', () => readNum(name));
    el.addEventListener('blur', () => { if (!local.has(name)) el.value = fmtNum(state.config[name]); });
  }
  form.querySelectorAll('[data-bstep]').forEach((b) => b.addEventListener('click', () => {
    const name = b.dataset.bstep;
    const f = fields.get(name);
    const r = parseField(input(name).value, f);
    const base = 'value' in r ? r.value : state.config[name];
    input(name).value = fmtNum(Math.min(f.max, Math.max(f.min, base + Number(b.dataset.d))));
    readNum(name);
  }));
  for (const name of ['label', 'scoop', 'lip']) input(name).addEventListener('change', (e) => change(name, e.target.checked));
  form.querySelectorAll('input[name="bheight"]').forEach((r) => r.addEventListener('change', () => {
    if (!r.checked) return;
    setHeightMode(r.value);
    if (r.value === 'units') { local.delete('drawer_height'); showError('drawer_height', ''); change('drawer_height', 0); } else {
      const v = state.config.drawer_height || '';
      input('drawer_height').value = v ? fmtNum(v) : '';
      if (v) change('drawer_height', v); else input('drawer_height').focus();
    }
  }));
  const printerSelect = input('printer');
  printerSelect.replaceChildren(...printerField.options.map((o) => h('option', { value: o.value, title: o.label, text: o.hint ? `${o.short || o.label}  ·  ${o.hint}` : o.label })));
  printerSelect.addEventListener('change', () => change('printer', printerSelect.value));
  form.addEventListener('submit', (e) => e.preventDefault());

  function setHeightMode(mode) {
    state.heightMode = mode;
    $('b-units-row').hidden = mode !== 'units';
    $('b-drawer-row').hidden = mode !== 'drawer';
    form.querySelectorAll('input[name="bheight"]').forEach((r) => { r.checked = r.value === mode; });
  }

  function syncForm() {
    const c = state.config;
    for (const name of ['w', 'd', 'u', 'cols', 'rows', 'count']) input(name).value = fmtNum(c[name]);
    input('drawer_height').value = c.drawer_height ? fmtNum(c.drawer_height) : '';
    for (const name of ['label', 'scoop', 'lip']) input(name).checked = c[name];
    printerSelect.value = c.printer;
    setHeightMode(c.drawer_height ? 'drawer' : 'units');
    renderReadouts();
  }

  function renderReadouts() {
    const c = state.config;
    $('b-size-mm').textContent = `${mm(c.w * PITCH - 0.5)} × ${mm(c.d * PITCH - 0.5)} mm outside, in 42 mm grid cells.`;
    const el = $('b-height-mm');
    el.textContent = '';
    const u = state.plan && state.heightMode === 'drawer' ? state.plan.bin.u : c.u;
    const lip = c.lip ? ' + 4.4 mm lip' : '';
    if (state.heightMode === 'drawer') {
      if (state.plan && state.plan.drawer) el.append('Fits ', h('span', { class: 'readout', text: plural(u, 'unit') }), `: ${u * UNIT} mm tall${lip}.`);
      else el.textContent = 'Enter the clear height to size the bin.';
    } else {
      el.append(h('span', { class: 'readout', text: `${u * UNIT} mm` }), ` tall${lip}, the foot included.`);
    }
  }

  function change(name, value) {
    if (state.config[name] === value) return;
    state.config[name] = value;
    if (name === 'printer') state.onPrinter?.(value);
    renderReadouts();
    onHash();
    schedule();
  }

  function abortPending() {
    clearTimeout(timer);
    if (controller) controller.abort();
    seq++;
    setBusy(false);
    if (viewer.hasModel()) setStale(true);
  }

  // ------------------------------------------------------------ hash
  function writeHash(q) {
    q.set('s', 'bins');
    for (const [name, key] of Object.entries(HASH_KEYS)) {
      const v = state.config[name];
      if (typeof v === 'boolean') q.set(key, v ? '1' : '0');
      else if (name !== 'drawer_height' || v) q.set(key, typeof v === 'number' ? fmtNum(v) : v);
    }
    if (state.view.mode === 'plate') { q.set('view', 'plate'); q.set('plate', String(state.view.plate)); }
  }
  function readHash(q) {
    for (const [name, key] of Object.entries(HASH_KEYS)) {
      if (!q.has(key)) continue;
      const raw = q.get(key);
      if (name === 'printer') { if (printerField.options.some((o) => o.value === raw)) state.config.printer = raw; continue; }
      const f = fields.get(name);
      if (f.type === 'bool') { state.config[name] = raw === '1'; continue; }
      const r = parseField(raw, f);
      if ('value' in r) state.config[name] = r.value;
    }
    if (q.get('s') === 'bins' && q.get('view') === 'plate') state.view = { mode: 'plate', plate: Math.max(0, parseInt(q.get('plate'), 10) || 0) };
  }

  // ------------------------------------------------------------ regenerate
  function schedule() {
    clearTimeout(timer);
    if (!state.active) return;
    setBusy(true);
    timer = setTimeout(() => regenerate({ plan: true }), DEBOUNCE_MS);
  }

  function apiConfig() {
    const c = { ...state.config };
    if (state.heightMode === 'units') c.drawer_height = 0;
    return c;
  }

  async function regenerate({ plan: needPlan }) {
    clearTimeout(timer);
    if (local.size) { setBusy(false); return; }
    if (state.heightMode === 'drawer' && !state.config.drawer_height) { setBusy(false); return; }
    const mine = ++seq;
    if (controller) controller.abort();
    controller = new AbortController();
    const { signal } = controller;
    setBusy(true);
    try {
      const bin = apiConfig();
      if (needPlan || !state.plan) {
        const plan = await (await post('/api/bins/plan', { bin }, signal)).json();
        if (mine !== seq) return;
        state.plan = plan;
        clearServerErrors();
        if (state.view.mode === 'plate' && state.view.plate >= plan.build_plates.length) { state.view = { mode: 'layout', plate: 0 }; pendingFit = true; onHash(); }
        state.exportState = { disabled: false, busy: null, error: null };
        renderReadouts();
        renderUi();
      }
      const view = { ...state.view };
      const body = view.mode === 'plate' ? { bin, view: 'plate', plate: view.plate } : { bin, view: 'layout' };
      const buffer = await (await post('/api/bins/mesh', body, signal)).arrayBuffer();
      if (mine !== seq) return;
      const gltf = await parseGlb(buffer);
      if (mine !== seq) return;
      showModel(gltf.scene, view);
      showMessage('');
      setStale(false);
    } catch (err) {
      if (err.name === 'AbortError' || mine !== seq) return;
      if (err instanceof ApiError && err.status === 422) setServerError(err.field, err.message);
      else console.error(err);
      state.exportState = { ...state.exportState, disabled: true };
      if (state.plan) renderUi();
      if (viewer.hasModel()) setStale(true); else showMessage(err.message);
    } finally {
      if (mine === seq) setBusy(false);
    }
  }

  const serverErr = new Set();
  function setServerError(field, message) {
    if (field && fields.has(field) || field === 'printer') { serverErr.add(field); showError(field, message); }
    else { $('binFormError').textContent = message; $('binFormError').hidden = false; }
  }
  function clearServerErrors() {
    for (const f of serverErr) showError(f, '');
    serverErr.clear();
    $('binFormError').hidden = true;
  }

  function pieceColor(id) {
    if (id === 'clip') return CLIP_COLOR;
    const i = state.plan ? state.plan.pieces.findIndex((p) => p.id === id) : 0;
    return PIECE_COLORS[Math.max(0, i) % PIECE_COLORS.length];
  }

  function showModel(scene, view) {
    const plan = state.plan;
    viewportEl.dataset.mode = view.mode === 'plate' ? 'stack' : 'layout';
    if (view.mode === 'layout') {
      viewer.setModel(scene, { mode: 'layout', drawer: [plan.bin.cells[0] * PITCH, plan.bin.cells[1] * PITCH], colorOf: pieceColor });
    } else {
      viewer.setModel(scene, { mode: 'stack', bed: plan.bed.size, tower: null, keepouts: plan.bed.keepouts, limit: plan.bed.height });
    }
    if (pendingFit) { viewer.setViewDir('iso'); pendingFit = false; }
  }

  // ------------------------------------------------------------ tabs, legend, summary
  function selectView(view) {
    if (view.mode === state.view.mode && view.plate === state.view.plate) return;
    state.view = view;
    pendingFit = true;
    onHash();
    renderUi();
    regenerate({ plan: false });
  }

  function renderUi() {
    if (!state.active) return;
    renderTabs();
    renderLegend();
    renderSummary();
  }

  function renderTabs() {
    const tabs = $('viewTabs');
    tabs.textContent = '';
    const add = (label, view, title) => {
      const sel = view.mode === state.view.mode && (view.mode === 'layout' || view.plate === state.view.plate);
      tabs.append(h('button', { type: 'button', role: 'tab', title, 'aria-selected': String(sel), onclick: () => selectView(view), text: label }));
    };
    add('The bin', { mode: 'layout', plate: 0 }, 'One bin as it sits on the grid');
    for (const bp of state.plan ? state.plan.build_plates : []) add(`Build plate ${bp.index + 1}`, { mode: 'plate', plate: bp.index }, `Build plate ${bp.index + 1} as it prints`);
  }

  function renderLegend() {
    const legend = $('legend');
    legend.textContent = '';
    const p = state.plan;
    if (!p) return;
    const item = (color, text) => legend.append(h('span', { class: 'legend-item' }, h('span', { class: 'swatch', style: `background:${hex(color)}` }), text));
    if (state.view.mode === 'layout') {
      if (p.split) p.pieces.forEach((pc) => item(pieceColor(pc.id), `${pc.cells[0]} × ${pc.cells[1]} piece`));
      else item(pieceColor(p.pieces[0].id), `${p.bin.cells[0]} × ${p.bin.cells[1]} bin`);
      if (p.clips_per_bin) item(CLIP_COLOR, plural(p.clips_per_bin, 'clip'));
    } else {
      item(COLORS.pla, 'PLA');
    }
  }

  function howToPrint(p) {
    const steps = [
      ['Open the 3MF in Bambu Studio.', `It is set up for the ${p.printer.name}${p.totals.build_plates > 1 ? `, with ${p.totals.build_plates} build plates already arranged` : ''}. One filament, PLA.`],
      ['Leave supports off.', 'Bins print upright on their feet. The hollow feet and the label shelf print without supports.'],
    ];
    if (p.split && p.clips_per_bin) steps.push(['Snap the pieces together.', `Put the pieces in the grid side by side, then press ${p.clips_per_bin === 1 ? 'the clip' : 'the clips'} down over the two touching walls. They lift out as one bin.`]);
    else if (p.split) steps.push(['Set the pieces side by side.', 'The grid holds each piece in place. The stacking lip leaves no room for clips, so they stay separate.']);
    if (p.bin.label) steps.push(['Label it.', 'The shelf takes 12 mm label-maker tape (Brother TZe, Dymo D1). Stick it on flat, readable from above.']);
    return h('ol', { class: 'steps' }, ...steps.map(([a, b]) => h('li', {}, h('strong', { text: a }), ` ${b}`)));
  }

  function renderSummary() {
    const root = $('summary');
    root.textContent = '';
    const p = state.plan;
    if (!p) {
      root.append(h('div', { class: 'sum-section summary-empty' }, h('h2', { text: 'Your bins' }), h('p', { class: 'muted', text: 'Working out your bin…' })));
      return;
    }
    const b = p.bin;
    const busy = state.exportState.busy;
    const run = (fmt) => runExport(fmt);
    root.append(h('section', { class: 'sum-section sum-head' },
      h('h2', { text: p.count > 1 ? 'Your bins' : 'Your bin' }),
      h('p', { class: 'sum-lead' },
        h('strong', { text: `${p.count > 1 ? `${p.count} × ` : ''}${b.cells[0]} × ${b.cells[1]} × ${b.u}u` }),
        `, ${dims(b.size)} × ${mm(b.size[2])} mm, on `, h('strong', { text: plural(p.totals.build_plates, 'build plate') }),
        `. About ${p.totals.grams} g of PLA.`),
      h('button', { type: 'button', class: 'btn btn-primary btn-download', disabled: state.exportState.disabled || busy === '3mf', onclick: () => run('3mf') },
        h('span', { class: 'btn-label', text: busy === '3mf' ? 'Preparing your file…' : 'Download 3MF for Bambu Studio' })),
      h('p', { class: 'sum-alt' },
        h('span', { class: 'mono file-name', text: p.filename }),
        h('button', { type: 'button', class: 'link', disabled: state.exportState.disabled || busy === 'stl-zip', onclick: () => run('stl-zip') }, busy === 'stl-zip' ? 'Preparing…' : 'or get STL files (.zip)')),
      state.exportState.error ? h('p', { class: 'export-error', role: 'alert', text: state.exportState.error }) : null));

    const facts = [
      ['Inside height', `${mm(b.interior_height_mm)} mm above a flat floor`],
      ['Compartments', b.compartments[0] * b.compartments[1] > 1 ? `${b.compartments[0]} × ${b.compartments[1]}` : 'One open bin'],
      ['Label', b.label ? 'Shelf for 12 mm tape' : 'None'],
      ['Scoop', b.scoop ? (b.scoop_radius_mm ? `${mm(b.scoop_radius_mm)} mm radius` : 'Too short for one') : 'None'],
      ['Stacking lip', b.lip ? 'Yes, 4.4 mm' : 'None'],
    ];
    if (p.drawer) facts.unshift(['Drawer', `${mm(p.drawer.height_mm)} mm clear fits ${plural(p.drawer.max_units, 'unit')}`]);
    root.append(h('section', { class: 'sum-section' }, h('h3', { text: 'The bin' }),
      h('dl', { class: 'facts' }, ...facts.map(([k, v]) => h('div', {}, h('dt', { text: k }), h('dd', { text: v }))))));

    if (p.split) {
      root.append(h('section', { class: 'sum-section' }, h('h3', { text: 'Split to fit the printer' }),
        h('p', { class: 'help', text: `Too big for the ${p.printer.short_name} in one piece, so it prints as ${plural(p.pieces.length, 'piece')} of ${p.pieces.map((x) => `${x.cells[0]} × ${x.cells[1]}`).join(' and ')} cells. Each piece is a complete bin${p.clips_per_bin ? `; ${plural(p.clips_per_bin, 'printed clip')} hold${p.clips_per_bin === 1 ? 's' : ''} them together. No glue.` : ', held in place by the grid.'}` })));
    }

    const cards = p.build_plates.map((bp) => {
      const selected = state.view.mode === 'plate' && state.view.plate === bp.index;
      const what = [bp.pieces ? plural(bp.pieces, p.split ? 'piece' : 'bin') : null, bp.clips ? plural(bp.clips, 'clip') : null].filter(Boolean).join(' + ');
      return h('li', {}, h('button', { type: 'button', class: 'plate-card', 'aria-pressed': String(selected), onclick: () => selectView({ mode: 'plate', plate: bp.index }) },
        h('span', { class: 'plate-title' }, h('span', { class: 'plate-name', text: `Build plate ${bp.index + 1}` }), h('span', { class: 'plate-meta', text: `${mm(bp.height_mm)} mm tall` })),
        h('span', { class: 'plate-swaps', text: what })));
    });
    root.append(h('section', { class: 'sum-section' }, h('h3', { text: 'What gets printed' }), h('ul', { class: 'plate-list' }, ...cards)));
    root.append(h('section', { class: 'sum-section' }, h('h3', { text: 'How to print' }), howToPrint(p)));
  }

  function download(blob, filename) {
    const url = URL.createObjectURL(blob);
    const a = h('a', { href: url, download: filename });
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
  }

  async function runExport(format) {
    if (state.exportState.busy || state.exportState.disabled) return;
    const set = (patch) => { state.exportState = { ...state.exportState, ...patch }; renderUi(); };
    set({ busy: format, error: null });
    try {
      const res = await post('/api/bins/export', { bin: state.plan.config, format });
      const cd = res.headers.get('Content-Disposition') || '';
      const m = /filename="?([^";]+)"?/i.exec(cd);
      download(await res.blob(), m ? m[1] : (format === '3mf' ? 'bins.3mf' : 'bins_stl.zip'));
      set({ busy: null });
    } catch (err) {
      set({ busy: null, error: `The download failed. ${err.message}` });
    }
  }

  return {
    readHash,
    writeHash,
    hover(info) {
      if (!state.plan) return null;
      if (state.view.mode === 'layout') {
        if (info.segment === 'clip') return { title: 'Seam clip', detail: 'Snaps over the two touching walls' };
        const pc = state.plan.pieces.find((x) => x.id === info.segment);
        return pc ? { title: `${dims(pc.size)} mm`, detail: `${pc.cells[0]} × ${pc.cells[1]} cells${state.plan.split ? ' · one piece of the bin' : ''}` } : null;
      }
      return { title: 'PLA', detail: 'Prints upright, no supports' };
    },
    get printer() { return state.config.printer; },
    setPrinter(p) { if (p && p !== state.config.printer) { state.config.printer = p; printerSelect.value = p; state.plan = null; } },
    set onPrinter(fn) { state.onPrinter = fn; },
    activate() {
      state.active = true;
      form.hidden = false;
      syncForm();
      pendingFit = true;
      renderSummary();
      renderTabs();
      renderLegend();
      regenerate({ plan: !state.plan });
    },
    deactivate() {
      state.active = false;
      form.hidden = true;
      clearTimeout(timer);
      if (controller) controller.abort();
      seq++;
    },
  };
}
