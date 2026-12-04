// three.js viewport. Model space is millimetres, Z up (as delivered by the API);
// everything lives under `root`, which is rotated so model Z maps to three's Y.

import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';

export const COLORS = {
  background: 0xe7eaee,
  pla: 0x93a3b5,
  petg: 0xf0701f,
  edge: 0x27303b,
  petgEdge: 0x9a3d06,
  bed: 0xd9dee4,
  bedLine: 0xb9c1cb,
  bedOutline: 0x6d7887,
  tower: 0xb7791f,
  limit: 0x8f99a6,
  drawer: 0x3d4753,
  // Categorical palette for distinct segment sizes in the layout view.
  sizes: [0x5b84b1, 0xe0a04a, 0x5fa58a, 0xa9799f, 0xcf6b62, 0x8b8f6a, 0x6aa3b8, 0x9a9a9a],
};

export const hex = (n) => `#${n.toString(16).padStart(6, '0')}`;

const FOV = 32;
const MAX_EXPLODE_GAP = 24; // mm between levels at slider = 1
const loader = new GLTFLoader();

export function parseGlb(buffer) {
  return new Promise((resolve, reject) => loader.parse(buffer, '', resolve, reject));
}

/** "plate:<level>:<segment>" | "separator:<level>" | "prop:<level>", optional "@<stack>" suffix
 *  -> {kind, level, segment, stack} */
function parseNodeName(obj) {
  const full = (obj.userData && obj.userData.name) || obj.name || '';
  const at = full.lastIndexOf('@');
  const raw = at >= 0 ? full.slice(0, at) : full;
  const stack = at >= 0 ? parseInt(full.slice(at + 1), 10) : (Number.isFinite(obj.userData.stack) ? obj.userData.stack : null);
  const [kind, level, ...rest] = raw.split(':');
  if (kind !== 'plate' && kind !== 'separator' && kind !== 'prop') return null;
  const lv = Number.isFinite(obj.userData.level) ? obj.userData.level : parseInt(level, 10) || 0;
  return { kind, level: lv, segment: rest.join(':') || obj.userData.segment || null, stack };
}

function solidMaterial(color, clippingPlanes) {
  const m = new THREE.MeshStandardMaterial({
    color, roughness: 0.78, metalness: 0, flatShading: true, side: THREE.DoubleSide,
    polygonOffset: true, polygonOffsetFactor: 1, polygonOffsetUnits: 1, clippingPlanes,
  });
  // Darken back faces so the inside of a sectioned part reads as cut material.
  m.onBeforeCompile = (shader) => {
    shader.fragmentShader = shader.fragmentShader.replace(
      '#include <color_fragment>',
      '#include <color_fragment>\n if (!gl_FrontFacing) diffuseColor.rgb *= 0.5;',
    );
  };
  return m;
}

export function createViewer({ canvas, container, labelsEl, onHover }) {
  const renderer = new THREE.WebGLRenderer({ canvas, antialias: true, stencil: true, preserveDrawingBuffer: true });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  renderer.setClearColor(COLORS.background);
  renderer.localClippingEnabled = true;

  const scene = new THREE.Scene();
  scene.add(new THREE.HemisphereLight(0xffffff, 0x9aa3ad, 1.5));
  const headlight = new THREE.DirectionalLight(0xffffff, 1.7);
  scene.add(headlight);

  const root = new THREE.Group();
  root.rotation.x = -Math.PI / 2; // model Z up -> world Y up
  scene.add(root);
  const modelGroup = new THREE.Group();
  const decorGroup = new THREE.Group();
  root.add(decorGroup, modelGroup);
  // Section caps live in world space on the clip plane (see buildCaps).
  const capGroup = new THREE.Group();
  capGroup.visible = false;
  scene.add(capGroup);

  const persp = new THREE.PerspectiveCamera(FOV, 1, 1, 50000);
  const ortho = new THREE.OrthographicCamera(-1, 1, 1, -1, -20000, 50000);
  let camera = persp;
  persp.position.set(300, 300, 400);

  const controls = new OrbitControls(camera, canvas);
  controls.enableDamping = false;
  controls.zoomSpeed = 1.2;
  controls.screenSpacePanning = true;
  controls.addEventListener('change', requestRender);
  controls.addEventListener('start', () => { userMoved = true; });

  const clipPlane = new THREE.Plane(new THREE.Vector3(0, 0, -1), 0);
  const clipping = []; // shared by all model materials; empty = section off

  const state = {
    mode: 'layout', explode: 0, section: 0, axis: 'y',
    bounds: null,       // model-space Box3 of the un-exploded model
    nodes: [],          // [{obj, info, baseZ, material}]
    labels: [],         // [{el, pos: Vector3 (model space)}]
    hovered: null,
  };

  let dirty = true;
  let userMoved = true; // false between a programmatic fit and the first user camera move
  let ortHalf = 200; // ortho half height at zoom 1
  function requestRender() { dirty = true; }

  // ---------- sizing ----------
  function resize(refit = true) {
    if (refit && !userMoved && state.nodes.length) { fit(); return; }
    const w = Math.max(1, container.clientWidth);
    const h = Math.max(1, container.clientHeight);
    renderer.setSize(w, h, false);
    const aspect = w / h;
    persp.aspect = aspect;
    persp.updateProjectionMatrix();
    ortho.left = -ortHalf * aspect; ortho.right = ortHalf * aspect;
    ortho.top = ortHalf; ortho.bottom = -ortHalf;
    ortho.updateProjectionMatrix();
    requestRender();
  }
  new ResizeObserver(() => resize()).observe(container);

  // ---------- helpers ----------
  const disposables = new Set();
  const track = (x) => { disposables.add(x); return x; };

  function clearGroup(group) {
    group.traverse((o) => {
      if (o.geometry) o.geometry.dispose();
      if (o.material) (Array.isArray(o.material) ? o.material : [o.material]).forEach((m) => m.dispose());
    });
    group.clear();
  }

  function lineLoop(points, color, opts = {}) {
    const geo = new THREE.BufferGeometry().setFromPoints(points.map((p) => new THREE.Vector3(...p)));
    const mat = opts.dashed
      ? new THREE.LineDashedMaterial({ color, dashSize: 6, gapSize: 4, transparent: true, opacity: opts.opacity ?? 1 })
      : new THREE.LineBasicMaterial({ color, transparent: opts.opacity != null, opacity: opts.opacity ?? 1 });
    const line = opts.segments ? new THREE.LineSegments(geo, mat) : new THREE.LineLoop(geo, mat);
    if (opts.dashed) line.computeLineDistances();
    return line;
  }

  function addLabel(text, pos, cls = '') {
    const node = document.createElement('div');
    node.className = `vp-label ${cls}`;
    node.textContent = text;
    labelsEl.append(node);
    state.labels.push({ el: node, pos: new THREE.Vector3(...pos) });
  }

  function clearLabels() {
    labelsEl.textContent = '';
    state.labels = [];
  }

  const fmt = (v) => String(+(+v).toFixed(2));

  // ---------- decor ----------
  function buildStackDecor({ bed, tower, limit, keepouts = [] }) {
    const [bx, by] = bed;
    const z = -0.06;
    const plate = new THREE.Mesh(
      new THREE.PlaneGeometry(bx, by),
      new THREE.MeshBasicMaterial({ color: COLORS.bed, side: THREE.DoubleSide, polygonOffset: true, polygonOffsetFactor: 2, polygonOffsetUnits: 2 }),
    );
    plate.position.set(bx / 2, by / 2, z);
    decorGroup.add(plate);

    const grid = [];
    const step = bx % 32 === 0 && by % 32 === 0 ? 32 : 25;
    for (let x = step; x < bx - 1e-6; x += step) grid.push([x, 0, z + 0.02], [x, by, z + 0.02]);
    for (let y = step; y < by - 1e-6; y += step) grid.push([0, y, z + 0.02], [bx, y, z + 0.02]);
    if (grid.length) decorGroup.add(lineLoop(grid, COLORS.bedLine, { segments: true }));
    decorGroup.add(lineLoop([[0, 0, z + 0.03], [bx, 0, z + 0.03], [bx, by, z + 0.03], [0, by, z + 0.03]], COLORS.bedOutline));
    addLabel(`Bed ${fmt(bx)} × ${fmt(by)}`, [0, 0, 0], 'label-bed');

    if (limit) {
      decorGroup.add(lineLoop([[0, 0, limit], [bx, 0, limit], [bx, by, limit], [0, by, limit]], COLORS.limit, { dashed: true, opacity: 0.9 }));
      decorGroup.add(lineLoop(
        [[0, 0, 0], [0, 0, limit], [bx, 0, 0], [bx, 0, limit], [bx, by, 0], [bx, by, limit], [0, by, 0], [0, by, limit]],
        COLORS.limit, { dashed: true, segments: true, opacity: 0.55 },
      ));
      addLabel(`Printer height ${fmt(limit)} mm`, [0, 0, limit], 'label-limit');
    }

    // printer keep-out zones (e.g. the X1 / P1 front-left corner): nothing is placed there
    for (const [x0, y0, x1, y1] of keepouts) {
      const kz = 0.04;
      decorGroup.add(lineLoop([[x0, y0, kz], [x1, y0, kz], [x1, y1, kz], [x0, y1, kz]], COLORS.limit, { dashed: true }));
      addLabel('Keep-out', [(x0 + x1) / 2, (y0 + y1) / 2, 0], 'label-limit');
    }

    if (tower) {
      const { x, y, w, d } = tower;
      const tz = 0.05;
      const fill = new THREE.Mesh(
        new THREE.PlaneGeometry(w, d),
        new THREE.MeshBasicMaterial({ color: COLORS.tower, transparent: true, opacity: 0.22, side: THREE.DoubleSide, depthWrite: false }),
      );
      fill.position.set(x + w / 2, y + d / 2, tz);
      decorGroup.add(fill);
      const hatch = [];
      const pitch = 5;
      for (let k = pitch; k < w + d; k += pitch) {
        const x0 = Math.min(k, w), y0 = Math.max(0, k - w);
        const x1 = Math.max(0, k - d), y1 = Math.min(k, d);
        hatch.push([x + x0, y + y0, tz], [x + x1, y + y1, tz]);
      }
      decorGroup.add(lineLoop(hatch, COLORS.tower, { segments: true, opacity: 0.7 }));
      decorGroup.add(lineLoop([[x, y, tz], [x + w, y, tz], [x + w, y + d, tz], [x, y + d, tz]], COLORS.tower));
      addLabel('Prime tower', [x + w / 2, y + d / 2, 0], 'label-tower');
    }
  }

  function buildLayoutDecor({ drawer }) {
    const [dx, dy] = drawer;
    const z = -0.05, m = 0;
    decorGroup.add(lineLoop([[-m, -m, z], [dx + m, -m, z], [dx + m, dy + m, z], [-m, dy + m, z]], COLORS.drawer));
    // Dimension lines along the front and left edges.
    const o = Math.max(12, Math.min(dx, dy) * 0.05), t = o * 0.35;
    const dims = [
      [0, -o, z], [dx, -o, z], [0, -o - t, z], [0, -o + t, z], [dx, -o - t, z], [dx, -o + t, z],
      [-o, 0, z], [-o, dy, z], [-o - t, 0, z], [-o + t, 0, z], [-o - t, dy, z], [-o + t, dy, z],
    ];
    decorGroup.add(lineLoop(dims, COLORS.drawer, { segments: true, opacity: 0.8 }));
    addLabel(`${fmt(dx)} mm`, [dx / 2, -o, 0], 'label-dim');
    addLabel(`${fmt(dy)} mm`, [-o, dy / 2, 0], 'label-dim');
  }

  // ---------- section caps ----------
  // Stencil technique: for every colour group, count back faces minus front faces of the
  // clipped (closed) meshes, then paint a plane on the cut wherever the count is non-zero.
  let stencilMeshes = [];
  function stencilMaterial(side, op) {
    return new THREE.MeshBasicMaterial({
      side, clippingPlanes: clipping, depthWrite: false, depthTest: false, colorWrite: false,
      stencilWrite: true, stencilFunc: THREE.AlwaysStencilFunc,
      stencilFail: op, stencilZFail: op, stencilZPass: op,
    });
  }
  function buildCaps(groups) {
    clearGroup(capGroup);
    stencilMeshes = [];
    const capGeo = new THREE.PlaneGeometry(20000, 20000);
    let order = 1;
    for (const [color, meshes] of groups) {
      const back = stencilMaterial(THREE.BackSide, THREE.IncrementWrapStencilOp);
      const front = stencilMaterial(THREE.FrontSide, THREE.DecrementWrapStencilOp);
      for (const mesh of meshes) {
        for (const mat of [back, front]) {
          const sm = new THREE.Mesh(mesh.geometry, mat);
          sm.renderOrder = order;
          sm.raycast = () => {};
          sm.visible = false;
          mesh.add(sm);
          stencilMeshes.push(sm);
        }
      }
      const cap = new THREE.Mesh(capGeo, new THREE.MeshBasicMaterial({
        color: new THREE.Color(color).multiplyScalar(0.62),
        stencilWrite: true, stencilRef: 0, stencilFunc: THREE.NotEqualStencilFunc,
        stencilFail: THREE.ReplaceStencilOp, stencilZFail: THREE.ReplaceStencilOp, stencilZPass: THREE.ReplaceStencilOp,
      }));
      cap.renderOrder = order + 0.5;
      cap.onAfterRender = (r) => r.clearStencil();
      capGroup.add(cap);
      order += 1;
    }
  }

  // ---------- model ----------
  /**
   * gltfScene: result.scene of GLTFLoader. opts:
   *   mode 'layout': {drawer:[x,y], colorOf(segmentId) -> hex number}
   *   mode 'stack':  {bed:[x,y], tower:{x,y,w,d}|null, limit:number, keepouts:[[x0,y0,x1,y1]]}
   */
  function setModel(gltfScene, opts) {
    clearGroup(modelGroup);
    clearGroup(decorGroup);
    clearLabels();
    state.nodes = [];
    state.hovered = null;
    state.mode = opts.mode;

    const edgeCache = new Map();
    const matCache = new Map();
    const edgeMats = {
      plate: new THREE.LineBasicMaterial({ color: COLORS.edge, clippingPlanes: clipping }),
      separator: new THREE.LineBasicMaterial({ color: COLORS.petgEdge, clippingPlanes: clipping }),
    };
    edgeMats.prop = edgeMats.plate; // PLA props between plates
    const pla = new THREE.Color(COLORS.pla);
    const capMeshes = new Map();

    // Named nodes may sit anywhere in the hierarchy (exporters often add a root node).
    // Collect them, then re-parent each directly under modelGroup keeping its transform,
    // so that position.z is in model millimetres for the explode offset.
    modelGroup.add(gltfScene);
    modelGroup.updateMatrixWorld(true);
    const found = [];
    (function collect(o) {
      const info = parseNodeName(o);
      if (info) { found.push([o, info]); return; }
      [...o.children].forEach(collect);
    })(gltfScene);
    for (const [obj] of found) modelGroup.attach(obj);
    modelGroup.remove(gltfScene);

    for (const [obj, info] of found) {
      let color;
      if (opts.mode === 'layout') color = opts.colorOf(info.segment);
      else if (info.kind === 'separator') color = COLORS.petg;
      else color = pla.clone().offsetHSL(0, 0, info.level % 2 ? 0.035 : -0.02).getHex();
      let material = matCache.get(color);
      if (!material) { material = solidMaterial(color, clipping); matCache.set(color, material); }

      const meshes = [];
      obj.traverse((o) => { if (o.isMesh) meshes.push(o); });
      if (!capMeshes.has(color)) capMeshes.set(color, []);
      capMeshes.get(color).push(...meshes);
      meshes.forEach((o) => {
        o.material = material;
        o.userData.node = obj;
        let edges = edgeCache.get(o.geometry.uuid);
        if (!edges) {
          edges = new THREE.EdgesGeometry(o.geometry, 25);
          edgeCache.set(o.geometry.uuid, edges);
        }
        const lines = new THREE.LineSegments(edges, edgeMats[info.kind]);
        lines.raycast = () => {};
        o.add(lines);
      });
      const z0 = Number.isFinite(obj.userData.z0) ? obj.userData.z0 : obj.position.z;
      const z1 = Number.isFinite(obj.userData.z1) ? obj.userData.z1 : null;
      state.nodes.push({ obj, info: { ...info, z0, z1 }, baseZ: obj.position.z, material });
    }

    modelGroup.updateMatrixWorld(true);
    // Bounds in model space (root is the only transform above modelGroup).
    const inv = new THREE.Matrix4().copy(root.matrixWorld).invert();
    const box = new THREE.Box3();
    for (const n of state.nodes) {
      n.obj.traverse((o) => {
        if (!o.isMesh) return;
        if (!o.geometry.boundingBox) o.geometry.computeBoundingBox();
        const b = o.geometry.boundingBox.clone().applyMatrix4(o.matrixWorld).applyMatrix4(inv);
        box.union(b);
      });
    }
    state.bounds = box.isEmpty() ? new THREE.Box3(new THREE.Vector3(), new THREE.Vector3(1, 1, 1)) : box;

    if (opts.mode === 'stack') { buildStackDecor(opts); buildCaps(capMeshes); }
    else { buildLayoutDecor(opts); buildCaps(new Map()); }

    applyExplode();
    applySection();
    requestRender();
  }

  function applyExplode() {
    const gap = state.mode === 'stack' ? state.explode * MAX_EXPLODE_GAP : 0;
    for (const n of state.nodes) {
      const k = n.info.kind === 'plate' ? n.info.level : n.info.level + 0.5;
      n.obj.position.z = n.baseZ + k * gap;
    }
    requestRender();
  }

  function applySection() {
    clipping.length = 0;
    const b = state.bounds;
    if (state.mode === 'stack' && state.section > 0 && b) {
      if (state.axis === 'y') {
        const c = b.min.y + state.section * (b.max.y - b.min.y);
        clipPlane.normal.set(0, 0, -1); // keep model y > c (world z < -c)
        clipPlane.constant = -c;
      } else {
        const c = b.max.x - state.section * (b.max.x - b.min.x);
        clipPlane.normal.set(-1, 0, 0); // keep model x < c
        clipPlane.constant = c;
      }
      clipping.push(clipPlane);
      // Put the cap planes on the cut, facing the removed side.
      for (const cap of capGroup.children) {
        if (state.axis === 'y') { cap.rotation.set(0, 0, 0); cap.position.set(0, 0, clipPlane.constant); }
        else { cap.rotation.set(0, Math.PI / 2, 0); cap.position.set(clipPlane.constant, 0, 0); }
      }
    }
    const on = clipping.length > 0;
    capGroup.visible = on;
    for (const sm of stencilMeshes) sm.visible = on;
    requestRender();
  }

  /** Position of the cut in model mm, or null when the section is off. */
  function sectionPosition() {
    const b = state.bounds;
    if (!b || state.section <= 0) return null;
    return state.axis === 'y'
      ? b.min.y + state.section * (b.max.y - b.min.y)
      : b.max.x - state.section * (b.max.x - b.min.x);
  }

  // ---------- camera ----------
  function contentBox() {
    const box = new THREE.Box3();
    root.updateMatrixWorld(true);
    box.expandByObject(modelGroup);
    if (state.mode === 'layout') box.expandByObject(decorGroup);
    else {
      // Include the bed, but not the full height-limit cage.
      decorGroup.children.forEach((c) => { if (c.isMesh) box.expandByObject(c); });
    }
    if (box.isEmpty()) box.set(new THREE.Vector3(-100, 0, -100), new THREE.Vector3(100, 50, 100));
    return box;
  }

  function fit(dir) {
    const box = contentBox();
    const center = box.getCenter(new THREE.Vector3());
    const d = (dir ? dir.clone() : camera.position.clone().sub(controls.target)).normalize();
    if (d.lengthSq() === 0) d.set(0.6, 0.55, 0.8).normalize();

    // Basis of the view looking along -d.
    const up = Math.abs(d.y) > 0.999 ? new THREE.Vector3(0, 0, -1) : new THREE.Vector3(0, 1, 0);
    const right = new THREE.Vector3().crossVectors(up, d).normalize();
    const vup = new THREE.Vector3().crossVectors(d, right).normalize();
    let ex = 0, ey = 0, ez = 0;
    for (let i = 0; i < 8; i++) {
      const p = new THREE.Vector3(i & 1 ? box.max.x : box.min.x, i & 2 ? box.max.y : box.min.y, i & 4 ? box.max.z : box.min.z).sub(center);
      ex = Math.max(ex, Math.abs(p.dot(right)));
      ey = Math.max(ey, Math.abs(p.dot(vup)));
      ez = Math.max(ez, Math.abs(p.dot(d)));
    }
    const w = container.clientWidth, h = container.clientHeight;
    const aspect = w / Math.max(1, h);
    // Leave room for the overlay toolbars at the top and bottom.
    const padX = 1.12, padY = 1 / Math.max(0.5, 1 - 150 / Math.max(300, h));
    const tan = Math.tan(THREE.MathUtils.degToRad(FOV / 2));
    const dist = Math.max((ey * padY) / tan, (ex * padX) / (tan * aspect)) + ez;

    controls.target.copy(center);
    persp.position.copy(center).addScaledVector(d, dist);
    ortho.position.copy(center).addScaledVector(d, Math.max(dist, 2000));
    ortHalf = Math.max(ey * padY, (ex * padX) / aspect) * 1.08;
    ortho.zoom = 1;
    camera.up.set(0, 1, 0);
    userMoved = false;
    resize(false);
    controls.update();
    requestRender();
  }

  const DIRS = {
    iso: new THREE.Vector3(0.62, 0.52, 0.78),
    top: new THREE.Vector3(0, 1, 0.0008),
    front: new THREE.Vector3(0, 0.0008, 1),
    side: new THREE.Vector3(1, 0.0008, 0),
  };

  function setViewDir(name) { fit(DIRS[name] || DIRS.iso); }

  function setProjection(kind) {
    const next = kind === 'ortho' ? ortho : persp;
    if (next === camera) return;
    const target = controls.target;
    const offset = camera.position.clone().sub(target);
    const tan = Math.tan(THREE.MathUtils.degToRad(FOV / 2));
    if (next === ortho) {
      ortHalf = offset.length() * tan;
      ortho.zoom = 1;
      ortho.position.copy(target).add(offset.clone().setLength(Math.max(offset.length(), 2000)));
    } else {
      const dist = (ortHalf / ortho.zoom) / tan;
      persp.position.copy(target).add(offset.setLength(dist));
    }
    next.quaternion.copy(camera.quaternion);
    next.up.copy(camera.up);
    camera = next;
    controls.object = camera;
    resize(false);
    controls.update();
    requestRender();
  }

  // ---------- hover ----------
  const raycaster = new THREE.Raycaster();
  const pointer = new THREE.Vector2();
  const hoverMat = new Map();

  function setHovered(node, event) {
    if (state.hovered !== node) {
      if (state.hovered) state.hovered.obj.traverse((o) => { if (o.userData.node) o.material = state.hovered.material; });
      state.hovered = node;
      if (node) {
        let m = hoverMat.get(node.material);
        if (!m) {
          m = node.material.clone();
          m.onBeforeCompile = node.material.onBeforeCompile;
          m.clippingPlanes = clipping;
          m.emissive = new THREE.Color(0xffffff);
          m.emissiveIntensity = 0.16;
          hoverMat.set(node.material, m);
        }
        node.obj.traverse((o) => { if (o.userData.node) o.material = m; });
      }
      requestRender();
    }
    if (onHover) onHover(node ? node.info : null, event);
  }

  canvas.addEventListener('pointermove', (e) => {
    if (e.buttons) { setHovered(null, e); return; }
    const r = canvas.getBoundingClientRect();
    pointer.set(((e.clientX - r.left) / r.width) * 2 - 1, -((e.clientY - r.top) / r.height) * 2 + 1);
    raycaster.setFromCamera(pointer, camera);
    const hits = raycaster.intersectObjects(modelGroup.children, true)
      .filter((h) => clipping.every((p) => p.distanceToPoint(h.point) >= 0));
    const hit = hits.find((h) => h.object.userData.node);
    const node = hit ? state.nodes.find((n) => n.obj === hit.object.userData.node) : null;
    setHovered(node || null, e);
  });
  canvas.addEventListener('pointerleave', (e) => setHovered(null, e));

  // ---------- render loop ----------
  const v = new THREE.Vector3();
  function updateLabels() {
    const w = container.clientWidth, h = container.clientHeight;
    for (const l of state.labels) {
      v.copy(l.pos).applyMatrix4(root.matrixWorld).project(camera);
      const visible = v.z > -1 && v.z < 1;
      l.el.style.display = visible ? '' : 'none';
      if (visible) l.el.style.transform = `translate(${((v.x + 1) / 2 * w).toFixed(1)}px, ${((1 - v.y) / 2 * h).toFixed(1)}px)`;
    }
  }

  function frame() {
    requestAnimationFrame(frame);
    if (!dirty) return;
    dirty = false;
    headlight.position.copy(camera.position).add(v.set(-0.4, 0.9, 0.2).multiplyScalar(camera.position.distanceTo(controls.target) * 0.6));
    headlight.target.position.copy(controls.target);
    headlight.target.updateMatrixWorld();
    renderer.render(scene, camera);
    updateLabels();
  }
  resize(false);
  frame();

  return {
    setModel,
    setExplode(t) { state.explode = t; applyExplode(); },
    setSection(t, axis) { state.section = t; if (axis) state.axis = axis; applySection(); },
    sectionPosition,
    explodeGap: () => state.explode * MAX_EXPLODE_GAP,
    setProjection,
    setViewDir,
    fit: () => fit(),
    hasModel: () => state.nodes.length > 0,
    nodeCount: () => state.nodes.length,
    requestRender,
  };
}
