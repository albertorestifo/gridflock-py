// Summary panel rendered from POST /api/plan.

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

export const mm = (v) => String(+(+v).toFixed(2));
export const dims = (size) => `${mm(size[0])} × ${mm(size[1])}`;
const grams = (g) => (g >= 100 ? Math.round(g).toString() : (+g.toFixed(1)).toString());

export const DEFAULT_HEIGHT_LIMIT = 256;

export function renderSummary(root, plan, { colorOfSize, active, onSelectStack, onSelectPlate }) {
  root.textContent = '';
  if (!plan) {
    root.append(h('div', { class: 'summary-empty' },
      h('p', { text: 'No plan yet.' }),
      h('p', { class: 'muted', text: 'The plan appears here once the configuration is valid.' })));
    return;
  }

  const totalPlates = plan.stacks.reduce((a, s) => a + s.plates, 0);
  const pla = plan.stacks.reduce((a, s) => a + s.pla_g, 0);
  const petg = plan.stacks.reduce((a, s) => a + s.petg_g, 0);

  // ---- header
  root.append(h('section', { class: 'sum-section sum-head' },
    h('h2', { text: 'Print plan' }),
    h('p', { class: 'sum-drawer' },
      h('span', { class: 'muted', text: 'Drawer ' }),
      h('span', { class: 'mono', text: `${dims(plan.drawer.size)} mm` })),
    h('dl', { class: 'totals' },
      h('div', {}, h('dt', { text: 'Plates' }), h('dd', { class: 'mono', text: String(totalPlates) })),
      h('div', {}, h('dt', { text: plan.build_plates ? 'Build plates' : 'Stacks' }), h('dd', { class: 'mono', text: String(plan.build_plates ? plan.build_plates.length : plan.stacks.length) })),
      h('div', {}, h('dt', { text: 'PLA' }), h('dd', { class: 'mono', text: `${grams(pla)} g` })),
      h('div', {}, h('dt', { text: 'PETG' }), h('dd', { class: 'mono', text: `${grams(petg)} g` })))));

  // ---- segments
  const rows = plan.segments.map((s) => h('tr', {},
    h('td', {}, h('span', { class: 'swatch', style: `background:${colorOfSize(s.size)}` }), h('span', { class: 'seg-id', text: s.id })),
    h('td', { class: 'mono', text: dims(s.size) }),
    h('td', { class: 'mono', text: `${s.cells[0]} × ${s.cells[1]}` }),
    h('td', { class: 'mono num-cell', text: String(s.count) }),
    h('td', { class: 'mono num-cell', text: String(s.stack + 1) })));
  root.append(h('section', { class: 'sum-section' },
    h('h3', {}, 'Segments', h('span', { class: 'count', text: String(plan.segments.length) })),
    h('table', { class: 'seg-table' },
      h('thead', {}, h('tr', {},
        h('th', { text: 'ID' }), h('th', { text: 'Size, mm' }), h('th', { text: 'Cells' }),
        h('th', { class: 'num-cell', text: 'Qty' }), h('th', { class: 'num-cell', text: 'Stack' }))),
      h('tbody', {}, ...rows))));

  // ---- build plates, with their stacks
  const meter = (value, limit) => {
    const ratio = value / limit;
    const over = ratio > 1 + 1e-9;
    return [over, h('span', { class: `meter ${over ? 'over' : ''}`, role: 'img', 'aria-label': `Height ${mm(value)} of ${mm(limit)} mm` },
      h('span', { class: 'meter-fill', style: `width:${Math.min(100, ratio * 100).toFixed(1)}%` }))];
  };
  const mats = (pla, petg, extra) => h('span', { class: 'stack-row mats' },
    h('span', {}, h('span', { class: 'dot dot-pla' }), h('span', { class: 'mono', text: `${grams(pla)} g` }), ' PLA'),
    h('span', {}, h('span', { class: 'dot dot-petg' }), h('span', { class: 'mono', text: `${grams(petg)} g` }), ' PETG'),
    extra);
  const stackCard = (s) => {
    const selected = active.mode === 'stack' && active.stack === s.index;
    const tower = s.prime_tower ? (s.prime_tower.inside_cell ? 'tower in a cell' : 'tower') : '';
    return h('li', {},
      h('button', {
        type: 'button', class: 'stack-card stack-card-sub', 'aria-pressed': selected ? 'true' : 'false',
        title: `Isolate stack ${s.index + 1} in the viewport`, onclick: () => onSelectStack(s.index),
      },
      h('span', { class: 'stack-title' },
        h('span', { class: 'swatch', style: `background:${colorOfSize(s.size)}` }),
        h('span', { class: 'stack-name', text: `Stack ${s.index + 1}` }),
        h('span', { class: 'mono stack-size', text: `${dims(s.size)} mm` })),
      h('span', { class: 'stack-row' },
        h('span', { class: 'mono', text: `${s.plates} ${s.plates === 1 ? 'plate' : 'plates'} · ${mm(s.height_mm)} mm` }),
        h('span', { class: 'muted', text: [s.rotation ? `rotated ${s.rotation}°` : '', tower].filter(Boolean).join(' · ') }))));
  };
  const plates = plan.build_plates || [];
  if (plates.length) {
    const cards = plates.map((bp) => {
      const selected = active.mode === 'plate' && active.plate === bp.index;
      const limit = bp.height_limit_mm ?? DEFAULT_HEIGHT_LIMIT;
      const [over, bar] = meter(bp.height_mm, limit);
      const t = bp.prime_tower;
      const towerText = !t ? 'no tower' : t.host != null ? `tower: stack ${t.host + 1}` : 'tower beside';
      const members = bp.stacks.map((i) => plan.stacks[i]).filter(Boolean);
      return h('li', { class: 'plate-item' },
        h('button', {
          type: 'button', class: 'stack-card plate-card', 'aria-pressed': selected ? 'true' : 'false',
          title: `Show build plate ${bp.index + 1} in the viewport`, onclick: () => onSelectPlate(bp.index),
        },
        h('span', { class: 'stack-title' },
          h('span', { class: 'stack-name', text: `Plate ${bp.index + 1}` }),
          h('span', { class: 'mono stack-size', text: `${members.length} ${members.length === 1 ? 'stack' : 'stacks'} · ${bp.swaps} swaps` })),
        h('span', { class: 'stack-row' },
          h('span', { class: 'mono', text: `${members.reduce((a, s) => a + s.plates, 0)} plates` }),
          h('span', { class: `mono ${over ? 'over' : ''}`, text: `${mm(bp.height_mm)} / ${mm(limit)} mm` })),
        bar,
        mats(bp.pla_g, bp.petg_g, h('span', { class: 'muted', text: towerText }))),
        h('ul', { class: 'stack-list stack-sublist' }, ...members.map(stackCard)));
    });
    root.append(h('section', { class: 'sum-section' },
      h('h3', {}, 'Build plates', h('span', { class: 'count', text: String(plates.length) })),
      h('ul', { class: 'stack-list' }, ...cards)));
  } else {
    root.append(h('section', { class: 'sum-section' },
      h('h3', {}, 'Stacks', h('span', { class: 'count', text: String(plan.stacks.length) })),
      h('ul', { class: 'stack-list' }, ...plan.stacks.map(stackCard))));
  }

  // ---- split search
  const search = plan.search || [];
  if (search.length) {
    const seg = plan.segmentation || {};
    const rows = search.map((c) => h('tr', { class: c.chosen ? 'chosen' : null, title: c.valid ? '' : 'does not fit the bed' },
      h('td', { class: 'mono', text: `${c.plan_x.join('+')} × ${c.plan_y.join('+')}` }),
      h('td', { class: 'mono num-cell', text: String(c.build_plates) }),
      h('td', { class: 'mono num-cell', text: String(c.stacks) }),
      h('td', { class: 'mono num-cell', text: String(c.segments) }),
      h('td', { class: 'mono num-cell', text: mm(c.max_height) }),
      h('td', { class: 'mono num-cell', text: String(c.swaps) })));
    root.append(h('section', { class: 'sum-section' },
      h('h3', {}, 'Split search', h('span', { class: 'count', text: `${seg.candidates ?? search.length}` })),
      h('table', { class: 'seg-table search-table' },
        h('thead', {}, h('tr', {},
          h('th', { text: 'Cells X × Y' }), h('th', { class: 'num-cell', text: 'Plates' }), h('th', { class: 'num-cell', text: 'Stacks' }),
          h('th', { class: 'num-cell', text: 'Segs' }), h('th', { class: 'num-cell', text: 'Max h' }), h('th', { class: 'num-cell', text: 'Swaps' }))),
        h('tbody', {}, ...rows))));
  }

  // ---- warnings
  const warnings = plan.warnings || [];
  root.append(h('section', { class: 'sum-section' },
    h('h3', {}, 'Warnings', h('span', { class: `count ${warnings.length ? 'count-warn' : ''}`, text: String(warnings.length) })),
    warnings.length
      ? h('ul', { class: 'warn-list' }, ...warnings.map((w) => h('li', { class: /^FAIL\b/.test(w) ? 'warn-fail' : null },
        h('span', { class: 'warn-icon', 'aria-hidden': 'true', text: '!' }), h('span', { text: w }))))
      : h('p', { class: 'muted ok-line', text: 'None. The plan fits the printer as configured.' })));
}
