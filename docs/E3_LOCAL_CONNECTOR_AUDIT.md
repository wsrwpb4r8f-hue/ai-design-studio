# E3 本地连接器补齐（模块 H）审计：8 软件统一探测 + 统一适配器 + 安全沙箱 + 模型闭环

> 日期：2027-01-03 · 分支：`feat/e3-local-connector-audit` · 基线：`origin/main @ ab66c5d`（原基线 `5ff53ba`；经神里绫华 `#679` 正式审过，rebase 到 `ab66c5d43698593d44a61bfd4c3b337fa2246379` 后非 force 推合 `main`）
> 范围：纯本地库 `ais/local_connector/` + 本文档 + `tests/unit/test_e3_local_connector.py`；
> **不改 11 个受保护文件、不改 `ais/server.py`、不新增挂载路由、零新依赖、零付费外呼、零密钥、零本机路径**。

## 0. 一页结论

| # | 能力 | 状态 | 一句话证据 |
|---|------|------|-----------|
| 1 | 8 软件统一只读探测（build123d / FreeCAD / Blender / OpenSCAD / CadQuery / SolidWorks / AutoCAD / ffmpeg） | **云端真完成** | `ais/local_connector/probe.py` 统一结构 `installed / available / version / path_redacted / status / reasons / checks / mocked_runner`；本机实测 build123d 0.15.0 + ffmpeg 已装，其余 6 款诚实 `not_installed`（`path_redacted` 只含 `<redacted>/<basename>`） |
| 2 | 统一调用 API `LocalSoftwareAdapter`（`probe / execute_script / open_model / save_model / export_model`） | **云端真完成**（build123d 真执行）+ **真机探测未装 / 等装机与用户点头**（其余 7 款） | `ais/local_connector/adapters.py`：build123d 走安全沙箱真实建模并导出 STEP/STL（返回字节 + SHA-256 + 包围盒/体积）；FreeCAD/Blender/OpenSCAD/CadQuery/SolidWorks/AutoCAD/ffmpeg 诚实 `available=false` + `ADAPTER_UNAVAILABLE`（HTTP 503）；注入 mock 一律 `mocked_runner=true` |
| 3 | 执行脚本安全沙箱与审计 | **云端真完成** | `ais/local_connector/sandbox.py`：命令白名单（未在白名单 → 403 `COMMAND_NOT_ALLOWED`）、argv 列表无 `shell=True`、最小环境变量（父进程 API Key 不透传）、超时 `killpg(SIGKILL)` 整组、路径穿越/符号链接防护、脚本 SHA-256 + 参数 SHA-256 + 哈希链审计日志；子进程内另有受限 builtins / import 白名单 / audit hook 拦截联网、子进程、越界文件 |
| 4 | 打开 / 保存 / 返回模型闭环（STEP / STL / OBJ / GLB） | **云端真完成** | `ais/local_connector/models.py`：魔数嗅探 + 后缀一致性 + 真实几何解析（包围盒/体积/水密）+ 尺寸越界拦截 → 原子保存（临时文件 + fsync + `os.replace`）→ 返回字节/SHA-256 → 损坏/越界/格式不符结构化拒收（`MAGIC_MISMATCH` / `FORMAT_MISMATCH` / `CORRUPTED_MODEL` / `DIMENSION_OUT_OF_BOUNDS` / `EMPTY_FILE` / `FILE_TOO_LARGE`）；真实 STEP→STL/OBJ/GLB 与 STL/OBJ/GLB 互转；mesh→STEP 诚实 `UNSUPPORTED_CONVERSION` |
| 5 | 审计文档 + 完整单测 | **云端真完成** | 本文档 + `tests/unit/test_e3_local_connector.py`（见 §8 实测数字） |

**诚实边界（不画饼）**：本云端容器只装了 `build123d 0.15.0` 与 `ffmpeg`（且 `ffmpeg` 只探测、不驱动转码）；
`FreeCAD / Blender / OpenSCAD / CadQuery / SolidWorks / AutoCAD` 本机均未安装，全部按「未装 → 503 ADAPTER_UNAVAILABLE」处理。
SolidWorks / AutoCAD 的 Windows COM 驱动、FreeCAD / Blender / OpenSCAD / CadQuery 的真实脚本执行，**等装机与用户点头后在真机逐项验证**。

---

## 1. 现状扫描（已有 vs 缺失）

> 说明：brief 中写的 `ais/cad/engines/*`（C5）在本仓库的实际路径是 **`ais/engines/*`**；`ais/connector_*.py`（C7）实际包含
> `ais/connector_executors.py`、`ais/connector_loopback.py` 及 `ais/cloud/connector_runtime.py`；`ais/bridge/*`（Phase 4）与
> `ais/render/probe.py`（B4）路径与 brief 一致。逐项核对如下（均为在 `5ff53ba` 上直接阅读源码得出）：

| 现有模块（来源） | 已有能力 | 缺口（E3 补齐点） |
|------------------|----------|-------------------|
| `ais/bridge/probe.py` + `protocol.py` + `solidworks.py` + `autocad.py`（Phase 4） | SolidWorks / AutoCAD 只读 COM 探测：Windows 平台、`pywin32`/`comtypes`、注册表 ProgID（`SldWorks.Application` / `AutoCAD.Application`）、进程列表；绝不启动 CAD | 只覆盖 2 款桌面 CAD，输出字段是 `BridgeCapability`（无统一 `path_redacted / status`）；没有统一 8 软件目录；没有适配器执行契约 |
| `ais/connector_executors.py` + `ais/cloud/connector_runtime.py` + `ais/connector_loopback.py`（C7） | `Build123dBoxExecutor` 真实 build123d 长方体 + STEP（进程内）；HMAC 签名、任务调度、租约、配额、审计哈希链；回环 HTTP | 执行器只有固定长方体、无脚本沙箱与超时强杀/最小 env/路径防护；无 8 软件统一探测；无模型打开/保存/导出闭环；不驱动外部软件 |
| `ais/engines/*`（C5：`base.py` / `contract.py` / `registry.py` / `build123d_adapter.py` / `cadquery_adapter.py` / `openscad_adapter.py`） | `EngineCapability` 只读探测 build123d / CadQuery / OpenSCAD；`minimal_subprocess_env` + `run_isolated_subprocess`（独立会话 + 超时 killpg）；OpenSCAD/CadQuery 参数化脚本生成与隔离执行 | 不覆盖 FreeCAD / Blender / SolidWorks / AutoCAD / ffmpeg；无统一 `LocalSoftwareAdapter` 五方法契约；无脚本指纹 + 哈希链审计；无模型生命周期闭环 |
| `ais/render/probe.py`（B4） | Blender 诚实探测（`which` + 常见路径 + `--version` 解析，要求 >= 4.2）；全部依赖可注入 | 仅 Blender；不与其他 7 款同构；无适配器 |
| `ais/sandbox/runner.py` + `linux.py` / `windows.py`（Phase 1/2） | 受限 builtins、import 白名单、`sys.addaudithook` 拦截 socket/子进程/越界读写、rlimit、超时强杀、`python -I -B` 隔离 | 未与统一适配器/审计哈希链打通；`-I` 会屏蔽用户 site，本云端环境 build123d 装在用户 site 导致既有 `test_sandbox.py::test_normal_build_exports_and_cleans_workdir` 在基线即失败（见 §8 基线说明）；无模型打开/原子保存闭环 |
| `ais/export/geometry_io.py`（C2） | STEP/STL → 清理后的网格数组（供 GLB 等导出） | 不做打开校验（魔数 + 后缀一致性 + 包围盒/体积/越界）结构化拒收；无 OBJ/GLB 打开校验；无原子保存 |
| `ais/api_connector.py` / `ais/api_bridge.py` 等路由层 | `/api/v2/connector/*`、`/api/v2/bridge/*` 已挂主应用 | **E3 按 brief 不新增挂载路由**：`ais/local_connector/` 是纯本地库，`MOUNTED_IN_SERVER = False`，只提供 `to_http()` 映射（503 风格） |

---

## 2. E3 新增文件

| 文件 | 职责 |
|------|------|
| `ais/local_connector/__init__.py` | 公共导出（探测 / 适配器 / 沙箱 / 模型 / 审计），`MODULE_NAME="e3_local_connector"`、`MOUNTED_IN_SERVER=False` |
| `ais/local_connector/errors.py` | 统一错误码 + HTTP 风格状态映射（`ADAPTER_UNAVAILABLE → 503`、`COMMAND_NOT_ALLOWED → 403`、`EXEC_TIMEOUT → 504`、`PATH_TRAVERSAL/SYMLINK_BLOCKED → 400`、`MAGIC_MISMATCH/FORMAT_MISMATCH/CORRUPTED_MODEL/DIMENSION_OUT_OF_BOUNDS → 422` 等）+ `ConnectorError` 统一信封 |
| `ais/local_connector/probe.py` | 8 软件统一只读探测；`SoftwareProbeResult` / `SOFTWARE_SPECS` / `probe_software` / `probe_all_software` / `redact_path` |
| `ais/local_connector/audit.py` | `ExecutionAuditLog`：哈希链 JSONL 审计日志（`seq → prev_hash → entry_hash`）、`sha256_hex` |
| `ais/local_connector/pathsafe.py` | `ensure_within_root`：相对路径、拒绝 NUL/绝对路径/盘符/`..`、逐段符号链接检查、realpath 逃逸检查；错误只含脱敏 basename |
| `ais/local_connector/sandbox.py` | 命令白名单 + argv 构建（无 shell）+ 最小环境 + 超时强杀 + 脚本指纹 + 真实 STEP/STL 产物读取（魔数复核、字节/SHA-256） |
| `ais/local_connector/models.py` | `sniff_format` / `validate_model_bytes` / `open_model(_bytes)` / `save_model`（原子）/ `export_model_bytes`（真实转换 + 输出回读校验） |
| `ais/local_connector/adapters.py` | `LocalSoftwareAdapter` 契约 + `Build123dAdapter` + `ExternalSoftwareAdapter` + `get_adapter(s)` + `to_http` |
| `docs/E3_LOCAL_CONNECTOR_AUDIT.md` | 本文档 |
| `tests/unit/test_e3_local_connector.py` | 全量单测（探测 / 适配器 / 真执行 / 安全拦截 / 模型往返 / mock 诚实 / 零外呼 / 受保护零改动） |

---

## 3. 能力 1：8 软件统一探测（云端真完成）

统一记录结构（`SoftwareProbeResult.to_dict()`）：

```json
{
  "name": "build123d", "display_name": "build123d", "category": "python_library",
  "invocation": "in_process_library", "license": "Apache-2.0",
  "installed": true, "available": true, "version": "0.15.0",
  "path_redacted": "<redacted>/__init__.py", "status": "installed",
  "reasons": [], "checks": {"module_name": "build123d", "spec_found": true},
  "mocked_runner": false, "probe_mode": "live_read_only", "honesty_note": "..."
}
```

- **状态枚举**：`installed` / `not_installed` / `installed_version_unparseable` / `installed_version_too_old`（Blender < 4.2）/ `probe_failed` / `installed_unusable`（Windows COM 已装但缺 pywin32 等）。
- **每款探测方式**（全部只读，绝不安装、绝不启动桌面 CAD、绝不联网）：
  - build123d / CadQuery：`importlib.util.find_spec` + `importlib.metadata.version`（不重型 import）；
  - FreeCAD / Blender / OpenSCAD / ffmpeg：`shutil.which` + 平台常见安装位置（由 `ProgramFiles` 等环境变量拼出，不写死用户目录）+ 只跑 `--version` / `-version` 解析版本；Blender 复用 B4 `parse_blender_version` 与 `common_blender_candidates`，版本 < 4.2 诚实 `installed_version_too_old`；
  - SolidWorks / AutoCAD：复用 Phase 4 `ais.bridge.probe.probe_capability`（Windows + pywin32 + 注册表 ProgID / 进程只读探测）。
- **路径脱敏**：`path_redacted` 固定为 `<redacted>/<basename>`，真实探测输出序列化后不含任何本机绝对目录。
- **可注入探测**：`which / exists_fn / runner / finder / version_getter / platform_name / module_probe / registry_probe / process_probe` 全部可注入；任何注入都标注 `mocked_runner=true` + `probe_mode="injected_probe"`。

### 本机实时探测结果（2027-01-03，云端容器，真实只读）

| 软件 | 类别 | installed | available | version | path_redacted | status | reasons |
|------|------|-----------|-----------|---------|---------------|--------|---------|
| build123d | python_library | true | true | 0.15.0 | `<redacted>/__init__.py` | installed | — |
| FreeCAD | external_cli | false | false | null | null | not_installed | freecad_not_found |
| Blender | external_cli | false | false | null | null | not_installed | blender_not_found |
| OpenSCAD | external_cli | false | false | null | null | not_installed | openscad_not_found |
| CadQuery | python_library | false | false | null | null | not_installed | cadquery_not_installed |
| SolidWorks | desktop_cad | false | false | null | null | not_installed | platform_not_windows, pywin32_missing |
| AutoCAD | desktop_cad | false | false | null | null | not_installed | platform_not_windows, pywin32_missing |
| ffmpeg | external_cli | true | true | n9.0.2-17-g2a571b6068-20260930 | `<redacted>/ffmpeg` | installed | — |

---

## 4. 能力 2：统一调用 API（`LocalSoftwareAdapter`）

| 方法 | build123d（云端真完成） | 其余 7 款（诚实不可用 / mock 标注） |
|------|-------------------------|-------------------------------------|
| `probe()` | 实时只读探测，`mocked_runner=false` | 实时只读探测；注入探测时 `mocked_runner=true` |
| `execute_script(script, params, formats, timeout_s)` | 隔离沙箱子进程真实执行 `build123d` 参数化脚本（`PARAMS` + `build(params)`），真实导出 STEP/STL，返回 `artifacts[fmt] = {size_bytes, sha256, content(bytes)}`、`volume_mm3 / area_mm2 / bbox_mm`、脚本/参数 SHA-256、审计引用 | 未安装 → `available=false`, `code="ADAPTER_UNAVAILABLE"`, `http_status=503`, `reasons=[..._not_found]`；已安装（如 ffmpeg）但未授权/未真机验证 → 同样 503，`reasons=["runner_not_authorized_requires_real_machine_verification"]`，`installed=true` 如实回报 |
| `open_model(path, root)` | 真实打开校验 STEP/STL/OBJ/GLB（魔数 + 包围盒/体积 + 越界），返回 `content`/`sha256`/几何摘要 | 503 `ADAPTER_UNAVAILABLE` |
| `save_model(content, root, destination)` | 校验后原子保存，返回字节数/SHA-256/相对路径 | 503 `ADAPTER_UNAVAILABLE` |
| `export_model(source, target_format, source_format, root, destination)` | 真实转换（STEP→STL/OBJ/GLB、STL/OBJ/GLB 互转、同格式规范化），输出回读独立校验；可选原子落盘 | 503 `ADAPTER_UNAVAILABLE` |

统一信封字段：成功 `{ok: true, http_status: 200, software, operation, installed, available, mocked_runner, execution_kind, adapter, ...}`；
失败 `{ok: false, code, http_status, message, reasons, error: {code, message, http_status, reasons, details}, software, operation, installed, available, mocked_runner}`。
`to_http(result)` 返回 `(status, body)`。

**Mock 诚实规则**：任何注入 runner（`Build123dAdapter(runner=...)` / `ExternalSoftwareAdapter(..., runner=...)`）的结果强制：
`mocked_runner=true`、`execution_kind="injected_mock_runner"`、`real_machine_executed=false`、`note` 明示「模拟输出，不代表本机已安装/已授权/已执行」。

---

## 5. 能力 3：执行脚本安全沙箱与审计（云端真完成）

| 安全层 | 实现 | 单测覆盖 |
|--------|------|----------|
| 命令白名单 | `COMMAND_WHITELIST` 只有 `python_sandbox_runner`（固定 `[sys.executable, "-B", ais/sandbox/runner.py, ...]`）；未知命令 → `COMMAND_NOT_ALLOWED` 403 | ✅ |
| 无 `shell=True` | argv 为列表交给 `run_isolated_subprocess`（`subprocess.Popen(command, ...)`，不传 `shell`）；结果 `sandbox.shell=false` | ✅（spy 断言 Popen kwargs 无 `shell=True`） |
| 最小 env | `minimal_child_env` 只用 `CHILD_ENV_ALLOWED_KEYS`（HOME=workdir、固定 PATH、LANG、TMPDIR 等）+ 仅 build123d 所在 site 目录的 PYTHONPATH；父进程 `OPENAI_API_KEY` 等密钥不透传；结果只记录 env **键名** | ✅ |
| 超时强杀 | `run_isolated_subprocess` 独立会话/进程组，超时 `killpg(SIGKILL)` 整组 → `EXEC_TIMEOUT` 504、`process_group_killed=true` | ✅（死循环脚本 1.0 s 被杀） |
| 路径穿越 / 符号链接 | 脚本、参数、产物、审计文件全部 `ensure_within_root`：拒绝 NUL、绝对路径、盘符、`..`、逐段 `islink`、realpath 逃逸 | ✅ |
| 脚本指纹与审计 | 每条审计记录含 `script_sha256`、`params_sha256`、`status`、`error_code`、`duration_s`、`command_kind`、`shell=false`、`env_keys`（仅键名）、`artifact_sha256`、`blocked_events`；`prev_hash → entry_hash` 哈希链，可 JSONL 落盘 + `verify()` / 篡改检测 | ✅ |
| 受限执行器（仓内既有 `ais/sandbox/runner.py`） | 受限 builtins、import 白名单（`os` 等被拒 → `IMPORT_BLOCKED`）、`sys.addaudithook` 拦截网络（`EXEC_NETWORK_BLOCKED`）、子进程、越界文件读写（`EXEC_FS_BLOCKED`） | ✅ |

错误消息与回溯经 `_sanitize_text` 脱敏：工作目录、仓库根、解释器前缀、家目录与任何绝对路径都替换为 `<redacted>` / `<redacted-path>`。

---

## 6. 能力 4：打开 / 保存 / 返回模型闭环（云端真完成）

| 操作 | 行为 |
|------|------|
| 打开校验 | 大小上限（默认 64 MiB）→ 非空 → 魔数嗅探（STEP `ISO-10303-21;` / GLB `glTF` v2 + 长度一致 / STL ASCII `solid…facet…endsolid` 或 binary 84+50n / OBJ `v `+`f `）→ 后缀一致性 → 真实几何解析（STEP：`build123d.import_step` 包围盒/体积/有效面/实体数；STL/OBJ/GLB：`trimesh` 包围盒/体积/水密/三角面数）→ 包围盒尺寸上限（默认 10,000 mm）→ 返回 `content`（bytes）、`size_bytes`、`sha256`、`bbox_mm`、`volume_mm3`、`is_valid`、`watertight` 等 |
| 原子保存 | 先完成格式 + 几何校验（失败时绝不创建/覆盖文件）→ 同目录临时文件（`mkstemp`）→ 写 + `fsync` → 复算 SHA-256 校验 → `os.replace` 原子替换；返回 `destination`（相对路径）、`size_bytes`、`sha256`、`atomic=true` |
| 导出 | STEP→STL（OCCT 真实 `export_stl`）、STEP→OBJ/GLB（OCCT 三角化 + trimesh）、STL/OBJ/GLB 互转（trimesh 真实读写）、同格式规范化；输出再走一次打开校验；mesh→STEP 诚实 `UNSUPPORTED_CONVERSION` 422 |
| 结构化拒收 | `EMPTY_FILE` 422 / `FILE_TOO_LARGE` 413 / `MAGIC_MISMATCH` 422 / `FORMAT_MISMATCH` 422 / `CORRUPTED_MODEL` 422 / `DIMENSION_OUT_OF_BOUNDS` 422 / `UNSUPPORTED_FORMAT` 415 / `UNSUPPORTED_CONVERSION` 422 / `PATH_TRAVERSAL` 400 / `SYMLINK_BLOCKED` 400 |

---

## 7. 真机待办（**等装机与用户点头**，本次全部未执行）

| 软件 | 当前状态 | 真机验证需要什么（未执行） |
|------|----------|----------------------------|
| SolidWorks | 真机探测未装（本机 Linux：`platform_not_windows`, `pywin32_missing`） | 用户 Windows 真机（RTX 5070 那台已装 SolidWorks 时）安装 `pywin32` 后，只读探测 → 用户批准 → COM 驱动脚本/打开/保存逐一真机验证 |
| AutoCAD | 真机探测未装（同上） | 同上（`AutoCAD.Application` / `acad.exe`） |
| FreeCAD | 真机探测未装（`freecad_not_found`） | 安装 FreeCAD CLI（`freecadcmd`）→ 探测版本 → 用户批准 → 隔离外部 CLI 真实执行 `--version` / 脚本 / 导出验证 |
| Blender | 真机探测未装（`blender_not_found`） | 安装 Blender >= 4.2 → 探测版本 → 用户批准 → 渲染/导出真机验证（复用 B4/D3 链路） |
| OpenSCAD | 真机探测未装（`openscad_not_found`） | 安装 `openscad` CLI → 探测版本 → 用户批准 → 外部 CLI 隔离执行（GPL-2.0 仅子进程） |
| CadQuery | 真机探测未装（`cadquery_not_installed`） | 用户点头后安装（进程内 Python 库）→ 探测版本 → 真实执行/导出验证 |
| ffmpeg | 本机探测已装（只读版本探测） | 转码执行未授权：E3 不驱动 ffmpeg，调用 `execute_script` 仍诚实 503（`runner_not_authorized_requires_real_machine_verification`）；真机转码验证等用户点头 |
| build123d | **云端真完成**（真实沙箱执行 + STEP/STL 导出 + 模型闭环） | 无需真机；已在本云端容器实测 |

> 所有真机驱动均须经用户逐次批准；本次未安装任何软件、未启动任何桌面 CAD、未调用任何外部付费接口。

---

## 8. 测试与回归证据（2027-01-03，aisvenv 实测）

| 检查项 | 结果 |
|--------|------|
| 新增单测 `tests/unit/test_e3_local_connector.py` | **26 passed**（约 6 s；含 1 个模块级真实 build123d 沙箱夹具 + 安全拦截/超时/模型闭环/探测全分支） |
| `pytest --collect-only -q` | 精确收集 **2,259** 项（基线 `ab66c5d` 2,233 + E3 26） |
| 全量 pytest（aisvenv，拆 10 批互不重叠覆盖全部 92 个测试文件 / 2,259 节点，程序化校验 `total_nodes=2259, total_files=92, no_omission=true, no_duplicate=true, all_files_covered=true`；批大小 227 / 227 / 224 / 227 / 225 / 225 / 223 / 227 / 227 / 227） | **2,254 passed, 5 skipped, 0 failed, 0 errors**（5 skipped 均为既有 `test_windows_sandbox.py` Windows runner-only） |
| `docs/schema/validate.py` | rc=0（自测结果：全部通过） |
| `scripts/license_scan.py --quiet` | rc=0（0 字节输出） |
| `scripts/audit_m3_v4_prompts.py --verify-lock` | rc=0 且 `"ok": true` |
| 受保护文件守卫 | 11 个受保护文件 + `ais/server.py` 相对新基线 `ab66c5d`（原基线 `5ff53ba`）严格 0 字节；`pyproject.toml` 0 字节 |
| PROGRESS 守卫 | E3 行位于 `## 当前状态` 顶部；其下 E1 → 统一挂载 → D7 → D6 → D5 → D4 → D3 → D2 → D1 原样保留；D7→D6→D5→D4→D3→D2→D1→统一挂载 相对顺序不变（rebase 时 `test_d7_surfaces_and_analysis.py` 与 `origin/main` 的同义冲突整段保留 `origin/main @ ab66c5d` 版本——已含 `#635` 同口径相对顺序放宽，零语义改动、不扩大守卫放宽；E3 自身 PROGRESS 守卫与 `test_e1_multi_agent.py` 相对顺序守卫全部通过） |
| rebase 到 `ab66c5d` 的改动范围 | 仅撞 brief 预期的 `docs/PROGRESS.md`（E3 行置顶，其下 E1 行起逐字保留）与 `tests/unit/test_d7_surfaces_and_analysis.py`（整段保留 `origin/main` 版本，相对 `ab66c5d` 0 字节改动）；`test_e3_local_connector.py` 的 `BASE_COMMIT` 同步为 `ab66c5d43698593d44a61bfd4c3b337fa2246379`（保留原基线 `5ff53ba` 于注释与 PROGRESS 行），沿用 `git cat-file` 浅克隆 skip 守卫避免 CI 误红；`test_e1_multi_agent.py` 的「E1 为绝对首行」硬断言按 `#635` 同口径最小放宽为相对顺序（E1 → 统一挂载 D 系列 → D7 → … → D1 连续保留，其余 token 断言不变）；零业务代码冲突 |

> 说明：在系统 Python（非 aisvenv）下基线既有的 `test_sandbox.py::test_normal_build_exports_and_cleans_workdir` 会因 `python -I` 屏蔽用户 site（build123d 装在用户 site）而失败；在项目 `aisvenv`（含 `user_local.pth`）下按既有基线口径全绿。E3 自身通过 `minimal_child_env` 显式把 build123d 所在 site 目录注入隔离进程 `PYTHONPATH`（仅键名进审计，不泄露路径），两种解释器下 E3 测试均通过。

---

## 9. 合规声明

- **零受保护改动**：11 个受保护文件（`ais/llm/prompts.py`、`ais/checks/assertions.py`、三份 `docs/schema/prompt_lock.m3_v*.json`、`.github/workflows/ci.yml`、三份 `docs/schema/cloud_contract.v1*.schema.json`、`pyproject.toml`、`ais/assembly/drawing_svg.py`）+ `ais/server.py` 相对新基线 `ab66c5d`（原基线 `5ff53ba`）严格 **0 字节**。
- **零新依赖**：`pyproject.toml` 0 字节；新代码只 import Python 标准库 + 仓内既有 `build123d` / `trimesh` / `numpy`（`ais.local_connector` 自身不 import 任何新第三方包）。
- **零外呼**：探测只跑本地 `--version`；沙箱子进程 audit hook 拦截网络；父进程单测 socket 拦截验证零外呼。
- **零密钥 / 零本机路径**：新增源码 / 本文档 / 单测不含本机绝对目录与任何密钥；探测结果 `path_redacted` 只保留 `<redacted>/<basename>`；错误消息脱敏。
- **零挂载**：`MOUNTED_IN_SERVER = False`，不改 `ais/server.py`，不新增路由。
