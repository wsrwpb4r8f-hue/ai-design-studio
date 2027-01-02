# E1 多智能体真编排 —— 诚实审计（10 Agent 真链路 + 8 机制 + 4 上限）

> 对应神里绫华 `#661` E1 清单：「Requirement / Vision / Prompt / Planning / CAD / Engineering /
> Review / Rendering / File / Coordinator 十个 Agent 现在是契约还是真能跑？真链路：多步骤规划、
> 工具调用、结果检查、失败重试、中间结果保存、进度显示、关键操作确认、循环 / 时间 / 资源 / 权限
> 上限——逐项实测，缺的补。」
>
> 基线：`origin/main @ 642a9d6`（原基线 `5ff53ba`，含 D1–D7 + D2/D3/D4/D7 统一挂载）；实现位于 `ais/agents/`（纯本地、零新依赖、零外呼、
> 零真实 LLM/VLM/Blender/FEA 调用、零本机路径）；单测 `tests/unit/test_e1_multi_agent.py`
> **40 项**；`11 个受保护文件 + ais/server.py` 相对基线严格 **0 字节**。

## 0. 一句话结论

- **补之前**：仓库里只有两项相关资产——`docs/ARCHITECTURE.md §7` 的「10 角色」**纯文档契约**
  （且角色名与原始提示词的 10 个 Agent 不一致：Clarifier / Spec Architect / Parametric Modeler …）
  以及 `ais/pipeline/agent.py` 的 **单 Agent** 状态机（`SingleAgentOrchestrator`）。原始提示词第五阶段列出的
  10 个 Agent（Requirement / Vision / Prompt / Planning / CAD / Engineering / Review / Rendering /
  File / Coordinator）**没有可执行实现**；「多步骤 DAG 规划 / 工具调用 / 结果检查 / 重试 / 中间结果 /
  进度 / 确认门禁 / 循环·时间·资源·权限上限」也**没有编排层**（`ais/approval/gate.py` 只有红线审批原语）。
- **补之后**：`ais/agents/` 落地 **10 个真实可执行角色**（9 个执行 Agent 共 **19 个真实工具** + Coordinator
  规则引擎），**18 步 DAG** 端到端默认链路在本机实测 **succeeded**（约 0.9–1.0 s），8 项机制与 4 类硬上限
  **逐项有单测实测**；凡依赖外部 LLM / VLM / Blender / 3D FEA 的步骤**诚实走本地确定性适配器或
  not_executed / dry_run**，绝不伪造外部执行。
- **未做 / 明确不做的部分**：没有新增任何 HTTP 路由（不改 `ais/server.py`，主应用 OpenAPI 无 `/agents`
  路径）；10 个 Agent 的「云端 LLM 大脑」线路**未接入**（确定性本地模式的诚实边界）；3D FEA/CFD/模态/
  疲劳、真 Blender 渲染出片、VLM 尺寸识别均**未执行**（返回结构化未执行/诚实 unavailable 标记，非假装）。

## 1. 逐 Agent 现状审计（真执行 / 局部诚实降级 / 外部未接）

| # | Agent | 现状 | 真实执行的工具（仓内已有函数） | 诚实降级 / 外部未接边界 |
|---:|---|---|---|---|
| 1 | **Requirement** | ✅ 真执行（确定性本地） | `requirement.extract` → `ais.prompt_eng.extract.extract_requirement`（规则+正则字段抽取、provenance 置信度）+ `ais.templates.catalog.template_ids/get_template` 关键词选模板 | LLM 级需求理解**未调用**（`llm_used=false`）；文本无法识别零件类型时确定性失败 `TEMPLATE_NOT_IDENTIFIED`（不瞎猜） |
| 2 | **Vision** | ✅ 真执行（草图预检）/ 图像语义**未接** | `vision.sketch_preflight` → `ais.intake.sketch.preflight_sketch`（魔数、分辨率、亮度/对比度/空白阈值、Laplacian 清晰度、澄清问题） | **VLM 未接**：`vlm_connected=false`、`dimension_recognition.executed=false`（`hand_drawn_dimension_recognition_not_implemented`）、`geometry_generated=false`；无图片输入时诚实 `status=not_executed, reason=no_image_input` |
| 3 | **Prompt** | ✅ 真执行（规则型提示词工程，D2 模块） | `prompt.optimize` → `optimize_prompt`（不可变修订 + 内容哈希 + 假设标注）；`prompt.contradictions` → `detect_contradictions`（**18 条**矛盾规则）；`prompt.routes` → `recommend_routes`（4–5 条路线透明打分） | 无 LLM 改写（`rule_based=true, llm_used=false`）；路线推荐 `simulation_performed=false, fea_performed=false`；critical 矛盾触发后置检查失败（不静默改需求） |
| 4 | **Planning** | ✅ 真执行（DAG 规划 + 参数校验） | `planning.validate_params` → `ais.templates.catalog.validate_params`（硬范围/未知参数/默认值填充）；`PlanningAgent.build_plan` 生成 **18 步 DAG**（依赖边 + 可选步骤 + 红线确认步骤） | 无 LLM 规划器（`llm_used=false`）；DAG 校验失败（环/未知依赖/重复/非法重排）确定性 `PlanningError`；`skip` 只允许可选步骤 |
| 5 | **CAD** | ✅ 真执行（build123d / OCCT） | `cad.build` → `build_template`（真实 B-rep 建模 + 体积/包围盒/实体数/is_valid + 解析公式对账）；`cad.export_step` → `export_step_bytes`（固定时间戳 ISO-10303-21）；`cad.export_stl` → `export_stl_bytes`（二进制 STL） | 无外部 CAD 软件；尺寸偏差经模板解析公式机检（包围盒 ≤0.05 mm、体积相对误差 ≤1e-3），不达标后置检查失败 |
| 6 | **Engineering** | ✅ 真执行（确定性工程分析） | `engineering.kb_rules` → `knowledge_base.check_metrics`（按工艺类别机检）；`engineering.inertia` → `advanced_analysis.compute_inertia`（OCCT 质量/质心/惯量张量）；`engineering.overhang` → `overhang_analysis`（真实网格悬垂统计 + 6 轴摆放建议） | **3D FEA/CFD/模态/疲劳未执行**：`fea_3d_performed=false, cfd_performed=false`，仅 `probe_3d_solvers()` 只读探测；KB 规则为离线经验规则（`missing_input` 如实计数，不编造通过） |
| 7 | **Review** | ✅ 真执行（确定性评审门禁） | `review.geometry`：建模 ok/is_valid/实体数 + 解析误差 + KB critical 命中 + 惯量物理合理 + 提示词完整性的逐项检查；`review.artifacts`：**从磁盘重读**并复核全部产物 SHA-256/字节（STEP 头尾与 `MANIFOLD_SOLID_BREP`、STL 二进制长度公式、PNG 魔数与尺寸、动画关键帧、Blender zip 清单/dry_run/嵌入 STL、全局 `verify_all`） | 无 LLM 评审、无 3D 仿真；评审不达标 → `ReviewFailure`：可返工项触发有界返工（`rework_rounds` 上限），不可返工项直接失败；产物缺失/被篡改 fail-closed |
| 8 | **Rendering** | ✅ 局部真执行 / 渲染出片**未接** | `render.raster` → `soft_raster.rasterize_mesh`（真实正交 z-buffer + Lambert/Blinn-Phong 光栅）+ `encode_png_rgb` → 640×480 PNG；`render.animation` → `turntable_animation` + `validate_tracks` + `summarize_tracks`（5 关键帧 360° 闭环）；`render.blender_bundle` → `export_blender_bundle_bytes`（确定性 dry-run zip：`render_scene.py` + `scene_manifest.json` + README + 嵌入真实 STL） | **Blender 渲染未执行**：`blender_render_executed=false`、`probe_blender()` 如实报告 `available=false / blender_not_found`；zip 清单恒 `dry_run=true, executed=false, has_rendered_output=false`；MP4/视频未生成 |
| 9 | **File** | ✅ 真执行（交付封装 + 红线门禁） | `file.package` → 逐一重读磁盘验证 + `manifest.json`（产物路径/字节/SHA-256/生产者步骤/核验结果/诚实边界）；`file.high_risk_action` → 经 `ais.approval.gate.ApprovalGate` 红线审批（publish_github / install_software / spend_money / delete_file），**未批准绝不执行**，审批审计写 `approvals.jsonl` | 红线动作本身**只在用户批准后**才由调用方注册的 handler 执行（编排层不内置任何真实发布/安装/付费/删除实现）；无 handler 时诚实 `CONFIRMATION_HANDLER_MISSING` |
| 10 | **Coordinator** | ✅ 真执行（确定性规则引擎） | `orchestrator.py`：DAG 拓扑调度、依赖检查、后置检查、瞬态重试/确定性不重试、返工重规划、每步检查点 + SHA-256 指纹、结构化进度事件、确认门禁暂停/恢复、四类硬上限 | 不做内容生成；`agents.Coordinator.executed=true` 仅表示调度运行；无任何自由对话式循环 |

**所有 Agent 的「外部依赖」都在 `agents[role].external_dependencies` 与
`result.honest_boundaries` 中显式列出**（`llm_api_called=false`、`external_network_called=false`、
`vlm_invoked=false`、`dimension_recognition_performed=false`、`fea_3d_performed=false`、
`cfd_performed=false`、`blender_render_executed=false`）。

## 2. 端到端 10 Agent 真链路（默认 18 步 DAG）

输入示例：文本「设计一个 60×40 的铝制散热片底座，底板厚 4 mm，8 片鳍片，鳍片厚 2 mm、高 20 mm，
CNC 加工，批量 10 件」+ 320×240 草图 PNG + 显式参数；输出目录为调用方指定的运行目录。

| # | step_id | Agent | 依赖（关键） | 实测结果（本机） |
|---:|---|---|---|---|
| 1 | `req.extract` | Requirement | — | `template_id=heatsink_fin_base`（关键词 `散热`），`process=cnc_milling`、`material=aluminum_6061_t6` |
| 2 | `vision.preflight` | Vision | — | 320×240、verdict=ok；`dimension_recognition.executed=false` |
| 3 | `prompt.optimize` | Prompt | req.extract | 内容哈希校验通过、原文未改、假设 t tol=±0.1 mm 标为 assumed_default |
| 4 | `prompt.contradictions` | Prompt | prompt.optimize | 18 条规则全执行、critical=0、state_unchanged |
| 5 | `prompt.routes` | Prompt | prompt.optimize | ≥4 条路线、规则打分（非仿真） |
| 6 | `planning.validate_params` | Planning | req.extract, prompt.routes | 参数硬范围/未知参数校验，默认值填充 0 项 |
| 7 | `cad.build` | CAD | planning.validate_params | 真实 build123d：`is_valid=true`、1 实体、bbox 60×40×24 mm、体积 28,800 mm³、解析误差 0 / 1.3e-16 |
| 8 | `cad.export_step` | CAD | cad.build | 真实 STEP 128,556 B（`ISO-10303-21;` … `END-ISO-10303-21;`、含 `MANIFOLD_SOLID_BREP`） |
| 9 | `cad.export_stl` | CAD | cad.build | 真实二进制 STL 7,084 B、140 三角面，`84+50×140` 长度吻合 |
| 10 | `eng.kb_rules` | Engineering | cad.build, planning.validate_params | `wall_thickness=2.0`（min(base_t=4, fin_t=2)）、bbox 指标真实；`fea_3d_performed=false` |
| 11 | `eng.inertia` | Engineering | cad.build | OCCT 质量属性：质量 **77.76 g**、质心 [30,20,10]、惯量对角项 `Ixx=13235.4, Iyy=27578.88, Izz=32312.52 g·mm²` |
| 12 | `eng.overhang` | Engineering | cad.build | 真实网格悬垂统计：`support_risk=none`、0 支撑区域 |
| 13 | `review.geometry` | Review | cad.build, eng.* | 全部检查项通过（warn 仅记录） |
| 14 | `render.raster` | Rendering | cad.export_stl, review.geometry | 640×480 PNG（软光栅，unique_colors≥2、coverage>5%） |
| 15 | `render.animation` | Rendering | review.geometry | 5 关键帧 1..24、首尾 Z 旋转 360° 闭环、`rendered=false` |
| 16 | `render.blender_bundle` | Rendering | cad.export_stl, render.animation | dry-run zip（4 条目、嵌入 STL 哈希一致、`dry_run=true/executed=false`）、`blender_available=false` |
| 17 | `review.artifacts` | Review | cad.export_step, cad.export_stl, review.geometry, render.* | 产物磁盘重读复核 5/5 通过（STEP/STL/PNG/动画/zip） |
| 18 | `file.package` | File | review.artifacts, review.geometry | `manifest.json`：5 个产物 + SHA-256 + `verification.all_ok=true`；交付共 6 文件（含 manifest 自身） |

产物（运行目录下 `artifacts/`）：`part.step`、`part.stl`、`preview.png`、`animation.json`、
`blender_project.zip`、`manifest.json`；每步输出另存 `artifacts/steps/<step_id>.json` 并被
`checkpoint.json` 的 `output_sha256` 固定。进度事件写 `events.jsonl`（`run_started → step_started/
step_succeeded ×18 → run_finished`，含 `seq / step_index / total_steps / percent / agent / status /
elapsed_ms`，百分比单调 0→100）。

## 3. 8 项机制逐项证据与边界

| 机制 | 真实实现 | 实测证据（`tests/unit/test_e1_multi_agent.py`） | 边界 |
|---|---|---|---|
| 1. 多步骤规划（DAG / 步骤清单 / 依赖顺序 / 跳过 / 重排） | `contracts.TaskPlan`（`validate` 环检测 Kahn、`topological_order`、`skip` 仅可选步、`reorder` 依赖合法校验）+ `PlanningAgent.build_plan`（18 步 DAG）+ `rework_plan`（返工重规划） | `test_planning_dag_covers_all_agents_and_topological_order`、`test_planning_skip_optional_and_reject_non_optional`、`test_planning_reorder_valid_and_invalid`、`test_task_plan_invalid_graphs_rejected`（`PLAN_CYCLE/PLAN_UNKNOWN_DEPENDENCY/PLAN_DUPLICATE_STEP/PLAN_UNKNOWN_AGENT/PLAN_REORDER_INVALID/STEP_NOT_OPTIONAL`）、`test_skip_optional_rendering_steps_runner`、`test_reorder_override_changes_execution_order` | 规划规则型（无 LLM 规划器）；`skip` 只对可选步骤（渲染 3 步）；重排必须保持依赖偏序 |
| 2. 真实工具调用 | 10 Agent 的 19 个工具全部调用仓内既有纯本地函数（build123d、prompt_eng、knowledge_base、advanced_analysis、soft_raster、animation、blender_export、approval.gate） | `test_ten_agent_roster_is_real_and_whitelisted`（19 工具、单归属、白名单一致）、`test_e2e_ten_agent_pipeline_real_execution`（体积/质量/STEP/STL/PNG/关键帧/zip 独立复核）、`test_e2e_artifacts_on_disk_sha256_and_external_reverification` | 外部 LLM/VLM/Blender/FEA 不调用，诚实标注 |
| 3. 结果检查（每步后置校验，不达标失败或返工） | 每工具 `agent.post_check()` 逐项检查并写入 `step.checks`；不通过 → `RESULT_CHECK_FAILED`（确定性，不重试）或 Review `ReviewFailure` → 有界返工 | `test_post_check_failure_fails_step_without_retry`（6 个失败检查项、1 次尝试、下游 pending）、`test_review_failure_triggers_bounded_rework_and_passes`（返工 5 步后通过，attempts_used=23）、`test_review_rework_exhausted_is_bounded_and_honest` | 返工最多 `max_rework_rounds`（默认 1）轮；不可返工项（KB critical / 提示词完整性）直接失败 |
| 4. 失败重试（指数退避、仅瞬态、确定性不重试） | `TransientToolError` → `max_retries`（默认 2）次、退避 `base×2^(n-1)` 封顶；`DeterministicToolError` / `ReviewFailure` / `GuardrailViolation` **0 重试** | `test_transient_failure_retries_with_exponential_backoff`（sleeps=[0.05,0.1]、attempts=3、retry_count=2）、`test_transient_retry_exhausted_fails_bounded`（attempts=2、下游未执行）、`test_deterministic_error_is_never_retried`（calls=1、sleeps=[]） | 无真实 HTTP/LLM 瞬态（本地确定性）；重试延迟可注入 sleeper 供无等待验证 |
| 5. 中间结果保存（每步落盘 + SHA-256 + 断点恢复） | 每步成功即写 `artifacts/steps/<id>.json` + `checkpoint.json`（原子写，含 `output_sha256`、产物记录、计数器、确认状态）；`resume()` 先 `verify_checkpoint_integrity` 重算每步输出与每个产物 SHA-256/字节，再从黑板的 `bb_patch` 重放重建上下文，已成功步骤不重跑 | `test_e2e_artifacts_on_disk_sha256_and_external_reverification`（18 个 step 输出指纹）、`test_checkpoint_interrupt_and_resume_continues_without_reexecution`（interrupt→resume：`cad.build` 仅执行 1 次、18/18 完成、幂等 resume）、`test_checkpoint_tamper_and_missing_fail_closed`（改 step 输出/改 STL 字节 → `CHECKPOINT_CORRUPTED`；缺 checkpoint → `CHECKPOINT_NOT_FOUND`；复用目录 → `RUN_DIR_IN_USE`） | 恢复要求同机同版本代码；点篡改 fail-closed 不自动修复；`inputs/sketch.*` 仅存输入副本 |
| 6. 进度显示（步号 / 百分比 / 当前 Agent / 状态 / 耗时） | `ProgressEvent` 结构化事件 + `progress_callback` + `events.jsonl` + `latest_snapshot` + `result.progress` | `test_e2e_progress_events_structured_and_monotonic`（38 事件、18 started/succeeded 成对、percent 单调 0→100、seq 连续、`events.jsonl` 与 `result.events` 逐条一致、snapshot 对齐） | 百分比按已完成（succeeded+skipped）步数 / 总步数；事件为本地同步回调，无 WebSocket 推送 |
| 7. 关键操作确认门禁（高风险/外部/删文件/花钱/发版停在 `awaiting_confirmation`，未批准绝不执行） | `File.high_risk_action` 步骤 `requires_confirmation=true` → Coordinator 调 `ConfirmationGate`（封装 `ais.approval.gate.ApprovalGate` 红线列表 + 追加式审计）创建 `pending` 请求并**立即停住**；`approve/reject` + `resume` 才继续；`execute` 永远复核 `status==approved` | `test_confirmation_gate_pauses_and_resume_does_not_execute_unapproved`（handler 0 次、审计仅 `request`、重复 resume 不重复建请求）、`test_confirmation_gate_approve_executes_exactly_once`（审计 `request→decision→executed`、handler 恰 1 次、幂等 resume 不再执行）、`test_confirmation_gate_reject_blocks_execution`（`blocked_by_confirmation`、`CONFIRMATION_REJECTED`、审计无 executed）、`test_confirmation_gate_cross_instance_and_handler_missing`（跨实例 resume/approve、无 handler 诚实 `CONFIRMATION_HANDLER_MISSING`、非法红线动作 `UNKNOWN_RED_LINE_ACTION`） | 编排层不内置真实发布/安装/付费/删除实现；handler 由调用方提供；仅在 `request.high_risk_actions` 声明红线动作时插入确认步骤（默认本地打包不需要确认） |
| 8. 硬上限护栏 | 见 §4 四类：循环/步数、超时/时间预算、资源（输出字节/文件数/步输出大小）、权限（角色工具白名单 + 路径围栏） | 见 §4 每个错误码对应测试 | 超时为协作式（步骤边界 + 尝试后校验，可注入 clock 确定性测试），不做线程级强制中断；步数上限为每次运行 24（默认）、单步重试 2、循环指纹同 (Agent, Tool) 最多 2 次 |

## 4. 四类硬上限护栏逐项触发实测

| 上限类别 | 配置项（默认） | 触发错误码 | 实测测试（结果） |
|---|---|---|---|
| 循环 / 步数 | `max_loop_repeats=2`（同 Agent+Tool 调用次数）；`max_total_steps=24`（含重试与返工的总执行次数）；`max_rework_rounds=1` | `LOOP_LIMIT_EXCEEDED`、`MAX_STEPS_EXCEEDED` | `test_guardrail_loop_limit_stops_endless_rework`（无限返工注入 → 第 3 次 cad.build 前被拦，invocations=3>2，rework_rounds=2）、`test_guardrail_max_total_steps`（max_total_steps=5 → 第 6 次尝试前拦截，attempts_used=5，`planning.validate_params` failed、`cad.build` pending） |
| 超时 / 时间预算 | `total_timeout_s=30`；`step_timeout_s=10`（每次尝试） | `TIME_BUDGET_EXCEEDED`、`STEP_TIMEOUT` | `test_guardrail_total_time_budget`（注入 40 s 步 → elapsed 40,000 ms > 30,000 ms 失败）、`test_guardrail_step_timeout`（单步 2,000 ms > 1 s → `STEP_TIMEOUT`） |
| 资源（输出字节 / 文件数 / 步输出） | `max_output_bytes=4 MiB`；`max_files=16`；`max_step_output_bytes=256 KiB` | `RESOURCE_LIMIT_OUTPUT_BYTES`、`RESOURCE_LIMIT_FILES`、`RESOURCE_LIMIT_STEP_OUTPUT` | `test_guardrail_resource_file_and_byte_limits`（max_files=3 → 第 4 个产物 animation.json 前拦截且仅 3 产物落盘；max_output_bytes=50,000 → 128,556 B STEP 写出前拦截，artifacts 为空）、`test_guardrail_step_output_size_cap`（req.extract 输出 >5,000 B 被拦截）、`test_artifact_store_limits_do_not_leave_files_on_disk`（超限不落盘、覆盖同路径不重复计数、篡改可检出） |
| 权限（角色工具白名单 + 路径围栏） | `ROLE_TOOL_WHITELIST`（10 角色 × 19 工具，一工具一归属）；`PermissionPolicy.resolve_rel_path`（禁绝对路径/`..`/反斜杠/NUL/非白名单后缀/保留路径/逃逸 run 目录） | `PERMISSION_DENIED_TOOL`、`PERMISSION_DENIED_PATH` | `test_permission_whitelist_tool_denied_end_to_end`（CAD 冒充调 `file.high_risk_action` → 执行前拒绝，role=CAD/tool=file.high_risk_action）、`test_permission_path_containment_and_traversal_blocked`（11 类非法路径全部拒绝；工具写 `../escape.json` 端到端被拦且父目录无残留文件） |

## 5. 诚实边界清单（没有做的，绝不写成功）

- **零真实 LLM API 调用**：Requirement / Prompt / Planning 全部规则型本地确定性适配器（`llm_used=false`）。
- **零真实 VLM / 尺寸识别**：Vision 只做草图质量预检；`dimension_recognition.executed=false`、
  `vlm_connected=false`；无图片时 `status=not_executed, reason=no_image_input`。
- **零 3D FEA / CFD / 模态 / 疲劳**：`eng.kb_rules.honest_limits` 恒 `fea_3d_performed=false`、
  `cfd_performed=false`、`modal_performed=false`、`fatigue_performed=false`，只读 `probe_3d_solvers()`。
- **零 Blender 渲染出片 / 视频**：`render.blender_bundle` 为 dry-run 工程包（`dry_run=true, executed=false,
  has_rendered_output=false`）；`blender_render_executed=false`；`probe_blender()` 本机 `available=false,
  reasons=[blender_not_found]`；PNG 预览是本地软件光栅（不是 Cycles 渲染）。
- **零外部网络 / 零新依赖 / 零密钥**：`socket.socket.connect` 拦截下整条流水线 0 次外呼
  （`test_no_external_network_during_full_pipeline`）；AST 检查新文件仅用 stdlib + 既有仓内模块
  （`numpy` 仅在单测造 PNG 夹具用到，运行时代码不新增第三方依赖）；`pyproject.toml` 0 字节。
- **零新 HTTP 路由**：未改 `ais/server.py`，未新增挂载路由（`test_e1_api_not_mounted_in_server`）；
  编排能力以纯本地库 `ais.agents` 提供（`MultiAgentOrchestrator` / `OrchestrationRequest` / `GuardConfig`）。
- **返工不是自动改设计**：`review.geometry` 失败时返工只重跑「建模 + 工程分析 + 评审」5 步（同一参数），
  不擅自修改用户尺寸；KB critical 命中属不可返工项，直接诚实失败。

## 6. 变更文件与验证

- 新增：`ais/agents/__init__.py`、`contracts.py`（角色/错误/DAG `TaskPlan`/请求/结果/进度事件）、
  `guards.py`（`GuardConfig` / `PermissionPolicy` / `ConfirmationGate`）、`artifacts.py`（`ArtifactStore` 资源上限 +
  路径围栏 + SHA-256 记录）、`checkpoint.py`（原子检查点/步骤输出指纹/完整性校验）、`roles.py`（10 个角色类 +
  19 个真实工具 + 逐工具后置检查）、`orchestrator.py`（`ToolRegistry` + `MultiAgentOrchestrator` 协调引擎）；
  新增 `tests/unit/test_e1_multi_agent.py`（**40 项**）与本文件。
- 修改：`docs/PROGRESS.md`（顶部新增 E1 行）；`tests/unit/test_mount_d_series_e2e.py`（仅把「统一挂载 D 系列」
  条目的 `bullets[0]` 顶部硬断言按既有 `#635` 同口径最小放宽为相对顺序：允许更新的 E1 排在统一挂载之上，
  E1 → 统一挂载 → D7 → D6 → D5 → D4 → D3 → D2 → D1 链保持连续，原条目全部 token 断言保留）。
  经神里绫华 `#670` 正式审过批准 rebase 到 `642a9d6` 后：`tests/unit/test_d7_surfaces_and_analysis.py` 冲突为同义冲突，
  整段保留 origin/main（`642a9d6`）版本，零语义改动；`test_e1_multi_agent.py` 的 `BASE_COMMIT` 同步为 `642a9d6`（原基线 `5ff53ba` 保留于注释与 PROGRESS 行）。
- 受保护守卫：`11 个受保护文件 + ais/server.py` 相对 `642a9d6`（原基线 `5ff53ba`）严格 0 字节；`pyproject.toml` 0 字节；
  新文件零本机路径 / 零密钥（`test_new_files_no_local_paths_or_secrets_and_progress_line`）。
- 本机验证（aisvenv，rebase 后新 commit 实测）：新增单测 **40 passed**；`--collect-only` 精确收集 **2,233** 项（基线 2,193 + 40）；
  全量 pytest 分批 **2,228 passed, 5 skipped, 0 failed**；`docs/schema/validate.py` rc=0；
  `scripts/license_scan.py --quiet` rc=0；`scripts/audit_m3_v4_prompts.py --verify-lock` ok=true。
  （非 force 推合 `main`，CI 3/3 见 Task 报告。）
