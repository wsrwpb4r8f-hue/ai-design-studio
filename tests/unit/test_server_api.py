"""M4: FastAPI backend + static Web UI end-to-end tests (TestClient + MockLLM transport).

The LLM side is a scripted MockLLM transport — these are PIPELINE tests, NOT a
real LLM benchmark. Geometry, sandbox execution, STEP/STL artifacts, B-rep
measurement and C1–C5 checks are all REAL (build123d 0.15.0).
"""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import load_script, load_spec
from fastapi.testclient import TestClient

from ais.approval import ApprovalGate
from ais.config import load_settings
from ais.llm import LLMClient, LLMConfig
from ais.server import create_app

SECRET = "sk-m4-server-secret-abcdef1234567890"
P01_SCRIPT = load_script("P01")
P01_SPEC = load_spec("P01")
BAD_SYNTAX_SCRIPT = 'PARAMS = {"length": 100.0}\n\n\ndef build(params:\n    return None\n'


class ScriptedTransport:
    def __init__(self, contents: list[str]):
        self.contents = list(contents)
        self.calls: list[dict] = []

    def __call__(self, url, headers, payload, timeout):
        self.calls.append({"url": url, "headers": dict(headers), "payload": copy.deepcopy(payload)})
        content = self.contents.pop(0) if self.contents else "not valid json"
        envelope = {
            "id": "chatcmpl-mock",
            "model": "mock-1",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
        return 200, json.dumps(envelope)


def make_client(contents: list[str], *, api_key: str = "", mode: str = "local", provider: str = "mock", model: str = "mock-1"):
    transport = ScriptedTransport(contents)
    cfg = LLMConfig(
        mode=mode,
        provider=provider,
        base_url="https://api.example.test/v1" if mode == "cloud" else "http://127.0.0.1:11434/v1",
        model=model,
        api_key=api_key,
    )
    return LLMClient(cfg, transport=transport), transport


def ready_spec() -> dict:
    return copy.deepcopy(P01_SPEC)


def clarify_spec() -> dict:
    spec = copy.deepcopy(P01_SPEC)
    for p in spec["parameters"]:
        if p["name"] == "hole_inset":
            p["source"] = "ai_default"
            p["confirmed"] = False
            p["criticality"] = "critical"
    spec["open_questions"] = [
        {
            "id": "Q1",
            "target_kind": "parameter",
            "target_id": "hole_inset",
            "question": "四角通孔的孔中心距相邻两边多少？建议 10 mm",
            "blocking": True,
            "status": "open",
        }
    ]
    return spec


def clarify_json(spec: dict | None, questions: list | None = None, need: bool = True) -> str:
    if questions is None:
        questions = [
            {
                "id": "Q1",
                "parameter": "hole_inset",
                "question": "四角通孔的孔中心距相邻两边多少？建议 10 mm",
                "suggested_value": 10,
                "unit": "mm",
            }
        ]
    return json.dumps({"need_clarification": need, "questions": questions, "spec": spec}, ensure_ascii=False)


def script_json(script: str) -> str:
    return json.dumps({"script": script, "explanation": "mock"}, ensure_ascii=False)


def make_app(tmp_path, sandbox_config, contents, *, api_key="", mode="local", provider="mock", model="mock-1", key_configured_env=None):
    client, transport = make_client(contents, api_key=api_key, mode=mode, provider=provider, model=model)
    settings = load_settings(root=tmp_path, env={})
    settings.data_dir = tmp_path / "data"
    settings.sandbox = sandbox_config
    app = create_app(settings=settings, client=client)
    return app, TestClient(app), transport, settings


def create_project(tc: TestClient, title: str = "M4 测试项目") -> str:
    r = tc.post("/api/projects", json={"title": title})
    assert r.status_code == 201, r.text
    return r.json()["project"]["project_id"]


def is_stl_bytes(data: bytes) -> bool:
    if len(data) >= 84:
        n = int.from_bytes(data[80:84], "little")
        if 84 + n * 50 == len(data):
            return True
    return data.lstrip()[:5].lower() == b"solid"


# ---------------------------------------------------------------------------
# health
# ---------------------------------------------------------------------------
def test_health_reports_engine_sandbox_dual_brain_without_key(tmp_path, sandbox_config):
    app, tc, transport, settings = make_app(tmp_path, sandbox_config, [], api_key=SECRET, mode="cloud")
    r = tc.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["engine"]["name"] == "build123d"
    assert body["engine"]["available"] is True
    assert body["engine"]["build123d"] == "0.15.0"
    assert body["sandbox"]["sandbox_mode"] == "subprocess-rlimit+audit-hook"
    for k in ("S1_isolation", "S2_network", "S3_fs_write", "S4_limits"):
        assert k in body["sandbox"]
    llm = body["llm"]
    assert llm["mode"] == "cloud" and llm["provider"] == "mock"
    assert llm["key_configured"] is True
    assert "api_key" not in llm
    assert body["limits"]["max_repair_attempts"] == 3
    assert body["limits"]["max_llm_calls"] == 8
    assert body["prompt_version"] == "m3-v2"
    assert SECRET not in r.text
    assert "sk-" not in r.text


def test_health_key_not_configured_default(tmp_path, sandbox_config):
    app, tc, transport, settings = make_app(tmp_path, sandbox_config, [])
    body = tc.get("/api/health").json()
    assert body["llm"]["key_configured"] is False


# ---------------------------------------------------------------------------
# projects CRUD
# ---------------------------------------------------------------------------
def test_projects_crud_and_error_codes(tmp_path, sandbox_config):
    app, tc, transport, settings = make_app(tmp_path, sandbox_config, [])
    r = tc.get("/api/projects")
    assert r.status_code == 200 and r.json()["projects"] == [] and r.json()["count"] == 0

    r = tc.post("/api/projects", json={"title": "  安装板项目  "})
    assert r.status_code == 201
    project = r.json()["project"]
    pid = project["project_id"]
    assert pid.startswith("prj_")
    assert project["title"] == "安装板项目"
    assert project["state"] == "IDLE" and project["current_version"] == 0

    # duplicate id / invalid id / blank title
    assert tc.post("/api/projects", json={"title": "x", "project_id": pid}).status_code == 409
    assert tc.post("/api/projects", json={"title": "x", "project_id": "../evil"}).status_code == 400
    assert tc.post("/api/projects", json={"title": "   "}).status_code == 400
    assert tc.post("/api/projects", json={"title": ""}).status_code == 422  # pydantic min_length

    r = tc.get("/api/projects")
    assert r.json()["count"] == 1 and r.json()["projects"][0]["project_id"] == pid

    r = tc.get(f"/api/projects/{pid}")
    assert r.status_code == 200
    body = r.json()
    assert body["project"]["project_id"] == pid
    assert body["spec"] is None and body["current"] is None and body["versions"] == []
    assert body["current_version"] == 0

    r = tc.get(f"/api/projects/{pid}/versions")
    assert r.status_code == 200
    assert r.json()["versions"] == [] and r.json()["count"] == 0

    assert tc.get("/api/projects/prj_does_not_exist").status_code == 404
    assert tc.get("/api/projects/bad$id/versions").status_code == 400
    assert tc.get(f"/api/projects/{pid}/versions/1").status_code == 404
    assert tc.get(f"/api/projects/{pid}/versions/0").status_code == 400


# ---------------------------------------------------------------------------
# full E2E: generate -> CLARIFYING -> confirm -> PREVIEW_READY -> 0-LLM params -> artifacts
# ---------------------------------------------------------------------------
def test_e2e_generate_confirm_params_zero_llm_and_artifacts(tmp_path, sandbox_config):
    contents = [clarify_json(clarify_spec()), script_json(P01_SCRIPT)]
    app, tc, transport, settings = make_app(tmp_path, sandbox_config, contents)
    store = app.state.store
    pid = create_project(tc, "带孔安装板")

    # ---- generate: missing critical dim -> CLARIFYING (<=3 questions), codegen NOT called
    r = tc.post(f"/api/projects/{pid}/generate", json={"text": "做一个 100×60×8 的安装板，四角 4 个 Ø6 通孔，圆角 R5"})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["state"] == "CLARIFYING" and res["outcome"] == "clarifying"
    assert 1 <= len(res["questions"]) <= 3
    assert res["questions"][0]["parameter"] == "hole_inset"
    assert res["llm_calls"] == 1 and len(transport.calls) == 1
    assert store.list_versions(pid) == []

    detail = tc.get(f"/api/projects/{pid}").json()
    assert detail["project"]["state"] == "CLARIFYING"
    assert detail["current"] is None
    assert detail["spec"]["parameters"][4]["source"] == "ai_default"
    assert detail["project"]["agent"]["pending_questions"][0]["parameter"] == "hole_inset"

    # ---- confirm: unlocks SPEC_READY -> GENERATED -> ... -> PREVIEW_READY (first_pass)
    r = tc.post(f"/api/projects/{pid}/confirm", json={"answers": {"hole_inset": 10}})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["state"] == "PREVIEW_READY" and res["outcome"] == "first_pass"
    assert res["passed"] is True and res["version"] == 1
    assert res["repair_rounds"] == 0
    assert res["llm_calls"] == 1  # confirm request spent exactly 1 call (codegen)
    assert len(transport.calls) == 2  # clarify + codegen total

    checks = {c["id"]: c for c in res["checks"]}
    assert checks["C1"]["status"] == "pass" and checks["C1"]["severity"] == "gate"
    assert checks["C4"]["status"] == "pass"
    assert checks["C5-approx"]["status"] == "warning"
    assert checks["C5-approx"]["severity"] == "warning"
    assert checks["C5-approx"]["approximate"] is True
    hole_inset = next(p for p in res["spec"]["parameters"] if p["name"] == "hole_inset")
    assert hole_inset["source"] == "user" and hole_inset["confirmed"] is True

    detail = tc.get(f"/api/projects/{pid}").json()
    assert detail["current_version"] == 1 and detail["last_good_version"] == 1
    assert detail["project"]["state"] == "PREVIEW_READY"
    assert detail["current"]["version"] == 1
    assert len(detail["versions"]) == 1
    vmeta = detail["versions"][0]
    assert vmeta["status"] == "preview_ready" and vmeta["outcome"] == "first_pass" and vmeta["passed"] is True
    assert vmeta["artifacts"]["step"] is True and vmeta["artifacts"]["stl"] is True

    vers = tc.get(f"/api/projects/{pid}/versions").json()
    assert vers["count"] == 1 and vers["current_version"] == 1
    # single-version read-only view (rollback inspection)
    v1 = tc.get(f"/api/projects/{pid}/versions/1").json()
    assert v1["version"] == 1 and v1["meta"]["passed"] is True and v1["checks"]
    assert "def build(params)" in v1["script"]

    # ---- 0-LLM param edit: hole_d 6 -> 8
    calls_before = len(transport.calls)
    r = tc.post(f"/api/projects/{pid}/params", json={"edits": {"hole_d": 8}})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["outcome"] == "param_edit" and res["state"] == "PREVIEW_READY"
    assert res["passed"] is True and res["version"] == 2
    assert res["llm_calls"] == 0 and res["json_repair_attempts"] == 0
    assert len(transport.calls) == calls_before  # ZERO LLM calls
    assert all(abs(h["diameter"] - 8.0) <= 0.01 for h in res["measurement"]["holes"])
    assert len(res["measurement"]["holes"]) == 4
    assert next(p for p in res["spec"]["parameters"] if p["name"] == "hole_d")["value"] == 8

    # ---- 0-LLM param edit: length 100 -> 120
    r = tc.post(f"/api/projects/{pid}/params", json={"edits": {"length": 120}})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["version"] == 3 and res["passed"] is True and res["llm_calls"] == 0
    assert abs(res["measurement"]["bbox_size"][0] - 120.0) <= 0.01
    assert next(p for p in res["spec"]["parameters"] if p["name"] == "length")["value"] == 120
    assert len(transport.calls) == calls_before  # still zero LLM calls

    vers = tc.get(f"/api/projects/{pid}/versions").json()
    assert [v["version"] for v in vers["versions"]] == [1, 2, 3]
    assert vers["current_version"] == 3
    assert vers["versions"][1]["outcome"] == "param_edit" and vers["versions"][1]["parent_version"] == 1
    assert vers["versions"][2]["edits_applied"] == {"length": 120}

    # ---- invalid edits -> 400 BEFORE any sandbox run, no new version created
    before_dirs = sorted(p.name for p in (store.version_dir(pid, 1)).parent.iterdir())
    r = tc.post(f"/api/projects/{pid}/params", json={"edits": {"hole_d": 999}})
    assert r.status_code == 400
    d = r.json()["detail"]
    assert d["code"] == "INVALID_PARAMETER_EDIT"
    assert "VALUE_OUT_OF_RANGE" in d["error_codes"]

    r = tc.post(f"/api/projects/{pid}/params", json={"edits": {"hole_inset": 30}})
    assert r.status_code == 400
    d = r.json()["detail"]
    assert "HOLE_OUT_OF_BOUNDS" in d["error_codes"]

    assert tc.post(f"/api/projects/{pid}/params", json={"edits": {"nope": 1}}).status_code == 400
    assert tc.post(f"/api/projects/{pid}/params", json={"edits": {"length": "abc"}}).status_code == 400
    assert tc.post(f"/api/projects/{pid}/params", json={"edits": {"length": True}}).status_code == 400
    assert tc.post(f"/api/projects/{pid}/params", json={"edits": {}}).status_code == 400
    assert tc.post(f"/api/projects/{pid}/params", json={"edits": {"length": 50, "width": 10}}).status_code == 400  # 2*10+6 > 10? -> HOLE_OUT_OF_BOUNDS

    after_dirs = sorted(p.name for p in (store.version_dir(pid, 1)).parent.iterdir())
    assert after_dirs == before_dirs == ["v1", "v2", "v3"]
    assert len(transport.calls) == calls_before

    # ---- artifacts (whitelist) on the latest version
    base = f"/api/projects/{pid}/versions/3/artifacts"
    r = tc.get(f"{base}/step")
    assert r.status_code == 200
    assert r.text.lstrip().startswith("ISO-10303-21;")
    assert "step" in r.headers["content-type"]
    assert "attachment" in r.headers.get("content-disposition", "")

    r = tc.get(f"{base}/stl")
    assert r.status_code == 200 and len(r.content) > 100 and is_stl_bytes(r.content)
    assert "stl" in r.headers["content-type"]

    r = tc.get(f"{base}/measure")
    assert r.status_code == 200
    m = r.json()
    assert len(m["bbox_size"]) == 3 and abs(m["bbox_size"][0] - 120.0) <= 0.01

    r = tc.get(f"{base}/check")
    assert r.status_code == 200
    ck = {c["id"]: c for c in r.json()}
    assert "C1" in ck and "C5" in ck and "C5-approx" in ck
    assert ck["C5-approx"]["severity"] == "warning" and ck["C5-approx"]["approximate"] is True

    r = tc.get(f"{base}/repair_log")
    assert r.status_code == 200 and r.json()["round"] == 0 and r.json()["source"] == "param_edit"

    r = tc.get(f"{base}/spec")
    assert r.status_code == 200 and r.json()["schema_version"] == "1.0"

    r = tc.get(f"{base}/meta")
    assert r.status_code == 200 and r.json()["version"] == 3
    assert r.json()["edits_applied"] == {"length": 120}

    r = tc.get(f"{base}/script")
    assert r.status_code == 200 and "def build(params)" in r.text

    # older version still viewable / downloadable (回退查看)
    r = tc.get(f"/api/projects/{pid}/versions/1/artifacts/check")
    assert r.status_code == 200
    ck1 = {c["id"]: c for c in r.json()}
    assert ck1["C4"]["status"] == "pass"

    # ---- path traversal / whitelist rejections
    assert tc.get(f"{base}/..%2F..%2F..%2Fetc%2Fpasswd").status_code == 400
    assert tc.get(f"{base}/%2e%2e%2f%2e%2e%2fetc%2fpasswd").status_code == 400
    assert tc.get(f"{base}/..%5C..%5Cetc%5Cpasswd").status_code == 400
    assert tc.get(f"{base}/project.json").status_code == 400
    assert tc.get(f"{base}/version_meta.json").status_code == 400
    assert tc.get(f"{base}/extra.json").status_code == 400
    assert tc.get(f"/api/projects/{pid}/versions/99/artifacts/step").status_code == 404
    assert tc.get(f"/api/projects/{pid}/versions/0/artifacts/step").status_code == 400
    assert tc.get(f"/api/projects/{pid}/versions/1/artifacts/nope").status_code == 400
    # client-normalised dot segments either 422 (bad version int) / 404 / 400 — never project.json content
    raw = tc.get(f"/api/projects/{pid}/versions/1/artifacts/../../project.json")
    assert raw.status_code in (400, 404, 422)
    assert "target_kind" not in raw.text and "\"project_id\"" not in raw.text


# ---------------------------------------------------------------------------
# error paths: budget exceeded / config error / nothing to confirm
# ---------------------------------------------------------------------------
def test_generate_budget_exceeded_returns_429(tmp_path, sandbox_config):
    contents = [
        clarify_json(ready_spec(), [], False),  # 1
        "not json",  # 2 (malformed -> retried)
        script_json(BAD_SYNTAX_SCRIPT),  # 3
        "{oops",  # 4 (repair1 malformed)
        script_json(BAD_SYNTAX_SCRIPT),  # 5
        "{oops",  # 6 (repair2 malformed)
        script_json(BAD_SYNTAX_SCRIPT),  # 7
        "{oops",  # 8 (repair3 malformed) -> retry would be call 9
    ]
    app, tc, transport, settings = make_app(tmp_path, sandbox_config, contents)
    pid = create_project(tc)
    r = tc.post(f"/api/projects/{pid}/generate", json={"text": "做一个安装板"})
    assert r.status_code == 429
    d = r.json()["detail"]
    assert d["code"] == "LLM_BUDGET_EXCEEDED"
    assert len(transport.calls) == 8
    detail = tc.get(f"/api/projects/{pid}").json()
    assert detail["project"]["agent"]["last_error"]["code"] == "LLM_BUDGET_EXCEEDED"


def test_generate_needs_human_and_failed_version_without_stl(tmp_path, sandbox_config):
    contents = [
        clarify_json(ready_spec(), [], False),
        script_json(BAD_SYNTAX_SCRIPT + "\n# 0"),
        script_json(BAD_SYNTAX_SCRIPT + "\n# 1"),
        script_json(BAD_SYNTAX_SCRIPT + "\n# 2"),
        script_json(BAD_SYNTAX_SCRIPT + "\n# 3"),
    ]
    app, tc, transport, settings = make_app(tmp_path, sandbox_config, contents)
    pid = create_project(tc)
    r = tc.post(f"/api/projects/{pid}/generate", json={"text": "做一个安装板"})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["state"] == "NEEDS_HUMAN" and res["outcome"] == "needs_human"
    assert res["repair_rounds"] == 3 and res["llm_calls"] == 5 and res["passed"] is False
    assert [v["version"] for v in res["versions"]] == [1, 2, 3, 4]
    assert len(res["repair_log"]) == 3

    detail = tc.get(f"/api/projects/{pid}").json()
    assert detail["project"]["state"] == "NEEDS_HUMAN"
    assert detail["current_version"] == 0 and detail["current"] is None
    assert [v["version"] for v in detail["versions"]] == [1, 2, 3, 4]
    assert detail["versions"][-1]["status"] == "needs_human"
    assert detail["versions"][0]["gate_fail_ids"] == [] and detail["versions"][0]["error_code"] == "SYNTAX_ERROR"

    # failed version has no STL artifact -> 404; check.json / repair_log.json still served
    assert tc.get(f"/api/projects/{pid}/versions/4/artifacts/stl").status_code == 404
    r = tc.get(f"/api/projects/{pid}/versions/4/artifacts/repair_log")
    assert r.status_code == 200 and len(r.json()["rounds"]) == 3
    assert tc.get(f"/api/projects/{pid}/versions/4/artifacts/check").status_code == 200

    # confirming when nothing is pending -> 400
    r = tc.post(f"/api/projects/{pid}/confirm", json={"answers": {"hole_inset": 10}})
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "NOTHING_TO_CONFIRM"

    # invalid param edit when there is no usable version -> 400
    r = tc.post(f"/api/projects/{pid}/params", json={"edits": {"hole_d": 8}})
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "NO_USABLE_VERSION"


def test_generate_without_llm_key_returns_config_error_without_leaking(tmp_path, sandbox_config):
    client, transport = make_client([], api_key="", mode="cloud", provider="openai-compatible", model="gpt-test")
    settings = load_settings(root=tmp_path, env={})
    settings.data_dir = tmp_path / "data"
    settings.sandbox = sandbox_config
    app = create_app(settings=settings, client=client)
    tc = TestClient(app)
    pid = create_project(tc)
    r = tc.post(f"/api/projects/{pid}/generate", json={"text": "做一个安装板"})
    assert r.status_code == 400
    d = r.json()["detail"]
    assert d["code"] == "LLM_CONFIG_ERROR"
    assert "AIS_LLM_API_KEY" in d["message"]
    assert len(transport.calls) == 0  # no network / transport attempt
    assert SECRET not in r.text


def test_generate_unknown_project_404(tmp_path, sandbox_config):
    app, tc, transport, settings = make_app(tmp_path, sandbox_config, [])
    r = tc.post("/api/projects/prj_missing/generate", json={"text": "hi"})
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "PROJECT_NOT_FOUND"


# ---------------------------------------------------------------------------
# approvals (read-only view of pending red-line requests)
# ---------------------------------------------------------------------------
def test_approvals_lists_only_pending_and_is_read_only(tmp_path, sandbox_config):
    app, tc, transport, settings = make_app(tmp_path, sandbox_config, [])
    empty = tc.get("/api/approvals").json()
    assert empty["pending"] == [] and empty["count"] == 0 and empty["read_only"] is True

    gate = ApprovalGate(settings.audit_path)
    req1 = gate.request("install_software", {"package": "jsonschema"}, "需要安装 jsonschema 做 Schema 复验")
    req2 = gate.request("delete_file", {"path": "data/tmp.txt"}, "清理临时文件")
    gate.approve(req2.request_id, decided_by="宝宝")
    req3 = gate.request("publish_github", {"branch": "feat/phase1-m3-m4"}, "推送 GitHub")
    audit_before = settings.audit_path.read_text(encoding="utf-8")

    r = tc.get("/api/approvals")
    assert r.status_code == 200
    body = r.json()
    assert body["read_only"] is True
    assert body["count"] == 2
    ids = {p["request_id"] for p in body["pending"]}
    assert ids == {req1.request_id, req3.request_id}
    assert all(p["status"] == "pending" for p in body["pending"])
    assert {p["action"] for p in body["pending"]} == {"install_software", "publish_github"}
    # read-only: nothing appended, files untouched
    assert settings.audit_path.read_text(encoding="utf-8") == audit_before


# ---------------------------------------------------------------------------
# static Web UI: offline, dynamic params, no CDN, JS syntax
# ---------------------------------------------------------------------------
def test_static_web_ui_is_offline_and_renders_params_dynamically(tmp_path, sandbox_config):
    app, tc, transport, settings = make_app(tmp_path, sandbox_config, [])
    r = tc.get("/")
    assert r.status_code == 200
    html = r.text
    for token in ("viewport", "/static/app.js", "/static/viewer.js", "PartSpec 参数", "追问确认", "repair_log.json"):
        assert token in html
    for bad in ("http://", "https://", "cdn.", "unpkg", "jsdelivr"):
        assert bad not in html

    app_js = tc.get("/static/app.js").text
    assert "spec.parameters.forEach" in app_js  # params panel fully driven by PartSpec.parameters
    assert "/params" in app_js and "/confirm" in app_js and "/generate" in app_js
    assert "C5-approx" in app_js and "approximate: true" in app_js
    assert "hole_inset" not in app_js and "corner_r" not in app_js and "hole_d" not in app_js  # no hardcoded part fields
    assert "http://" not in app_js and "https://" not in app_js

    viewer_js = tc.get("/static/viewer.js").text
    for token in ("webgl", "wireframe", "parseStl", "AISViewer", "three.js"):
        assert token in viewer_js
    assert "http://" not in viewer_js and "https://" not in viewer_js
    assert "cdn." not in viewer_js.lower()

    styles = tc.get("/static/styles.css")
    assert styles.status_code == 200 and "grid-template-columns" in styles.text
    vendor = tc.get("/static/vendor/README.md")
    assert vendor.status_code == 200 and "three.js" in vendor.text


def test_frontend_js_syntax_with_node(tmp_path, sandbox_config):
    node = Path("/workspace/.tools/node22/bin/node")
    if not node.exists():
        node = shutil.which("node")
    assert node is not None, "node binary not available for `node --check`"
    app, tc, transport, settings = make_app(tmp_path, sandbox_config, [])
    web_dir = Path(__file__).resolve().parents[2] / "ais" / "web"
    for fname in ("app.js", "viewer.js"):
        proc = subprocess.run([str(node), "--check", str(web_dir / fname)], capture_output=True, text=True)
        assert proc.returncode == 0, f"node --check {fname} failed: {proc.stderr}"
