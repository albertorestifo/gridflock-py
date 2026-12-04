// The drawer form: width, depth, number of drawers, plate style, printer. The markup is in index.html;
// ranges, defaults and the printer list come from GET /api/schema so the page and the server agree.

export const fmtNum = (v) => (Number.isFinite(v) ? String(+(+v).toFixed(3)) : '');

/** Text -> {value} | {error}, in the words a person reads next to the field. */
export function parseField(text, field) {
  const t = String(text).trim().replace(',', '.');
  if (t === '') return { error: 'Enter a number' };
  if (!/^(\d+\.?\d*|\.\d+)$/.test(t)) return { error: 'Enter a number' };
  const v = Number(t);
  const unit = field.unit ? ` ${field.unit}` : '';
  if (field.type === 'int' && !Number.isInteger(v)) return { error: 'Enter a whole number' };
  if (v < field.min) return { error: `Must be at least ${fmtNum(field.min)}${unit}` };
  if (v > field.max) return { error: `Must be at most ${fmtNum(field.max)}${unit}` };
  return { value: v };
}

export function defaultsOf(schema) {
  return Object.fromEntries(schema.fields.map((f) => [f.name, f.default]));
}

/** Any object (URL hash, old link) -> a complete, valid config. Bad or missing values fall back to defaults. */
export function sanitizeConfig(schema, raw) {
  const out = defaultsOf(schema);
  for (const f of schema.fields) {
    const v = raw ? raw[f.name] : undefined;
    if (v == null) continue;
    if (f.type === 'enum') {
      if (f.options.some((o) => o.value === v)) out[f.name] = v;
    } else {
      const r = parseField(v, f);
      if ('value' in r) out[f.name] = r.value;
    }
  }
  return out;
}

export function createParamPanel(form, schema, { onChange, onInvalid }) {
  const fields = new Map(schema.fields.map((f) => [f.name, f]));
  const numeric = schema.fields.filter((f) => f.type !== 'enum');
  const input = (name) => form.querySelector(`#f-${name}`);
  const errorEl = (name) => form.querySelector(`#e-${name}`);
  const holder = (name) => form.querySelector(`[data-field="${name}"]`);
  const formError = form.querySelector('#formError');
  const local = new Set();   // fields whose text is not a valid value right now
  const server = new Set();  // fields the server rejected

  function showError(name, message) {
    const el = errorEl(name);
    if (el) el.textContent = message || '';
    const h = holder(name);
    if (h) h.toggleAttribute('data-invalid', Boolean(message));
    const i = input(name);
    if (i) i.setAttribute('aria-invalid', String(Boolean(message)));
  }

  function read(name) {
    const r = parseField(input(name).value, fields.get(name));
    server.delete(name);
    if ('error' in r) {
      local.add(name);
      showError(name, r.error);
      onInvalid(name);
      return;
    }
    local.delete(name);
    showError(name, '');
    onChange(name, r.value);
  }

  for (const f of numeric) {
    const el = input(f.name);
    el.addEventListener('input', () => read(f.name));
    el.addEventListener('blur', () => { if (!local.has(f.name)) el.value = fmtNum(Number(el.value.trim().replace(',', '.'))); });
    el.addEventListener('keydown', (e) => {
      if (e.key !== 'ArrowUp' && e.key !== 'ArrowDown') return;
      const r = parseField(el.value, f);
      if (!('value' in r)) return;
      e.preventDefault();
      const next = Math.min(f.max, Math.max(f.min, r.value + (e.key === 'ArrowUp' ? 1 : -1) * (e.shiftKey ? 10 : 1)));
      el.value = fmtNum(next);
      read(f.name);
    });
  }

  form.querySelectorAll('.step').forEach((b) => b.addEventListener('click', () => {
    const f = fields.get('sets');
    const el = input('sets');
    const r = parseField(el.value, f);
    const base = 'value' in r ? r.value : f.default;
    el.value = fmtNum(Math.min(f.max, Math.max(f.min, base + Number(b.dataset.step))));
    read('sets');
  }));

  form.querySelectorAll('input[name="style"]').forEach((r) => r.addEventListener('change', () => {
    if (!r.checked) return;
    server.delete('style');
    showError('style', '');
    onChange('style', r.value);
  }));

  // Printer dropdown: options (only printers verified by slicing) from the schema.
  const printerSelect = form.querySelector('#f-printer');
  const printerField = fields.get('printer');
  if (printerSelect && printerField) {
    printerSelect.replaceChildren(...printerField.options.map((o) => {
      const opt = document.createElement('option');
      opt.value = o.value;
      opt.textContent = o.hint ? `${o.short || o.label}  ·  ${o.hint}` : o.label;
      opt.title = o.label;
      return opt;
    }));
    printerSelect.addEventListener('change', () => {
      server.delete('printer');
      showError('printer', '');
      onChange('printer', printerSelect.value);
    });
  }

  form.addEventListener('submit', (e) => e.preventDefault());

  return {
    setConfig(config) {
      for (const f of numeric) {
        input(f.name).value = fmtNum(config[f.name]);
        local.delete(f.name);
        showError(f.name, '');
      }
      form.querySelectorAll('input[name="style"]').forEach((r) => { r.checked = r.value === config.style; });
      if (printerSelect && config.printer) printerSelect.value = config.printer;
    },
    hasLocalErrors: () => local.size > 0,
    /** Show a server rejection next to its field, or under the form when it is about the drawer as a whole. */
    setServerError(field, message) {
      if (field && fields.has(field)) {
        server.add(field);
        showError(field, message);
        formError.hidden = true;
      } else {
        formError.textContent = message;
        formError.hidden = false;
      }
    },
    clearServerErrors() {
      for (const name of server) showError(name, '');
      server.clear();
      formError.hidden = true;
    },
  };
}
