# Phase 2c 最小演示：静态 GLB + Three.js 按 `node.name` 驱动关节 pivot

> 对应任务：**`#134-(b)`（2c 静态 GLB + Three.js pivot 演示页）**。
> 本目录是**本地演示**：不部署、不推 GitHub、不触碰任何既有源码/文档。
> 设计依据：`docs/PHASE2C_ASSEMBLY_BENCH.md`（`#131` 压测实测）与 `#134` 写死的 3 条设计约束。

---

## 1. 文件清单

| 文件 | 大小 | 说明 |
|---|---:|---|
| `generate_demo.py` | 18,301 B | 用仓库现有 `build123d 0.15.0` 构建装配体、**一次**导出 `demo.glb`、写 `assembly.json`，并用 `pygltflib` 读回校验（`--verify-only` 只校验） |
| `demo.glb` | 184,880 B | 静态二进制 glTF：5 个节点（根 `assembly` + 4 个零件节点）、4 个 mesh、`animations = 0` |
| `assembly.json` | 3,518 B | 前端 manifest：`schema_version`、`glb_file`、`bind_by: "node.name"`、`units: "mm"`、`coord_note`、`nodes[]` |
| `index.html` | 6,380 B | 极简离线可读页面（importmap 指向本地 `./vendor/three/`，零 CDN、零构建步骤） |
| `app.js` | 12,717 B | 原生 ES Module + Three.js：按 `node.name` 绑定、关节滑杆、爆炸滑杆、播放/暂停、重置、实时数值 |
| `vendor/three/three.module.js` | 675,006 B | **three.js 0.188.0**（MIT）浏览器 ES module（上游 `build/three.module.js`，原样未改） |
| `vendor/three/three.core.js` | 1,500,994 B | three.js 0.188.0 核心模块（`three.module.js` 的本地相对导入） |
| `vendor/three/addons/loaders/GLTFLoader.js` | 119,952 B | Three.js GLTFLoader（依赖本地 `BufferGeometryUtils.js` 与 `SkeletonUtils.js`） |
| `vendor/three/addons/controls/OrbitControls.js` | 41,008 B | Three.js OrbitControls（随包 vendored、清单与 HTTP 冒烟覆盖；当前页面保留自带极简轨道交互） |
| `vendor/three/addons/utils/BufferGeometryUtils.js` | 41,512 B | GLTFLoader 的相对导入依赖 |
| `vendor/three/addons/utils/SkeletonUtils.js` | 11,535 B | GLTFLoader 的相对导入依赖（r188 起） |
| `vendor/LICENSE` | 1,081 B | three.js 上游 MIT 许可原文（未改动） |
| `vendor/VENDOR_MANIFEST.json` | — | 记录精确版本号 `0.188.0`、revision `188`、每个文件来源 URL / 字节数 / SHA-256 / SPDX `MIT` |
| `README.md` | — | 本文件 |
| `tests/unit/test_phase2c_demo_manifest.py` | 13,262 B | 契约测试（15 项）：标准库读 GLB JSON chunk，**不新增依赖**；`--verify-only` 子进程测试在无 `pygltflib` 时干净跳过 |
| `tests/unit/test_threejs_offline_vendor.py` | — | 离线 vendor 验证：零外网 import/CDN、manifest 字节/SHA-256/许可证、`node --check`、零 `mesh.name`、Node 端模块导入与 `demo.glb` 解析、本地 `127.0.0.1` http.server 全路由 200 |

> ⚠️ 仓库根 `.gitignore` 里有 `*.glb`，所以提交 `demo.glb` 时需要 `git add -f demos/phase2c_assembly/demo.glb`（或由主代理统一处理；本任务未修改 `.gitignore`）。

---

## 2. 三条设计约束如何落实

| # | `#134` 约束 | 落实方式 | 证据 |
|---|---|---|---|
| 1 | **静态 GLB 一次导出 + 前端驱动节点**（不做每帧 `export_gltf`） | `generate_demo.py` 只在装配完成时调用一次 `export_gltf(asm, ..., binary=True)`；`app.js` 运行时只改 `node.quaternion` / `node.position`，无任何服务端回环 | `pygltflib` 读回 `len(glb.animations) == 0`；页面状态栏显示 `animations = 0` |
| 2 | **前端绑定严格按 `node.name`**（绝不用 `mesh.name`） | `app.js` 中唯一查找是 `scene.getObjectByName(spec.name)`（`gltf.scene.getObjectByName`）；`app.js` 源码不含 `mesh.name` 绑定 | 复用 `copy.copy(arm_template)` 后 GLB 两张 arm mesh 的 `mesh.name` **都被覆盖成 `arm_b`**，而 `node.name` 仍是唯一的 `arm_a` / `arm_b` |
| 3 | **运动件局部原点放在关节 pivot** | 摆臂局部原点 = 铰链孔中心 `(0,0,0)`（叶片沿 +Y 0..70 mm）；滑块局部原点 = 底面中心安装点 `(0,0,0)`；`RigidJoint` 挂在零件局部原点，再由 `RevoluteJoint`/`LinearJoint.attach` 摆到世界铰点 | 读回 GLB：`arm_a.translation = [-0.055,-0.035,0.007] m = (-55,-35,7) mm`（= 铰点）、`arm_b = (55,-35,7)`、`slider_a = (0,-50,4)`（= 安装点），`pivot_delta_mm` 全为 `0.0` |

前端核心逻辑（`app.js`）：

```js
// 绑定（只用 node.name）
const node = scene.getObjectByName(spec.name);          // gltf.scene.getObjectByName(...)
const restQuat = node.quaternion.clone();
const restPos  = node.position.clone();

// 关节角滑杆（revolute）
const q = new THREE.Quaternion().setFromAxisAngle(axis, angleDeg * Math.PI / 180);
node.quaternion.copy(restQuat).multiply(q);

// 爆炸滑杆（+ 线性关节平移）
node.position.copy(restPos).addScaledVector(explodeVec, explodeFactor);
if (joint_type === 'linear') node.position.addScaledVector(axis, value_mm * 0.001);
```

---

## 3. 演示装配体（真实 build123d 0.15.0 参数化实体）

装配坐标 **Z-up、毫米**，底板中心在原点：

| 节点 `node.name` | `kind` | 关节 | 枢轴 / 静止位置 (mm) | 关节范围 | `explode_vector` (mm @ factor 1) | 几何 |
|---|---|---|---|---|---|---|
| `base` | `base` | `fixed` | `(0, 0, 0)` | — | `(0, 0, 0)` | 200×140×8 mm 底板，4 个 Ø8 角部安装孔（布尔减去） |
| `arm_a` | `arm` | `revolute`（轴 +Z） | `(-55, -35, 7)` | `-90 … +90°` | `(0, 0, 25)` | 14×70×6 mm 摆臂 + Ø18 铰台 + Ø8 枢轴孔 + Ø5 端孔；局部原点 = 枢轴 |
| `arm_b` | `arm` | `revolute`（轴 +Z） | `(55, -35, 7)` | `-90 … +90°` | `(0, 0, 25)` | **与 `arm_a` 共用同一 `arm_template`**（`copy.copy`，共享 `TopoDS_TShape`） |
| `slider_a` | `slider` | `linear`（轴 +Z） | `(0, -50, 4)` | `0 … 60 mm` | `(0, 0, 25)` | 24×24×10 mm 滑块 + Ø8 定位销 + Ø4 中心通孔；局部原点 = 底面中心 |

所有关节都是真实 `build123d.joints`：基板上 `RevoluteJoint` / `LinearJoint`，运动件上局部原点处 `RigidJoint`，静止姿态 `attach(angle=0.0)` / `attach(position=0.0)`。

### 坐标口径（`coord_note`）

- `assembly.json` 里的坐标、轴、范围全部是**装配 Z-up、毫米**。
- `demo.glb` 的 `node.translation` 是 **glTF 米制**，但仍在父节点 `assembly` 的 **Z-up** 空间里；根节点 `assembly` 带 `[-0.7071068, 0, 0, 0.7071068]` 的 Z-up→Y-up 四元数。
- 所以前端：`node.position = rest_position / 1000`；线性位移 `= axis × value_mm / 1000`；爆炸位移 `= explode_vector × factor / 1000`；旋转对子节点自身四元数施加 `node.quaternion.copy(restQuat).multiply(setFromAxisAngle(axis, angleRad))`。

---

## 4. `pygltflib` 读回实证（2026-12-31，本沙盒实测）

运行 `.venv/bin/python demos/phase2c_assembly/generate_demo.py --verify-only` 的真实输出摘要：

| 项 | 实测值 |
|---|---|
| `demo.glb` 字节 | **184,880 B** |
| 节点名 `glb.nodes[*].name` | `["assembly", "base", "arm_a", "arm_b", "slider_a"]`（5 个，`node.name` 唯一） |
| `glb.meshes[*].name` | `["base", "arm_b", "arm_b", "slider_a"]` — **两张摆臂 mesh 都被覆盖成 `arm_b`** |
| 根节点 `assembly.rotation` | `[-0.707107, 0.0, 0.0, 0.707107]`（Z-up→Y-up） |
| `glb.animations` | `0`（**静态导出证明**） |
| `arm_a` 节点 `translation` | `[-0.055, -0.035, 0.007] m` = `(-55, -35, 7) mm`，相对 manifest `pivot_delta_mm = (0, 0, 0)` |
| `arm_b` 节点 `translation` | `[0.055, -0.035, 0.007] m` = `(55, -35, 7) mm`，`pivot_delta_mm = (0, 0, 0)` |
| `slider_a` 节点 `translation` | `[0.0, -0.05, 0.004] m` = `(0, -50, 4) mm`，`pivot_delta_mm = (0, 0, 0)` |
| `base` 节点 `translation` | `[0, 0, 0]`，静止四元数 `[0, 0, 0, 1]` |
| 静止 `rotation`（三个运动件） | 单位四元数（`abs(w) = 1.0`，`attach(0)`） |
| 复用去重证据 | `arm_a`（mesh 1）与 `arm_b`（mesh 2）的 `mesh.name` 相同（都是 `arm_b`），但两者引用的 **accessor 集合完全相同**（16 个 accessor，含 POSITION 与 indices，共用同一段 bufferView → 几何只存一份） |

**为什么必须按 `node.name` 绑定**：`build123d 0.15.0` 的 glTF 导出器按 `TopoDS_TShape` 身份复用网格缓冲时，会把共享模板的所有 `mesh.name` 写成**最后一个实例**的名字（这里 `arm_a` 的 mesh 也叫 `arm_b`）。若前端用网格名查找（如 `scene.getObjectByName(mesh.name)` 或遍历 `mesh.name === "arm_a"`），`arm_a` 永远找不到 / 两个节点撞名。`node.name` 始终正确且唯一，所以本演示 **只用 `getObjectByName(node.name)`**。读回校验也会断言「两张 arm mesh 的访问器相同且 mesh 名均为 `arm_b`」，一旦上游导出器行为变化会直接报错。

---

## 5. 如何运行

### 5.1 生成 / 重新校验（仓库根目录）

```bash
cd /workspace/ai-design-studio
.venv/bin/python demos/phase2c_assembly/generate_demo.py              # 重新生成 demo.glb + assembly.json 并校验
.venv/bin/python demos/phase2c_assembly/generate_demo.py --verify-only  # 只读回校验现有文件
/workspace/.tools/node22/bin/node --check demos/phase2c_assembly/app.js  # JS 语法校验（本沙盒 node 在 .tools 下）
.venv/bin/python -m pytest tests/unit/test_phase2c_demo_manifest.py -q
```

### 5.2 离线运行（three.js 已随仓 vendored，**断网可用**）

本目录已经随仓 vendored **three.js 0.188.0（MIT）** 到 `./vendor/three/`，并使用 `index.html` 的本地 importmap 把 `three` 与 `three/addons/` 映到 `./vendor/three/`；**不需要下载、不需要 `npm install`、零外网请求、零构建步骤**。

- **上游版本**：npm 包 `three@0.188.0`（`REVISION = '188'`，`three.core.js` 内写死）
- **来源**：npm registry tarball `https://registry.npmjs.org/three/-/three-0.188.0.tgz`（4,490,394 B，SHA-256 `6a831e501974e52888e996ef7f02dd6e4d964e469717f3171249a14049d8b8d9`），并逐文件与 `https://unpkg.com/three@0.188.0/` 交叉核对 SHA-256 完全一致
- **许可**：MIT；上游原文保留在 `vendor/LICENSE`（1,081 B，SHA-256 `8b378ebe60e2fe500158cb0ac71cb5e8b7d92953c2abcc63a0eb90499653b5bc`）
- **机器可读清单**：`vendor/VENDOR_MANIFEST.json`（每个 vendored 文件的 `path` / `upstream_path` / `source_url` / `bytes` / `sha256` / `spdx_license`）

| Vendored 文件（`demos/phase2c_assembly/vendor/` 下） | 上游路径（`three@0.188.0`） | 字节 | SHA-256 |
|---|---|---:|---|
| `three/three.module.js` | `build/three.module.js` | 675,006 | `39285d39d35cc2200d6f702a4ecdd72289ee905fdc47efee823b3b254221e25d` |
| `three/three.core.js` | `build/three.core.js` | 1,500,994 | `d1b39908842386771ba74ea324af1e0e9778f9c3667a95fb2e4bef07038519a7` |
| `three/addons/loaders/GLTFLoader.js` | `examples/jsm/loaders/GLTFLoader.js` | 119,952 | `717f702725ebd3b22b5af22f89695b6389b4e0d9c8b5c30ac2a1031f1ed4a671` |
| `three/addons/controls/OrbitControls.js` | `examples/jsm/controls/OrbitControls.js` | 41,008 | `8801a6fbfe0775849c8f2abb0708c102517168520a777ee91c7770d8fa03de01` |
| `three/addons/utils/BufferGeometryUtils.js` | `examples/jsm/utils/BufferGeometryUtils.js` | 41,512 | `fd5a27dce7880979e264b79395d35f123a86835a9ef5b90dc5b4db697abc40c6` |
| `three/addons/utils/SkeletonUtils.js` | `examples/jsm/utils/SkeletonUtils.js` | 11,535 | `b1632a703206c3d830de9fcbe515696770d04b71a15ee6b50afa6d2c3298c86f` |
| `LICENSE` | `LICENSE` | 1,081 | `8b378ebe60e2fe500158cb0ac71cb5e8b7d92953c2abcc63a0eb90499653b5bc` |

> 注：`GLTFLoader.js` 在 r188 会 `import { ... } from 'three'` 并相对导入 `../utils/BufferGeometryUtils.js` 与 `../utils/SkeletonUtils.js`；`three.module.js` 相对导入 `./three.core.js`。全部传递依赖都已落在 `./vendor/three/` 中。当前 `app.js` 沿用内建的极简 pointer orbit + wheel zoom；`OrbitControls.js` 也随包 vendored 并纳入清单与本地 HTTP 200 冒烟，供后续交互增强直接使用。

在浏览器里看（ES Module 与 `fetch()` 不允许 `file://`，必须起本地 HTTP 服务器；只绑 `127.0.0.1`）：

```bash
cd /workspace/ai-design-studio/demos/phase2c_assembly
python3 -m http.server 8017 --bind 127.0.0.1
# 浏览器打开 http://127.0.0.1:8017/
```

页面：拖动旋转视角 / 滚轮缩放；`arm_a`、`arm_b` 两个角度滑杆、`slider_a` 平移滑杆、爆炸滑杆；「播放动画 / 暂停动画」「重置」；右侧显示 `bind_by: node.name`、节点绑定命中列表和各关节实时数值。

若 `vendor/three/` 缺失，`app.js` 的 `import('three')` 与相对兜底 import 都会被捕获并在页面顶部显示中文提示（不会白屏无说明）。

---

## 6. 测试与诚实标注

已实际运行：

- `.venv/bin/python -m pytest tests/unit/test_phase2c_demo_manifest.py -q` → **15 passed**（测试用标准库读 GLB 的 JSON chunk，CI 只装 `.[dev]` 也不需要 `pygltflib`；生成器自身的 `--verify-only` 读回仍用已装的 `pygltflib`，缺库时该单项测试 `importorskip` 跳过）。
- `.venv/bin/python -m pytest tests/unit/test_threejs_offline_vendor.py -q` → **8 passed**。
- `/workspace/.tools/node22/bin/node --check demos/phase2c_assembly/app.js` → 退出码 0；`node --test tests/node/test_phase2c_app_mock.mjs` → **8 pass / 0 fail**；`.venv/bin/python -m pytest tests/unit/test_phase2c_node_mock.py -q` → **2 passed**。
- `.venv/bin/python demos/phase2c_assembly/generate_demo.py --verify-only` → `VERIFICATION OK`。

**未做 / 未验证（诚实标注）**：

- ❌ **仍未做真实浏览器 / 无头浏览器 / GPU 渲染截图验证**：本沙盒无浏览器、无 Playwright、无 GPU，页面的像素效果、WebGL 帧率、鼠标交互手感 **均未实测**。已做的是：`pygltflib` 读回校验 GLB 结构 + `node --check` 校验 JS 语法 + 静态代码审阅 + Node 22 实际导入本地 vendored three.js 0.188.0 模块并用真实 `GLTFLoader` 解析 `demo.glb` + 本地 `127.0.0.1` `http.server` 全 `.js`/`.glb` 路由 HTTP 200 冒烟（见 `tests/unit/test_threejs_offline_vendor.py`）。
- ✅ three.js 0.188.0（MIT）已随仓 vendored 到 `demos/phase2c_assembly/vendor/`（未执行 npm 全局安装、未入库 `node_modules`）；未部署到任何公网/本地对外服务；未修改 `ais/`、`docs/PROGRESS.md`、`.gitignore` 等任何既有文件。
- 演示几何只含 Box/Cylinder 基本体（平面 + 圆柱面），不含倒角/样条/NURBS 曲面；与压测同口径。
- 本演示只覆盖 1 个装配体、4 个零件节点（1 固定 + 2 铰接 + 1 平移），是「最小演示页」，不是 `ais serve` 里的产品功能集成。
