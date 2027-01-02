# AI Design Studio（中文说明）

**开源、本地优先的 AI CAD 工作台：用文字或工程图描述零件 → 补齐关键尺寸 → 生成可编辑的参数化模型（build123d）→ 沙箱执行 → 几何自检 → 3D 预览 → 改参数 → 导出 STEP / STL / GLB / OBJ / 3MF / IGES / DXF。**

[English README](./README.md)

---

## 项目定位

- **代码即 CAD**：模型是可读、可版本化的 `build123d` Python 脚本 + 参数表；改参数是确定性重算，不重复调用 LLM。
- **真相来自几何测量**：尺寸从导出的 STEP（OCCT B-rep）回读测量，与声明值比对，硬门禁容差 **0.01 mm**。
- **AI 生成的代码只在沙箱里跑**：Linux 子进程 + rlimit + 审计钩子（禁 socket、禁越界写）；Windows Job Object + 审计钩子；可选 Docker 内核级隔离档位（`docker/Dockerfile.sandbox`）。
- **许可证边界干净**：主仓 Apache-2.0；不链接 GPL/AGPL 代码（OpenSCAD 仅作为外部 CLI 进程边界），不捆绑非商用模型权重，DWG 明确不支持（只做 DXF）。

---

## 当前已合入的能力

| 模块 | 能力 |
|---|---|
| **Phase 1 主线** | 单 Agent 闭环：文字 → 澄清问题（≤3）→ `PartSpec`（v1 正式 JSON Schema Draft 2020-12 + 语义校验；v2 图纸草案）→ 生成 build123d 脚本 → 沙箱执行 → C1–C5 硬编码自检 → 失败自动修复（≤3 轮）→ 3D 预览 → 0-LLM 改参 → 导出 STEP/STL |
| **图纸识图管线** | `replay`（默认，零外呼）/ `mock` / `live` 三种模式；`live` 需本地 VLM Key（`GEMINI_API_KEY` 或 `AIS_VLM_API_KEY`），否则 fail-closed 503；`AIS_ENABLE_LIVE_VLM=0` 一键关回 403 |
| **Phase 2 工程顾问** | 9 种材料参考库、几何/可制造性检查、多方案对比与透明打分；FEA/干涉/成本报价字段诚实标 `unavailable`（规则估算非仿真） |
| **Phase 3 装配与工程图** | 干涉检查（0.05 mm 容差）、OCCT 二维工程图 SVG（A3 标准比例排版）、BOM、公差链、ISO 配合 |
| **Phase 4 CAD 桥接** | SolidWorks / AutoCAD 桥接框架：诚实探测、计划与 dry-run 导出包；真实 COM 执行未接通（fail-closed） |
| **Phase 5 云端契约** | 多租户蓝图、RBAC、配额账本、队列/DLQ、审计与可观测的**纯契约 + 内存参考实现**；不部署、不接任何真实云服务 |
| **C1 多模态输入** | PDF 工程图 / 多视图 / 手绘草图 / 语音能力契约与上传解析；几何生成诚实 `not_executed` |
| **C2 导出格式** | OBJ / 3MF / IGES / DXF 真实导出与回读校验；DWG 恒不可用并返回 501 |
| **C3 专业工作台** | 四栏 Web UI、中/英文切换、浏览器原生语音按钮（带隐私提示） |
| **C4 网格体检** | 网格水密性/拓扑体检 + box/cylinder 基本体拟合并重建 B-rep STEP；图生 3D 模型未安装（`unavailable`） |
| **C5 多引擎** | OpenSCAD / CadQuery 能力探测与隔离执行契约（默认关闭，需显式开关且本机已安装）；Blender 渲染执行链路（默认关闭） |
| **C6 项目版本工作台** | 不可变快照、命名分支、结构化 diff、不销毁历史的回退、SHA-256 完整性校验、软删归档 |
| **C7 本地连接器** | HMAC-SHA256 签名的本地连接器 ↔ 云端任务回环链路（仅 `127.0.0.1`、默认禁用、零真实云/零真实 CAD） |
| **D1 3D 查看器** | 纯前端零依赖软光栅渲染：剖切、测量、线框、材质、灯光、装配分组、选件高亮；支持 STL/OBJ/GLB |
| **D2 提示词工程** | 原始 vs 优化对比（假设显式标注）、18 条确定性矛盾规则、透明设计路线推荐、多轮修改与回退；**独立路由未挂主应用** |
| **选项 B 模板与知识库** | 10 个参数化零件模板 + 34 条工程规则知识库；GLB（glTF 2.0）导出 |

完整交付记录、提交与测试计数见 [`docs/PROGRESS.md`](./docs/PROGRESS.md)、[`docs/PHASE1_TO_5_CLOSEOUT.md`](./docs/PHASE1_TO_5_CLOSEOUT.md) 与 [`docs/OPTION_B_CLOSEOUT.md`](./docs/OPTION_B_CLOSEOUT.md)。

### 诚实的未完成边界

- **不接真实云**：Phase 5 与 C7 是契约/本地回环实现，没有部署脚本、域名、账号或付款；C7 默认禁用。
- **图生 3D 网格未安装**：仓库不捆绑任何 3D 生成模型权重；`/api/v2/reverse/capabilities` 如实报 `unavailable`。
- **外部引擎按本机实况**：CadQuery / OpenSCAD / Blender 未安装时接口诚实地报不可用；SolidWorks / AutoCAD 只做 dry-run，不做真实 COM 控制。
- **VLM 需要你自己的 Key**：默认请求模式 `replay` 零外呼；`live` 没配 Key 直接 503，绝不回退伪造结果。
- **D2 路由尚未挂进主应用**：`/api/v2/prompt-eng/*` 目前是独立可测试路由（`MOUNTED_IN_SERVER = False`），等统一挂载。
- **Docker 配置未在本仓库交付环境实测构建（`docker_runtime_verified: false`）**：`Dockerfile` / `docker-compose.yml` 经静态语法与路径核对；本环境无 `docker` 命令。
- 更多口径见 [`docs/C7_CONNECTOR_AND_CLOUD_READINESS.md`](./docs/C7_CONNECTOR_AND_CLOUD_READINESS.md) 与 `docs/PROGRESS.md` 的「已知问题」。

---

## 本地运行

要求：**Python 3.12+**（与 `pyproject.toml` 一致）。建议在虚拟环境中安装：

```bash
python3.12 -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -e .
cp .env.example .env            # 按需填写；不填 Key 也能离线使用 replay/模板/工作台
ais doctor                      # 查看引擎、双大脑、沙箱四要素与审批红线
ais serve --host 127.0.0.1 --port 8000
```

打开 <http://127.0.0.1:8000/> 使用 Web UI；接口文档在 <http://127.0.0.1:8000/api/docs>（OpenAPI JSON：`/api/openapi.json`）。服务默认只绑定回环地址 `127.0.0.1`，没有内置登录鉴权，请勿直接暴露到公网。

可选 Docker（容器端口 8000，默认关闭 live VLM / 多引擎 / Blender 执行开关，只映射回环）：

```bash
docker compose up --build
# 或：docker build -t ai-design-studio:local . && docker run --rm -p 127.0.0.1:8000:8000 ai-design-studio:local
```

离线示例（零 Key、零联网）：

```bash
python examples/01_templates_and_glb.py
python examples/02_projects_workbench.py
python examples/03_prompt_engineering.py
```

更多示例说明见 [`examples/README.md`](./examples/README.md)。

---

## 测试与校验

```bash
pytest -q                                              # 全部单元 / 集成测试
python docs/schema/validate.py                         # PartSpec Schema 结构 + 语义自测
python scripts/license_scan.py --quiet                 # 依赖许可证扫描（零 GPL/AGPL 强传染）
python scripts/audit_m3_v4_prompts.py --verify-lock    # 提示词 / Schema 哈希锁校验
```

---

## 文档导航

- [`docs/API.md`](./docs/API.md) — **API 总索引**（按主应用 `create_app()` 实际路由自动核对生成，另列尚未挂载的独立路由模块）
- [`docs/PROGRESS.md`](./docs/PROGRESS.md) — 进度真相（每次开工先读）
- [`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md) — 总体架构、沙箱设计、目录规划
- [`docs/ROADMAP.md`](./docs/ROADMAP.md) — Phase 1–5 路线与验收标准
- [`docs/EVIDENCE.md`](./docs/EVIDENCE.md) — 沙箱与 build123d 实测原始记录
- [`docs/RESEARCH.md`](./docs/RESEARCH.md) — 竞品与许可证调研
- [`docs/WEB_UI_V2_API_CONTRACT.md`](./docs/WEB_UI_V2_API_CONTRACT.md) — Web UI v2 上传/澄清契约草案

---

## 参与贡献与安全

- 贡献流程、分支 / 提交规范、受保护文件与测试门禁：[`CONTRIBUTING.md`](./CONTRIBUTING.md)
- 行为准则：[`CODE_OF_CONDUCT.md`](./CODE_OF_CONDUCT.md)
- 漏洞报告与密钥管理规范：[`SECURITY.md`](./SECURITY.md)

---

## 许可证

[Apache License 2.0](./LICENSE)。第三方依赖与许可证声明见 [`THIRD_PARTY_NOTICES.md`](./THIRD_PARTY_NOTICES.md)。
