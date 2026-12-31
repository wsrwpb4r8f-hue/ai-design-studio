// Phase 2c demo app.js — Node-side mock-THREE scene-graph test (#140-2).
//
// What this does
//   * Loads the REAL demos/phase2c_assembly/app.js (unmodified, from its real
//     path) inside Node 22. No npm install, no three.js download, no browser.
//   * Registers a Node ESM resolve hook (module.register + data: URL) that maps
//     the bare specifiers 'three' and 'three/addons/loaders/GLTFLoader.js' to
//     minimal in-memory mock modules built from the classes below.
//   * Provides a minimal DOM (document.getElementById / createElement /
//     addEventListener / dispatchEvent), window, fetch (serves the real
//     assembly.json), and requestAnimationFrame on globalThis.
//   * Builds the mock glTF scene graph from the REAL assembly.json and
//     deliberately reproduces the build123d TShape-reuse quirk: BOTH arm
//     meshes are named 'arm_b' (the overwritten mesh name). Every mock Mesh's
//     `.name` property getter THROWS (and bumps meshNameAccessCount), so any
//     app code path that reads mesh.name instead of node.name fails at once.
//
// Asserted behaviour (see subtests):
//   1. node.name drives revolute `quaternion` (restQuat * R(axis, angle)),
//      arm_a / arm_b independent, base untouched.
//   2. node.name drives `position`: linear joint travel + explode factor.
//   3. Slider range limits clamp to the manifest `range` (the page relies on
//      the native <input type="range" min max> clamp; the mock input below
//      emulates that browser behaviour, and the min/max attributes the app
//      writes from assembly.json are asserted too).
//   4. Reset button restores every restQuat / restPos and the explode slider.
//   5. Zero mesh.name reads across the whole run.
//
// Honest scope note: this is a Node-side mock-THREE scene-graph verification
// only. It does NOT render WebGL/GPU pixels and is NOT a real-browser
// screenshot acceptance.

import test from 'node:test';
import assert from 'node:assert/strict';
import module from 'node:module';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(HERE, '..', '..');
const DEMO_DIR = path.join(REPO_ROOT, 'demos', 'phase2c_assembly');
const MANIFEST_PATH = path.join(DEMO_DIR, 'assembly.json');
const APP_PATH = path.join(DEMO_DIR, 'app.js');

const manifest = JSON.parse(fs.readFileSync(MANIFEST_PATH, 'utf8'));

// ---------------------------------------------------------------------------
// Minimal mock THREE classes.
//
// These are serialized with Function.prototype.toString() into a data: URL
// ESM module (see buildModuleSource), so they must be self-contained: only
// reference each other (by class name) and globalThis. Object2D-style shared
// state lives on globalThis.__PHASE2C_MOCK__.
// ---------------------------------------------------------------------------

class Vector3 {
  constructor(x = 0, y = 0, z = 0) {
    this.x = x;
    this.y = y;
    this.z = z;
  }
  set(x, y, z) {
    this.x = x;
    this.y = y;
    this.z = z;
    return this;
  }
  copy(v) {
    this.x = v.x;
    this.y = v.y;
    this.z = v.z;
    return this;
  }
  clone() {
    return new Vector3(this.x, this.y, this.z);
  }
  add(v) {
    this.x += v.x;
    this.y += v.y;
    this.z += v.z;
    return this;
  }
  sub(v) {
    this.x -= v.x;
    this.y -= v.y;
    this.z -= v.z;
    return this;
  }
  addScaledVector(v, s) {
    this.x += v.x * s;
    this.y += v.y * s;
    this.z += v.z * s;
    return this;
  }
  multiplyScalar(s) {
    this.x *= s;
    this.y *= s;
    this.z *= s;
    return this;
  }
  length() {
    return Math.hypot(this.x, this.y, this.z);
  }
  normalize() {
    const len = this.length();
    if (len > 0) this.multiplyScalar(1 / len);
    return this;
  }
  toArray() {
    return [this.x, this.y, this.z];
  }
}

class Quaternion {
  constructor(x = 0, y = 0, z = 0, w = 1) {
    this.x = x;
    this.y = y;
    this.z = z;
    this.w = w;
  }
  set(x, y, z, w) {
    this.x = x;
    this.y = y;
    this.z = z;
    this.w = w;
    return this;
  }
  copy(q) {
    this.x = q.x;
    this.y = q.y;
    this.z = q.z;
    this.w = q.w;
    return this;
  }
  clone() {
    return new Quaternion(this.x, this.y, this.z, this.w);
  }
  identity() {
    this.x = 0;
    this.y = 0;
    this.z = 0;
    this.w = 1;
    return this;
  }
  setFromAxisAngle(axis, angle) {
    const half = angle / 2;
    const s = Math.sin(half);
    this.x = axis.x * s;
    this.y = axis.y * s;
    this.z = axis.z * s;
    this.w = Math.cos(half);
    return this;
  }
  // this = this * q (Hamilton product, same convention as three.js)
  multiply(q) {
    const ax = this.x;
    const ay = this.y;
    const az = this.z;
    const aw = this.w;
    const bx = q.x;
    const by = q.y;
    const bz = q.z;
    const bw = q.w;
    this.x = ax * bw + aw * bx + ay * bz - az * by;
    this.y = ay * bw + aw * by + az * bx - ax * bz;
    this.z = az * bw + aw * bz + ax * by - ay * bx;
    this.w = aw * bw - ax * bx - ay * by - az * bz;
    return this;
  }
  length() {
    return Math.hypot(this.x, this.y, this.z, this.w);
  }
  normalize() {
    const len = this.length();
    if (len > 0) {
      this.x /= len;
      this.y /= len;
      this.z /= len;
      this.w /= len;
    }
    return this;
  }
  toArray() {
    return [this.x, this.y, this.z, this.w];
  }
}

class Object3D {
  constructor() {
    this.isObject3D = true;
    this.isMesh = false;
    this.name = '';
    this.parent = null;
    this.children = [];
    this.position = new Vector3();
    this.quaternion = new Quaternion();
    this.rotation = { x: 0, y: 0, z: 0 };
  }
  add(...objects) {
    for (const obj of objects) {
      if (!obj) continue;
      if (obj.parent) {
        const idx = obj.parent.children.indexOf(obj);
        if (idx >= 0) obj.parent.children.splice(idx, 1);
      }
      obj.parent = this;
      this.children.push(obj);
    }
    return this;
  }
  traverse(callback) {
    callback(this);
    for (const child of this.children) {
      if (child && typeof child.traverse === 'function') child.traverse(callback);
    }
  }
  // node.name lookup only: mesh children are skipped WITHOUT reading .name
  // (their name is the TShape-overwritten glTF mesh name, never a lookup key).
  getObjectByName(name) {
    if (this.isMesh) return undefined;
    if (this.name === name) return this;
    for (const child of this.children) {
      if (!child || child.isMesh) continue;
      if (typeof child.getObjectByName === 'function') {
        const found = child.getObjectByName(name);
        if (found) return found;
      }
    }
    return undefined;
  }
  lookAt() {
    return this;
  }
  updateMatrix() {}
}

class Group extends Object3D {}

class Scene extends Object3D {
  constructor() {
    super();
    this.isScene = true;
    this.background = null;
  }
}

// Mock glTF Mesh: `.name` is a TRAP — the real GLB has both arm meshes named
// 'arm_b' because build123d 0.15 shares the TopoDS_TShape. Any read throws.
class Mesh {
  constructor(meshName = '') {
    this.isMesh = true;
    this.isObject3D = true;
    this.parent = null;
    this.children = [];
    this.position = new Vector3();
    this.quaternion = new Quaternion();
    this.rotation = { x: 0, y: 0, z: 0 };
    // diagnostic only: the glTF mesh name that was actually exported (overwritten)
    this.__gltfMeshName = String(meshName);
    Object.defineProperty(this, 'name', {
      configurable: false,
      enumerable: false,
      get() {
        const shared = globalThis.__PHASE2C_MOCK__;
        if (shared) shared.meshNameAccessCount += 1;
        throw new Error('FORBIDDEN mesh.name access (glTF TShape reuse overwrites mesh names)');
      },
      set() {
        const shared = globalThis.__PHASE2C_MOCK__;
        if (shared) shared.meshNameAccessCount += 1;
        throw new Error('FORBIDDEN mesh.name write');
      },
    });
  }
  add() {
    return this;
  }
  traverse(callback) {
    callback(this);
  }
}

class PerspectiveCamera extends Object3D {
  constructor(fov = 50, aspect = 1, near = 0.1, far = 2000) {
    super();
    this.isCamera = true;
    this.fov = fov;
    this.aspect = aspect;
    this.near = near;
    this.far = far;
    this.projectionUpdates = 0;
    this.lookAtTarget = null;
  }
  updateProjectionMatrix() {
    this.projectionUpdates += 1;
  }
  lookAt(target) {
    this.lookAtTarget = target && target.clone ? target.clone() : target;
  }
}

class HemisphereLight extends Object3D {
  constructor(skyColor, groundColor, intensity) {
    super();
    this.isLight = true;
    this.skyColor = skyColor;
    this.groundColor = groundColor;
    this.intensity = intensity;
  }
}

class DirectionalLight extends Object3D {
  constructor(color, intensity) {
    super();
    this.isLight = true;
    this.color = color;
    this.intensity = intensity;
  }
}

class GridHelper extends Object3D {
  constructor(size, divisions, color1, color2) {
    super();
    this.size = size;
    this.divisions = divisions;
    this.color1 = color1;
    this.color2 = color2;
  }
}

class Color {
  constructor(value = 0) {
    this.value = value;
  }
  set(value) {
    this.value = value;
    return this;
  }
}

class Box3 {
  constructor(min = new Vector3(), max = new Vector3()) {
    this.min = min;
    this.max = max;
  }
  setFromObject(object) {
    let minX = Infinity;
    let minY = Infinity;
    let minZ = Infinity;
    let maxX = -Infinity;
    let maxY = -Infinity;
    let maxZ = -Infinity;
    const visit = (obj) => {
      if (!obj) return;
      const p = obj.position;
      if (p) {
        minX = Math.min(minX, p.x - 0.05);
        minY = Math.min(minY, p.y - 0.05);
        minZ = Math.min(minZ, p.z - 0.05);
        maxX = Math.max(maxX, p.x + 0.05);
        maxY = Math.max(maxY, p.y + 0.05);
        maxZ = Math.max(maxZ, p.z + 0.05);
      }
      for (const child of obj.children || []) visit(child);
    };
    visit(object);
    if (!Number.isFinite(minX)) {
      minX = -0.1;
      minY = -0.1;
      minZ = -0.1;
      maxX = 0.1;
      maxY = 0.1;
      maxZ = 0.1;
    }
    this.min.set(minX, minY, minZ);
    this.max.set(maxX, maxY, maxZ);
    return this;
  }
  getCenter(target) {
    return target.set(
      (this.min.x + this.max.x) / 2,
      (this.min.y + this.max.y) / 2,
      (this.min.z + this.max.z) / 2,
    );
  }
  getBoundingSphere(target) {
    const center = this.getCenter(new Vector3());
    target.center = center;
    target.radius = Math.hypot(
      this.max.x - center.x,
      this.max.y - center.y,
      this.max.z - center.z,
    );
    return target;
  }
}

class Sphere {
  constructor(center = new Vector3(), radius = -1) {
    this.center = center;
    this.radius = radius;
  }
}

class WebGLRenderer {
  constructor(parameters = {}) {
    this.domElement = parameters.canvas || null;
    this.antialias = !!parameters.antialias;
    this.pixelRatio = 1;
    this.size = { width: 0, height: 0 };
    this.renderCalls = 0;
    this.lastScene = null;
    this.lastCamera = null;
    const shared = globalThis.__PHASE2C_MOCK__;
    if (shared) shared.renderers.push(this);
  }
  setPixelRatio(ratio) {
    this.pixelRatio = ratio;
  }
  setSize(width, height) {
    this.size.width = width;
    this.size.height = height;
  }
  render(scene, camera) {
    this.renderCalls += 1;
    this.lastScene = scene;
    this.lastCamera = camera;
  }
}

class Clock {
  constructor() {
    this.delta = 0.016;
  }
  getDelta() {
    return this.delta;
  }
}

// Order matters: base classes must be exported before subclasses (the
// generated module evaluates `class X extends Y` at load time).
const THREE_CLASSES = {
  Vector3,
  Quaternion,
  Object3D,
  Group,
  Scene,
  Mesh,
  PerspectiveCamera,
  HemisphereLight,
  DirectionalLight,
  GridHelper,
  Color,
  Box3,
  Sphere,
  WebGLRenderer,
  Clock,
};

class MockGLTFLoader {
  load(url, onLoad, onProgress, onError) {
    const shared = globalThis.__PHASE2C_MOCK__;
    shared.gltfRequests.push(url);
    try {
      const gltf = shared.makeGltf();
      if (typeof onLoad === 'function') onLoad(gltf);
    } catch (err) {
      if (typeof onError === 'function') onError(err);
      else throw err;
    }
  }
}

// ---------------------------------------------------------------------------
// Minimal DOM mock
// ---------------------------------------------------------------------------

class MockElement {
  constructor(tagName) {
    this.tagName = String(tagName).toUpperCase();
    this.id = '';
    this.className = '';
    this.hidden = false;
    this.type = '';
    this.children = [];
    this.parentNode = null;
    this.listeners = new Map();
    this.textContent = '';
    this.clientWidth = 960;
    this.clientHeight = 540;
    this._innerHTML = '';
  }
  get innerHTML() {
    return this._innerHTML;
  }
  set innerHTML(value) {
    this._innerHTML = String(value);
    if (this._innerHTML === '') {
      for (const child of this.children) child.parentNode = null;
      this.children = [];
    }
  }
  append(...nodes) {
    for (const node of nodes) {
      if (node == null) continue;
      if (node.parentNode) {
        const idx = node.parentNode.children.indexOf(node);
        if (idx >= 0) node.parentNode.children.splice(idx, 1);
      }
      node.parentNode = this;
      this.children.push(node);
    }
  }
  addEventListener(type, handler) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(handler);
  }
  dispatchEvent(event) {
    const ev = event && event.type ? event : { type: String(event) };
    if (ev.target == null) ev.target = this;
    ev.currentTarget = this;
    for (const handler of this.listeners.get(ev.type) || []) handler.call(this, ev);
    return true;
  }
  click() {
    this.dispatchEvent({ type: 'click', target: this });
  }
  setPointerCapture() {}
  hasPointerCapture() {
    return false;
  }
  releasePointerCapture() {}
}

// <input type="range"> that clamps like a browser: value is sanitized to
// [min, max] when set. app.js relies on this native clamp — it wires the
// manifest range straight into input.min / input.max.
class MockInputElement extends MockElement {
  constructor() {
    super('input');
    this.type = 'text';
    this.step = '1';
    this._min = '';
    this._max = '';
    this._value = '';
    this._sanitizing = false;
  }
  get min() {
    return this._min;
  }
  set min(v) {
    this._min = String(v);
    this._sanitize();
  }
  get max() {
    return this._max;
  }
  set max(v) {
    this._max = String(v);
    this._sanitize();
  }
  get value() {
    return this._value;
  }
  set value(v) {
    this._value = String(v);
    this._sanitize();
  }
  _sanitize() {
    if (this.type !== 'range' || this._value === '' || this._sanitizing) return;
    this._sanitizing = true;
    try {
      const lo = this._min === '' ? 0 : Number(this._min);
      const hi = this._max === '' ? 100 : Number(this._max);
      let n = Number(this._value);
      if (!Number.isFinite(n)) n = lo;
      if (n < lo) n = lo;
      if (n > hi) n = hi;
      this._value = String(n);
    } finally {
      this._sanitizing = false;
    }
  }
}

function createMockDocument() {
  const byId = new Map();
  const make = (tag, id) => {
    const el = tag === 'input' ? new MockInputElement() : new MockElement(tag);
    if (id) {
      el.id = id;
      byId.set(id, el);
    }
    return el;
  };
  make('div', 'banner').hidden = true;
  make('canvas', 'viewport');
  make('code', 'bind-mode');
  make('ul', 'bind-list');
  make('div', 'joint-controls');
  make('span', 'explode-readout');
  const explode = make('input', 'explode');
  explode.type = 'range';
  explode.min = '0';
  explode.max = '1';
  explode.step = '0.01';
  explode.value = '0';
  make('button', 'btn-play').textContent = '播放动画';
  make('button', 'btn-reset').textContent = '重置';
  return {
    byId,
    getElementById(id) {
      return byId.get(id) || null;
    },
    createElement(tag) {
      return String(tag).toLowerCase() === 'input'
        ? new MockInputElement()
        : new MockElement(tag);
    },
  };
}

// ---------------------------------------------------------------------------
// Mock glTF scene graph built from the real assembly.json
// ---------------------------------------------------------------------------

function buildMockGltf(T, mf) {
  const scene = new T.Scene();
  scene.name = 'Scene';
  const root = new T.Group();
  root.name = mf.root_node; // 'assembly'
  // root Z-up -> Y-up quaternion like the real demo.glb root node
  root.quaternion.set(-Math.SQRT1_2, 0, 0, Math.SQRT1_2);
  scene.add(root);

  const nodesByName = new Map();
  const meshesByName = new Map();
  const allMeshes = [];
  for (const spec of mf.nodes) {
    const node = new T.Group();
    node.name = spec.name;
    const [xMm, yMm, zMm] = spec.rest_position;
    node.position.set(xMm / 1000, yMm / 1000, zMm / 1000); // mm -> m
    // rest quaternion stays identity, like the real GLB (attach(0))
    // TShape-reuse trap: BOTH arm meshes carry the overwritten name 'arm_b'
    const meshName = spec.kind === 'arm' ? 'arm_b' : spec.name;
    const mesh = new T.Mesh(meshName);
    node.add(mesh);
    root.add(node);
    nodesByName.set(spec.name, node);
    meshesByName.set(spec.name, mesh);
    allMeshes.push(mesh);
  }
  return { scene, root, nodesByName, meshesByName, allMeshes };
}

// ---------------------------------------------------------------------------
// Small test helpers
// ---------------------------------------------------------------------------

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function waitFor(predicate, label, timeoutMs = 5000) {
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    if (predicate()) return;
    await sleep(5);
  }
  throw new Error(`timeout waiting for ${label}`);
}

function buildModuleSource(classes) {
  return Object.entries(classes)
    .map(([name, cls]) => `export const ${name} = (${cls.toString()});`)
    .join('\n');
}

function toDataUrl(source) {
  return 'data:text/javascript;charset=utf-8,' + encodeURIComponent(source);
}

function quatAxisAngle(axis, deg) {
  const half = ((deg * Math.PI) / 180) / 2;
  const s = Math.sin(half);
  return {
    x: axis[0] * s,
    y: axis[1] * s,
    z: axis[2] * s,
    w: Math.cos(half),
  };
}

function assertQuatClose(actual, expected, message, eps = 1e-6) {
  for (const key of ['x', 'y', 'z', 'w']) {
    const diff = Math.abs(actual[key] - expected[key]);
    assert.ok(
      diff < eps,
      `${message}: quaternion.${key}=${actual[key]} vs expected ${expected[key]} (diff ${diff} >= ${eps})`,
    );
  }
}

function assertQuatAngleClose(actual, expectedDeg, message, eps = 1e-6) {
  const w = Math.min(1, Math.abs(actual.w));
  const deg = (2 * Math.acos(w) * 180) / Math.PI;
  assert.ok(
    Math.abs(deg - Math.abs(expectedDeg)) < eps,
    `${message}: rotation angle ${deg}° vs expected ${Math.abs(expectedDeg)}°`,
  );
}

function assertVecClose(actual, expected, message, eps = 1e-9) {
  for (const key of ['x', 'y', 'z']) {
    const diff = Math.abs(actual[key] - expected[key]);
    assert.ok(
      diff < eps,
      `${message}: position.${key}=${actual[key]} vs expected ${expected[key]} (diff ${diff} >= ${eps})`,
    );
  }
}

function expectedPosition(spec, { jointValue = 0, explode = 0 } = {}) {
  const base = spec.rest_position.map((v) => v / 1000);
  const ev = spec.explode_vector;
  const isLinear = spec.joint_type === 'linear' && Array.isArray(spec.axis);
  const axis = isLinear ? spec.axis : [0, 0, 0];
  const linear = isLinear ? jointValue : 0;
  return {
    x: base[0] + (ev[0] / 1000) * explode + (axis[0] * linear) / 1000,
    y: base[1] + (ev[1] / 1000) * explode + (axis[1] * linear) / 1000,
    z: base[2] + (ev[2] / 1000) * explode + (axis[2] * linear) / 1000,
  };
}

function findJointRow(controlsEl, nodeName) {
  for (const row of controlsEl.children) {
    const head = row.children[0];
    const nameEl = head && head.children[0];
    if (nameEl && nameEl.textContent === nodeName) return row;
  }
  return null;
}

const IDENTITY = { x: 0, y: 0, z: 0, w: 1 };

// ---------------------------------------------------------------------------
// The test
// ---------------------------------------------------------------------------

test('phase2c app.js (real file) under mock THREE — node.name quaternion/position, clamp, reset, zero mesh.name reads', async (t) => {
  const shared = {
    manifest,
    meshNameAccessCount: 0,
    gltfRequests: [],
    fetchRequests: [],
    renderers: [],
    makeGltf: null,
  };
  globalThis.__PHASE2C_MOCK__ = shared;

  // ---- mock THREE + GLTFLoader modules via ESM resolve hook ----
  const threeUrl = toDataUrl(buildModuleSource(THREE_CLASSES));
  const loaderUrl = toDataUrl(`export const GLTFLoader = (${MockGLTFLoader.toString()});`);
  const hooksSource = [
    'export async function resolve(specifier, context, nextResolve) {',
    `  if (specifier === 'three') return { url: ${JSON.stringify(threeUrl)}, shortCircuit: true };`,
    `  if (specifier === 'three/addons/loaders/GLTFLoader.js') return { url: ${JSON.stringify(loaderUrl)}, shortCircuit: true };`,
    '  return nextResolve(specifier, context);',
    '}',
  ].join('\n');
  module.register(toDataUrl(hooksSource));

  // Same cached data: URL module instance the app will resolve to.
  const T = await import(threeUrl);
  let built = null;
  shared.makeGltf = () => {
    built = buildMockGltf(T, manifest);
    return { scene: built.scene, animations: [] };
  };

  // ---- prove the mesh.name trap is armed before running app.js ----
  let guardProbeThrew = false;
  try {
    void new T.Mesh('arm_b').name;
  } catch (err) {
    guardProbeThrew = /FORBIDDEN mesh\.name access/.test(String(err && err.message));
  }
  assert.equal(guardProbeThrew, true, 'mock Mesh.name getter must throw (guard armed)');
  assert.equal(shared.meshNameAccessCount, 1, 'probe read must be counted');
  shared.meshNameAccessCount = 0; // reset after the deliberate probe

  // ---- DOM / window / fetch / rAF globals ----
  const documentMock = createMockDocument();
  globalThis.document = documentMock;
  const windowListeners = new Map();
  globalThis.window = {
    devicePixelRatio: 2,
    innerWidth: 1280,
    innerHeight: 720,
    addEventListener(type, handler) {
      if (!windowListeners.has(type)) windowListeners.set(type, []);
      windowListeners.get(type).push(handler);
    },
  };
  const rafQueue = [];
  globalThis.requestAnimationFrame = (cb) => {
    rafQueue.push(cb);
    return rafQueue.length;
  };
  globalThis.cancelAnimationFrame = () => {};
  globalThis.fetch = async (url, init) => {
    shared.fetchRequests.push({ url, init });
    if (url !== './assembly.json') {
      return { ok: false, status: 404, json: async () => ({}) };
    }
    return { ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(manifest)) };
  };

  // ---- import the REAL app.js from its real path (query busts module cache) ----
  const appUrl = pathToFileURL(APP_PATH).href + '?phase2c-mock-test=' + Date.now();
  await import(appUrl);

  const banner = documentMock.getElementById('banner');
  await waitFor(
    () => banner.hidden === false && banner.textContent !== '',
    'app.js main() to finish (banner update)',
  );
  assert.equal(
    banner.className,
    '',
    `app.js banner reported an error: ${banner.textContent}`,
  );

  // ---- fixtures / lookups ----
  const specByName = new Map(manifest.nodes.map((n) => [n.name, n]));
  const node = (name) => built.nodesByName.get(name);
  const controlsEl = documentMock.getElementById('joint-controls');
  const explodeInput = documentMock.getElementById('explode');
  const explodeReadout = documentMock.getElementById('explode-readout');
  const btnPlay = documentMock.getElementById('btn-play');
  const btnReset = documentMock.getElementById('btn-reset');

  function sliderFor(name) {
    const row = findJointRow(controlsEl, name);
    assert.ok(row, `joint row for ${name} must exist`);
    const input = row.children.find((c) => c.tagName === 'INPUT');
    assert.ok(input, `slider input for ${name} must exist`);
    return input;
  }
  function readoutFor(name) {
    const row = findJointRow(controlsEl, name);
    const head = row.children[0];
    return head.children[2];
  }
  function driveSlider(name, value) {
    const input = sliderFor(name);
    input.value = String(value); // mock range input clamps like the browser
    input.dispatchEvent({ type: 'input', target: input });
    return input;
  }

  // -------------------------------------------------------------------------
  await t.test('initial pose: bound by node.name, joints at rest from assembly.json', () => {
    assert.match(banner.textContent, /4 个节点全部按 node\.name 绑定成功/);
    assert.match(banner.textContent, /demo\.glb/);
    assert.match(banner.textContent, /animations = 0/);
    assert.equal(documentMock.getElementById('bind-mode').textContent, 'bind_by: node.name');
    assert.equal(documentMock.getElementById('bind-list').children.length, 4);
    assert.equal(controlsEl.children.length, 4, 'one control row per manifest node');

    assert.deepEqual(shared.gltfRequests, [manifest.glb_file]);
    assert.equal(shared.fetchRequests.length, 1);
    assert.equal(shared.fetchRequests[0].url, './assembly.json');
    assert.equal(shared.fetchRequests[0].init && shared.fetchRequests[0].init.cache, 'no-store');

    // four nodes found, each distinct from each other
    for (const spec of manifest.nodes) {
      const n = node(spec.name);
      assert.ok(n, `mock glTF node ${spec.name} must have been bound`);
      assert.equal(n.name, spec.name);
      assertVecClose(n.position, expectedPosition(spec), `${spec.name} initial position`);
      assertQuatClose(n.quaternion, IDENTITY, `${spec.name} initial quaternion`);
    }
    assert.equal(shared.renderers.length, 1, 'one WebGLRenderer constructed');
    const renderer = shared.renderers[0];
    assert.equal(renderer.pixelRatio, 2, 'pixelRatio = min(devicePixelRatio, 2)');
    assert.equal(renderer.size.width, 960);
    assert.equal(renderer.size.height, 540);

    // slider attributes wired from manifest range
    for (const spec of manifest.nodes) {
      const row = findJointRow(controlsEl, spec.name);
      const input = row.children.find((c) => c.tagName === 'INPUT');
      if (spec.joint_type === 'fixed') {
        assert.equal(input, undefined, 'fixed node (base) has no slider');
        continue;
      }
      assert.ok(input, `${spec.name} has a slider`);
      assert.equal(input.type, 'range');
      assert.equal(input.min, String(spec.range[0]));
      assert.equal(input.max, String(spec.range[1]));
      assert.equal(input.value, String(spec.rest_value ?? 0));
    }
  });

  // -------------------------------------------------------------------------
  await t.test('1. node.name drives quaternion: arm_a +45°, then arm_b -30° independently', () => {
    const armASpec = specByName.get('arm_a');
    const armBSpec = specByName.get('arm_b');
    const baseSpec = specByName.get('base');
    assert.deepEqual(armASpec.range, [-90, 90]);
    assert.deepEqual(armBSpec.range, [-90, 90]);

    // ---- arm_a -> +45 deg about +Z ----
    driveSlider('arm_a', 45);
    const expectedA45 = quatAxisAngle([0, 0, 1], 45);
    assertQuatClose(node('arm_a').quaternion, expectedA45, 'arm_a @ +45°');
    assertQuatAngleClose(node('arm_a').quaternion, 45, 'arm_a @ +45°');
    assert.equal(readoutFor('arm_a').textContent, '45.0°');

    // arm_b and base must be untouched (quaternion AND position)
    assertQuatClose(node('arm_b').quaternion, IDENTITY, 'arm_b untouched after arm_a move');
    assertQuatClose(node('base').quaternion, IDENTITY, 'base untouched after arm_a move');
    assertVecClose(node('arm_b').position, expectedPosition(armBSpec), 'arm_b position untouched');
    assertVecClose(node('base').position, expectedPosition(baseSpec), 'base position untouched');
    assertVecClose(node('arm_a').position, expectedPosition(armASpec), 'arm_a position untouched by rotation');

    // ---- arm_b -> -30 deg about +Z, independently ----
    driveSlider('arm_b', -30);
    const expectedB30 = quatAxisAngle([0, 0, 1], -30);
    assertQuatClose(node('arm_b').quaternion, expectedB30, 'arm_b @ -30°');
    assertQuatAngleClose(node('arm_b').quaternion, -30, 'arm_b @ -30°');
    assert.equal(readoutFor('arm_b').textContent, '-30.0°');
    // arm_a must still be at +45
    assertQuatClose(node('arm_a').quaternion, expectedA45, 'arm_a still @ +45° after arm_b move');
    assert.equal(readoutFor('arm_a').textContent, '45.0°');
    assertQuatClose(node('base').quaternion, IDENTITY, 'base untouched after arm_b move');

    // back to rest for the next sections
    driveSlider('arm_a', 0);
    driveSlider('arm_b', 0);
    assertQuatClose(node('arm_a').quaternion, IDENTITY, 'arm_a back to rest');
    assertQuatClose(node('arm_b').quaternion, IDENTITY, 'arm_b back to rest');
  });

  // -------------------------------------------------------------------------
  await t.test('2. node.name drives position: slider_a linear travel + explode factor', () => {
    const sliderSpec = specByName.get('slider_a');
    const armASpec = specByName.get('arm_a');
    const armBSpec = specByName.get('arm_b');
    const baseSpec = specByName.get('base');
    assert.deepEqual(sliderSpec.range, [0, 60]);
    assert.deepEqual(sliderSpec.explode_vector, [0, 0, 25]);

    // ---- slider_a -> 30 mm along +Z ----
    driveSlider('slider_a', 30);
    assertVecClose(
      node('slider_a').position,
      expectedPosition(sliderSpec, { jointValue: 30 }),
      'slider_a @ 30 mm',
    );
    // exact metres: rest (0,-0.050,0.004) + 0.030 in Z
    assertVecClose(node('slider_a').position, { x: 0, y: -0.05, z: 0.034 }, 'slider_a @ 30 mm (raw m)');
    assert.equal(readoutFor('slider_a').textContent, '30.0 mm');
    assertQuatClose(node('slider_a').quaternion, IDENTITY, 'slider_a quaternion unchanged by linear move');
    assertVecClose(node('arm_a').position, expectedPosition(armASpec), 'arm_a position untouched by slider_a');
    assertVecClose(node('base').position, expectedPosition(baseSpec), 'base untouched by slider_a');

    // ---- explode 0 -> 1 ----
    explodeInput.value = '1';
    explodeInput.dispatchEvent({ type: 'input', target: explodeInput });
    assertVecClose(
      node('arm_a').position,
      expectedPosition(armASpec, { explode: 1 }),
      'arm_a exploded (factor 1)',
    );
    assertVecClose(
      node('arm_b').position,
      expectedPosition(armBSpec, { explode: 1 }),
      'arm_b exploded (factor 1)',
    );
    assertVecClose(
      node('slider_a').position,
      expectedPosition(sliderSpec, { jointValue: 30, explode: 1 }),
      'slider_a exploded + 30 mm (factor 1)',
    );
    // exact metres: arm_a z = 0.007 + 0.025 ; arm_b z same ; slider_a z = 0.004 + 0.030 + 0.025
    assertVecClose(node('arm_a').position, { x: -0.055, y: -0.035, z: 0.032 }, 'arm_a exploded (raw m)');
    assertVecClose(node('arm_b').position, { x: 0.055, y: -0.035, z: 0.032 }, 'arm_b exploded (raw m)');
    assertVecClose(node('slider_a').position, { x: 0, y: -0.05, z: 0.059 }, 'slider_a exploded (raw m)');
    // base is fixed: explode_vector = [0,0,0]
    assertVecClose(node('base').position, { x: 0, y: 0, z: 0 }, 'base fixed under explode');
    assertQuatClose(node('arm_a').quaternion, IDENTITY, 'arm_a quaternion unchanged by explode');
    assert.equal(explodeReadout.textContent, '×1.00（移动件 +25.0 mm）');

    // ---- explode factor 0.5 (partial) ----
    explodeInput.value = '0.5';
    explodeInput.dispatchEvent({ type: 'input', target: explodeInput });
    assertVecClose(
      node('arm_a').position,
      { x: -0.055, y: -0.035, z: 0.007 + 0.0125 },
      'arm_a explode 0.5',
    );
    assertVecClose(
      node('slider_a').position,
      { x: 0, y: -0.05, z: 0.004 + 0.03 + 0.0125 },
      'slider_a explode 0.5 + 30 mm',
    );
    assert.equal(explodeReadout.textContent, '×0.50（移动件 +12.5 mm）');

    // ---- explode back to 0 ----
    explodeInput.value = '0';
    explodeInput.dispatchEvent({ type: 'input', target: explodeInput });
    assertVecClose(node('arm_a').position, expectedPosition(armASpec), 'arm_a explode 0');
    assertVecClose(
      node('slider_a').position,
      expectedPosition(sliderSpec, { jointValue: 30, explode: 0 }),
      'slider_a explode 0 (still 30 mm)',
    );
    assert.equal(explodeReadout.textContent, '×0.00（移动件 +0.0 mm）');

    // back to rest
    driveSlider('slider_a', 0);
    assertVecClose(node('slider_a').position, expectedPosition(sliderSpec), 'slider_a back to rest');
  });

  // -------------------------------------------------------------------------
  await t.test('3. slider limits clamp to assembly.json range (revolute ±90°, linear 0..60 mm)', () => {
    // manifest sanity: the fixture declares the ranges the brief asks for
    assert.deepEqual(specByName.get('arm_a').range, [-90, 90]);
    assert.deepEqual(specByName.get('arm_b').range, [-90, 90]);
    assert.deepEqual(specByName.get('slider_a').range, [0, 60]);

    // ---- arm_a: 180 -> clamped to 90 ----
    let input = driveSlider('arm_a', 180);
    assert.equal(input.value, '90', 'arm_a slider clamps 180 -> 90');
    assertQuatClose(node('arm_a').quaternion, quatAxisAngle([0, 0, 1], 90), 'arm_a clamped @ +90°');
    assertQuatAngleClose(node('arm_a').quaternion, 90, 'arm_a clamped @ +90°');
    assert.equal(readoutFor('arm_a').textContent, '90.0°');
    assertQuatClose(node('arm_b').quaternion, IDENTITY, 'arm_b untouched by arm_a overrange');

    // ---- arm_a: -180 -> clamped to -90 ----
    input = driveSlider('arm_a', -180);
    assert.equal(input.value, '-90', 'arm_a slider clamps -180 -> -90');
    assertQuatClose(node('arm_a').quaternion, quatAxisAngle([0, 0, 1], -90), 'arm_a clamped @ -90°');
    assertQuatAngleClose(node('arm_a').quaternion, -90, 'arm_a clamped @ -90°');
    assert.equal(readoutFor('arm_a').textContent, '-90.0°');

    // ---- arm_b: 123 -> clamped to 90 ----
    input = driveSlider('arm_b', 123);
    assert.equal(input.value, '90', 'arm_b slider clamps 123 -> 90');
    assertQuatClose(node('arm_b').quaternion, quatAxisAngle([0, 0, 1], 90), 'arm_b clamped @ +90°');

    // ---- slider_a: 999 -> clamped to 60 mm ----
    const sliderSpec = specByName.get('slider_a');
    input = driveSlider('slider_a', 999);
    assert.equal(input.value, '60', 'slider_a slider clamps 999 -> 60 mm');
    assertVecClose(
      node('slider_a').position,
      expectedPosition(sliderSpec, { jointValue: 60 }),
      'slider_a clamped @ 60 mm',
    );
    assertVecClose(node('slider_a').position, { x: 0, y: -0.05, z: 0.064 }, 'slider_a @ 60 mm (raw m)');
    assert.equal(readoutFor('slider_a').textContent, '60.0 mm');

    // ---- slider_a: -50 -> clamped to 0 mm ----
    input = driveSlider('slider_a', -50);
    assert.equal(input.value, '0', 'slider_a slider clamps -50 -> 0 mm');
    assertVecClose(
      node('slider_a').position,
      expectedPosition(sliderSpec, { jointValue: 0 }),
      'slider_a clamped @ 0 mm',
    );
    assert.equal(readoutFor('slider_a').textContent, '0.0 mm');

    // back to rest
    driveSlider('arm_a', 0);
    driveSlider('arm_b', 0);
    driveSlider('slider_a', 0);
  });

  // -------------------------------------------------------------------------
  await t.test('4. reset button restores all restQuat and restPos', () => {
    // move everything away from rest
    driveSlider('arm_a', 60);
    driveSlider('arm_b', -45);
    driveSlider('slider_a', 40);
    explodeInput.value = '0.7';
    explodeInput.dispatchEvent({ type: 'input', target: explodeInput });

    assertQuatClose(node('arm_a').quaternion, quatAxisAngle([0, 0, 1], 60), 'pre-reset arm_a');
    assertQuatClose(node('arm_b').quaternion, quatAxisAngle([0, 0, 1], -45), 'pre-reset arm_b');
    assertVecClose(
      node('slider_a').position,
      expectedPosition(specByName.get('slider_a'), { jointValue: 40, explode: 0.7 }),
      'pre-reset slider_a',
    );
    assert.equal(explodeInput.value, '0.7');

    // click 重置
    btnReset.click();

    for (const spec of manifest.nodes) {
      const n = node(spec.name);
      assertQuatClose(n.quaternion, IDENTITY, `${spec.name} reset quaternion`);
      assertVecClose(n.position, expectedPosition(spec), `${spec.name} reset position`);
    }
    assert.equal(explodeInput.value, '0', 'explode slider reset to 0');
    assert.equal(explodeReadout.textContent, '×0.00（移动件 +0.0 mm）');
    assert.equal(sliderFor('arm_a').value, '0');
    assert.equal(sliderFor('arm_b').value, '0');
    assert.equal(sliderFor('slider_a').value, '0');
    assert.equal(readoutFor('arm_a').textContent, '0.0°');
    assert.equal(readoutFor('arm_b').textContent, '0.0°');
    assert.equal(readoutFor('slider_a').textContent, '0.0 mm');
    assert.equal(btnPlay.textContent, '播放动画', 'reset stops the animation');
  });

  // -------------------------------------------------------------------------
  await t.test('extra: one animation frame renders and keeps joints within range', () => {
    const renderer = shared.renderers[0];
    const rendersBefore = renderer.renderCalls;
    assert.equal(rafQueue.length, 1, 'exactly one requestAnimationFrame(frame) queued after main()');

    // play button toggles
    btnPlay.click();
    assert.equal(btnPlay.textContent, '暂停动画');

    const frame = rafQueue.shift();
    frame(); // runs stepAnimation(dt) for the single joint set + renderer.render()
    assert.equal(renderer.renderCalls, rendersBefore + 1, 'renderer.render called once per frame');
    assert.ok(renderer.lastScene && renderer.lastCamera, 'render() receives scene and camera');
    assert.equal(renderer.lastCamera.fov, 40);
    assert.equal(rafQueue.length, 1, 'frame re-queues itself');

    // stepAnimation keeps each joint within its manifest range
    const readNum = (name) => parseFloat(readoutFor(name).textContent);
    for (const name of ['arm_a', 'arm_b']) {
      const v = readNum(name);
      assert.ok(v >= -90 && v <= 90, `${name} animation value ${v} within [-90, 90]`);
    }
    const sv = readNum('slider_a');
    assert.ok(sv >= 0 && sv <= 60, `slider_a animation value ${sv} within [0, 60]`);

    // pause then reset
    btnPlay.click();
    assert.equal(btnPlay.textContent, '播放动画');
    btnReset.click();
    assertQuatClose(node('arm_a').quaternion, IDENTITY, 'arm_a reset after animation');
    assertVecClose(node('slider_a').position, expectedPosition(specByName.get('slider_a')), 'slider_a reset after animation');
  });

  // -------------------------------------------------------------------------
  await t.test('5. zero mesh.name reads across the whole run (TShape trap armed)', () => {
    assert.equal(
      shared.meshNameAccessCount,
      0,
      'app.js (and the mock scene) must never read mesh.name — lookup is node.name only',
    );
    // the trap really exists in the mock scene: both arm meshes are named 'arm_b'
    assert.equal(built.meshesByName.get('arm_a').__gltfMeshName, 'arm_b');
    assert.equal(built.meshesByName.get('arm_b').__gltfMeshName, 'arm_b');
    assert.equal(built.allMeshes.length, 4);
    // node names stay unique and are what got bound
    assert.deepEqual(
      [...built.nodesByName.keys()].sort(),
      manifest.nodes.map((n) => n.name).sort(),
    );
  });
});
