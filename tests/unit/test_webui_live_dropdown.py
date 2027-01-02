"""Web UI drawing-mode ``live`` dropdown (v4.1 regression fix, issue #563).

v4 (a706e2f → 497b4bb) shipped Web UI source whose ``#drawing-mode`` select only
had ``replay`` / ``mock`` options; the v3 Windows zip had two outer-layer patch
lines adding ``<option value="live" selected>`` by hand.  This test locks the
source fix in place and re-verifies the honest fail-closed semantics behind the
live option:

  1. ``ais/web/index.html`` carries ``<option value="live" selected>`` inside
     ``#drawing-mode`` as the default, with replay/mock still selectable and
     honest copy (no key → 503 ``LIVE_VLM_NOT_CONFIGURED``; kill switch → 403
     ``LIVE_VLM_NOT_AUTHORIZED``; never fakes success).
  2. ``ais/web/app.js`` shows the live status hint and maps the 503/403 error
     codes to honest Chinese messages instead of a fake success.
  3. Submitting the UI default (multipart ``mode=live``) against a real
     ``create_app()`` with no vision key still fails closed with HTTP 503
     ``LIVE_VLM_NOT_CONFIGURED``; with ``AIS_ENABLE_LIVE_VLM=0`` it still fails
     closed with HTTP 403 ``LIVE_VLM_NOT_AUTHORIZED``. Zero network calls.
  4. The HTTP request default mode stays ``replay`` (only the browser select
     defaults to ``live``); API contract is unchanged.

All fixtures are inline; ZERO network, ZERO external files beyond the two web
source files, ZERO paid API calls, ZERO secrets.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ais.config import load_settings  # noqa: E402
from ais.pipeline import drawing_intake as di  # noqa: E402
from ais.server import create_app  # noqa: E402

INDEX_HTML = REPO_ROOT / "ais" / "web" / "index.html"
APP_JS = REPO_ROOT / "ais" / "web" / "app.js"

_DUMMY_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16

_VLM_ENV_KEYS = (
    "GEMINI_API_KEY",
    "AIS_VLM_API_KEY",
    "AIS_VLM_PROVIDER",
    "AIS_VLM_MODEL",
    "AIS_VLM_BASE_URL",
    "AIS_VLM_MAX_RETRIES",
    "AIS_VLM_RETRY_BACKOFF_SECONDS",
    "AIS_VLM_FALLBACK_MODELS",
    "AIS_VLM_OPENAI_API_KEY",
    "OPENAI_API_KEY",
    "AIS_ENABLE_LIVE_VLM",
    di.ENV_ENABLE_LIVE_VLM,
)


@pytest.fixture(autouse=True)
def _clear_vlm_env(monkeypatch):
    for key in _VLM_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    calls: list = []

    def _boom(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("network call attempted in webui live dropdown test")

    monkeypatch.setattr("urllib.request.urlopen", _boom)
    return calls


def _settings(tmp_path):
    settings = load_settings(root=tmp_path, env={})
    settings.data_dir = tmp_path / "data"
    return settings


def _drawing_select_block(html: str) -> str:
    m = re.search(r'<select id="drawing-mode"[^>]*>(.*?)</select>', html, re.S)
    assert m, "missing <select id=\"drawing-mode\"> in index.html"
    return m.group(1)


# ---------------------------------------------------------------------------
# 1. Static UI checks: live option present, selected by default, honest copy
# ---------------------------------------------------------------------------
def test_index_html_has_live_option_selected_default_and_replay_mock_kept():
    html = INDEX_HTML.read_text(encoding="utf-8")
    block = _drawing_select_block(html)

    # exact option order: live (default) -> replay -> mock
    values = re.findall(r'<option value="([^"]+)"', block)
    assert values == ["live", "replay", "mock"], values

    # exactly one selected option, and it is live
    selected = re.findall(r'<option value="([^"]+)"[^>]*\bselected\b', block)
    assert selected == ["live"], selected
    assert re.search(r'<option value="live"\s+selected>', block)

    # live option label matches the v3 zip wording (real network + local key)
    live_opt = re.search(r'<option value="live"[^>]*>([^<]+)</option>', block).group(1)
    assert "真联网识图" in live_opt and "GEMINI_API_KEY" in live_opt
    replay_opt = re.search(r'<option value="replay"[^>]*>([^<]+)</option>', block).group(1)
    assert "回放" in replay_opt and "零外呼" in replay_opt
    mock_opt = re.search(r'<option value="mock"[^>]*>([^<]+)</option>', block).group(1)
    assert "契约测试" in mock_opt

    # honest section copy: live is real network, missing key = 503, kill switch = 403
    section = html[html.index('id="drawing-intake"'): html.index("</section>", html.index('id="drawing-intake"'))]
    for token in (
        "live 真联网",
        "GEMINI_API_KEY",
        "503 LIVE_VLM_NOT_CONFIGURED",
        "AIS_ENABLE_LIVE_VLM=0",
        "403 LIVE_VLM_NOT_AUTHORIZED",
        "绝不回退或伪造成功",
    ):
        assert token in section, f"missing honest live copy token in drawing-intake: {token}"

    # no external refs / forbidden wording regressions in index.html
    for bad in ("http://", "https://", "cdn.", "unpkg", "jsdelivr"):
        assert bad not in html, f"external reference in index.html: {bad}"
    for bad in ("已连接", "已连上", "绿灯已亮", "连接成功"):
        assert bad not in html, f"forbidden wording in index.html: {bad}"


# ---------------------------------------------------------------------------
# 2. Static JS checks: live status hint + honest 503/403 error mapping
# ---------------------------------------------------------------------------
def test_app_js_live_status_hint_and_honest_error_codes():
    js = APP_JS.read_text(encoding="utf-8")
    for token in (
        'mode === "live"',
        "真联网 · 用本机 / .env 的 GEMINI_API_KEY",
        "未配置 Key 会返回 503",
        "replay/mock 零外呼",
        '"LIVE_VLM_NOT_CONFIGURED"',
        "503 LIVE_VLM_NOT_CONFIGURED",
        "本机未配置视觉 Key",
        "未发出任何请求",
        '"LIVE_VLM_NOT_AUTHORIZED"',
        "403 LIVE_VLM_NOT_AUTHORIZED",
        "AIS_ENABLE_LIVE_VLM=0",
    ):
        assert token in js, f"missing live dropdown JS token: {token}"
    # no external URLs introduced
    assert "http://" not in js and "https://" not in js

    found = shutil.which("node")
    node = Path(found) if found else None
    if node is None or not node.exists():
        # workspace-local node fallback (relative to the repo root, no absolute path baked in)
        ws = REPO_ROOT.parents[1] if len(REPO_ROOT.parents) > 1 else REPO_ROOT.parent
        cand = ws / ".tools" / "node22" / "bin" / "node"
        node = cand if cand.exists() else None
    if node is None or not node.exists():
        pytest.skip("node binary not available for JS syntax check")
    proc = subprocess.run([str(node), "--check", str(APP_JS)], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr or proc.stdout


# ---------------------------------------------------------------------------
# 3. Default UI live submission still fails closed 503 / 403 (zero network)
# ---------------------------------------------------------------------------
def test_live_submission_without_key_returns_503_honest(tmp_path, _no_network):
    app = create_app(settings=_settings(tmp_path))
    with TestClient(app) as client:
        # exactly what the UI's default <option value="live" selected> submits
        r = client.post(
            "/api/v2/drawing/extract",
            files={"file": ("drawing.png", _DUMMY_PNG, "image/png")},
            data={"mode": "live", "build": "0", "include_stl": "0"},
        )
    assert r.status_code == 503, r.text
    err = r.json()
    assert err["ok"] is False
    assert err["error"]["code"] == "LIVE_VLM_NOT_CONFIGURED"
    assert err["error"]["live_vlm_call"] is False
    assert err["error"]["real_vlm_connected"] is False
    # never a fake success / replay fallback payload
    assert "session_id" not in err and "stl_base64" not in err
    assert _no_network == []


def test_live_submission_with_kill_switch_returns_403_honest(tmp_path, monkeypatch, _no_network):
    monkeypatch.setenv("AIS_ENABLE_LIVE_VLM", "0")
    app = create_app(settings=_settings(tmp_path))
    with TestClient(app) as client:
        r = client.post(
            "/api/v2/drawing/extract",
            files={"file": ("drawing.png", _DUMMY_PNG, "image/png")},
            data={"mode": "live", "build": "0", "include_stl": "0"},
        )
    assert r.status_code == 403, r.text
    err = r.json()
    assert err["ok"] is False
    assert err["error"]["code"] == "LIVE_VLM_NOT_AUTHORIZED"
    assert err["error"]["live_vlm_call"] is False
    assert "session_id" not in err
    assert _no_network == []


# ---------------------------------------------------------------------------
# 4. API request default stays replay (UI-only default)
# ---------------------------------------------------------------------------
def test_api_contract_default_mode_stays_replay(tmp_path):
    app = create_app(settings=_settings(tmp_path))
    with TestClient(app) as client:
        c = client.get("/api/v2/drawing/contract")
        assert c.status_code == 200
        doc = c.json()
    assert doc["default_mode"] == "replay"
    assert doc["modes"] == ["replay", "mock", "live"]
    assert doc["zero_external_calls_by_default"] is True
