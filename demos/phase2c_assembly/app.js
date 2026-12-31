// Phase 2c minimal demo — static GLB + Three.js driving nodes by node.name.
//
// Three design constraints fixed by review #134 (see docs/PHASE2C_ASSEMBLY_BENCH.md):
//   1. demo.glb is a static export done once (animations == []). Nothing is
//      re-exported per frame; this page only edits node transforms.
//   2. Every node is looked up strictly by glTF node name via
//      gltf.scene.getObjectByName(spec.name). Never look a node up by mesh
//      name: build123d's copy.copy() TShape reuse overwrites the mesh name
//      of every shared instance with the last instance's name.
//   3. Each moving part's local origin is its joint pivot, so the joint
//      angle goes straight onto the node's own quaternion and offsets go
//      straight onto node.position — no extra pivot Group conversion.
//
// Offline vendoring: three.js 0.188.0 (MIT) lives under ./vendor/three/.
// index.html's importmap maps the bare specifiers 'three' and 'three/addons/'
// to those local files; the relative fallback below also works when served
// without an importmap. No CDN/network import anywhere (see
// vendor/VENDOR_MANIFEST.json for exact bytes/SHA-256).
//
// Verification status: syntax-checked with `node --check`, vendored ES modules
// import-smoke-tested in Node, and the vendored GLTFLoader parses demo.glb in
// Node; the page has NOT been rendered in a real browser/GPU in this
// environment — see README.md.

let THREE = null;
let GLTFLoader = null;
try {
  THREE = await import('three');
  ({ GLTFLoader } = await import('three/addons/loaders/GLTFLoader.js'));
} catch (err) {
  try {
    THREE = await import('./vendor/three/three.module.js');
    ({ GLTFLoader } = await import('./vendor/three/addons/loaders/GLTFLoader.js'));
  } catch (fallbackErr) {
    const banner = document.getElementById('banner');
    if (banner) {
      banner.hidden = false;
      banner.className = 'error';
      banner.textContent =
        '未找到本地 vendored three.js（./vendor/three/…）。请确认 vendor/ 目录完整，' +
        '并用本地 HTTP 服务器打开本页（例如 python3 -m http.server 8017 --bind 127.0.0.1），' +
        '不要直接用 file:// 打开。';
    }
    throw fallbackErr;
  }
}

const DEG2RAD = Math.PI / 180;
const MM2M = 0.001;
const MANIFEST_URL = './assembly.json';

const state = {
  manifest: null,
  joints: [],
  explodeFactor: 0,
  explodeMaxMm: 0,
  playing: false,
  playTime: 0,
};

function requireElement(id) {
  const el = document.getElementById(id);
  if (!el) throw new Error(`missing DOM element #${id}`);
  return el;
}

function showBanner(text, isError = false) {
  const banner = requireElement('banner');
  banner.hidden = false;
  banner.className = isError ? 'error' : '';
  banner.textContent = text;
}

async function loadManifest() {
  const res = await fetch(MANIFEST_URL, { cache: 'no-store' });
  if (!res.ok) throw new Error(`assembly.json HTTP ${res.status}`);
  const manifest = await res.json();
  if (manifest.bind_by !== 'node.name') {
    throw new Error(`assembly.json bind_by=${manifest.bind_by}; this demo only supports node.name`);
  }
  return manifest;
}

function loadGltf(url) {
  return new Promise((resolve, reject) => {
    new GLTFLoader().load(url, resolve, undefined, reject);
  });
}

// Strict node.name binding — the ONLY node lookup used by this page.
function bindNodes(scene, manifest) {
  const joints = [];
  for (const spec of manifest.nodes) {
    const node = scene.getObjectByName(spec.name);
    if (!node) {
      throw new Error(`node.name "${spec.name}" not found in GLB — check assembly.json / demo.glb`);
    }
    joints.push({
      spec,
      node,
      restQuat: node.quaternion.clone(),
      restPos: node.position.clone(),
      axis: spec.axis ? new THREE.Vector3(...spec.axis).normalize() : null,
      explodeVec: new THREE.Vector3(...spec.explode_vector).multiplyScalar(MM2M),
      value: Number(spec.rest_value ?? 0),
      sliderEl: null,
      readoutEl: null,
    });
  }
  return joints;
}

function formatValue(joint) {
  if (joint.spec.joint_type === 'revolute') return `${joint.value.toFixed(1)}°`;
  if (joint.spec.joint_type === 'linear') return `${joint.value.toFixed(1)} mm`;
  return '固定';
}

// Apply the current joint values + explode factor to the GLB nodes.
function applyPose() {
  for (const j of state.joints) {
    const { spec, node, restQuat, restPos, axis, explodeVec } = j;

    // Revolute joint: node.quaternion = restQuat * R(axis, angleRad)
    if (spec.joint_type === 'revolute') {
      const q = new THREE.Quaternion().setFromAxisAngle(axis, j.value * DEG2RAD);
      node.quaternion.copy(restQuat).multiply(q);
    } else {
      node.quaternion.copy(restQuat);
    }

    // Position: rest position + explode offset + linear joint travel
    node.position.copy(restPos).addScaledVector(explodeVec, state.explodeFactor);
    if (spec.joint_type === 'linear') {
      node.position.addScaledVector(axis, j.value * MM2M);
    }

    if (j.readoutEl) j.readoutEl.textContent = formatValue(j);
  }

  const explodeReadout = document.getElementById('explode-readout');
  if (explodeReadout) {
    const mm = state.explodeFactor * state.explodeMaxMm;
    explodeReadout.textContent = `×${state.explodeFactor.toFixed(2)}（移动件 +${mm.toFixed(1)} mm）`;
  }
}

function buildControls(manifest) {
  const container = requireElement('joint-controls');
  container.innerHTML = '';
  requireElement('bind-mode').textContent = `bind_by: ${manifest.bind_by}`;

  const list = requireElement('bind-list');
  list.innerHTML = '';

  for (const j of state.joints) {
    const spec = j.spec;

    const row = document.createElement('div');
    row.className = 'joint-row';

    const head = document.createElement('div');
    head.className = 'joint-head';

    const nameEl = document.createElement('span');
    nameEl.className = 'node-name';
    nameEl.textContent = spec.name;

    const kindEl = document.createElement('span');
    kindEl.className = 'kind';
    kindEl.textContent = spec.joint_type;

    const readout = document.createElement('span');
    readout.className = 'readout';
    readout.textContent = formatValue(j);
    j.readoutEl = readout;

    head.append(nameEl, kindEl, readout);
    row.append(head);

    const labelEl = document.createElement('div');
    labelEl.className = 'label';
    labelEl.textContent = spec.label;
    row.append(labelEl);

    if (spec.joint_type !== 'fixed') {
      const input = document.createElement('input');
      input.type = 'range';
      input.min = String(spec.range[0]);
      input.max = String(spec.range[1]);
      input.step = '1';
      input.value = String(spec.rest_value ?? 0);
      input.addEventListener('input', () => {
        j.value = Number(input.value);
        if (state.playing) setPlaying(false);
        applyPose();
      });
      j.sliderEl = input;
      row.append(input);

      const rangeEl = document.createElement('div');
      rangeEl.className = 'range';
      rangeEl.textContent = `${spec.range[0]} … ${spec.range[1]} ${spec.unit}`;
      row.append(rangeEl);
    }

    container.append(row);

    const li = document.createElement('li');
    li.textContent = `${spec.name} → getObjectByName(node.name) ✓（${spec.kind}）`;
    list.append(li);
  }
}

function setPlaying(playing) {
  state.playing = playing;
  const btn = requireElement('btn-play');
  btn.textContent = playing ? '暂停动画' : '播放动画';
  if (playing) state.playTime = 0;
}

function stepAnimation(dt) {
  state.playTime += dt;
  const t = state.playTime;
  let idx = 0;
  for (const j of state.joints) {
    const spec = j.spec;
    if (spec.joint_type === 'revolute') {
      const [lo, hi] = spec.range;
      const mid = (lo + hi) / 2;
      const amp = ((hi - lo) / 2) * 0.8;
      j.value = mid + amp * Math.sin(t * 1.5 + idx * 1.3);
    } else if (spec.joint_type === 'linear') {
      const [lo, hi] = spec.range;
      const mid = (lo + hi) / 2;
      const amp = (hi - lo) / 2;
      j.value = mid + amp * Math.sin(t * 1.1);
    }
    if (j.sliderEl) j.sliderEl.value = String(j.value);
    idx += 1;
  }
  applyPose();
}

function resetAll() {
  setPlaying(false);
  state.playTime = 0;
  state.explodeFactor = 0;
  for (const j of state.joints) {
    j.value = Number(j.spec.rest_value ?? 0);
    if (j.sliderEl) j.sliderEl.value = String(j.value);
  }
  requireElement('explode').value = '0';
  applyPose();
}

async function main() {
  state.manifest = await loadManifest();
  const manifest = state.manifest;
  state.explodeMaxMm = Math.max(
    0,
    ...manifest.nodes.map((n) => Math.hypot(...n.explode_vector)),
  );

  const canvas = requireElement('viewport');
  const renderer = new THREE.WebGLRenderer({ canvas, antialias: true });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));

  const scene = new THREE.Scene();
  scene.background = new THREE.Color(0x10151d);

  const camera = new THREE.PerspectiveCamera(40, 1, 0.01, 20);

  scene.add(new THREE.HemisphereLight(0xdde8ff, 0x2a2f3a, 1.4));
  const sun = new THREE.DirectionalLight(0xffffff, 2.2);
  sun.position.set(0.4, 0.7, 0.5);
  scene.add(sun);
  const fill = new THREE.DirectionalLight(0x88aaff, 0.8);
  fill.position.set(-0.5, 0.3, -0.4);
  scene.add(fill);

  // Simple ground grid under the base plate (scene units are metres).
  const grid = new THREE.GridHelper(0.8, 16, 0x334155, 0x1f2937);
  grid.position.y = -0.0045;
  scene.add(grid);

  const gltf = await loadGltf(manifest.glb_file);
  const modelPivot = new THREE.Group();
  modelPivot.add(gltf.scene);
  scene.add(modelPivot);

  state.joints = bindNodes(gltf.scene, manifest);
  buildControls(manifest);

  // Frame the camera from the GLB bounding box.
  const box = new THREE.Box3().setFromObject(gltf.scene);
  const center = box.getCenter(new THREE.Vector3());
  const sphere = box.getBoundingSphere(new THREE.Sphere());
  const camDir = new THREE.Vector3(0.95, 0.85, 1.25).normalize();
  const dist = (sphere.radius / Math.sin((camera.fov * DEG2RAD) / 2)) * 1.15;
  camera.position.copy(center).addScaledVector(camDir, dist);
  camera.lookAt(center);

  // Minimal pointer orbit + wheel zoom (no OrbitControls addon needed).
  let dragging = false;
  let lastX = 0;
  let lastY = 0;
  canvas.addEventListener('pointerdown', (e) => {
    dragging = true;
    lastX = e.clientX;
    lastY = e.clientY;
    canvas.setPointerCapture(e.pointerId);
  });
  canvas.addEventListener('pointermove', (e) => {
    if (!dragging) return;
    modelPivot.rotation.y += (e.clientX - lastX) * 0.008;
    modelPivot.rotation.x = Math.max(
      -0.9,
      Math.min(0.9, modelPivot.rotation.x + (e.clientY - lastY) * 0.006),
    );
    lastX = e.clientX;
    lastY = e.clientY;
  });
  const endDrag = (e) => {
    dragging = false;
    if (canvas.hasPointerCapture && canvas.hasPointerCapture(e.pointerId)) {
      canvas.releasePointerCapture(e.pointerId);
    }
  };
  canvas.addEventListener('pointerup', endDrag);
  canvas.addEventListener('pointercancel', endDrag);
  canvas.addEventListener(
    'wheel',
    (e) => {
      e.preventDefault();
      const scale = Math.exp(e.deltaY * 0.001);
      const offset = camera.position.clone().sub(center).multiplyScalar(scale);
      const len = offset.length();
      if (len > 0.08 && len < 3.0) camera.position.copy(center).add(offset);
    },
    { passive: false },
  );

  // UI wiring
  requireElement('explode').addEventListener('input', (e) => {
    state.explodeFactor = Number(e.target.value);
    applyPose();
  });
  requireElement('btn-play').addEventListener('click', () => setPlaying(!state.playing));
  requireElement('btn-reset').addEventListener('click', resetAll);

  applyPose();

  function resize() {
    const w = canvas.clientWidth || window.innerWidth;
    const h = canvas.clientHeight || window.innerHeight;
    renderer.setSize(w, h, false);
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    camera.aspect = w / Math.max(1, h);
    camera.updateProjectionMatrix();
  }
  window.addEventListener('resize', resize);
  resize();

  const clock = new THREE.Clock();
  function frame() {
    const dt = Math.min(clock.getDelta(), 0.05);
    if (state.playing) stepAnimation(dt);
    renderer.render(scene, camera);
    requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);

  showBanner(
    `静态 GLB 一次导出 · ${manifest.nodes.length} 个节点全部按 node.name 绑定成功 · ` +
      `${manifest.glb_file} · animations = ${gltf.animations.length}`,
  );
}

main().catch((err) => {
  console.error(err);
  showBanner(`加载失败：${err.message || err}`, true);
});
