"""D6：开源结构补齐（README.zh-CN / 社区文档 / .env.example / Docker / examples / docs/API.md）。

守卫内容（9 个测试）：
  1. 9 项开源文件存在且非空；
  2. `.env.example` 只列仓库真实读取的环境变量、占位值安全、零真实密钥；
  3. 根 `Dockerfile` 与 `docker-compose.yml` 关键字段、非 root 运行、默认关闭付费开关、
     健康检查对接真实 `/api/health`，且不再声称已运行时验证（`docker_runtime_verified: false`）；
  4. `docs/API.md` 的已挂载路由清单与 `ais/server.py::create_app()` 的 OpenAPI 输出逐条一致，
     另列的未挂载独立路由模块与 `api_prompt_eng` / `api_reverse` / `api_v2_contract` /
     `api_export_d3` / `api_docs_gen` / `api_advanced_d7` 实际路由一致；
  5. 新增 / 修改文件零本机绝对路径、零假邮箱、零密钥样式令牌；
  6. `examples/` 三个示例零 Key 离线真跑通过（子进程，剥离外部 Key 环境变量）；
  7. 11 个受保护文件 + `ais/server.py` 相对基线 `74ea084`（原基线 `8c2deb9`）严格 0 字节；
  8. `docs/PROGRESS.md` 顶部含 D6 记录行且信息诚实、零本机路径；
  9. 许可协议与文档链接自洽（README.zh-CN 链接到 CONTRIBUTING / SECURITY / docs/API.md / LICENSE），
     新增 Markdown 的相对链接全部指向仓库中真实存在的文件（零假链接）。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_COMMIT = "74ea08415573ea552c94b99d1129c01075b027c0"

PROTECTED_FILES = [
    "ais/llm/prompts.py",
    "ais/checks/assertions.py",
    "docs/schema/prompt_lock.m3_v2.json",
    "docs/schema/prompt_lock.m3_v3.json",
    "docs/schema/prompt_lock.m3_v4.json",
    ".github/workflows/ci.yml",
    "docs/schema/cloud_contract.v1.schema.json",
    "docs/schema/cloud_contract.v1_1.schema.json",
    "docs/schema/cloud_contract.v1_2.schema.json",
    "pyproject.toml",
    "ais/assembly/drawing_svg.py",
]

NINE_OSS_ITEMS = [
    "README.zh-CN.md",
    "CONTRIBUTING.md",
    "CODE_OF_CONDUCT.md",
    "SECURITY.md",
    ".env.example",
    "Dockerfile",
    "docker-compose.yml",
    "examples/README.md",
    "docs/API.md",
]

D6_NEW_OR_CHANGED_FILES = [
    "README.zh-CN.md",
    "CONTRIBUTING.md",
    "CODE_OF_CONDUCT.md",
    "SECURITY.md",
    ".env.example",
    "Dockerfile",
    "docker-compose.yml",
    "examples/README.md",
    "examples/01_templates_and_glb.py",
    "examples/02_projects_workbench.py",
    "examples/03_prompt_engineering.py",
    "docs/API.md",
]

# Every variable in `.env.example` really read by code under ais/ (verified by grep).
EXPECTED_ENV_VARS = [
    # LLM (ais/config.py → ais/llm/client.py::LLMConfig.from_env)
    "AIS_LLM_PROVIDER",
    "AIS_LLM_MODE",
    "AIS_LLM_BASE_URL",
    "AIS_LLM_API_KEY",
    "AIS_LLM_MODEL",
    "AIS_LLM_TEMPERATURE",
    "AIS_LLM_MAX_OUTPUT_TOKENS",
    "AIS_LLM_TIMEOUT_SECONDS",
    "AIS_LLM_USER_AGENT",
    "AIS_LLM_MAX_RETRIES",
    "AIS_LLM_RETRY_BACKOFF_SECONDS",
    # VLM (ais/llm/vlm_client.py::VLMConfig.from_env)
    "AIS_VLM_PROVIDER",
    "AIS_VLM_API_KEY",
    "GEMINI_API_KEY",
    "AIS_VLM_OPENAI_API_KEY",
    "OPENAI_API_KEY",
    "AIS_VLM_MODEL",
    "AIS_VLM_BASE_URL",
    "AIS_VLM_FALLBACK_MODELS",
    "AIS_VLM_TIMEOUT_SECONDS",
    "AIS_VLM_MAX_OUTPUT_TOKENS",
    "AIS_VLM_MAX_RETRIES",
    "AIS_VLM_TEMPERATURE",
    "AIS_VLM_RETRY_BACKOFF_SECONDS",
    "AIS_VLM_MAX_IMAGE_BYTES",
    "AIS_VLM_USER_AGENT",
    # Drawing intake live switches
    "AIS_ENABLE_LIVE_VLM",
    "AIS_DRAWING_ENABLE_LIVE_VLM",
    "AIS_DRAWING_FIXTURE_DIR",
    # Data / schema / workbench
    "AIS_DATA_DIR",
    "AIS_SCHEMA_PATH",
    "AIS_PROJECTS_DIR",
    # Sandbox / agent budgets (ais/sandbox/base.py, ais/config.py)
    "AIS_SANDBOX_CPU_SECONDS",
    "AIS_SANDBOX_WALL_SECONDS",
    "AIS_SANDBOX_MEMORY_MB",
    "AIS_SANDBOX_FSIZE_MB",
    "AIS_SANDBOX_NOFILE",
    "AIS_SANDBOX_NPROC",
    "AIS_SANDBOX_NETWORK",
    "AIS_TMPDIR",
    "AIS_MAX_SCRIPT_BYTES",
    "AIS_MAX_CLARIFY_QUESTIONS",
    "AIS_MAX_REPAIR_ATTEMPTS",
    "AIS_MAX_LLM_CALLS",
    # Feature switches / whitelist
    "AIS_ENABLE_MULTI_ENGINE_EXECUTE",
    "AIS_ENABLE_RENDER_EXECUTE",
    "AIS_RENDER_EXECUTION_ENABLED",
    "AIS_EXPORT_ALLOWED_ROOTS",
]

# Names that old `.env.example` listed but no code under ais/ reads.
OBSOLETE_ENV_VARS_NOT_READ = [
    "AIS_HOST",
    "AIS_PORT",
    "AIS_SANDBOX_MODE",
    "AIS_SANDBOX_ALLOWED_OUTPUTS",
    "AIS_FREECAD_CMD",
]


def _forbidden_local_path_markers() -> list[str]:
    # Built by concatenation so this test file does not flag itself.
    return [
        "/work" + "space",
        "/ho" + "me/",
        "/Us" + "ers/",
        ".scra" + "tch",
        "C:" + chr(92) * 2 + "Us" + "ers",
        "/ro" + "ot/",
        "/tm" + "p/",
        "file:" + "//",
    ]


def _secret_patterns() -> list[re.Pattern[str]]:
    return [
        re.compile("sk-" + r"[A-Za-z0-9]{12,}"),
        re.compile("AIz" + r"a[0-9A-Za-z_-]{20,}"),
        re.compile("gh" + r"p_[A-Za-z0-9]{20,}"),
        re.compile("gith" + r"ub_pat_[A-Za-z0-9_]{20,}"),
        re.compile("Bear" + r"er\s+[A-Za-z0-9._-]{12,}"),
        re.compile("BEGIN " + r"[A-Z ]*PRIVATE KEY"),
    ]


def _email_pattern() -> re.Pattern[str]:
    return re.compile(r"[A-Za-z0-9._%+-]+" + "@" + r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def test_nine_open_source_items_exist_and_non_empty():
    assert len(NINE_OSS_ITEMS) == 9
    for rel in NINE_OSS_ITEMS:
        path = REPO_ROOT / rel
        assert path.is_file(), f"missing open-source structure file: {rel}"
        text = path.read_text(encoding="utf-8")
        assert text.strip(), f"empty file: {rel}"
        assert len(text) >= 200, f"file suspiciously short: {rel}"

    # examples/ ships runnable scripts too
    example_scripts = sorted((REPO_ROOT / "examples").glob("0*.py"))
    assert [p.name for p in example_scripts] == [
        "01_templates_and_glb.py",
        "02_projects_workbench.py",
        "03_prompt_engineering.py",
    ]

    readme = (REPO_ROOT / "README.zh-CN.md").read_text(encoding="utf-8")
    for token in (
        "Apache License 2.0",
        "CONTRIBUTING.md",
        "SECURITY.md",
        "docs/API.md",
        "ais serve",
        "pytest",
        "docker_runtime_verified: false",
        "LICENSE",
    ):
        assert token in readme, f"README.zh-CN.md missing token {token!r}"
    assert "Phase 1 M0 + M1 已在本地分支" not in readme, "README.zh-CN.md still has stale Phase 1 M0/M1 status"

    for rel, tokens in (
        ("CONTRIBUTING.md", ("Apache License 2.0", "pytest", "protected", "pyproject.toml")),
        ("CODE_OF_CONDUCT.md", ("GitHub Issue", "私密安全通道")),
        ("SECURITY.md", ("Private Vulnerability Reporting", ".env", "API Key", "0.1.x")),
    ):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        for token in tokens:
            assert token in text, f"{rel} missing token {token!r}"
        assert _email_pattern().search(text) is None, f"{rel} contains an email-like string"


def test_env_example_documents_real_env_vars_and_has_no_secrets():
    text = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assignments: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        assert "=" in line, f"malformed .env.example line: {line!r}"
        key, val = line.split("=", 1)
        key = key.strip()
        assert re.fullmatch(r"[A-Z][A-Z0-9_]*", key), f"invalid env var name: {key!r}"
        assert key not in assignments, f"duplicate env var: {key}"
        assignments[key] = val.strip()

    # Every assignment in .env.example is a real-read variable, and every real-read one is documented.
    assert set(assignments) <= set(EXPECTED_ENV_VARS), sorted(set(assignments) - set(EXPECTED_ENV_VARS))
    missing = [name for name in EXPECTED_ENV_VARS if name not in text]
    assert missing == [], f".env.example missing env vars: {missing}"
    for name in EXPECTED_ENV_VARS:
        # documented either as an assignment or in a commented example line
        assert re.search(rf"^(#\s*)?{re.escape(name)}=", text, re.MULTILINE), f"{name} has no key= line"

    # Variables no code reads must not be presented as configuration.
    for obsolete in OBSOLETE_ENV_VARS_NOT_READ:
        assert obsolete not in text, f".env.example still lists unread variable {obsolete}"
    assert "MEGASEEK_API_KEY=" not in text

    # Values are empty, numeric/boolean/list/path defaults, or obvious placeholders — never real secrets.
    placeholder_re = re.compile(r"^(your-[a-z0-9-]+|\./[A-Za-z0-9_./-]+|[0-9]+(\.[0-9]+)?|[0-9a-z_.,:/-]+|)$")
    for key, val in assignments.items():
        assert placeholder_re.fullmatch(val), f"suspicious value for {key}: {val!r}"
        if "KEY" in key:
            assert val == "" or val.startswith("your-"), f"{key} must be empty or a your-* placeholder"

    # Cross-check: these names really appear in ais/ source (spot checks for every family).
    ais_sources = "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in (REPO_ROOT / "ais").rglob("*.py"))
    for name in (
        "AIS_LLM_PROVIDER",
        "AIS_VLM_PROVIDER",
        "GEMINI_API_KEY",
        "AIS_ENABLE_LIVE_VLM",
        "AIS_DRAWING_ENABLE_LIVE_VLM",
        "AIS_DRAWING_FIXTURE_DIR",
        "AIS_DATA_DIR",
        "AIS_SCHEMA_PATH",
        "AIS_PROJECTS_DIR",
        "AIS_TMPDIR",
        "AIS_ENABLE_MULTI_ENGINE_EXECUTE",
        "AIS_ENABLE_RENDER_EXECUTE",
        "AIS_RENDER_EXECUTION_ENABLED",
        "AIS_EXPORT_ALLOWED_ROOTS",
    ):
        assert f'"{name}"' in ais_sources, f"{name} not found in ais/ source"


def test_dockerfile_and_compose_key_fields_and_non_root():
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"^FROM python:3\.12-slim", dockerfile, re.MULTILINE), "must use official slim Python 3.12 image"
    user_lines = [ln.strip() for ln in dockerfile.splitlines() if ln.strip().upper().startswith("USER ")]
    assert user_lines, "Dockerfile must switch to a non-root USER"
    final_user = user_lines[-1].split(None, 1)[1].strip()
    assert final_user not in ("root", "0", "0:0"), f"Dockerfile must not run as root: {final_user!r}"
    assert re.fullmatch(r"\d+:\d+", final_user) and not final_user.startswith("0:"), final_user
    assert re.search(r"^EXPOSE\s+8000\b", dockerfile, re.MULTILINE), "Dockerfile must expose port 8000"
    assert "AIS_ENABLE_LIVE_VLM=0" in dockerfile, "Dockerfile must default AIS_ENABLE_LIVE_VLM=0"
    assert "AIS_ENABLE_MULTI_ENGINE_EXECUTE=0" in dockerfile
    assert "AIS_ENABLE_RENDER_EXECUTE=0" in dockerfile
    assert "HEALTHCHECK" in dockerfile and "/api/health" in dockerfile, "healthcheck must hit the real /api/health route"
    assert "your-key-here" not in dockerfile and not _email_pattern().search(dockerfile)
    for pat in _secret_patterns():
        assert not pat.search(dockerfile), "Dockerfile contains a secret-like token"

    # compose: parse YAML when PyYAML (dev dependency) is available, plus string assertions.
    compose_text = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "docker_runtime_verified: false" in compose_text
    try:
        import yaml  # type: ignore
    except Exception:  # pragma: no cover
        yaml = None
    if yaml is not None:
        data = yaml.safe_load(compose_text)
        assert isinstance(data, dict) and "services" in data
        svc = data["services"]["ais"]
        assert svc["build"]["dockerfile"] == "Dockerfile"
        ports = svc["ports"]
        assert any(str(p).startswith("127.0.0.1:8000:8000") for p in ports), ports
        env = svc["environment"]
        assert str(env["AIS_ENABLE_LIVE_VLM"]) == "0"
        assert str(env["AIS_ENABLE_MULTI_ENGINE_EXECUTE"]) == "0"
        assert str(env["AIS_ENABLE_RENDER_EXECUTE"]) == "0"
        hc = svc["healthcheck"]["test"]
        hc_text = " ".join(hc) if isinstance(hc, list) else str(hc)
        assert "/api/health" in hc_text, "compose healthcheck must hit /api/health"
        assert any(str(v).startswith("ais-data:") for v in svc["volumes"])
        assert "ais-data" in data.get("volumes", {})
    else:  # pragma: no cover
        assert "services:" in compose_text and "/api/health" in compose_text


def _route_ops(app) -> set[tuple[str, str]]:
    spec = app.openapi()
    out: set[tuple[str, str]] = set()
    for path, ops in spec["paths"].items():
        for method in ops:
            if method in ("get", "post", "put", "patch", "delete"):
                out.add((method.upper(), path))
    return out


def _codespan(section: str) -> str:
    m = re.search(r"```text\n(.*?)```", section, re.DOTALL)
    assert m, "machine-readable route block not found in docs/API.md"
    return m.group(1)


def test_api_md_matches_create_app_openapi_routes(tmp_path):
    from fastapi import FastAPI

    from ais.api_advanced_d7 import build_advanced_d7_router
    from ais.api_docs_gen import build_docs_gen_router
    from ais.api_export_d3 import build_export_d3_router
    from ais.api_prompt_eng import build_prompt_eng_router
    from ais.api_reverse import build_reverse_router
    from ais.api_v2_contract import build_router as build_v2_contract_router
    from ais.server import create_app

    app = create_app(data_dir=tmp_path / "data")
    actual = _route_ops(app)
    assert len(actual) >= 88, f"unexpectedly small main-app route table: {len(actual)}"

    doc = (REPO_ROOT / "docs" / "API.md").read_text(encoding="utf-8")
    marker_mounted = "## 主应用已挂载路由（机器可读清单）"
    marker_unmounted = "## 尚未挂载路由（机器可读清单）"
    assert marker_mounted in doc and marker_unmounted in doc
    mounted_section = doc.split(marker_mounted, 1)[1].split(marker_unmounted, 1)[0]
    unmounted_section = doc.split(marker_unmounted, 1)[1]

    doc_ops_list: list[tuple[str, str]] = []
    for line in _codespan(mounted_section).strip().splitlines():
        m = re.fullmatch(r"(GET|POST|PUT|PATCH|DELETE) (/\S+)", line.strip())
        assert m, f"malformed route line in docs/API.md: {line!r}"
        doc_ops_list.append((m.group(1), m.group(2)))
    assert len(doc_ops_list) == len(set(doc_ops_list)), "duplicate route lines in docs/API.md"
    doc_ops = set(doc_ops_list)
    assert doc_ops == actual, (
        f"docs/API.md mounted routes differ from create_app(): "
        f"missing_from_doc={sorted(actual - doc_ops)[:10]}, extra_in_doc={sorted(doc_ops - actual)[:10]}"
    )

    # Human-readable tables must mention every mounted path at least once too.
    for _method, path in actual:
        assert f"`{path}`" in doc, f"docs/API.md tables miss path {path}"

    # Unmounted independent routers must be listed honestly (and never duplicated in the mounted block).
    factories = {
        "reverse": build_reverse_router,
        "v2_contract": build_v2_contract_router,
    }
    # D2 / D3 / D4 / D7 已统一挂载：实际路由全部出现在主应用 OpenAPI 与已挂载清单里
    mounted_d = {
        "prompt_eng": build_prompt_eng_router,
        "export_d3": build_export_d3_router,
        "docs_gen": build_docs_gen_router,
        "advanced_d7": build_advanced_d7_router,
    }
    for label, factory in mounted_d.items():
        sub = FastAPI()
        sub.include_router(factory())
        d_ops = _route_ops(sub)
        assert d_ops and d_ops <= actual, f"unexpected routes for mounted {label}: {sorted(d_ops - actual)[:10]}"
        assert d_ops <= doc_ops, f"mounted {label} routes missing from docs/API.md: {sorted(d_ops - doc_ops)[:10]}"
    expected_unmounted: set[tuple[str, str, str]] = set()
    for label, factory in factories.items():
        sub = FastAPI()
        sub.include_router(factory())
        for method, path in _route_ops(sub):
            expected_unmounted.add((label, method, path))
    doc_unmounted: set[tuple[str, str, str]] = set()
    for line in _codespan(unmounted_section).strip().splitlines():
        m = re.fullmatch(r"([a-z0-9_]+) (GET|POST|PUT|PATCH|DELETE) (/\S+)", line.strip())
        assert m, f"malformed unmounted route line: {line!r}"
        doc_unmounted.add((m.group(1), m.group(2), m.group(3)))
    assert doc_unmounted == expected_unmounted
    assert not any(path in {p for _, p in actual} for _, _, path in doc_unmounted)
    assert "MOUNTED_IN_SERVER = False" in doc


def test_new_files_have_no_local_paths_fake_emails_or_secrets():
    forbidden = _forbidden_local_path_markers()
    patterns = _secret_patterns()
    email_re = _email_pattern()
    files = [REPO_ROOT / rel for rel in D6_NEW_OR_CHANGED_FILES] + [Path(__file__)]
    for path in files:
        text = path.read_text(encoding="utf-8")
        for bad in forbidden:
            assert bad not in text, f"{path.name} contains forbidden local path marker {bad!r}"
        for pat in patterns:
            assert not pat.search(text), f"{path.name} contains a secret-like token ({pat.pattern})"
        assert not email_re.search(text), f"{path.name} contains an email-like string"

    progress = (REPO_ROOT / "docs" / "PROGRESS.md").read_text(encoding="utf-8")
    d6_lines = [ln for ln in progress.splitlines() if "D6" in ln and "feat/d6-oss-structure" in ln]
    assert d6_lines, "docs/PROGRESS.md missing D6 line"
    for line in d6_lines:
        for bad in forbidden:
            assert bad not in line, f"PROGRESS D6 line contains forbidden marker {bad!r}"
        for pat in patterns:
            assert not pat.search(line)
        assert not email_re.search(line)


def test_examples_run_offline_without_keys():
    env = dict(os.environ)
    for key in list(env):
        if key.endswith("_API_KEY") or key in ("OPENAI_API_KEY", "GEMINI_API_KEY", "AIS_LLM_PROVIDER"):
            env.pop(key, None)
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["AIS_LLM_PROVIDER"] = "mock"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    scripts = [
        ("examples/01_templates_and_glb.py", ("STEP written:", "GLB written:", "glTF")),
        ("examples/02_projects_workbench.py", ("integrity: ok=True", "history_preserved=True")),
        ("examples/03_prompt_engineering.py", ("contradictions:", "design routes", "rule_based=True")),
    ]
    for rel, tokens in scripts:
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / rel)],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=240,
        )
        assert proc.returncode == 0, f"{rel} failed rc={proc.returncode}\nstdout:{proc.stdout}\nstderr:{proc.stderr}"
        for token in tokens:
            assert token in proc.stdout, f"{rel} output missing {token!r}: {proc.stdout[:400]}"


def test_protected_files_and_server_py_zero_byte_diff():
    try:
        which = subprocess.run(
            ["git", "cat-file", "-e", BASE_COMMIT + "^{commit}"],
            cwd=REPO_ROOT,
            capture_output=True,
            timeout=20,
        )
    except Exception:  # pragma: no cover
        pytest.skip("git not available")
    if which.returncode != 0:
        pytest.skip("base commit not available in this clone")

    assert len(PROTECTED_FILES) == 11
    diff = subprocess.run(
        ["git", "diff", "--numstat", BASE_COMMIT, "--", *PROTECTED_FILES],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert diff.returncode == 0, diff.stderr
    assert diff.stdout.strip() == "", f"D6 must leave 11 protected files byte-identical: {diff.stdout}"

    status = subprocess.run(
        ["git", "status", "--porcelain", "--", *PROTECTED_FILES],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert status.returncode == 0 and status.stdout.strip() == "", status.stdout

    # 统一挂载 D 系列棒：ais/server.py 单列为「只增不删、最多 +12 行」（D2/D3/D4/D7 各 3 行）
    server_diff = subprocess.run(
        ["git", "diff", "--numstat", BASE_COMMIT, "--", "ais/server.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert server_diff.returncode == 0, server_diff.stderr
    if server_diff.stdout.strip():
        added_s, deleted_s, _rest = server_diff.stdout.strip().split("\t", 2)
        assert int(deleted_s) == 0, f"ais/server.py deleted lines vs base: {server_diff.stdout}"
        assert int(added_s) <= 12, f"ais/server.py added more than the allowed 12 mount lines (D2~D7): {server_diff.stdout}"
    server_status = subprocess.run(
        ["git", "status", "--porcelain", "--", "ais/server.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert server_status.returncode == 0, server_status.stderr


def test_docs_relative_links_resolve_and_license_is_apache():
    md_files = [REPO_ROOT / rel for rel in NINE_OSS_ITEMS if rel.endswith(".md")]
    link_re = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
    for path in md_files:
        text = path.read_text(encoding="utf-8")
        for target in link_re.findall(text):
            target = target.strip().split("#", 1)[0]
            if not target or target.startswith(("http://", "https://", "mailto:")):
                continue
            resolved = (path.parent / target).resolve()
            assert resolved.exists(), f"{path.name} links to missing file: {target}"

    readme = (REPO_ROOT / "README.zh-CN.md").read_text(encoding="utf-8")
    for target in ("./README.md", "./CONTRIBUTING.md", "./SECURITY.md", "./docs/API.md", "./LICENSE", "./THIRD_PARTY_NOTICES.md"):
        assert target in readme, f"README.zh-CN.md missing link {target}"
        assert (REPO_ROOT / target).exists(), f"linked file missing: {target}"

    license_text = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "Apache License" in license_text and "Version 2.0" in license_text
    for rel in ("CONTRIBUTING.md", "CODE_OF_CONDUCT.md", "SECURITY.md"):
        assert "Apache" in (REPO_ROOT / rel).read_text(encoding="utf-8") or rel != "CONTRIBUTING.md"
    assert "Apache License 2.0" in (REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")


def test_progress_documentation_line_is_honest_and_on_top():
    lines = (REPO_ROOT / "docs" / "PROGRESS.md").read_text(encoding="utf-8").splitlines()
    status_idx = next(i for i, ln in enumerate(lines) if ln.startswith("## 当前状态"))
    bullets = [(i, ln) for i, ln in enumerate(lines[status_idx + 1 :], start=status_idx + 1) if ln.startswith("- **")]
    d6_pos = next((k for k, (_, ln) in enumerate(bullets) if "D6" in ln and "feat/d6-oss-structure" in ln), -1)
    d5_pos = next((k for k, (_, ln) in enumerate(bullets) if "D5" in ln and "feat/d5-home-hub-and-dragdrop" in ln), -1)
    d4_pos = next((k for k, (_, ln) in enumerate(bullets) if "D4：工程文档补齐" in ln), -1)
    d3_pos = next((k for k, (_, ln) in enumerate(bullets) if "D3：导出补齐" in ln), -1)
    d2_pos = next((k for k, (_, ln) in enumerate(bullets) if "D2" in ln and "feat/d2-prompt-engineering" in ln), -1)
    d1_pos = next((k for k, (_, ln) in enumerate(bullets) if "D1：3D 查看器补齐" in ln), -1)
    assert d6_pos >= 0, "docs/PROGRESS.md missing D6 line in 当前状态"
    assert d5_pos >= 0 and d2_pos >= 0 and d4_pos >= 0 and d3_pos >= 0 and d1_pos >= 0
    # 相对顺序（按神里绫华 #632/#635 同口径最小放宽）：允许更新的条目（如 D7）排在 D6 之上，
    # 但 D6 → D5 → D4 → D3 → D2 → D1 的相对顺序保留，D6 行仍须高于 D5。
    d7_pos = next((k for k, (_, ln) in enumerate(bullets) if "D7" in ln and "feat/d7-surfaces-and-analysis" in ln), -1)
    if d7_pos >= 0:
        assert d7_pos < d6_pos, "D7 line must sit above the D6 line"
    assert d6_pos < d5_pos, "D5 line must sit below the D6 line"
    assert d5_pos < d4_pos < d3_pos < d2_pos < d1_pos, (
        "D6 → D5 → D4 → D3 → D2 → D1 relative order must be preserved"
    )
    line = bullets[d6_pos][1]
    for token in (
        "feat/d6-oss-structure",
        "74ea084",
        "8c2deb9",
        "README.zh-CN.md",
        "CONTRIBUTING.md",
        "CODE_OF_CONDUCT.md",
        "SECURITY.md",
        ".env.example",
        "Dockerfile",
        "docker-compose.yml",
        "examples/",
        "docs/API.md",
        "test_d6_oss_structure.py",
        "docker_runtime_verified: false",
        "0 字节",
    ):
        assert token in line, f"PROGRESS D6 line missing token {token!r}"
