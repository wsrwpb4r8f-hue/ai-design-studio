# Phase 2c 大装配每帧重建性能压测（10 / 30 / 50 件）

> 对应任务：**#131-3**（依据神里绫华 `#127` + `#131` 与 `docs/PHASE2_RESEARCH.md` §4.1 的实测事实）。
> 脚本：`scripts/bench_assembly_rebuild.py`（本文件为唯一新增文档；**未修改任何 `ais/` 源码、未新增依赖**）。
> 原始数据：`/workspace/.scratch/phase2c-bench/results.json`（含逐帧样本、每次导出样本、GLB 结构统计、断言结果）。
> 临时 GLB：`/workspace/.scratch/phase2c-bench/assembly_{10,30,50}_{unique,reuse}.glb`、`probe_pivot_*.glb`。

---

## 0. 结论摘要（TL;DR，除注明“估算”外均为实测数字）

1. **离线“每帧重建 + 导出 GLB”的瓶颈 99.2%～99.4% 在 `export_gltf`**，不在姿态更新与 `Compound` 重建：
   - 单帧「姿态更新（关节 attach）+ 父 `Compound` 重建」：**0.45 / 1.51 / 2.62 ms**（10 / 30 / 50 件，中位）；
   - `export_gltf(binary=True)` 单次导出：**71.2 / 199.9 / 310.4 ms**（不复用实体）与 **30.4 / 44.4 / 54.8 ms**（复用实体，见 §3.3）。
   - 离线每帧管线理论 CPU 上限：**13.9 / 5.0 / 3.2 FPS**（不复用几何），**32.4 / 21.8 / 17.4 FPS**（复用实体 GLB）。
2. **“仅导出一次静态 GLB + 前端 Three.js 驱动节点矩阵/关键帧”是推荐方案**：首次下载 0.18～0.51 MiB（10 件）到 0.21～2.38 MiB（50 件），10 Mbps 下 0.15～2.0 s；之后每帧服务器成本 ≈ 0，客户端只更新 N−1 个节点（O(N)），帧率受显示器/GPU vsync 封顶 **60 FPS**（客户端帧成本为**估算**，本沙盒无浏览器/GPU，未实测）。
3. **每帧流式传输 GLB 不可行**：不复用几何时 50 件 @30 fps 需 **599 Mbps**（@60 fps 需 **1198 Mbps**），100 Mbps 链路也只有 **5.0 FPS**；复用实体后降到 52.9 Mbps @30 fps（100 Mbps 下 56.7 FPS），但服务器侧每帧仍需 54.8 ms 导出（17.4 FPS 上限）。
4. **`copy.copy(template)` 复用 `TopoDS_TShape` 是免费的大幅优化**：build123d 的 glTF 导出器按 `TShape` 身份缓存网格，复用后 GLB **从 2.38 MiB 降到 0.21 MiB（50 件，11.3×）**（10 件 2.88×、30 件 7.48×），导出耗时 **快 2.3～5.7 倍**；且两种导出的**节点名（= `label`）与每节点 `translation + rotation` 逐项完全一致**（`node_transforms_match_* = True`），差别只在几何是否重复存储。（**怪癖**：复用模式下 `mesh.name` 会被最后一个实例的名字覆盖，前端必须按 **`node.name`** 查找节点，不要用 `mesh.name`。）
5. **`Compound` 必须每帧重建，且不能保留多个 `Compound`**：实测姿态改变后旧 `Compound` 的包围盒不变（仍为第 0 帧）；一旦用同一批子件构建新的 `Compound`，旧 `Compound` 的 `children` 会被“搬走”变空（`len==0`）、内核形状退化成残片（包围盒塌缩到某一件）——所以 2c 代码里同一批子件**只保留当前这一个 `Compound`**，每次改姿态后重建它，旧对象不要再用。
6. **GLB 是逐帧静态快照、`animations=0`，但节点自带 `translation + rotation`（四元数）**：每个子件节点的平移 = 该件局部原点位置，旋转 = 关节姿态角（末帧 +45° 时实测四元数 `[0,0,0.3827,0.9239]`）；根节点 `assembly` 带 Z-up→Y-up 旋转 `[-0.7071,0,0,0.7071]`。因此**静态 GLB 一次导出后，前端改节点四元数/位置即可得到任意帧**，完全不用回服务器重导出。
7. **局部原点 = 关节 pivot 时最省事**（实测 `pivot_origin_probe`）：默认几何中心为原点时 `node.translation` 是部件中心（`[48.0, 40.785, 4.0]` ≠ 铰链点 `[60,20,4]`）；把运动件几何重新以 pivot 为局部原点后，`node.translation == 铰链点 [60.0, 20.0, 4.0]` 且 `node.rotation` 恰为关节角 30.000°——Three.js 可直接对节点做 `quaternion` 关键帧（`AnimationMixer`/滑杆），无需 pivot Group 换算。

---

## 1. 测试环境（实测）

| 项 | 值 |
|---|---|
| CPU | AMD EPYC 9R45 96-Core（本沙盒配额 **4 vCPU**，共享宿主，跑测时另有并行后台任务 → 计时存在 ±10～15% 抖动，见 §5） |
| 内存 | 4 GiB 配额（`MemTotal` 4,023,792 kB）；Python + build123d/OCCT 导入后常驻 RSS ≈ 300 MiB |
| OS / 内核 | Linux 6.12.123-guest-1.2 x86_64（glibc 2.41） |
| Python | 3.12.16（`/workspace/ai-design-studio/.venv/bin/python`） |
| `build123d` | **0.15.0**（`nanocct` 8.0.2.2） |
| 其他 | `trimesh` 5.2.6、`numpy` 2.6.0、`pygltflib` 1.16.5（仅用于解析/校验 GLB，不参与导出） |
| 运行时间 | 2026-12-30 18:35:51 UTC（= 北京时间 02:35） |

复现命令（仓库根目录）：

```bash
cd /workspace/ai-design-studio
.venv/bin/python scripts/bench_assembly_rebuild.py \
    --parts 10,30,50 --frames 12 --export-repeats 7 \
    --workdir /workspace/.scratch/phase2c-bench \
    --out /workspace/.scratch/phase2c-bench/results.json
```

每个件数在**独立子进程**中运行（保证 RSS / `tracemalloc` 的基线干净）。

---

## 2. 方法（全部为真实 `build123d 0.15.0` 参数化实体，无 sleep/空壳）

**装配体建模**（`scripts/bench_assembly_rebuild.py`）：

- 1 块基板 `base_plate`：`Box(bx, by, 8)` **布尔减去** 4 个 Ø8 角部安装孔；
- N−1 个运动件，按 110 mm 网格排布（每格一件，静止不重叠），每第 5 件为滑台，其余为铰接臂：
  - `arm_XX`（铰接臂，**`RevoluteJoint`**）：`Box(12, 48, 5)` + 铰端 `Cylinder(Ø14×8)` 凸台 − Ø6 通孔（真布尔 fuse/cut）；局部 pivot 在 `(0, −24, 0)`；
  - `slider_XX`（滑台，**`LinearJoint`**，平移爆炸偏移）：`Box(18, 18, 10)` + 顶部 Ø8×6 定位销 − Ø4 通孔；安装点在底面中心 `(0, 0, −5)`。
- 关节全部为真实 `build123d.joints`：基板上为 `RevoluteJoint(axis=Z @ 格心+基板上表面, angular_range=(−180,180))` 与 `LinearJoint(axis=+Z, linear_range=(0,60))`；运动件上为 `RigidJoint` 作为被 attach 的 mating joint（关节都在部件处于局部原点时绑定；`attach` 负责摆位）。
- 每帧姿态：`RevoluteJoint.attach(arm_joint, angle)` + `LinearJoint.attach(slider_joint, position)`，**12 帧线性扫掠**：铰角 −45°→+45°、爆炸位移 0→50 mm（每帧全部运动件都变）。

| N | 网格 cols×rows | 基板 mm | 臂 + 滑台 | 运动关节数 |
|---:|---|---|---|---:|
| 10 | 4×3 | 464 × 354 × 8 | 8 + 1 | 9 |
| 30 | 6×5 | 684 × 574 × 8 | 24 + 5 | 29 |
| 50 | 8×7 | 904 × 794 × 8 | 40 + 9 | 49 |

**两种几何来源**（对应 brief 的“含 / 不含重复复用实体”）：

- **不复用（unique）**：每个运动件都用参数化基元独立重新构建（各自独立 B-rep / `TopoDS_TShape`）；
- **复用（reuse）**：`arm_tpl` / `slider_tpl` 各构建一次，其余实例 `copy.copy(template)`（build123d 官方文档语义：**共享底层 `TopoDS_TShape`，只换 `Location`**，即 OCCT 实例化），关节分别挂到各副本上。两种变体在相同末帧姿态下的节点 transform 逐项比对一致（`node_transforms_match_reuse/unique = True`）。

**指标与断言**：

1. **初次构建耗时**：几何构建（`geometry_ms`）与挂关节（`joints_ms`）分开计时；峰值内存用 `tracemalloc`（仅 Python 堆）与 `/proc/self/status` 的 `VmRSS`/`VmHWM`（进程级，含 OCCT C++ 内存）。
2. **单帧耗时**：姿态更新 `pose_ms` 与 `Compound(label="assembly", children=parts)` 重建 `rebuild_ms` 分开计时，12 帧取 min / 中位 / p95 / max（p95 为线性插值分位）。
   - **姿态签名 md5** = 所有子件 `bounding_box()` 六个坐标 + 质心 `center()` 坐标（4 位小数）的 md5；**断言相邻帧 md5 两两不同、组装体包围盒相邻帧两两不同**，否则抛 `AssertionError` 退出非零；
   - **陈旧 `Compound` 对照**：保留第 0 帧 `Compound`，第 1 帧改完姿态后（重建前）读其包围盒，**断言它仍等于第 0 帧包围盒**、并不同于重建后的第 1 帧。
3. **`export_gltf(asm, path, binary=True)`**：每个变体 1 次热身（不计入）+ **7 次**计时样本（中位/p95/min/max），记录文件字节数与重复样本尺寸是否恒定；再用 `pygltflib` 解析 GLB：节点数/节点名、`meshes`/`primitives`、逻辑三角形 vs 缓冲中实际存储的三角形、`animations`、带 transform 的节点数、网格去重复用倍数；并逐节点比对 unique vs reuse 的 transform。导出测量在 12 帧扫掠结束后的末帧姿态（+45°、爆炸 50 mm）上进行（导出耗时/大小只取决于拓扑，与姿态无关）。
4. **对比方案推导**（`results.json` 的 `cases.*.derived`）：离线每帧管线 = `pose + rebuild + export`；理论 FPS 上限 = `1000 / ms`；带宽 = `GLB 字节 × 8 × FPS`；静态 GLB 下载时间 = `字节 × 8 / 带宽`。**Three.js 客户端帧率是估算**（无浏览器/GPU，明确标注）。

---

## 3. 实测结果表

### 3.1 初次几何构建与峰值内存

| N | 初次构建 合计 ms（几何 + 关节） | 复用构建 合计 ms | `tracemalloc` 峰值 MiB（Python 堆） | RSS 增量 MiB（构建前 → 构建后，= HWM 增量） | 全流程峰值 RSS MiB |
|---:|---:|---:|---:|---:|---:|
| 10 | **208.5**（199.6 + 8.9） | 25.0 | 0.18 | +11.1（302.7 → 313.9） | 334.0 |
| 30 | **406.8**（384.1 + 22.8） | 28.2 | 0.25 | +15.2（303.5 → 318.6） | 345.2 |
| 50 | **475.1**（439.2 + 35.9） | 27.3 | 0.31 | +19.9（302.5 → 322.3） | 357.4 |

> 说明：`tracemalloc` 只统计 Python 堆分配（因此只有 0.18～0.31 MiB）；OCCT C++ 侧几何内存体现在 RSS 增量（+11.1 / +15.2 / +19.9 MiB，30→50 件边际约 0.24 MiB/件）；进程常驻基线 ≈ 300 MiB 是 Python + build123d/OCCT 导入本身。复用构建耗时基本不随件数增长（25～28 ms，全是基板 + 两个模板 + `copy.copy` 与挂关节的开销）。

### 3.2 单帧「姿态更新 + 父 `Compound` 重建」（12 帧，不复用几何为主）

| N | 姿态更新 ms（中位 / p95） | `Compound` 重建 ms（中位 / p95） | **单帧合计 ms（中位 / p95）** | 复用变体 单帧 ms（中位） | 相邻帧 md5 全不同 | 相邻帧组装 bbox 全不同 | 组装 bbox Zmax 首帧→末帧 |
|---:|---:|---:|---:|---:|---|---|---:|
| 10 | 0.382 / 0.804 | 0.065 / 0.121 | **0.445 / 0.920** | 0.451 | ✅（12 个） | ✅ | 20 → 70 mm |
| 30 | 1.218 / 1.338 | 0.293 / 0.302 | **1.511 / 1.638** | 1.451 | ✅（12 个） | ✅ | 20 → 70 mm |
| 50 | 1.992 / 2.192 | 0.631 / 0.754 | **2.619 / 2.932** | 2.577 | ✅（12 个） | ✅ | 20 → 70 mm |

姿态签名 md5（每件 bbox+质心）计算本身不计入帧耗时（10/30/50 件分别 4.3 / 12.9 / 22.0 ms，仅用于校验动作真实发生）。

- **md5 实测（每档 12 帧全不同）**：10 件首帧 `2b739a5e68a3cbfdb3bbc4d43a1af851` → 末帧 `e8389900fd6e65b5b404e593d372c24b`；30 件 `7bdbb540b17b3268f66905850b18d199` → `cb019766b616caaec070e77541287cc6`；50 件 `557fb21f8152d3e0d832fe4afe4af512` → `781ae5c2533d20b8393989bf0aeb507b`（全部 12 帧值见 `results.json` 的 `frames_unique.per_frame[*].pose_md5`）。
- **陈旧 `Compound` 对照（三种件数全部通过）**：第 1 帧改姿态后、重建前，第 0 帧 `Compound` 的包围盒仍为 `[−232,−177,−4,232,177,20]`（10 件）/ `[−342,−287,−4,342,287,20]`（30 件）/ `[−452,−397,−4,452,397,20]`（50 件），与重建后的第 1 帧（Zmax 25.56）不同；而一旦构建新 `Compound`，旧对象的 `children` 变 0，内核形状退化成残片（例：10 件时包围盒塌缩为 `[101,46,9.56,119,64,25.56]`）。→ **每帧必须重建 `Compound`，且旧 `Compound` 不能再用。**
- 关节 `attach` 的耗时随运动件数线性（≈ 0.04 ms/件）；`Compound(children)` 重建更便宜（≈ 0.012 ms/件）。

### 3.3 `export_gltf`（GLB）单次导出耗时与文件大小：不复用 vs 复用

| N | 不复用：中位 / p95 ms（min～max） | 不复用 GLB | 复用：中位 / p95 ms（min～max） | 复用 GLB | 大小比（不复用/复用） | 耗时比（不复用/复用） | 节点 / 网格 / primitives | animations |
|---:|---|---:|---|---:|---:|---:|---|---:|
| 10 | **71.2** / 75.5（69.3～76.8） | **0.506 MiB**（530,232 B） | **30.4** / 32.0（29.1～32.3） | **0.176 MiB**（184,008 B） | 2.88× | 2.34× | 11 / 10 / 91 | 0 |
| 30 | **199.9** / 204.3（190.6～205.7） | **1.443 MiB**（1,513,144 B） | **44.4** / 45.7（43.3～46.1） | **0.193 MiB**（202,384 B） | 7.48× | 4.51× | 31 / 30 / 271 | 0 |
| 50 | **310.4** / 327.8（294.0～330.0） | **2.380 MiB**（2,496,040 B） | **54.8** / 57.1（54.3～57.8） | **0.210 MiB**（220,392 B） | 11.33× | 5.66× | 51 / 50 / 451 | 0 |

GLB 结构（`pygltflib` 解析，全部为实测）：

| N | 变体 | 逻辑三角形 | 缓冲内实际存储三角形 | 唯一 POSITION accessor / 引用数 | 网格去重倍数 | `nodes_with_transform` | 节点名 == label | 节点 transform 与另一变体一致 |
|---:|---|---:|---:|---:|---:|---:|---|---|
| 10 | 不复用 | 12,572 | 12,572 | 91 / 91 | 1.00× | 10 | ✅ | ✅ |
| 10 | 复用 | 12,572 | **4,256** | 28 / 91 | **3.25×** | 10 | ✅ | ✅ |
| 30 | 不复用 | 35,676 | 35,676 | 271 / 271 | 1.00× | 30 | ✅ | ✅ |
| 30 | 复用 | 35,676 | **4,256** | 28 / 271 | **9.68×** | 30 | ✅ | ✅ |
| 50 | 不复用 | 58,780 | 58,780 | 451 / 451 | 1.00× | 50 | ✅ | ✅ |
| 50 | 复用 | 58,780 | **4,256** | 28 / 451 | **16.11×** | 50 | ✅ | ✅ |

要点：

- 节点数 = N + 1（根节点 `assembly` + N 个零件节点，节点名 = 零件 `label`，逐项核对一致）；`animations = 0`、`skins = 0`（与 §4.1 调研一致：**导出器不写动画轨道**）。
- 复用变体的缓冲里只存了 3 份几何（基板 + 1 份臂模板 + 1 份滑台模板，合计 4,256 个三角形）；其余 47 个节点只是带自己 `translation + rotation` 的节点，引用同一批 accessor。因此**复用 GLB 大小几乎与件数无关**（0.18 → 0.19 → 0.21 MiB，只是 JSON 节点表在长）。
- 复用变体的 `mesh.name` 全部被写成最后一个实例的名字（如 50 件时全是 `arm_49`，`mesh_names_all_distinct=false`），但 `node.name` 正确（`arm_01…arm_49`、`slider_05…`），且每节点 `translation/rotation` 与不复用导出逐项一致。**这是 `build123d 0.15.0` 导出器的缓存命名怪癖；前端按 `node.name` 索引即可，勿用 `mesh.name`。**
- 逻辑三角形数与件数成正比（约 1,180～1,260 三角形/件：50 件 58,780、30 件 35,676、10 件 12,572 —— 基板三角形固定，所以小件数摊得多；面 primitive：基板 10 个，臂/滑台各 9 个；10 件 91 = 10+8×9+1×9、30 件 271 = 10+24×9+5×9、50 件 451 = 10+40×9+9×9）；不复用时这些三角形会重复存储 N 份。
- 同一形态 7 次导出的文件字节完全一致（`sizes_identical_across_repeats=true`），导出返回均为 `True`。

### 3.4 对比方案：离线每帧重建导出 vs 静态 GLB 一次 + Three.js 驱动节点矩阵/关键帧

| 指标 | 离线每帧重建+导出（不复用几何） | 离线每帧重建+导出（复用实体 GLB） | **静态 GLB 一次 + Three.js 驱动** |
|---|---|---|---|
| 每帧服务器 CPU（中位 ms，10 / 30 / 50 件） | 71.7 / 201.4 / **313.0** | 30.9 / 45.9 / **57.5** | **≈ 0**（仅装配/改参时导出 1 次） |
| 理论 FPS 上限（本机 4 vCPU，中位） | **13.9 / 5.0 / 3.2** | **32.4 / 21.8 / 17.4** | **60**（vsync 封顶；客户端 JS/GPU 为估算，见下） |
| 理论 FPS 上限（p95） | 13.1 / 4.9 / 3.0 | — | 60 |
| 每帧载荷（10 / 30 / 50 件） | 0.51 / 1.44 / 2.38 MiB | 0.18 / 0.19 / 0.21 MiB | **0 B** |
| 30 fps 所需带宽 | 127 / 363 / 599 Mbps | 44 / 49 / 53 Mbps | ≈ 0 |
| 60 fps 所需带宽 | 255 / 726 / 1198 Mbps | 88 / 97 / 106 Mbps | ≈ 0 |
| 100 Mbps 链路理论 FPS 上限 | 23.6 / 8.3 / 5.0 | 67.9 / 61.8 / 56.7 | 60 |
| 10 Mbps 链路理论 FPS 上限 | 2.4 / 0.8 / 0.5 | 6.8 / 6.2 / 5.7 | 60（一次性下载） |
| 首次下载时间 | — | — | 10 Mbps：0.15 / 0.16 / 0.18 s（复用 GLB）；0.42 / 1.21 / 2.00 s（不复用 GLB）；100 Mbps：0.015～0.20 s |
| 交互延迟 | 每帧 RTT + 71～310 ms 服务器耗时 | 每帧 RTT + 30～55 ms | 本地即时（滑杆/关键帧零网络往返） |
| 只做姿态更新+重建、不导出（参考） | 2247 / 662 / 382 FPS（0.45 / 1.51 / 2.62 ms/帧） | 同左 | — |

**Three.js 静态 GLB 方案的可行性依据（GLB 实测 + 客户端估算）**：

- 静态 GLB 里每个零件节点的 `translation`/`rotation` 就是该件的位置与姿态（实测 10/50 件末帧：所有臂节点四元数 `[0,0,0.3827,0.9239]` = +45.000°，与 `attach(angle=45)` 一致；滑台 `translation.z` 随爆炸位移抬升，50 件末帧 `slider_05` = `[0.165, −0.330, 0.059]` m → 底面在 54 mm = 基板上表面 4 + 爆炸 50；根节点 `assembly` 带 Z-up→Y-up 旋转 `[-0.7071, 0.0, 0.0, 0.7071]`）。→ **前端只需对 N−1 个节点改 `quaternion` / `position`**（关节角→`Quaternion.setFromAxisAngle(axis, angle)`；爆炸→沿 `explode` 向量平移），不需要回服务端重新导出。
- 节点 pivot：**默认几何中心为局部原点时**，`node.translation` 是部件中心而非铰链点（probe 实测：`[48.0, 40.785, 4.0]` vs 铰链 `[60, 20, 4]`），直接转 `node.quaternion` 会绕部件中心转。**把运动件几何重新以关节 pivot 为局部原点后**（probe `arm_pivoted`），`node.translation == [60.0, 20.0, 4.0]`（= 铰链点）且 `node.rotation` 恰为关节角 30.000° → Three.js 可直接把 `node.quaternion` 作为关键帧轨道目标（`AnimationMixer` + `QuaternionKeyframeTrack`）或滑杆直接赋值，无需 pivot Group。若沿用默认原点，则前端需用 `assembly.json` 的 pivot/axis 建 pivot Group（`pivot.position=p；node.position.sub(p)`）——两种做法都可，前者更干净，建议 **2c 导出器把 pivot 设为运动件局部原点**。
- 客户端帧成本（**估算，未实测**）：每帧只做 O(N) 次四元数/位置赋值（N≤50 → 远小于 1 ms）与一次 3D 绘制（50 件、58,780 三角形，对任何现代 GPU 都是小场景），因此帧率受显示器 vsync 封顶 60 FPS。本沙盒无浏览器/GPU/Three.js vendored，真实像素与帧率**待用户本机 `ais serve` 目视验收**。

---

## 4. 对 2c 实现的具体建议

1. **2c-1（装配 + GLB，只读展示 + 爆炸滑杆）**：服务端只在装配建立/改参时导出**一次** GLB（50 件不复用 310 ms / 复用 55 ms，一次性可接受），并提供 `assembly.json`（`parts[{label,...}]`、`joints[{type,label,axis,pivot,range}]`、`explode[{part, vector}]`）。前端 Three.js 按 `assembly.json` 改节点位置做爆炸滑杆——**不要**为每一帧爆炸姿态回服务端重导出。
2. **2c-2（关节动画 / 关键帧）**：关键帧 `[{t, joint, value}]` 由服务端算好写进 JSON；前端 `AnimationMixer` + `QuaternionKeyframeTrack`（旋转）或滑杆直接改 `node.quaternion`。GLB 本身 `animations=0`，若要把动画“烘进”GLB，需 `pygltflib` 后处理（MIT，本沙盒已装，未在本次范围实测）。
3. **2c 导出复用**：对同规格重复件（紧固件、阵列件、同型号模块）优先用 `copy.copy(template)` 实例（共享 `TShape`）再挂各自 `RigidJoint`/地位置——GLB 与导出耗时降一个数量级（§3.3）。注意 `mesh.name` 覆盖怪癖，以及**同一批子件只保留一个当前 `Compound`**（构建新 `Compound` 会使旧对象失效）；`RigidJoint` 要在部件处于局部原点时绑定，再由 `attach` 摆位。
4. **离线逐帧导出只用于预烘焙**：若将来要离线生成 3D 动画帧（每帧一个 GLB），用复用实体导出仍需 30～55 ms/帧（10/30/50 件）；对比 2D 演示片路线（`drawing_view` SVG + ffmpeg，调研 §4.2 已实测）不在本瓶颈内。交互式 3D 一律走静态 GLB + 前端驱动。
5. **服务端实时姿态（不发 GLB）**：如果以后要在服务端做碰撞检查/同步，`attach + Compound 重建` 只要 0.45 / 1.51 / 2.62 ms/帧（10/30/50 件），完全实时的；慢的只是 `export_gltf` 的网格化/写出。

---

## 5. 诚实标注：未核实 / 局限

- **客户端 Three.js 帧率、每帧 JS 开销、真实浏览器像素**：**估算 / 未实测**——本沙盒无浏览器、无 GPU、three.js 未 vendored；所有“60 FPS”“<1 ms”均为基于节点数/三角形数的估算，不是测量值。
- **计时噪声**：沙盒为 96 核 EPYC 上的 4 vCPU 共享配额，跑测时另有并行后台任务。本文件数字取自最终一次完整运行（`results.json`，18:35:51Z）；此前几次完整运行的同类中位数波动范围：50 件不复用导出 310～367 ms、复用导出 55～74 ms；10 件不复用 68～76 ms；30 件不复用 190～221 ms；50 件单帧合计 2.55～2.63 ms；50 件构建 475～520 ms。（早期草稿运行中复用变体曾有一处摆位 bug——在设置 `Location` 之后才绑定 `RigidJoint` 导致实例偏移 4 mm；已修复并加入「两种导出的节点 transform 逐项一致」校验，上列复用数据均来自修复后的运行。）量级结论（导出占 99%+、复用快 2.3～5.7×、大小差 2.9～11.3×、离线不复用 ≤13.9 FPS / 复用 ≤32.4 FPS）在各次运行间一致。
- **部件复杂度**：本压测零件只含 Box + 圆柱凸台/通孔（平面 + 圆柱面，无倒角/样条/NURBS 曲面）。若真实零件曲面更多、网格更密，`export_gltf` 耗时与 GLB 大小会更大（**方向性推断，未针对曲面件实测**）；但“复用 TShape 复用网格、静态 GLB + 前端驱动”的结论与件数无关，仍成立。
- **姿态 md5 的定义**：`pose_signature` 是各件包围盒 + 质心的 md5（用于证明相邻帧几何确实变化），不是 BREP 字节级哈希；GLB 导出字节在 7 次同姿态重复中完全一致。
- **`tracemalloc` 不含 OCCT C++ 内存**；OCCT 侧内存看 RSS（增量 +11.1 / +15.2 / +19.9 MiB，30→50 件边际 ≈ 0.24 MiB/件）；RSS 采样受共享主机与页回收影响，故以 `VmHWM` 增量 + 全流程峰值两列对照报告。
- **内存与耗时未在 Windows / 用户本机实测**；CI 也未跑本脚本（本脚本不进 pytest 门禁，为按需压测工具）。
- 早前调研（`docs/PHASE2_RESEARCH.md` §4.1）的描述若理解为“`export_gltf` 写出节点无 transform”，本次 10/30/50 件实测的更正是：**节点带 `translation + rotation`（`nodes_with_transform = N`），且 `rotation` 直接等于关节角**（更利于前端驱动）；仍与调研一致的是 **`animations=0`** 与 **每帧必须重建 `Compound`**。

---

## 6. 相关文件与原始数据索引

| 文件 | 说明 |
|---|---|
| `scripts/bench_assembly_rebuild.py` | 压测脚本（CLI：`--parts/--frames/--export-repeats/--workdir/--out`；`--single N` 为内部子进程模式） |
| `/workspace/.scratch/phase2c-bench/results.json` | 原始结果：`meta`（环境）、`pivot_origin_probe`、`cases.{10,30,50}`（`build_unique`、`build_reuse`、`frames_unique`、`frames_reuse`、`export_unique`、`export_reuse`、`glb_unique`、`glb_reuse`、`derived`） |
| `/workspace/.scratch/phase2c-bench/single_{10,30,50}.json` | 每个件数子进程的原始输出 |
| `/workspace/.scratch/phase2c-bench/assembly_{10,30,50}_{unique,reuse}.glb` | 实测导出的 6 个 GLB（不复用 / 复用） |
| `/workspace/.scratch/phase2c-bench/probe_pivot_{centered,reorigined}.glb` | 局部原点 probe（默认中心 vs pivot 重定原点） |
| `docs/PHASE2_RESEARCH.md` §4.1 | 依据：`Compound(children)` 装配、`build123d.joints`、`export_gltf` 无动画、`Compound` 不自动重建 |
