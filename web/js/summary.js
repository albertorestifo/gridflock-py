// "Your print" panel, rendered from POST /api/plan.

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

export const mm = (v) => String(+(+v).toFixed(1));
export const dims = (size) => `${mm(size[0])} × ${mm(size[1])}`;
const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

export const DEFAULT_HEIGHT_LIMIT = 256;

function howToPrint(plan) {
  const stacked = plan.totals.swaps > 0;
  const many = plan.totals.build_plates > 1;
  const steps = [
    ['Open the 3MF in Bambu Studio.', (plan.printer ? `It is set up for the ${plan.printer.name}. ` : '') + (many
      ? `It has ${plan.totals.build_plates} build plates, already arranged. Print them one after the other.`
      : 'Everything is already arranged on the build plate. Leave it where it is.')],
    stacked
      ? ['Check the filaments.', 'Filament 1 is PLA for the plates, filament 2 is PETG for the thin separator sheets. Pick the spools you loaded for each.']
      : ['Check the filament.', 'This job is a single layer of plates, so only filament 1 (PLA) is used.'],
    ['Leave supports off.', stacked ? 'The PETG sheets do that job. Keep the prime tower where it is.' : 'The plates print flat on the bed.'],
    ['Use dry filament and leave the door open', stacked ? '(if your printer has one). Damp PETG strings and can fuse to the PLA. An open door keeps PLA from overheating.' : '(if your printer has one). An open door keeps PLA from overheating.'],
  ];
  if (stacked) steps.push(['Pull the stack apart.', 'When it has cooled, twist or pry the plates apart at a corner. Small PLA pegs through each PETG sheet hold the plates down while printing; they snap off by hand. Peel off the PETG sheets and pick off any peg stub left on a plate.']);
  return h('ol', { class: 'steps' }, ...steps.map(([lead, rest]) => h('li', {}, h('strong', { text: lead }), ` ${rest}`)));
}

export function renderSummary(root, plan, { colorOfSize, active, onSelectPlate, onExport, exportState = {} }) {
  root.textContent = '';
  if (!plan) {
    root.append(h('div', { class: 'sum-section summary-empty' },
      h('h2', { text: 'Your print' }),
      h('p', { class: 'muted', text: 'Working out how to print your drawer…' })));
    return;
  }

  const t = plan.totals;
  const drawers = plan.config.sets;

  // ---- headline + download
  const busy = exportState.busy;
  root.append(h('section', { class: 'sum-section sum-head' },
    h('h2', { text: 'Your print' }),
    h('p', { class: 'sum-lead' },
      h('strong', { text: plural(t.pieces, 'piece') }), ` for ${plural(drawers, 'drawer')} of ${dims(plan.drawer.size)} mm, on `,
      h('strong', { text: plural(t.build_plates, 'build plate') }), '.'),
    h('button', {
      type: 'button', class: 'btn btn-primary btn-download', id: 'export3mf', disabled: exportState.disabled || busy === '3mf',
      onclick: () => onExport('3mf'),
    }, h('span', { class: 'btn-label', text: busy === '3mf' ? 'Preparing your file…' : 'Download 3MF for Bambu Studio' })),
    h('p', { class: 'sum-alt' },
      h('span', { class: 'mono file-name', text: plan.filename }),
      h('button', { type: 'button', class: 'link', id: 'exportStl', disabled: exportState.disabled || busy === 'stl-zip', onclick: () => onExport('stl-zip') },
        busy === 'stl-zip' ? 'Preparing…' : 'or get STL files (.zip)')),
    exportState.error ? h('p', { class: 'export-error', role: 'alert', text: exportState.error }) : null));

  // ---- problems, only when there are any
  const problems = plan.problems || [];
  if (problems.length) {
    root.append(h('section', { class: 'sum-section' },
      h('h3', { text: 'Heads up' }),
      h('ul', { class: 'warn-list' }, ...problems.map((p) => h('li', { class: p.level === 'error' ? 'warn-fail' : null, title: p.detail || null },
        h('span', { class: 'warn-icon', 'aria-hidden': 'true', text: '!' }), h('span', { text: p.text }))))));
  }

  // ---- build plates and their stacks
  const cards = plan.build_plates.map((bp) => {
    const selected = active.mode === 'plate' && active.plate === bp.index;
    const members = bp.stacks.map((i) => plan.stacks[i]).filter(Boolean);
    return h('li', {},
      h('button', {
        type: 'button', class: 'plate-card', 'aria-pressed': selected ? 'true' : 'false',
        title: `Show build plate ${bp.index + 1} in the preview`, onclick: () => onSelectPlate(bp.index),
      },
      h('span', { class: 'plate-title' },
        h('span', { class: 'plate-name', text: `Build plate ${bp.index + 1}` }),
        h('span', { class: 'plate-meta', text: `${mm(bp.height_mm)} mm tall` })),
      h('span', { class: 'plate-swaps', text: bp.swaps ? `${plural(bp.swaps, 'filament swap')}` : 'No filament swaps' }),
      h('span', { class: 'stack-rows' }, ...members.map((s) => h('span', { class: 'stack-row' },
        h('span', { class: 'swatch', style: `background:${colorOfSize(s.size)}` }),
        h('span', { class: 'stack-count', text: `${s.plates} ×` }),
        h('span', { class: 'stack-size', text: `${dims(s.size)} mm` }),
        h('span', { class: 'stack-height', text: `${mm(s.height_mm)} mm high` }))))));
  });
  root.append(h('section', { class: 'sum-section' },
    h('h3', { text: t.build_plates === 1 ? 'What gets printed' : 'What gets printed, per build plate' }),
    h('ul', { class: 'plate-list' }, ...cards),
    t.swaps ? h('p', { class: 'help', text: `${plural(t.swaps, 'filament swap')} in total. The AMS does them for you.` }) : null));

  // ---- how to print
  root.append(h('section', { class: 'sum-section' }, h('h3', { text: 'How to print' }), howToPrint(plan)));
}
