# 参与贡献（CONTRIBUTING）

感谢你愿意改进 AI Design Studio。本项目坚持两条底线：**诚实**（不伪造基准分、不假装接了外部服务）与**许可证干净**（主仓 Apache-2.0，不引入 GPL/AGPL 强传染代码）。

## 1. 开发环境

```bash
python3.12 -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
python -m pytest -q
```

要求 Python 3.12+。核心引擎锁定 `build123d==0.15.*` 与 `nanocct==8.0.*`；不要随意升级/放宽。开发前请先读 [`docs/PROGRESS.md`](./docs/PROGRESS.md)，收工前更新它（已完成 / 未完成 / 已知问题 / 下一步）。

## 2. 分支与提交规范

- 从 `main` 切出短生命周期分支，命名形如 `feat/<scope>`、`fix/<scope>`、`docs/<scope>`、`test/<scope>`。
- 一次提交只做一件事；提交信息采用 Conventional Commits 风格并写清范围与事实：
  - `feat(d2): ...`、`fix(webui): ...`、`test(d6): ...`、`docs(api): ...`
- 提交信息与文档中**不要出现本机绝对路径**（如个人主目录）或任何密钥。
- 合并前保持历史可读，优先 rebase 到最新 `main`，避免无意义的 merge 噪音。

## 3. Pull Request 流程

1. 描述动机、改动范围、验证命令与**实际结果**（贴原始计数，如 `2083 passed, 5 skipped`）。
2. 注明涉及的路由 / 模块 / 文档是否同步更新（`docs/PROGRESS.md`、`docs/API.md` 等）。
3. 确认新增行为有对应自动化测试；新增接口不得破坏既有 OpenAPI 路由唯一性。
4. 维护者审阅通过后合入；CI 三个 job 全绿才算可合。

## 4. 测试与门禁

本地提交前请至少跑完：

```bash
python -m pytest -q
python docs/schema/validate.py
python scripts/license_scan.py --quiet
python scripts/audit_m3_v4_prompts.py --verify-lock
```

CI（`.github/workflows/ci.yml`）包含三个 job：

| Job | 内容 |
|---|---|
| `test-and-compliance`（ubuntu） | PartSpec Schema 校验、许可证扫描 + SBOM、全量 pytest |
| `freecad-a3`（ubuntu） | 锁定版 FreeCAD 无头对账（包围盒 ≤0.01 mm、体积 ≤0.1%、实体数严格相等） |
| `windows-appcontainer-spike`（Windows runner） | Windows AppContainer + Job Object 隔离 spike |

### 受保护文件与红线

以下方面属于项目红线，改动前请在 Issue 里先讨论并取得维护者明确同意：

- **受保护文件（11 protected files）**：`ais/llm/prompts.py`、`ais/checks/assertions.py`、`docs/schema/prompt_lock.m3_v2.json`、`docs/schema/prompt_lock.m3_v3.json`、`docs/schema/prompt_lock.m3_v4.json`、`.github/workflows/ci.yml`、`docs/schema/cloud_contract.v1.schema.json`、`docs/schema/cloud_contract.v1_1.schema.json`、`docs/schema/cloud_contract.v1_2.schema.json`、`pyproject.toml`、`ais/assembly/drawing_svg.py`。
  - 一般功能 PR 不应改动它们；若确需修改，请单独提交并说明理由，同时更新相关哈希锁（`scripts/audit_m3_v4_prompts.py --verify-lock` 必须仍为 `ok=true`）。
  - `pyproject.toml` 默认**零新依赖**：新增依赖需先过许可证审查（禁止 GPL/AGPL 强传染），并同步 `THIRD_PARTY_NOTICES.md` 与 `scripts/license_scan.py`。
- **不伪造结果**：基准分、通过率、外部服务连通性必须来自真实运行；未执行的能力一律如实标 `unavailable` / `not_executed` / `dry-run`。
- **零外呼默认**：新增测试不得访问外网；需要联网的能力必须默认关闭（fail-closed），并用显式开关开启。
- **密钥与隐私**：不得提交 `.env`、API Key、Token、个人路径或真实邮箱；详见 [`SECURITY.md`](./SECURITY.md)。
- **许可证边界**：不复制或链接 GPL/AGPL 代码（OpenSCAD 仅允许外部 CLI 子进程边界），不捆绑非商用模型权重，不支持 DWG 写入。

## 5. 代码与文档风格

- Python 3.12 类型标注（`from __future__ import annotations`），标准库优先，保持模块 docstring 诚实说明边界。
- 注释与文档以简体中文为主、关键术语保留英文；新增公开环境变量必须同步 `.env.example` 与 `docs/API.md`（如涉及路由）。
- 新路由挂进主应用后，请重新生成并核对 `docs/API.md` 的路由清单。

## 6. 许可协议

提交贡献即表示你同意以 **Apache License 2.0** 许可你的贡献，并确认你有权按该许可提交这些代码与文档。请勿提交版权不明或与 Apache-2.0 不兼容的代码。第三方声明统一记录在 [`THIRD_PARTY_NOTICES.md`](./THIRD_PARTY_NOTICES.md)。
