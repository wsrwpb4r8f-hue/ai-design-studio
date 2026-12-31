#!/usr/bin/env python3
"""Local live-sandbox HTTP server for the Web UI v2 demo bundle.

Serves the static bundle (index.html / app.js / data/…) on 127.0.0.1 and adds a
tiny JSON API so the browser can run the REAL clarification loop:

    GET  /mode.json    -> {"live_api": true, "mode": "live", ...}   (overrides the
                          static bundle's live_api=false at request time — no 404)
    GET  /api/health   -> {"ok": true, "mode": "live", ...}
    POST /api/clarify  -> {"image_id": ..., "answers": {...}}
                          runs ais.pipeline.clarification_session.apply_answers()
                          = drawing_to_spec re-run + validate_spec + real
                          build123d 0.15 sandbox build (C1–C5) and returns the
                          outcome (inline indexed STL mesh when ready=true).

Bound to 127.0.0.1 only. Zero LLM calls, zero external network.

Usage:
    .venv/bin/python scripts/serve_webui_v2_demo.py \\
        --bundle /workspace/downloads/ais-web-ui-v2-demo --port 8765
    # open http://127.0.0.1:8765/index.html
"""

from __future__ import annotations

import argparse
import functools
import http.server
import json
import socketserver
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ais.pipeline import clarification_session as cs  # noqa: E402
from ais.sandbox import SandboxConfig  # noqa: E402

DEFAULT_BUNDLE = Path("/workspace/downloads/ais-web-ui-v2-demo")
DEFAULT_PREDICTIONS = Path(
    "/workspace/downloads/public-drawing-fixtures-2026-12-31/predictions-repacked-evref-adapted.json"
)


def _build123d_version() -> str:
    try:
        import build123d

        return str(getattr(build123d, "__version__", "unknown"))
    except Exception:
        return "unknown"


class Handler(http.server.SimpleHTTPRequestHandler):
    predictions: dict[str, dict[str, Any]] = {}
    build123d_version: str = "unknown"

    def log_message(self, fmt: str, *args: Any) -> None:  # concise server log
        sys.stderr.write("[serve] " + (fmt % args) + "\n")

    def _send_json(self, obj: Any, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/mode.json":
            return self._send_json(
                {
                    "live_api": True,
                    "mode": "live",
                    "build123d_version": self.build123d_version,
                    "note": "本地实时沙箱：scripts/serve_webui_v2_demo.py（drawing_to_spec + build123d 0.15 沙盒）",
                }
            )
        if path == "/api/health":
            return self._send_json(
                {
                    "ok": True,
                    "mode": "live",
                    "build123d_version": self.build123d_version,
                    "engine": "ais-local-sandbox",
                    "parts": sorted(self.predictions),
                }
            )
        return super().do_GET()

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path != "/api/clarify":
            return self._send_json({"error": "not found"}, 404)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 200_000:
                raise ValueError("bad request body length")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("request body must be a JSON object")
            image_id = payload.get("image_id")
            answers = payload.get("answers") or {}
            rec = self.predictions.get(str(image_id))
            if rec is None:
                return self._send_json({"error": f"unknown image_id {image_id!r}"}, 404)
            outcome = cs.apply_answers(
                rec,
                answers,
                build=True,
                # generous limits: RLIMIT_NPROC is per-UID, so a running browser (many
                # helper processes/threads) would otherwise starve the sandbox child;
                # build123d/OCCT also needs a few threads to import cleanly.
                sandbox_config=SandboxConfig(wall_seconds=120.0, cpu_seconds=90, nproc=4096),
            )
            outcome["image_id"] = image_id
            outcome["mode"] = "live"
            return self._send_json(outcome)
        except ValueError as exc:
            return self._send_json(
                {"ready": False, "status": "bad_request", "error": str(exc), "open_questions": []}, 400
            )
        except Exception as exc:  # pragma: no cover - defensive
            return self._send_json(
                {
                    "ready": False,
                    "status": "server_error",
                    "error": f"{type(exc).__name__}: {exc}",
                    "open_questions": [],
                },
                500,
            )


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(bundle: Path, predictions_path: Path, host: str = "127.0.0.1", port: int = 8765):
    doc = json.loads(predictions_path.read_text(encoding="utf-8"))
    preds = {str(r.get("image_id")): r for r in doc.get("predictions") or [] if isinstance(r, dict)}
    Handler.predictions = preds
    Handler.build123d_version = _build123d_version()
    handler = functools.partial(Handler, directory=str(bundle))
    srv = _ThreadedHTTPServer((host, port), handler)
    return srv


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Live-sandbox HTTP server for the Web UI v2 demo bundle")
    ap.add_argument("--bundle", default=str(DEFAULT_BUNDLE))
    ap.add_argument("--predictions", default=str(DEFAULT_PREDICTIONS))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args(argv)
    if args.host not in ("127.0.0.1", "localhost"):
        print("refusing to bind a non-loopback address", file=sys.stderr)
        return 2
    bundle = Path(args.bundle)
    if not (bundle / "index.html").exists():
        print(f"missing bundle: {bundle}", file=sys.stderr)
        return 2
    srv = make_server(bundle, Path(args.predictions), args.host, args.port)
    print(f"[serve] http://{args.host}:{args.port}/index.html")
    print(f"[serve] live mode: /mode.json + /api/health + POST /api/clarify")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
