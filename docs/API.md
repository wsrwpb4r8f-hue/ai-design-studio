# API 总索引（API.md）

> 本文件由仓库**实际路由**核对生成：主应用清单与 `ais/server.py::create_app()` 的 OpenAPI 输出逐条一致，未挂载独立路由模块清单与各模块 router 工厂的实际路由一致（均由 `tests/unit/test_d6_oss_structure.py` 自动守卫，当前覆盖 `api_prompt_eng` / `api_reverse` / `api_v2_contract` / `api_export_d3` / `api_docs_gen` / `api_advanced_d7`）。**不要手写不存在的端点**；挂载新路由后请同步更新本文件。

## 基本信息

- 主应用工厂：`ais.server.create_app()`（`ais/server.py`）；CLI 启动：`ais serve --host 127.0.0.1 --port 8000`。
- OpenAPI JSON：`GET /api/openapi.json`；交互式文档（Swagger UI）：`GET /api/docs`；Web UI：`GET /`（静态资源挂载在 `/static`）。
- 默认只绑定回环地址 `127.0.0.1`，**没有内置登录鉴权**；请勿直接暴露公网。
- 多数 `/api/v2/*` 路由返回统一 JSON 信封（如 `{ok, module, error}` 或 `{ok, code, http_status, message}`），失败按模块返回 400/403/404/409/422/429/501/502/503。
- 付费 / 外部调用默认 fail-closed：`AIS_ENABLE_LIVE_VLM=0`（live 识图 403）、`AIS_ENABLE_MULTI_ENGINE_EXECUTE=0`（多引擎执行 403）、`AIS_ENABLE_RENDER_EXECUTE=0`（Blender 执行 403）。
- 主应用已挂载路由统计：**82 条路径 / 88 个操作**（不含 `/api/openapi.json`、`/api/docs`、`/`、`/static` 等框架/静态路由）。

## 已挂载路由（主应用 `create_app()`）

### 核心与 Phase 1 项目 API（`/api/*`，`ais/server.py`）

| 方法 | 路径 | OpenAPI 摘要 |
|---|---|---|
| `GET` | `/api/approvals` | Approvals |
| `GET` | `/api/health` | Health |
| `GET` | `/api/projects` | List Projects |
| `POST` | `/api/projects` | Create Project |
| `GET` | `/api/projects/{pid}` | Get Project |
| `POST` | `/api/projects/{pid}/confirm` | Confirm |
| `POST` | `/api/projects/{pid}/generate` | Generate |
| `POST` | `/api/projects/{pid}/params` | Edit Params |
| `GET` | `/api/projects/{pid}/versions` | List Versions |
| `GET` | `/api/projects/{pid}/versions/{version}` | Get Version |
| `GET` | `/api/projects/{pid}/versions/{version}/artifacts/{kind}` | Get Artifact |

### 图纸识图管线（`/api/v2/drawing/*`，`ais/api_drawing.py`）

| 方法 | 路径 | OpenAPI 摘要 |
|---|---|---|
| `POST` | `/api/v2/drawing/clarify` | Clarify Drawing |
| `GET` | `/api/v2/drawing/contract` | Get Contract |
| `POST` | `/api/v2/drawing/extract` | Extract Drawing |
| `GET` | `/api/v2/drawing/sessions/{session_id}` | Get Session |
| `POST` | `/api/v2/drawing/svg` | Drawing Svg |

### 工程顾问（`/api/v2/engineering/*`，`ais/api_engineering.py`）

| 方法 | 路径 | OpenAPI 摘要 |
|---|---|---|
| `POST` | `/api/v2/engineering/analytical-stress` | Analytical Stress Endpoint |
| `POST` | `/api/v2/engineering/analyze` | Analyze Part |
| `POST` | `/api/v2/engineering/cost-estimate` | Cost Estimate Endpoint |
| `GET` | `/api/v2/engineering/fea-status` | Get Fea Status |
| `GET` | `/api/v2/engineering/materials` | Get Materials |

### 多方案对比（`/api/v2/variants/*`，`ais/api_variants.py`）

| 方法 | 路径 | OpenAPI 摘要 |
|---|---|---|
| `POST` | `/api/v2/variants/compare` | Compare Variants |
| `POST` | `/api/v2/variants/compare-matrix` | Compare Matrix |
| `GET` | `/api/v2/variants/families` | Get Families |
| `GET` | `/api/v2/variants/{workspace_id}` | Get Variant Workspace |
| `POST` | `/api/v2/variants/{workspace_id}/edit` | Edit Variant |
| `POST` | `/api/v2/variants/{workspace_id}/rollback` | Rollback Variant |

### 导出 GLB（`ais/api_export.py`）与格式导出（`ais/api_export_formats.py`）

| 方法 | 路径 | OpenAPI 摘要 |
|---|---|---|
| `POST` | `/api/v2/export/3mf` | Export 3Mf Endpoint |
| `POST` | `/api/v2/export/dwg` | Export Dwg Endpoint |
| `POST` | `/api/v2/export/dxf` | Export Dxf Endpoint |
| `GET` | `/api/v2/export/formats` | Export Formats |
| `POST` | `/api/v2/export/glb` | Export Glb Endpoint |
| `POST` | `/api/v2/export/iges` | Export Iges Endpoint |
| `POST` | `/api/v2/export/obj` | Export Obj Endpoint |

### 装配 / 工程图 / BOM（`ais/api_phase3.py`）

| 方法 | 路径 | OpenAPI 摘要 |
|---|---|---|
| `POST` | `/api/v2/assembly/bom` | Assembly Bom |
| `POST` | `/api/v2/assembly/interference` | Assembly Interference |
| `GET` | `/api/v2/assembly/iso-fits` | Assembly Iso Fits |
| `POST` | `/api/v2/assembly/tolerance-stack` | Assembly Tolerance Stack |
| `POST` | `/api/v2/drawing/svg` | Drawing Svg |

### CAD 桥接（`/api/v2/bridge/*`，`ais/api_bridge.py`）

| 方法 | 路径 | OpenAPI 摘要 |
|---|---|---|
| `POST` | `/api/v2/bridge/execute` | Bridge Execute |
| `POST` | `/api/v2/bridge/export-bundle` | Bridge Export Bundle |
| `POST` | `/api/v2/bridge/plan` | Bridge Plan |
| `GET` | `/api/v2/bridge/status` | Bridge Status |

### 零件模板与工程规则知识库（`ais/api_templates.py`）

| 方法 | 路径 | OpenAPI 摘要 |
|---|---|---|
| `POST` | `/api/v2/knowledge-base/check` | Check Endpoint |
| `GET` | `/api/v2/knowledge-base/rules` | List Rules Endpoint |
| `GET` | `/api/v2/templates` | List Templates Endpoint |
| `GET` | `/api/v2/templates/{template_id}` | Get Template Endpoint |

### 动画 / 渲染 / Blender 框架（`/api/v2/render/*`，`ais/api_render.py`）

| 方法 | 路径 | OpenAPI 摘要 |
|---|---|---|
| `POST` | `/api/v2/render/execute` | Render Execute Endpoint |
| `POST` | `/api/v2/render/export-bundle` | Render Export Bundle Endpoint |
| `POST` | `/api/v2/render/plan` | Render Plan Endpoint |
| `GET` | `/api/v2/render/status` | Render Status Endpoint |

### 多模态输入（`/api/v2/intake/*`，`ais/api_multimodal.py`）

| 方法 | 路径 | OpenAPI 摘要 |
|---|---|---|
| `GET` | `/api/v2/intake/capabilities` | Get Capabilities |
| `POST` | `/api/v2/intake/multiview` | Post Multiview |
| `POST` | `/api/v2/intake/pdf` | Post Pdf |
| `POST` | `/api/v2/intake/sketch` | Post Sketch |

### 多引擎（`/api/v2/engines/*`，`ais/api_engines.py`）

| 方法 | 路径 | OpenAPI 摘要 |
|---|---|---|
| `POST` | `/api/v2/engines/execute` | Engines Execute Endpoint |
| `POST` | `/api/v2/engines/script` | Engines Script Endpoint |
| `GET` | `/api/v2/engines/status` | Engines Status Endpoint |

### 项目 / 版本工作台（`/api/v2/projects/*`，`ais/api_projects.py`）

| 方法 | 路径 | OpenAPI 摘要 |
|---|---|---|
| `GET` | `/api/v2/projects` | List Projects |
| `POST` | `/api/v2/projects` | Create Project |
| `DELETE` | `/api/v2/projects/{project_id}` | Delete Project |
| `GET` | `/api/v2/projects/{project_id}` | Get Project |
| `PATCH` | `/api/v2/projects/{project_id}` | Update Project |
| `GET` | `/api/v2/projects/{project_id}/branches` | List Branches |
| `POST` | `/api/v2/projects/{project_id}/branches` | Create Branch |
| `GET` | `/api/v2/projects/{project_id}/diff` | Diff Versions |
| `GET` | `/api/v2/projects/{project_id}/integrity` | Integrity |
| `POST` | `/api/v2/projects/{project_id}/restore` | Restore Project |
| `POST` | `/api/v2/projects/{project_id}/rollback` | Rollback |
| `GET` | `/api/v2/projects/{project_id}/versions` | List Versions |
| `POST` | `/api/v2/projects/{project_id}/versions` | Commit Version |
| `GET` | `/api/v2/projects/{project_id}/versions/{version_id}` | Get Version |

### 本地连接器 ↔ 云端任务（`/api/v2/connector/*`，`ais/api_connector.py`）

| 方法 | 路径 | OpenAPI 摘要 |
|---|---|---|
| `GET` | `/api/v2/connector/audit/verify` | Connector Audit Verify |
| `GET` | `/api/v2/connector/connectors` | Connector List |
| `GET` | `/api/v2/connector/connectors/{connector_id}` | Connector Describe |
| `POST` | `/api/v2/connector/connectors/{connector_id}/revoke-token` | Connector Revoke Token |
| `POST` | `/api/v2/connector/connectors/{connector_id}/rotate-token` | Connector Rotate Token |
| `POST` | `/api/v2/connector/jobs` | Connector Submit Job |
| `POST` | `/api/v2/connector/jobs/claim` | Connector Claim |
| `GET` | `/api/v2/connector/jobs/{job_id}` | Connector Get Job |
| `POST` | `/api/v2/connector/jobs/{job_id}/cancel` | Connector Cancel Job |
| `POST` | `/api/v2/connector/jobs/{job_id}/cancel-confirm` | Connector Cancel Confirm |
| `POST` | `/api/v2/connector/jobs/{job_id}/complete` | Connector Complete |
| `POST` | `/api/v2/connector/jobs/{job_id}/fail` | Connector Fail |
| `POST` | `/api/v2/connector/jobs/{job_id}/heartbeat` | Connector Heartbeat |
| `POST` | `/api/v2/connector/jobs/{job_id}/progress` | Connector Progress |
| `POST` | `/api/v2/connector/maintenance/reap-leases` | Connector Reap Leases |
| `POST` | `/api/v2/connector/settlements/{settle_entry_id}/reverse` | Connector Reverse Settlement |
| `GET` | `/api/v2/connector/status` | Connector Status |

## 尚未统一挂载的独立路由模块

以下模块在仓库中存在并可用独立 `FastAPI` app / `TestClient` 测试，但**尚未**通过 `ais/server.py` 挂进主应用（`MOUNTED_IN_SERVER = False` 或仅契约草案），因此不在上面的主应用清单里：

### D2 提示词工程 — `ais/api_prompt_eng.py`（`MOUNTED_IN_SERVER = False`，工厂 `build_prompt_eng_router()` / `create_prompt_eng_app()`）

| 方法 | 路径 | OpenAPI 摘要 |
|---|---|---|
| `POST` | `/api/v2/prompt-eng/contradictions` | Post Contradictions |
| `POST` | `/api/v2/prompt-eng/optimize` | Post Optimize |
| `POST` | `/api/v2/prompt-eng/routes` | Post Routes |
| `POST` | `/api/v2/prompt-eng/sessions` | Post Session |
| `GET` | `/api/v2/prompt-eng/sessions/{session_id}` | Get Session |
| `POST` | `/api/v2/prompt-eng/sessions/{session_id}/cancel` | Post Cancel |
| `POST` | `/api/v2/prompt-eng/sessions/{session_id}/confirm` | Post Confirm |
| `POST` | `/api/v2/prompt-eng/sessions/{session_id}/messages` | Post Message |
| `POST` | `/api/v2/prompt-eng/sessions/{session_id}/rollback` | Post Rollback |
| `GET` | `/api/v2/prompt-eng/sessions/{session_id}/rollback-points` | Get Rollback Points |
| `GET` | `/api/v2/prompt-eng/status` | Get Status |

### C4 网格体检 / 逆向能力 — `ais/api_reverse.py`（`MOUNTED_IN_SERVER = False`，工厂 `build_reverse_router()`）

| 方法 | 路径 | OpenAPI 摘要 |
|---|---|---|
| `POST` | `/api/v2/reverse/analyze` | Post Analyze |
| `GET` | `/api/v2/reverse/capabilities` | Get Capabilities |

### W4 Web UI v2 上传/澄清契约草案 — `ais/api_v2_contract.py`（仅契约骨架，未挂主应用，工厂 `build_router()` / `create_v2_contract_app()`）

| 方法 | 路径 | OpenAPI 摘要 |
|---|---|---|
| `GET` | `/api/v2/contract` | Get Contract |
| `POST` | `/api/v2/sessions` | Create Session |
| `DELETE` | `/api/v2/sessions/{session_id}` | Delete Session |
| `GET` | `/api/v2/sessions/{session_id}` | Get Session |
| `POST` | `/api/v2/sessions/{session_id}/clarify` | Clarify Session |
| `POST` | `/api/v2/sessions/{session_id}/downgrade` | Downgrade Session |

### D3 导出补齐（模块 J）— `ais/api_export_d3.py`（`MOUNTED_IN_SERVER = False`，工厂 `build_export_d3_router()` / `create_export_d3_app()`；11 条 `/api/v2/export-d3/*`）

PNG / JPG / SVG / PDF 真导出、MP4 / `.FCStd` / `.blend` 诚实不可用（503）、OpenSCAD `.scad` / FreeCAD `.FCMacro` / Blender 工程包；`GET capabilities` 实时探测各格式与后端可用性。

| 方法 | 路径 | OpenAPI 摘要 |
|---|---|---|
| `GET` | `/api/v2/export-d3/capabilities` | Capabilities Endpoint |
| `POST` | `/api/v2/export-d3/svg` | Export Svg Endpoint |
| `POST` | `/api/v2/export-d3/png` | Export Png Endpoint |
| `POST` | `/api/v2/export-d3/jpg` | Export Jpg Endpoint |
| `POST` | `/api/v2/export-d3/pdf` | Export Pdf Endpoint |
| `POST` | `/api/v2/export-d3/mp4` | Export Mp4 Endpoint |
| `POST` | `/api/v2/export-d3/scad` | Export Scad Endpoint |
| `POST` | `/api/v2/export-d3/fcstd` | Export Fcstd Endpoint |
| `POST` | `/api/v2/export-d3/fcmacro` | Export Fcmacro Endpoint |
| `POST` | `/api/v2/export-d3/blend` | Export Blend Endpoint |
| `POST` | `/api/v2/export-d3/blender-py` | Export Blender Py Endpoint |

### D4 工程文档补齐（模块 K）— `ais/api_docs_gen.py`（`MOUNTED_IN_SERVER = False`，工厂 `build_docs_gen_router()`；6 条 `/api/v2/docs/*`）

剖视图 SVG / 局部放大图 SVG / 装配说明 / 设计说明书 / 加工建议（Markdown+JSON）+ `GET capabilities`。

| 方法 | 路径 | OpenAPI 摘要 |
|---|---|---|
| `GET` | `/api/v2/docs/capabilities` | Capabilities Endpoint |
| `POST` | `/api/v2/docs/section-view` | Section View Endpoint |
| `POST` | `/api/v2/docs/detail-view` | Detail View Endpoint |
| `POST` | `/api/v2/docs/assembly-guide` | Assembly Guide Endpoint |
| `POST` | `/api/v2/docs/design-report` | Design Report Endpoint |
| `POST` | `/api/v2/docs/dfm-advice` | Dfm Advice Endpoint |

### D7 复杂曲面与高级工程分析 — `ais/api_advanced_d7.py`（`MOUNTED_IN_SERVER = False`，工厂 `build_advanced_d7_router()` / `create_advanced_d7_app()`；12 条 `/api/v2/advanced/*`）

放样 / 扫掠 / 旋转 / 翅片散热体 / 周期样条拉伸 / 圆角倒角过渡体真 B-rep 建模与 STEP/STL 导出、质心与转动惯量张量、稳定性、一维稳态导热、欧拉屈曲、3D 打印悬垂/支撑风险；FEA / CFD / 模态 / 疲劳恒诚实不可用（503 `SOLVER_UNAVAILABLE`，绝不输出伪造数值）。

| 方法 | 路径 | OpenAPI 摘要 |
|---|---|---|
| `GET` | `/api/v2/advanced/capabilities` | Capabilities Endpoint |
| `POST` | `/api/v2/advanced/surfaces/build` | Surfaces Build Endpoint |
| `POST` | `/api/v2/advanced/surfaces/export` | Surfaces Export Endpoint |
| `POST` | `/api/v2/advanced/analysis/inertia` | Analysis Inertia Endpoint |
| `POST` | `/api/v2/advanced/analysis/stability` | Analysis Stability Endpoint |
| `POST` | `/api/v2/advanced/analysis/thermal` | Analysis Thermal Endpoint |
| `POST` | `/api/v2/advanced/analysis/buckling` | Analysis Buckling Endpoint |
| `POST` | `/api/v2/advanced/analysis/overhang` | Analysis Overhang Endpoint |
| `POST` | `/api/v2/advanced/fea` | Advanced Fea Endpoint |
| `POST` | `/api/v2/advanced/cfd` | Advanced Cfd Endpoint |
| `POST` | `/api/v2/advanced/modal` | Advanced Modal Endpoint |
| `POST` | `/api/v2/advanced/fatigue` | Advanced Fatigue Endpoint |

## 主应用已挂载路由（机器可读清单）

下面代码块与 `create_app()` 的 OpenAPI `(METHOD, path)` 集合逐条对应，供测试自动比对：

```text
GET /api/approvals
GET /api/health
GET /api/projects
POST /api/projects
GET /api/projects/{pid}
POST /api/projects/{pid}/confirm
POST /api/projects/{pid}/generate
POST /api/projects/{pid}/params
GET /api/projects/{pid}/versions
GET /api/projects/{pid}/versions/{version}
GET /api/projects/{pid}/versions/{version}/artifacts/{kind}
POST /api/v2/assembly/bom
POST /api/v2/assembly/interference
GET /api/v2/assembly/iso-fits
POST /api/v2/assembly/tolerance-stack
POST /api/v2/bridge/execute
POST /api/v2/bridge/export-bundle
POST /api/v2/bridge/plan
GET /api/v2/bridge/status
GET /api/v2/connector/audit/verify
GET /api/v2/connector/connectors
GET /api/v2/connector/connectors/{connector_id}
POST /api/v2/connector/connectors/{connector_id}/revoke-token
POST /api/v2/connector/connectors/{connector_id}/rotate-token
POST /api/v2/connector/jobs
POST /api/v2/connector/jobs/claim
GET /api/v2/connector/jobs/{job_id}
POST /api/v2/connector/jobs/{job_id}/cancel
POST /api/v2/connector/jobs/{job_id}/cancel-confirm
POST /api/v2/connector/jobs/{job_id}/complete
POST /api/v2/connector/jobs/{job_id}/fail
POST /api/v2/connector/jobs/{job_id}/heartbeat
POST /api/v2/connector/jobs/{job_id}/progress
POST /api/v2/connector/maintenance/reap-leases
POST /api/v2/connector/settlements/{settle_entry_id}/reverse
GET /api/v2/connector/status
POST /api/v2/drawing/clarify
GET /api/v2/drawing/contract
POST /api/v2/drawing/extract
GET /api/v2/drawing/sessions/{session_id}
POST /api/v2/drawing/svg
POST /api/v2/engineering/analytical-stress
POST /api/v2/engineering/analyze
POST /api/v2/engineering/cost-estimate
GET /api/v2/engineering/fea-status
GET /api/v2/engineering/materials
POST /api/v2/engines/execute
POST /api/v2/engines/script
GET /api/v2/engines/status
POST /api/v2/export/3mf
POST /api/v2/export/dwg
POST /api/v2/export/dxf
GET /api/v2/export/formats
POST /api/v2/export/glb
POST /api/v2/export/iges
POST /api/v2/export/obj
GET /api/v2/intake/capabilities
POST /api/v2/intake/multiview
POST /api/v2/intake/pdf
POST /api/v2/intake/sketch
POST /api/v2/knowledge-base/check
GET /api/v2/knowledge-base/rules
GET /api/v2/projects
POST /api/v2/projects
DELETE /api/v2/projects/{project_id}
GET /api/v2/projects/{project_id}
PATCH /api/v2/projects/{project_id}
GET /api/v2/projects/{project_id}/branches
POST /api/v2/projects/{project_id}/branches
GET /api/v2/projects/{project_id}/diff
GET /api/v2/projects/{project_id}/integrity
POST /api/v2/projects/{project_id}/restore
POST /api/v2/projects/{project_id}/rollback
GET /api/v2/projects/{project_id}/versions
POST /api/v2/projects/{project_id}/versions
GET /api/v2/projects/{project_id}/versions/{version_id}
POST /api/v2/render/execute
POST /api/v2/render/export-bundle
POST /api/v2/render/plan
GET /api/v2/render/status
GET /api/v2/templates
GET /api/v2/templates/{template_id}
POST /api/v2/variants/compare
POST /api/v2/variants/compare-matrix
GET /api/v2/variants/families
GET /api/v2/variants/{workspace_id}
POST /api/v2/variants/{workspace_id}/edit
POST /api/v2/variants/{workspace_id}/rollback
```

## 尚未挂载路由（机器可读清单）

```text
prompt_eng POST /api/v2/prompt-eng/contradictions
prompt_eng POST /api/v2/prompt-eng/optimize
prompt_eng POST /api/v2/prompt-eng/routes
prompt_eng POST /api/v2/prompt-eng/sessions
prompt_eng GET /api/v2/prompt-eng/sessions/{session_id}
prompt_eng POST /api/v2/prompt-eng/sessions/{session_id}/cancel
prompt_eng POST /api/v2/prompt-eng/sessions/{session_id}/confirm
prompt_eng POST /api/v2/prompt-eng/sessions/{session_id}/messages
prompt_eng POST /api/v2/prompt-eng/sessions/{session_id}/rollback
prompt_eng GET /api/v2/prompt-eng/sessions/{session_id}/rollback-points
prompt_eng GET /api/v2/prompt-eng/status
reverse POST /api/v2/reverse/analyze
reverse GET /api/v2/reverse/capabilities
v2_contract GET /api/v2/contract
v2_contract POST /api/v2/sessions
v2_contract DELETE /api/v2/sessions/{session_id}
v2_contract GET /api/v2/sessions/{session_id}
v2_contract POST /api/v2/sessions/{session_id}/clarify
v2_contract POST /api/v2/sessions/{session_id}/downgrade
export_d3 GET /api/v2/export-d3/capabilities
export_d3 POST /api/v2/export-d3/svg
export_d3 POST /api/v2/export-d3/png
export_d3 POST /api/v2/export-d3/jpg
export_d3 POST /api/v2/export-d3/pdf
export_d3 POST /api/v2/export-d3/mp4
export_d3 POST /api/v2/export-d3/scad
export_d3 POST /api/v2/export-d3/fcstd
export_d3 POST /api/v2/export-d3/fcmacro
export_d3 POST /api/v2/export-d3/blend
export_d3 POST /api/v2/export-d3/blender-py
docs_gen GET /api/v2/docs/capabilities
docs_gen POST /api/v2/docs/section-view
docs_gen POST /api/v2/docs/detail-view
docs_gen POST /api/v2/docs/assembly-guide
docs_gen POST /api/v2/docs/design-report
docs_gen POST /api/v2/docs/dfm-advice
advanced_d7 GET /api/v2/advanced/capabilities
advanced_d7 POST /api/v2/advanced/surfaces/build
advanced_d7 POST /api/v2/advanced/surfaces/export
advanced_d7 POST /api/v2/advanced/analysis/inertia
advanced_d7 POST /api/v2/advanced/analysis/stability
advanced_d7 POST /api/v2/advanced/analysis/thermal
advanced_d7 POST /api/v2/advanced/analysis/buckling
advanced_d7 POST /api/v2/advanced/analysis/overhang
advanced_d7 POST /api/v2/advanced/fea
advanced_d7 POST /api/v2/advanced/cfd
advanced_d7 POST /api/v2/advanced/modal
advanced_d7 POST /api/v2/advanced/fatigue
```
