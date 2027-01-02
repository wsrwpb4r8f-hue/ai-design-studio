# C4 调研报告：图片 → 3D 网格（Image-to-3D Mesh）与 网格 → CAD / B-rep（Mesh-to-CAD）

> 日期：2027-01-02 · 分支 `feat/c4-img2mesh-feasibility` · 基线 `c768c66`（仅本地提交，未 push、未合 `main`）
> 范围：**只调研 + 零新依赖实测原型 + 诚实精度结论**；不安装任何重依赖（PyTorch / TripoSR / TRELLIS / Hunyuan3D 等），**未调用付费 API**，不花钱，不外呼网络。
> 证据等级标注：**【已联网核实】**＝ 2027-01-02 通过公开 GitHub LICENSE / README / 模型卡页面读到；**【经验估算/待联网复核】**＝ 未在官方文档找到明确数字或来源互相冲突，只作量级判断。

---

## 0. 结论摘要（先看这一段）

1. **图片 → 3D 网格目前只能得到「外观概念网格」，不是「精密机械 CAD」。**
   单张图片存在尺度/深度/内参歧义，开源图生 3D 模型输出的是带纹理或顶点色的**三角网格**（视觉外观先验），
   没有尺寸标注、没有公差、没有参数化特征树、没有解析圆柱/平面。它可以用于**可视化、渲染、游戏资产、3D 打印摆件/手办**，
   但**绝不能**当作 ±0.01 mm 级的机械 CAD 零件交付。若需要真实尺寸，必须附加参照物标定 + 人工/半自动重建，
   或回到「图纸/参数 → 参数化建模（build123d / PartSpec）」的主线。
2. **RTX 5070 12 GB 显存（用户真机）的候选排序（基于公开资料，待 C5 真机实测）：**
   - **TripoSR**：许可证 MIT（代码、权重、在线 demo 均 MIT，商用友好）【已联网核实】；官方 README 写明默认推理约 **6 GB VRAM**【已联网核实】→ 12 GB 可行（经验估算其实际显存余量充足，但 Windows 原生/ WSL 的 PyTorch CUDA 环境未在本机实测，**待 C5 真机验证**）。
   - **Hunyuan3D-2**：官方 README 写明**形状生成 6 GB、形状+纹理 16 GB**【已联网核实】；但许可证是 **Tencent Hunyuan 3D 2.0 Community License**（有地域排除、可接受使用政策、月活阈值、署名等条款，**不是 OSI 开源许可证**，进仓/再分发需法务复核）【已联网核实】→ 12 GB 只能跑**仅形状（无纹理）**，且许可证风险高，**不作为首选**。
   - **TRELLIS**：主仓 LICENSE 为 MIT，但维护者在 issue 中明确「高斯渲染 / 辐射场 / 网格提取（Modified Flexicubes）等组件不是商用许可，导出 GLB 还涉及 GPL-3.0 的 pymeshfix」，且官方要求 **至少 16 GB VRAM**【已联网核实】→ 12 GB 显存不足 + 子模块许可不干净，**C5 不引入**。
   - **InstantMesh**：仓库与模型卡为 Apache-2.0【已联网核实】；README **没有官方显存数字**，社区讨论中 `instant-mesh-base` 在 16 GB T4 可跑、`instant-mesh-large` 至少约 24 GB，第三方站点给出互相冲突的「8 GB 下限」【来源冲突/待联网复核】→ 12 GB 风险高，**不作首选**。
   - **SF3D（Stable Fast 3D）**：许可证为 **Stability AI Community License**（年营收 < 100 万美元可免费商用但需注册、须标注 "Powered by Stability AI"，超过阈值需企业许可）【已联网核实】；官方未在已读页面给出显存数字 → **待 C5 实测**，许可条款比 MIT 重。
   - **C5 建议**：先只装 **TripoSR（MIT，~6 GB）** 做真机图生网格实测；如确需更高质量再看 Hunyuan3D-2 mini（仅形状）并先过法务；TRELLIS / InstantMesh-large 不适合 12 GB 卡。
3. **网格 → CAD：现实可行的纯开源路径只有「基本体识别/拟合」，而不是「一键网格变 B-rep」。**
   - OCCT 的 `BRepBuilderAPI_Sewing` 只做**拓扑缝合**（把几何重合的面按边拼成壳/复合体），**不改变面数、不把你的三角面拟合成真圆柱/平面**——结果是几十万面的多面壳，STEP 体积巨大、没有参数化设计意图。【已联网核实：OCCT 参考手册 + 官方论坛】
   - 可行路线是**法向聚类 / 平面聚类 / RANSAC / 最小二乘圆拟合**（本项目原型用纯 `numpy` 实现，`trimesh` 只负责读网格；`scikit-learn` 是 BSD-3 但**不需要装**）→ 识别出纯长方体或纯圆柱 → 用 `build123d` 参数化重建 B-rep → 导出 STEP 并回读校验。
   - **授权红线**：FreeCAD 为 LGPL-2.1（弱 copyleft，本项目不链接、只可作外部进程参考）；OpenSCAD 为 GPL-2.0（强 copyleft，**一律不进仓、不链接**）；TRELLIS 导出链里的 pymeshfix 为 GPL-3.0（同样不进入）。【已联网核实】
4. **本次实测原型（`ais/reverse/mesh_to_cad.py`，零新依赖）结论：**
   - **纯长方体 STL**（含旋转 + 平移）：拟合 `box`，置信度 1.0，最大残差 ~1e-7 mm 量级，体积误差 ~1e-7，STEP 回读为 6 个 PLANE 面、体积误差 0.0、包围盒误差 0.0 mm。
   - **纯圆柱 STL（Ø40×20，500 三角面）**：拟合 `cylinder`，置信度 0.9834，最大径向残差 8.54e-7 mm；但 STL 内接多边形导致**真实、不可消除的离散化误差**：体积相对误差 0.0415%（网格小于解析圆柱）、包围盒最大误差 0.0062 mm（旋转后 0.010 mm）；STEP 回读是解析 `CYLINDER + PLANE` 三面体，对解析体积误差 3e-9，对网格体积误差 0.0415%。
   - **P01 带孔安装板 / P02 L 形支架 / P03 多孔法兰真实 STL**：全部诚实返回 `status="unsupported"`、`fit_type="unsupported"`、`reason="freeform_or_insufficient_confidence"`，绝不出 STEP；每个候选基本体都留下可审计的失败原因与实测指标（见 §4.3 实测表）。
   - **球面自由曲面 / 加噪扭曲圆柱 / 开放破损网格 / 非流形网格 / 反向绕序 / 多连通分量**：全部按对应原因拒收，绝不“捏”结果。

---

## 1. 调研方法与证据等级

- **联网核实（2027-01-02）**：读取了各模型公开 GitHub 仓库的 LICENSE / README、Hugging Face 模型卡、维护者 issue 回复、OCCT 参考手册与官方论坛帖，以及 FreeCAD / OpenSCAD / trimesh / scikit-learn / build123d(NOTICE) 的许可证文件。链接见 §7。
- **未做的事（如实声明）**：本任务**没有联网下载权重、没有 `pip install` 任何包、没有 GPU 推理、没有调用任何付费 3D API**；所有显存/速度数字都来自公开文档，**不是本机实测**。任何未能从官方页面直接确认的数字都标为【经验估算/待联网复核】。
- **本机实测的范围**：纯 CPU 的网格读入（`trimesh`）、数学拟合（`numpy`）、B-rep 重建与 STEP 回读（`build123d 0.15.0` / `nanocct 8.0`），夹具为仓内 `tests/parts/P01..P03` 手写参考脚本经沙箱真实建模产出的 STL，以及合成规则件/破损件。

---

## 2. 路线 A：图片 → 3D 网格（Image-to-3D Mesh）

### 2.1 开源可本地部署候选对比

| 模型 | 仓库 / 代表权重 | 许可证（联网核实） | 商用友好度 | 官方/公开显存要求 | RTX 5070 12 GB 可行性判断 | 典型输出特点 |
|---|---|---|---|---|---|---|
| **TripoSR** | `VAST-AI-Research/TripoSR` / `stabilityai/TripoSR` | **MIT**（代码、预训练模型、在线 demo 均 MIT，LICENSE 版权方 Tripo AI & Stability AI）【已联网核实】 | **高**（MIT 可商用、可再分发，保留版权与许可声明） | README：默认单图约 **6 GB VRAM**【已联网核实】 | **可行（首选）**：显存余量充足；Windows/WSL 的 PyTorch/CUDA 环境与首次下载权重耗时待 C5 真机实测 | 前馈 LRM，秒级单图重建；带顶点色或可选烘焙纹理的三角网格；质量偏“块面/外观概念”，非精确尺寸 |
| **InstantMesh** | `TencentARC/InstantMesh` | **Apache-2.0**（仓库 LICENSE 与 HF 模型卡）【已联网核实】；内部使用 Zero123++ 多视图扩散 | 中高（Apache-2.0），但需核对子权重/依赖的实际许可 | README **未给显存数字**；社区 issue：`instant-mesh-base` 在 16 GB T4 可跑、`instant-mesh-large` 至少约 24 GB；第三方站点称 8 GB 下限，来源互相冲突【待联网复核】 | **风险高（不推荐在 12 GB 上作首选）**：默认 large 分支按社区报告需 24 GB；base 分支 16 GB 能跑、12 GB 是否稳需要减 chunk/降分辨率实测 | 两阶段：Zero123++ 生成多视图 → 稀疏视图大重建模型（LRM），输出带纹理网格，比 TripoSR 细节好但显存/耗时高 |
| **TRELLIS** | `microsoft/TRELLIS` / `microsoft/TRELLIS-image-large` | 主仓与权重 **MIT**，但**子模块例外**：`diffoctreerast`、`Modified Flexicubes` 等不同许可；维护者在 issue #41 明确「渲染高斯/辐射场/网格提取等组件不可商用，导出 GLB 还涉及 GPL-3.0 的 pymeshfix」【已联网核实】 | **低（不干净）**：主模型 MIT，但端到端导出链含非商用组件与 GPL-3.0 依赖 | 维护者 issue #5：**至少 16 GB VRAM**【已联网核实】；TRELLIS.2 更高（24 GB 级，来源见第三方汇总【待联网复核】） | **不可行（12 GB 不足）** + 许可红线 | 结构化 3D 隐变量（SLAT），支持辐射场/3D 高斯/网格多种输出，质量高、细节丰富，但依赖重（CUDA 扩展编译）、许可复杂 |
| **Hunyuan3D-2** | `Tencent-Hunyuan/Hunyuan3D-2` / `tencent/Hunyuan3D-2(mini)` | **Tencent Hunyuan 3D 2.0 Community License**（非 OSI 开源）：明确排除欧盟/英国/韩国地域；含可接受使用政策、署名 “Powered by Tencent Hunyuan”、MAU 超过 100 万需另行申请许可（LICENSE 正文与 NOTICE 的阈值表述存在差异，需法务核对原文）【已联网核实】 | **低（非商用友好开源证）**：地域/MAU/使用限制 + 第三方组件 NOTICE 需逐项核对 | 官方 README：**形状生成 6 GB VRAM；形状 + 纹理合计 16 GB**【已联网核实】；社区封装版有 6 GB 仅形状、10 GB 含纹理的说法【待联网复核】 | **仅形状勉强可行（6 GB）**，12 GB 跑「形状+纹理」按官方数字不够；且许可风险高 | 两阶段：Hunyuan3D-DiT 形状扩散 + Hunyuan3D-Paint 纹理合成；提供 mini(0.6B)/Turbo 等变体；质量高、纹理好，但许可与依赖重 |
| **SF3D（Stable Fast 3D）** | `Stability-AI/stable-fast-3d` / `stabilityai/stable-fast-3d` | **Stability AI Community License**：研发/非商用/年营收 < 100 万美元商用免费，但商用需在 Stability 注册，须标注 “Powered by Stability AI”；≥ 100 万美元需企业许可【已联网核实】 | **中低**：可商用但有注册、署名与营收阈值；不得用于训练其他基础生成模型 | 已读官方页面**未给出显存数字**【待联网复核】 | **待 C5 实测**（经验估算：单图前馈重建，权重规模与 TripoSR 同量级，12 GB 大概率可跑，但未经核实） | 单图 → UV 展开 + 光照解耦的带纹理网格，适合游戏/渲染资产；同样是外观网格，不是 CAD |

> 说明：表中「12 GB 可行性」是对照官方/公开显存数字与卡容量做的**工程判断**，不是本机实测；Windows 原生 vs WSL、PyTorch CUDA 版本、`xformers/flash-attn` 等编译依赖都会影响实际峰值显存。所有第三方汇总网站的显存数字（如 InstantMesh 8 GB 说法）仅作参考并已标「待联网复核」。

### 2.2 各模型共通的典型输出特点

- **输出是三角网格**（STL/OBJ/PLY/GLB，常带纹理或顶点色），不是 B-rep / STEP / 参数化特征树。
- **尺度不可知**：单张 RGB 图没有绝对尺寸；多数前馈模型在归一化坐标空间中输出（典型做法是归一化到单位包围盒/包围球），**真实毫米尺寸完全丢失**，必须借助参照物（尺子、已知直径的硬币/螺丝、标定板）或用户输入补齐。【经验估算/待联网复核：具体归一化范围因模型实现而异，未逐个核实源码】
- **几何质量偏视觉外观**：薄壁、深孔、内腔、锐边、圆角、螺纹、齿轮齿等工程特征容易被抹平、粘连或出现非流形/自交；背面与遮挡区域靠先验“猜”。
- **拓扑不保证**：网格常需要修复（补洞、重网格、去孤岛）才能 3D 打印；即使闭合，也只是多面体壳，没有解析圆柱/平面。
- **耗时与显存**：TripoSR 级别前馈模型秒级；InstantMesh/TRELLIS/Hunyuan3D 等多阶段扩散模型通常数十秒到分钟级（具体数字未实测，**待 C5 真机计时**）。

### 2.3 缺失尺寸校准的风险

| 风险 | 说明 | 后果 |
|---|---|---|
| 尺度歧义 | 单图无深度/相机内参；模型输出尺度由训练归一化决定 | 生成件长度可能差任意倍率；无法直接用于装配 |
| 透视/畸变误差 | 拍摄角度、镜头畸变影响轮廓比例 | 圆可能变椭圆、垂直度/平面度失真 |
| 细节幻觉 | 遮挡面、背面、内部结构靠先验补全 | 孔位、壁厚、倒角与实际不符且无法从图判断 |
| 公差为零 | 网格没有尺寸公差、基准、几何公差（GD&T）概念 | 无法通过机械验收；不能生成工程图尺寸链 |
| 离散化误差 | 网格三角化本身有弦高误差（本报告 P03 STL 实测包围盒误差 0.0746 mm、圆柱体积误差 0.0415%） | 即使形状对，也达不到 ≤0.01 mm 验收门禁 |
| 许可与溯源 | 各模型权重/子模块许可不同（MIT / Apache-2.0 / 社区许可 / 非商用组件 / GPL） | 把模型或输出用于商用/再分发前必须逐项法务核对 |

### 2.4 诚实工程结论：外观概念网格 vs 精密机械 CAD

| 用途 | 图生 3D 网格是否合适 | 说明 |
|---|---|---|
| 外观概念设计 / 方案沟通 / 渲染图 | **合适** | 快速得到可看的 3D 资产；TripoSR/SF3D 类模型足够 |
| 游戏/展示资产（带纹理） | **合适** | 需人工修模、重拓扑、LOD |
| 3D 打印摆件/手办 | **较合适** | 需补洞/闭合检查；尺寸可任意缩放，精度看摆件要求 |
| 3D 打印功能件（配合、承力） | **不建议直接使用** | 需参照物标定 + 人工重建 + 公差校验；只能作草模参考 |
| **精密机械 CAD（尺寸、公差、装配、工程图）** | **不合适 / 不可替代** | 必须走参数化建模（图纸/PartSpec → build123d）或人工逆向建模；绝不能把图生网格吹成工业 CAD |

### 2.5 C5 装机阶段建议（待批准后执行）

1. **C5 真机实测对象（RTX 5070 12 GB）**：优先并只先装 **TripoSR**（MIT、~6 GB）到独立虚拟环境；记录：权重下载大小与耗时、单图峰值显存（`torch.cuda.max_memory_allocated`）、端到端耗时、输出网格是否闭合/面数、按参照物标定后的尺寸误差（预期只能到毫米级）。
2. **可选第二候选**：仅在法务确认 Hunyuan3D-2 Community License 可用后，测 `Hunyuan3D-2mini` **仅形状**（6 GB）；纹理（16 GB）在 12 GB 上不测或只记录失败。
3. **不测**：TRELLIS（16 GB + 非商用子模块 + GPL）、InstantMesh-large（约 24 GB）、任何付费云端 3D API（除非用户另行批准并给出预算）。
4. **验收口径**：图生网格的产物只允许标注为「概念网格（concept mesh）」，不得进入「精密 CAD」验收链路；若要让网格进入 CAD，必须先过本报告 §4 的逆向拟合门禁（目前仅纯 box/cylinder 能过，且需人工确认门禁）。

---

## 3. 路线 B：网格 → CAD / B-rep 逆向工程（Mesh-to-CAD）

### 3.1 可用纯开源路径对比

| 路径 | 做法 | 产出 | 优点 | 致命局限 | 许可/风险 |
|---|---|---|---|---|---|
| **OCCT `BRepBuilderAPI_Sewing`**（三角面缝合） | 把三角网格每个三角面转成 `TopoDS_Face`，用 `BRepBuilderAPI_Sewing` 按容差拓扑缝合 | 多面壳（shell）或复合体；可再 `BRepBuilderAPI_MakeSolid` 成实体 | 纯 OCCT（仓内已有 `nanocct`），能生成可打开的 STEP | **只做拓扑缝合，不改变面数与底层曲面**：每个三角面仍是一个平面 B-rep 面，**不会**变成真圆柱/规则平面；面数上万 → STEP 巨大、无参数化、无设计意图 | OCCT LGPL-2.1 + OCCT exception（仓内已接受，见 `THIRD_PARTY_NOTICES.md`） |
| **基本体识别 / 拟合（本原型）** | 网格体检 → 大平面法向聚类 → 正交方向构造长方体 / 端盖法向定轴 + 最小二乘圆拟合圆柱 → 门禁（法向面积、残差、体积、角间隙、置信度）→ `build123d` 参数化重建 → STEP → 回读校验 | 少量解析 B-rep 面（6 PLANE 或 CYLINDER+2 PLANE）的 STEP | 零新依赖（`numpy` + `trimesh` 读入 + `build123d` 导出）；结果可解释、可审计、误差可量化 | 只覆盖**纯长方体**与**纯圆柱**；带孔、圆角、L 形、多半径同轴、自由曲面一律诚实拒收 | `numpy` BSD-3 / `trimesh` MIT / `build123d` Apache-2.0【已联网核实】 |
| RANSAC / 平面聚类 + 圆柱拟合 + B-rep 布尔（后续扩展方向） | 分割平面/圆柱/球/锥等基本体 → 拟合参数 → 布尔加减恢复孔/槽/凸台 → 生成特征树 | 多特征参数化 STEP | 可覆盖棱柱类机械件 | 需要鲁棒分割、特征关系推断、孔/圆角/倒角语义识别；误分割会“看起来成功但尺寸错”，必须配严格门禁 | 纯 `numpy` 可实现；`scikit-learn` BSD-3 可选但本任务不装 |
| **FreeCAD** | 作为外部 GUI/CLI 工具做手工修补或网格转形状（`Part` 工作台） | 人工结果 | 成熟 | LGPL-2.1 弱 copyleft：**不链接进本项目**，仅可作为外部进程/人工参考（与 CI 里 FreeCAD 打开验收同一边界） | LGPL-2.1（弱 copyleft，需遵守通知/可替换库要求）【已联网核实】 |
| **OpenSCAD** | 脚本化实体建模 | 外部工具 | — | **GPL-2.0 强 copyleft**：本项目「GPL/AGPL 一律不进」红线 → 不链接、不嵌入、不作为依赖 | GPL-2.0（含 CGAL 链接例外）【已联网核实】 |
| 商用逆向软件（如专业网格逆向/修复工具） | 人工/半自动 | 参数化 CAD | 能力强 | 付费、闭源、本任务零费用红线；未评估、不推荐 | 付费；无版本/价格核实，不做结论 |

> 关于 `BRepBuilderAPI_Sewing` 的原文口径：OCCT 参考手册写「assemble contiguous shapes into one shape. Only manifold shapes will be found. Sewing will not be done in case of multiple edges.」；OCCT 官方论坛回复明确「Sewing performs topological sewing without changing number of faces and modification of underlying surfaces」。因此把三角网格喂给 Sewing **不会**得到解析曲面。

### 3.2 本次原型算法与门禁（`ais/reverse/mesh_to_cad.py`）

**流程**：

1. **读入**（`load_mesh_bytes` / `load_mesh_file`）：仅 `.stl` / `.obj` / `.3mf`，上限 32 MiB、500,000 三角面；`trimesh` 解析后按坐标焊合顶点（OBJ 的 v/vn 顶点副本会被合并）；丢弃零面积退化面并计数；任何错误结构化返回，消息只含文件名不回显目录。
2. **网格体检**（`inspect_mesh`）：顶点/面/边计数、boundary 边（重数=1）、非流形边（重数>2）、绕序不一致边（重数=2 但方向相同）、连通分量、欧拉示性数/亏格、表面积、带符号体积、体积质心、包围盒、**精确面积加权曲面二阶矩**的 PCA 主轴与主轴对齐（退化特征值如圆柱横向两轴相等时不做误判，改用世界系协方差非对角占比判据 `≤ sin(1°)`）。
3. **拓扑前置门禁**：非闭合 `mesh_not_watertight`（boundary 边或绕序不一致）、`mesh_non_manifold`、`mesh_invalid_volume`（带符号体积 ≤ 0）、`multiple_components`、`mesh_too_few_faces` → 直接 `unsupported`，不进入拟合。
4. **基本体候选**（对合格闭合网格）：
   - 先按 1° 容差、面积降序贪心聚类较大三角面的法向（只聚类面积 ≥ 0.2% 总面积的面；面积占比 < 0.5% 的簇不作候选轴）。
   - **box 候选**：从无向轴里找 3 个互相正交的方向（Gram-Schmidt 严格正交化，要求第三个方向有实际面簇支撑），构造定向包围盒。
   - **cylinder 候选**：取面积最大的至多 4 个法向聚类方向作为候选轴；每根轴做横向顶点 Kåsa 代数最小二乘圆拟合（`x²+y² = A·x + B·y + C`）。
5. **置信门禁**（全过才接受）：

| 门禁 | box | cylinder |
|---|---|---|
| 法向对齐面积占比 | ≥ **0.995** | ≥ **0.995**（面法向要么平行轴=端盖，要么垂直轴=侧壁） |
| 最大残差 | 顶点到盒面最大距离 ≤ max(0.05 mm, 1e-3 × 盒对角线) | 横向顶点径向残差 ≤ max(0.05 mm, 1e-3 × 直径)；所有顶点到有限圆柱表面距离 ≤ 同门限；端盖平面度 ≤ 同门限 |
| RMS 残差 | ≤ 0.5 × 最大残差门限 | ≤ 0.5 × 最大残差门限（径向） |
| 圆度覆盖 | — | 横向顶点绕拟合中心的最大角间隙 ≤ **30°** |
| 体积相对误差 | \|V_box − V_mesh\| / V_mesh ≤ **0.2%** | \|πR²H − V_mesh\| / V_mesh ≤ **0.5%**（允许 STL 内接多边形弦高误差） |
| 综合置信度 | `0.45·法向分 + 0.35·残差分 + 0.20·体积分` ≥ **0.90** | 同左 |

6. **结论**：任一候选及格 → `status="fitted"`、`fit_type="box"|"cylinder"`、`confidence`、参数、误差、`candidate_diagnostics`；
   全部不及格 → `status="unsupported"`、`fit_type="unsupported"`、`reason="freeform_or_insufficient_confidence"`、`parameters=null`、`errors=null`，但**保留所有候选的失败原因与指标**。
7. **STEP 导出与回读**（`export_fitted_step`）：只接受 `status="fitted"`；用 `build123d.Box / Cylinder` 参数化重建，`transform_shape(Matrix)` 刚体变换到拟合位姿，`export_step` 写出，再 `import_step` 独立回读，报告：STEP 字节数/SHA-256、是否 `ISO-10303-21` 头、`is_valid`、实体数、面数、面几何类型（`PLANE` / `CYLINDER`）、STEP vs 解析体积误差、STEP vs 网格体积误差、STEP vs 解析/网格包围盒误差。

**只读契约 API**（`ais/api_reverse.py`，**未挂载进 `ais/server.py`**，相对基线 0 字节改动）：
- `GET /api/v2/reverse/capabilities`：诚实能力清单（含 `image_to_mesh: unavailable / executed=false / no_local_image_to_3d_model_installed`、`freeform_mesh_to_brep: unsupported`、全部门禁阈值）。
- `POST /api/v2/reverse/analyze`：上传 base64 网格 + 文件名，返回体检 + 拟合；可选 `include_step`（仅拟合被接受时导出并回读 STEP，否则 422 `FIT_NOT_ACCEPTED`）。零本地路径读取、零外呼、零落盘、零付费。

### 3.3 真实夹具实测表（2027-01-02 本机实测）

所有数字为单测同款夹具的真实运行输出（`tests/unit/test_c4_mesh_to_cad.py`，`numpy 2.5.4` / `trimesh 5.2.6` / `build123d 0.15.0`）。合成件由 `build123d.export_stl` 默认公差生成；P01/P02/P03 为仓内沙箱真实建模的 STL。

| 夹具 | 水密 / 拓扑 | 网格体积 (mm³) | 网格包围盒 (mm) | 拟合结论 | 置信度 | 关键门禁实测（拒收原因） |
|---|---|---|---|---|---|---|
| 长方体 40×30×10（STL，12 面） | 水密，genus 0 | 12000.000 | 40×30×10 | **`fitted` / `box`** | **1.000000** | 法向对齐 1.000；最大残差 0.0 mm；体积误差 0.0；包围盒误差 0.0 |
| 长方体 40×30×10（旋转 25°/15°/40° + 平移 (100,−50,25)） | 水密，genus 0 | 11999.999 | 49.074×49.503×31.354（世界 AABB） | **`fitted` / `box`** | **0.999976** | 拟合尺寸 [10.000, 30.000, 40.000] mm；中心 (100.0,−50.0,25.0)；最大残差 4.4e-7 mm；体积误差 1.4e-7；主轴对齐 `False`（如实报告旋转） |
| 圆柱 Ø40×20（STL，500 三角面 / 252 顶点） | 水密，genus 0 | 25122.326 | 40×39.988×20（内接多边形，Y 向短 0.0124） | **`fitted` / `cylinder`** | **0.983411** | 法向对齐 1.000；最大径向残差 **8.54e-7 mm**；RMS 5.03e-7 mm；端盖平面度 0.0；角间隙 2.857°；体积相对误差 **0.04146%**；包围盒最大误差 **0.00622 mm** |
| 圆柱 Ø40×20（旋转 35°/20° + 平移 (−10,20,15)） | 水密，genus 0 | 25122.327 | 44.001×44.227×40.928 | **`fitted` / `cylinder`** | **0.983408** | 半径 20.000、高 20.000；最大径向残差 8.67e-7 mm；体积误差 0.04146%；包围盒误差 0.00509 mm |
| **P01 带孔安装板**（真实 STL，1292 面，genus 4） | 水密 | 46924.030（B-rep 46923.540） | 100×60×8 | **`unsupported`** `freeform_or_insufficient_confidence` | 0.774363（最高候选） | **box 候选**：法向对齐 **0.94303** < 0.995；体积误差 **2.293%** > 0.2%；顶点残差 0.0（孔/圆角顶点都在上下表面，单看残差会漏，必须靠法向面积+体积拦）；置信度 0.774 < 0.90 → 拒收。**cylinder 候选**（Z 轴）：径向残差 9.11 mm、体积误差 20.19% → 拒收 |
| **P02 L 形支架**（真实 STL，1044 面，genus 4） | 水密 | 64652.723（B-rep 64651.681） | 80×50×60 | **`unsupported`** `freeform_or_insufficient_confidence` | 0.444317 | **box 候选**：外盒体积 240000，体积误差 **271.2%**；最大顶点残差 **8.0 mm**（缺口内角距外盒面）；RMS 3.449 mm；法向对齐 0.97474 → 拒收。**cylinder 候选**：径向残差 30.3 mm、体积误差 68.1% → 拒收 |
| **P03 多孔法兰**（真实 STL，2040 面，genus 7） | 水密 | 114791.770（B-rep 114982.291） | 119.925×119.963×12 | **`unsupported`** `freeform_or_insufficient_confidence` | 0.450000 | **box 候选**：只有 1 个平面法向簇 → `no_three_orthogonal_plane_directions`。**cylinder 候选**（Z 轴）：法向对齐 **1.000** 通过（所有面都平行/垂直 Z），但最大径向残差 **25.14 mm**、RMS 14.01 mm、体积误差 **33.09%** → 拒收 |
| 球面自由曲面（icosphere 细分 2，半径 20，320 面） | 水密，genus 0 | 32376.357 | 40×40×40 | **`unsupported`** | 0.000000 | box：无法向候选轴（`no_three_orthogonal_plane_directions`）；cylinder：无候选轴（`no_planar_axis_candidate`） |
| **扭曲圆柱**（侧面加 0.8 mm 径向正弦噪声，256 面） | 水密，genus 0 | 25110.092 | 40.558×40.002×20 | **`unsupported`** | 0.594715 | **cylinder 候选**（Z 轴）：法向对齐 1.000、体积误差仅 0.170%（单看体积会漏），但最大径向残差 **0.808 mm** ≫ 门限 0.05 mm、RMS 0.565 mm → `max_radial_residual_above_gate` 等拒收 |
| **开放破损网格**（长方体删 2 个三角面，10 面） | **不水密**，boundary 边 4 | 10000.000（残缺） | 40×30×10 | **`unsupported`** | 0.0 | `reason="mesh_not_watertight"`；不进入拟合，无候选诊断，不导出 STEP |
| **非流形网格**（沿一条边加一片“鳍”，13 面） | 不水密，非流形边 1，boundary 边 2 | 9500.000 | 40×30×30 | **`unsupported`** | 0.0 | `reason="mesh_non_manifold"` |
| **反向绕序盒子**（所有面翻转） | 闭合但带符号体积为负 | signed < 0 | 40×30×10 | **`unsupported`** | 0.0 | `reason="mesh_invalid_volume"`；健康报告 `negative_signed_volume` |
| **两个不相连盒子** | 水密但 2 个连通分量 | — | — | **`unsupported`** | 0.0 | `reason="multiple_components"` |

**合格拟合的 B-rep STEP 回读实测**：

| 夹具 | STEP 大小 | 实体/面 | 面几何类型 | STEP 体积 (mm³) | STEP vs 解析体积误差 | STEP vs 网格体积误差 | STEP vs 解析包围盒误差 | STEP vs 网格包围盒误差 |
|---|---|---|---|---|---|---|---|---|
| 长方体 40×30×10 | 16,990 B | 1 实体 / 6 面 | `PLANE` | 12000.000 | 0.0 | 0.0 | 0.0 mm | 0.0 mm |
| 长方体（旋转+平移） | 17,631 B | 1 实体 / 6 面 | `PLANE` | 12000.002 | ≤1e-6 | ≤1e-5 | ≤1e-5 mm | **4.96e-6 mm** |
| 圆柱 Ø40×20 | 7,169 B | 1 实体 / 3 面 | `CYLINDER`, `PLANE` | 25132.741 | **3e-9** | **0.04146%** | 0.0 mm | **0.01243 mm** |
| 圆柱（旋转+平移） | 7,301 B | 1 实体 / 3 面 | `CYLINDER`, `PLANE` | 25132.746 | 1.3e-8 | 0.04147% | ≤1e-6 mm | **0.01019 mm** |

> 读法：STEP 的解析 B-rep 与「解析拟合值」几乎完全一致（1e-9 量级）；与「输入 STL 网格」之间的 0.04% 体积误差 / 0.01 mm 包围盒误差，来自 STL 用内接多边形逼近圆柱的**弦高误差**，是真实且不可消除的，已如实报告，不是拟合错误。同理，P03 的 STL 因为沙箱导出角容差较粗，包围盒实测 119.925×119.963×12（最大偏差 0.0746 mm），这也是网格离散化误差而非 B-rep 尺寸误差。

### 3.4 精度边界、适用零件类型与失败场景

**适用（可高置信拟合）**：
- 纯长方体 / 立方体（任意位姿，含旋转平移），要求外表面全部是平面、六个法向面完整；
- 纯圆柱（任意位姿），要求只有两个端面 + 一个半径的圆柱侧面（无凸台、无孔、无台阶、无倒角/圆角）。
- 精度上限：对无噪声 STL 的拟合残差在 1e-7 mm 量级（float32 STL 顶点存储精度限制）；误差主要来自 STL 离散化（弦高）而非算法；若输入来自 STEP 三角化（0.05 mm / 0.15 rad），圆柱弦高误差量级约 0.1%–0.2%。

**不适用（原型一律诚实拒收为 `unsupported`）**：
- 一切带孔零件（P01/P02/P03）、带圆角/倒角/筋/槽/台阶的零件、L 形/凹形等非凸棱柱、同轴多半径（法兰）、自由曲面（球/曲面外壳）、扫描噪声网格、薄壁件、非流形/开放/多体网格。
- 原因：原型只支持单一基本体的整体拟合；特征识别（平面分割 + 孔/凸台恢复 + 布尔重建）尚未实现，**不假装实现**。

**失败场景与诚实处理**：
| 场景 | 结果 |
|---|---|
| 低多边形棱柱（如六棱柱）当圆柱 | 角间隙 > 30° 且体积误差 > 0.5% → 拒收（不会把六棱柱说成圆柱） |
| 孔只在上下表面有顶点（P01） | 顶点到盒面残差可能为 0 → 靠**法向对齐面积** + **体积误差** 拦下 |
| 加噪网格体积碰巧接近基本体（扭曲圆柱体积误差 0.17%） | 靠**径向残差门禁**拦下 |
| 网格不闭合/非流形/反向/多体 | 拓扑前置门禁直接给出具体 `reason`，不进入拟合 |
| 拟合被拒却要求导出 STEP | `MeshReverseError("FIT_NOT_ACCEPTED", 422)` / HTTP 422，绝不写假 STEP |
| STEP 后端不可用 | `STEP_BACKEND_UNAVAILABLE`（503）诚实报错，绝不写假文件 |

### 3.5 推荐落地阶段

- **C4（本任务，已完成）**：调研报告 + 零新依赖网格体检/基本体拟合原型 + STEP 回读实测 + 只读契约 API（未挂 `server.py`），交神里绫华审阅。
- **C5（装机阶段，待用户批准）**：在 RTX 5070 真机装 TripoSR 做图生网格实测（显存/耗时/输出质量/是否需要标定）；结果同样只标注为「概念网格」，不进入精密 CAD 链路。是否把 `/api/v2/reverse/*` 挂进 `server.py`、是否扩展多特征逆向，由神里绫华审阅本报告后决定。
- **后续（未排期）**：若要提升网格→CAD 覆盖率，下一步是「平面/圆柱分割 + 孔/凸台布尔重建 + 特征树推断」，并配套更严格的假阳性门禁（体积、表面积、残差、特征数、拓扑一致性），而不是放宽现有门禁去迎合复杂件。

---

## 4. 零新依赖与许可合规说明

- **未改 `pyproject.toml`，未安装任何新包**；新增代码只使用：stdlib（`hashlib`/`math`/`tempfile`/`pathlib`/`base64`/`binascii`/`typing`/`dataclasses`）、仓内既有 `numpy`（BSD-3）、`trimesh`（MIT，仅读网格）、`build123d`（Apache-2.0，经 `nanocct` 使用 OCCT LGPL-2.1 + OCCT exception）、`fastapi`/`pydantic`（API 层）。【许可证均已联网核实】
- **零外呼网络、零密钥、零付费 API、零子进程**；单测中显式拦截 `socket.socket` 验证分析/导出全程无网络。
- **GPL/AGPL 红线**：本任务不引入 FreeCAD（LGPL-2.1）、OpenSCAD（GPL-2.0）、pymeshfix（GPL-3.0）或任何 TRELLIS 非商用子模块；它们只出现在调研对比中作为风险说明。
- **受保护文件**：11 个受保护文件 + `ais/server.py` 相对基线 `c768c66` 均 **0 字节改动**（新增单测 `test_protected_files_and_server_py_zero_byte_diff` 断言）。
- **`docs/PROGRESS.md`** 顶部新增 1 行 C4 记录（零本机绝对路径）。

---

## 5. 如何复现

```bash
# 新增单测（含 P01/P02/P03 真实沙箱 STL 与 STEP 回读）
python -m pytest tests/unit/test_c4_mesh_to_cad.py -q

# 仓库既有门禁
python docs/schema/validate.py
python scripts/license_scan.py --quiet
python scripts/audit_m3_v4_prompts.py --verify-lock
```

- 纯 Python 入口：`ais.api_reverse.reverse_analyze_bytes(raw_bytes, "part.stl", include_step=True)`
- 库入口：`ais.reverse.mesh_to_cad.analyze_mesh_bytes / analyze_mesh_file / fit_primitive / export_fitted_step`
- 只读 HTTP 路由（**未挂载**）：`ais.api_reverse.build_reverse_router()` → `GET /api/v2/reverse/capabilities`、`POST /api/v2/reverse/analyze`

---

## 6. 参考资料（2027-01-02 联网核实）

- TripoSR LICENSE (MIT)：https://github.com/VAST-AI-Research/TripoSR/blob/main/LICENSE
- TripoSR README（约 6GB VRAM for default options）：https://github.com/VAST-AI-Research/TripoSR/blob/main/README.md
- TripoSR 模型卡 (stabilityai/TripoSR, License: MIT)：https://huggingface.co/stabilityai/TripoSR
- InstantMesh LICENSE (Apache-2.0)：https://github.com/TencentARC/InstantMesh/blob/main/LICENSE
- InstantMesh README：https://github.com/TencentARC/InstantMesh/blob/main/README.md
- InstantMesh 显存社区讨论 issue #164：https://github.com/TencentARC/InstantMesh/issues/164
- TRELLIS LICENSE (MIT)：https://github.com/microsoft/TRELLIS/blob/main/LICENSE
- TRELLIS README（License 章节列出子模块例外）：https://github.com/microsoft/TRELLIS
- TRELLIS 商用许可维护者回复 issue #41：https://github.com/microsoft/TRELLIS/issues/41
- TRELLIS 显存维护者回复 issue #5：https://github.com/microsoft/TRELLIS/issues/5
- Hunyuan3D-2 LICENSE（Tencent Hunyuan 3D 2.0 Community License）：https://github.com/Tencent-Hunyuan/Hunyuan3D-2/blob/main/LICENSE
- Hunyuan3D-2 README（6GB shape / 16GB shape+texture）：https://github.com/Tencent-Hunyuan/Hunyuan3D-2/blob/main/README.md
- Hunyuan3D-2 NOTICE（第三方组件）：https://github.com/Tencent-Hunyuan/Hunyuan3D-2/blob/main/NOTICE
- SF3D LICENSE.md（Stability AI Community License）：https://github.com/Stability-AI/stable-fast-3d/blob/main/LICENSE.md
- SF3D 模型卡：https://huggingface.co/stabilityai/stable-fast-3d
- OCCT BRepBuilderAPI_Sewing 参考手册：https://occt3d.com/dev/doc/refman/html/class_b_rep_builder_a_p_i___sewing.html
- OCCT 论坛「Sewing of faces」（拓扑缝合不改变面数与底层曲面）：https://occt3d.com/dev/content/sewing-faces/
- FreeCAD LICENSE (LGPL-2.1)：https://github.com/FreeCAD/FreeCAD/blob/main/LICENSE
- OpenSCAD COPYING (GPL-2.0)：https://github.com/openscad/openscad/blob/HEAD/COPYING
- trimesh LICENSE (MIT)：https://github.com/mikedh/trimesh/blob/main/LICENSE.md
- scikit-learn COPYING (BSD-3-Clause)：https://github.com/scikit-learn/scikit-learn/blob/main/COPYING
- build123d NOTICE（Apache-2.0；OCCT 经 nanocct 以 LGPL-2.1 + exception 提供）：https://github.com/build123d/build123d/blob/main/NOTICE
- nanocct NOTICE（OCCT LGPL-2.1 + exception）：https://github.com/build123d/nanocct/blob/main/NOTICE

---

## 7. 未验证事项清单（诚实留痕）

1. 所有 image-to-3D 模型的**本机显存峰值、耗时、输出质量**均未在 RTX 5070 上实测（本任务不装重依赖）；表中数字来自公开文档，第三方站点数字已标「待联网复核」。
2. InstantMesh 官方 README 未给出 VRAM 要求，12 GB 能否稳定运行需 C5 实测（社区报告默认 large 需 ~24 GB）。
3. SF3D 的 VRAM 要求未在已读官方页面找到数字，12 GB 可行性为经验估算、待实测。
4. Hunyuan3D-2 LICENSE 正文与 NOTICE 的 MAU 阈值表述（100 万 vs 1 亿）存在差异，只有法务核对原文后才能做商用结论；本报告不提供法律意见。
5. 各模型训练数据/子依赖的许可证未逐一深挖（仅核对了主仓库 LICENSE、模型卡与维护者 issue 声明）；正式引入前须逐项过 `scripts/license_scan.py` 与人工法务复核。
6. 多特征网格→CAD（平面+圆柱分割、孔/槽/凸台布尔重建、特征树推断）未实现、未验证，只作为后续方向列出。
