// Parameter panel generated from GET /api/schema.
// No parameter names are hard-coded: everything comes from the schema.

const el = (tag, attrs = {}, ...children) => {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === false || v == null) continue;
    if (k === 'class') node.className = v;
    else if (k === 'text') node.textContent = v;
    else if (k.startsWith('on')) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? '' : v);
  }
  for (const c of children) if (c != null) node.append(c);
  return node;
};

export const fmtNum = (v) => (Number.isFinite(v) ? String(+(+v).toFixed(6)) : '');

const ACRONYMS = new Set(['pla', 'petg', 'abs', 'asa', 'tpu', 'pva', 'ams', 'stl', 'id', 'xy', 'z']);
export const humanize = (name) => {
  const s = name.split('_').map((w) => (ACRONYMS.has(w) ? w.toUpperCase() : w)).join(' ');
  return s.charAt(0).toUpperCase() + s.slice(1);
};

const decimals = (step) => {
  const s = String(step ?? 1);
  const i = s.indexOf('.');
  return i < 0 ? 0 : s.length - i - 1;
};

function parseNumber(text, param) {
  const t = text.trim().replace(',', '.');
  if (t === '') return { error: 'Required' };
  if (!/^[-+]?(\d+\.?\d*|\.\d+)$/.test(t)) return { error: 'Not a number' };
  const v = Number(t);
  if (param.type === 'int' && !Number.isInteger(v)) return { error: 'Whole numbers only' };
  if (param.min != null && v < param.min) return { error: `Minimum is ${fmtNum(param.min)}` };
  if (param.max != null && v > param.max) return { error: `Maximum is ${fmtNum(param.max)}` };
  return { value: v };
}

const equal = (a, b) => (Array.isArray(a) && Array.isArray(b)
  ? a.length === b.length && a.every((x, i) => x === b[i])
  : a === b);

export function defaultsOf(schema) {
  const out = {};
  for (const g of schema.groups) for (const p of g.params) {
    out[p.name] = Array.isArray(p.default) ? [...p.default] : p.default;
  }
  return out;
}

/** Keep only keys the schema knows, with values of the right shape. Returns {config, dropped}. */
export function sanitizeConfig(schema, raw) {
  const config = {};
  const dropped = [];
  const params = new Map(schema.groups.flatMap((g) => g.params.map((p) => [p.name, p])));
  for (const [k, v] of Object.entries(raw || {})) {
    const p = params.get(k);
    const n = p && (p.type === 'vec2' ? 2 : p.type === 'vec4' ? 4 : 0);
    const ok = p && (
      (p.type === 'list' && Array.isArray(v) && v.every((x) => typeof x === 'number' && Number.isFinite(x))) ||
      (p.type === 'bool' && typeof v === 'boolean')
      || ((p.type === 'number' || p.type === 'int') && typeof v === 'number' && Number.isFinite(v))
      || (p.type === 'enum' && (p.options || []).some((o) => o.value === v))
      || (n && Array.isArray(v) && v.length === n && v.every((x) => typeof x === 'number' && Number.isFinite(x)))
    );
    if (ok) config[k] = Array.isArray(v) ? [...v] : v; else dropped.push(k);
  }
  return { config, dropped };
}

export function createParamPanel(form, schema, { onChange, onHint, onInvalid }) {
  const fields = new Map();
  form.textContent = '';

  const showHint = (p) => onHint && onHint(p);

  function numberInput(param, label, commit) {
    const input = el('input', {
      type: 'text', inputmode: param.type === 'int' ? 'numeric' : 'decimal',
      class: 'num', spellcheck: 'false', 'aria-label': label,
    });
    input.addEventListener('input', commit);
    input.addEventListener('keydown', (e) => {
      if (e.key !== 'ArrowUp' && e.key !== 'ArrowDown') return;
      e.preventDefault();
      const step = (param.step ?? 1) * (e.shiftKey ? 10 : 1);
      const cur = parseNumber(input.value, { type: 'number' }).value ?? 0;
      let v = cur + (e.key === 'ArrowUp' ? step : -step);
      const d = Math.max(decimals(param.step), param.type === 'int' ? 0 : decimals(cur));
      v = +v.toFixed(d);
      if (param.min != null) v = Math.max(param.min, v);
      if (param.max != null) v = Math.min(param.max, v);
      input.value = fmtNum(v);
      commit();
    });
    input.addEventListener('blur', () => {
      const r = parseNumber(input.value, param);
      if ('value' in r) input.value = fmtNum(r.value);
    });
    return input;
  }

  function buildField(param) {
    const id = `p-${param.name}`;
    const label = param.label || humanize(param.name);
    const f = { param, value: param.default, localError: '', serverError: '' };

    const resetBtn = el('button', {
      type: 'button', class: 'reset', title: `Reset to default (${describe(param, param.default)})`,
      'aria-label': `Reset ${label} to default`,
      onclick: () => { f.write(param.default); emit(param.default); },
    }, '↺');
    const labelEl = el('label', { class: 'field-label', for: id, text: label });
    const control = el('div', { class: `control control-${param.type}` });
    const error = el('div', { class: 'field-error', role: 'alert' });
    const row = el('div', { class: 'field', 'data-type': param.type, 'data-name': param.name },
      el('div', { class: 'field-head' }, labelEl, resetBtn), control, error);

    const emit = (value) => {
      f.value = value;
      f.localError = '';
      refresh();
      onChange(param.name, value);
    };
    const refresh = () => {
      const msg = f.localError || f.serverError;
      error.textContent = msg;
      row.toggleAttribute('data-invalid', !!msg);
      row.toggleAttribute('data-modified', !equal(f.value, param.default));
      updateGroupCounts();
    };
    f.refresh = refresh;

    if (param.type === 'bool') {
      const input = el('input', { type: 'checkbox', id, class: 'check' });
      input.addEventListener('change', () => emit(input.checked));
      control.append(input);
      f.write = (v) => { input.checked = !!v; f.value = !!v; refresh(); };
    } else if (param.type === 'enum') {
      const select = el('select', { id, class: 'select' },
        ...(param.options || []).map((o) => el('option', { value: String(o.value), text: o.label ?? String(o.value) })));
      select.addEventListener('change', () => {
        const o = (param.options || [])[select.selectedIndex];
        emit(o ? o.value : select.value);
      });
      control.append(select);
      f.write = (v) => {
        select.selectedIndex = Math.max(0, (param.options || []).findIndex((o) => o.value === v));
        f.value = v; refresh();
      };
    } else if (param.type === 'list') { // comma-separated whole numbers, empty = auto
      const input = el('input', { type: 'text', id, class: 'num num-list', spellcheck: 'false', placeholder: 'auto', 'aria-label': label });
      const parse = () => {
        const t = input.value.trim();
        if (!t) return { value: [] };
        const parts = t.split(/[\s,;]+/).filter(Boolean);
        const out = [];
        for (const x of parts) {
          const r = parseNumber(x, { ...param, type: 'int' });
          if ('error' in r) return { error: `${x}: ${r.error}` };
          out.push(r.value);
        }
        return { value: out };
      };
      input.addEventListener('input', () => {
        const r = parse();
        if ('error' in r) { f.localError = r.error; refresh(); if (onInvalid) onInvalid(param.name); return; }
        emit(r.value);
      });
      control.append(input);
      f.write = (v) => {
        const same = document.activeElement === input && equal(parse().value, v);
        if (!same) input.value = (v || []).join(', ');
        f.value = [...(v || [])]; f.localError = ''; refresh();
      };
    } else if (param.type === 'vec2' || param.type === 'vec4') {
      const n = param.type === 'vec2' ? 2 : 4;
      const names = param.labels || (n === 2 ? ['X', 'Y'] : ['1', '2', '3', '4']);
      const inputs = [];
      const commit = () => {
        const parsed = inputs.map((i) => parseNumber(i.value, param));
        inputs.forEach((i, k) => i.toggleAttribute('data-bad', 'error' in parsed[k]));
        const bad = parsed.findIndex((r) => 'error' in r);
        if (bad >= 0) {
          f.localError = `${names[bad]}: ${parsed[bad].error}`;
          refresh();
          if (onInvalid) onInvalid(param.name);
          return;
        }
        emit(parsed.map((r) => r.value));
      };
      for (let k = 0; k < n; k++) {
        const input = numberInput(param, `${label} ${names[k]}`, commit);
        if (k === 0) input.id = id;
        inputs.push(input);
        control.append(el('span', { class: 'vec-cell' }, el('span', { class: 'vec-tag', text: names[k] }), input));
      }
      if (param.unit) control.append(el('span', { class: 'unit', text: param.unit }));
      f.write = (v) => {
        inputs.forEach((i, k) => {
          const same = document.activeElement === i && parseNumber(i.value, param).value === v[k];
          if (!same) i.value = fmtNum(v[k]);
          i.removeAttribute('data-bad');
        });
        f.value = [...v]; f.localError = ''; refresh();
      };
    } else { // number | int
      const commit = () => {
        const r = parseNumber(input.value, param);
        if ('error' in r) { f.localError = r.error; refresh(); if (onInvalid) onInvalid(param.name); return; }
        emit(r.value);
      };
      const input = numberInput(param, label, commit);
      input.id = id;
      control.append(input);
      if (param.unit) control.append(el('span', { class: 'unit', text: param.unit }));
      f.write = (v) => {
        const same = document.activeElement === input && parseNumber(input.value, param).value === v;
        if (!same) input.value = fmtNum(v);
        f.value = v; f.localError = ''; refresh();
      };
    }

    row.addEventListener('pointerenter', () => showHint(param));
    row.addEventListener('focusin', () => showHint(param));
    if (param.help) labelEl.title = param.help;
    f.row = row;
    return f;
  }

  const groups = [];
  function updateGroupCounts() {
    for (const g of groups) {
      const n = g.fields.filter((f) => f.row && f.row.hasAttribute('data-modified')).length;
      const bad = g.fields.some((f) => f.row && f.row.hasAttribute('data-invalid'));
      g.count.textContent = n ? `${n} changed` : '';
      g.details.toggleAttribute('data-invalid', bad);
    }
  }

  for (const group of schema.groups) {
    const count = el('span', { class: 'group-count' });
    const body = el('div', { class: 'group-body' });
    const details = el('details', { class: 'group', open: true },
      el('summary', {}, el('span', { class: 'group-name', text: group.name }), count), body);
    const g = { details, count, fields: [] };
    groups.push(g);
    for (const param of group.params) {
      const f = buildField(param);
      fields.set(param.name, f);
      g.fields.push(f);
      body.append(f.row);
    }
    form.append(details);
  }
  form.addEventListener('submit', (e) => e.preventDefault());

  return {
    /** Write a full config into the form without firing onChange. */
    setConfig(config) {
      for (const [name, f] of fields) if (name in config) f.write(config[name]);
    },
    /** True while some field holds text that cannot be sent (typing in progress). */
    hasLocalErrors: () => [...fields.values()].some((f) => f.localError),
    clearServerErrors() {
      for (const f of fields.values()) if (f.serverError) { f.serverError = ''; f.refresh(); }
    },
    /** Returns false when the field is unknown, so the caller can show the error elsewhere. */
    setServerError(name, message) {
      const f = fields.get(name);
      if (!f) return false;
      f.serverError = message;
      f.refresh();
      const group = f.row.closest('details');
      if (group) group.open = true;
      return true;
    },
  };
}

export function describe(param, v) {
  if (param.type === 'bool') return v ? 'on' : 'off';
  if (param.type === 'enum') {
    const o = (param.options || []).find((x) => x.value === v);
    return o ? (o.label ?? String(o.value)) : String(v);
  }
  if (param.type === 'list') return v && v.length ? v.join(', ') : 'auto';
  const u = param.unit ? ` ${param.unit}` : '';
  if (Array.isArray(v)) return v.map(fmtNum).join(' × ') + u;
  return fmtNum(v) + u;
}
