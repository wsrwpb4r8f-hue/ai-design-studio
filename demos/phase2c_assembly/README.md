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
| `index.html` | 5,900 B | 极简离线可读页面（importmap 指向本地 `./vendor/three/`，零 CDN、零构建步骤） |
| `app.js` | 12,099 B | 原生 ES Module + Three.js：按 `node.name` 绑定、关节滑杆、爆炸滑杆、播放/暂停、重置、实时数值 |
| `README.md` | — | 本文件 |
| `tests/unit/test_phase2c_demo_manifest.py` | 13,262 B | 契约测试（15 项）：标准库读 GLB JSON chunk，**不新增依赖**；`--verify-only` 子进程测试在无 `pygltflib` 时干净跳过 |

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

### 5.2 在浏览器里看（本沙盒**未做**真实浏览器验证）

本目录**不包含** three.js 文件（未下载、未 vendored，属装软件/下载审批红线）。在用户本机使用步骤：

1. 准备本地 three.js（r150+ 现代版本；MIT 许可），放到本目录的 `vendor/three/` 下，保持与 `index.html` 的 importmap 一致：

   ```
   demos/phase2c_assembly/vendor/three/three.module.js                     ← three/build/three.module.js
   demos/phase2c_assembly/vendor/three/addons/loaders/GLTFLoader.js        ← three/examples/jsm/loaders/GLTFLoader.js
   demos/phase2c_assembly/vendor/three/addons/utils/BufferGeometryUtils.js ← three/examples/jsm/utils/BufferGeometryUtils.js
   ```

   （`GLTFLoader.js` 会 `import { ... } from 'three'` 并引用 `../utils/BufferGeometryUtils.js`；三个文件齐全即可，无需构建工具。）
2. 在本目录起本地 HTTP 服务器（ES Module 与 `fetch()` 不允许 `file://`）：

   ```bash
   cd demos/phase2c_assembly
   python -m http.server 8017
   # 浏览器打开 http://127.0.0.1:8017/
   ```

3. 页面：拖动旋转视角 / 滚轮缩放；`arm_a`、`arm_b` 两个角度滑杆、`slider_a` 平移滑杆、爆炸滑杆；「播放动画 / 暂停动画」「重置」；右侧显示 `bind_by: node.name`、节点绑定命中列表和各关节实时数值。

若 `vendor/three/` 缺失，`app.js` 的 `import('three')` 会被捕获并在页面顶部显示中文提示（不会白屏无说明）。

---

## 6. 测试与诚实标注

已实际运行：

- `.venv/bin/python -m pytest tests/unit/test_phase2c_demo_manifest.py -q` → **15 passed**（测试用标准库读 GLB 的 JSON chunk，CI 只装 `.[dev]` 也不需要 `pygltflib`；生成器自身的 `--verify-only` 读回仍用已装的 `pygltflib`，缺库时该单项测试 `importorskip` 跳过）。
- `/workspace/.tools/node22/bin/node --check demos/phase2c_assembly/app.js` → 退出码 0。
- `.venv/bin/python demos/phase2c_assembly/generate_demo.py --verify-only` → `VERIFICATION OK`。

**未做 / 未验证（诚实标注）**：

- ❌ **没有真实浏览器 / 无头浏览器 / GPU 渲染截图验证**：本沙盒无浏览器、无 Playwright、无 GPU，也未下载 three.js。页面的像素效果、WebGL 帧率、鼠标交互手感、`GLTFLoader` 实际加载表现 **均未实测**，仅通过 `pygltflib` 读回校验 GLB 结构 + `node --check` 校验 JS 语法 + 静态代码审阅逻辑。
- ❌ 未随仓 vendored three.js（未联网下载、未装包）；未部署到任何公网/本地服务；未修改 `ais/`、`docs/PROGRESS.md`、`.gitignore` 等任何既有文件。
- 演示几何只含 Box/Cylinder 基本体（平面 + 圆柱面），不含倒角/样条/NURBS 曲面；与压测同口径。
- 本演示只覆盖 1 个装配体、4 个零件节点（1 固定 + 2 铰接 + 1 平移），是「最小演示页」，不是 `ais serve` 里的产品功能集成。
