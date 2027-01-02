"""E3 本地连接器：执行审计日志（哈希链 JSONL，纯 stdlib）。

每次脚本执行 / 模型打开 / 保存 / 导出都会生成一条审计记录：

  * ``script_sha256``：脚本文本 SHA-256 指纹（模型转换则为输入/输出内容哈希）；
  * ``status`` / ``error_code`` / ``duration_s`` / ``command_kind`` / ``shell``；
  * ``env_keys``：只记录子进程环境变量**键名**，绝不记录值（防止泄露）；
  * 记录之间以 ``prev_hash → entry_hash`` 串成哈希链，任何篡改由 :meth:`verify`
    检测；可选落盘为 JSONL（追加写 + fsync）。

审计记录**不包含**任何本机绝对路径（只存脱敏文件名 / 相对路径 / 哈希）。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def sha256_hex(data: bytes | bytearray | memoryview | str) -> str:
    """统一 SHA-256 十六进制辅助（str 按 UTF-8 编码）。"""
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(bytes(data)).hexdigest()


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compute_entry_hash(prev_hash: str, payload: dict[str, Any]) -> str:
    """对 ``prev_hash + 规范化 payload`` 求 SHA-256。"""
    return hashlib.sha256((str(prev_hash) + "\n" + _canonical_json(payload)).encode("utf-8")).hexdigest()


GENESIS_HASH = "0" * 64


class ExecutionAuditLog:
    """内存 + 可选 JSONL 落盘的哈希链审计日志。"""

    def __init__(self, path: str | Path | None = None) -> None:
        self._entries: list[dict[str, Any]] = []
        self._path: Path | None = Path(path) if path is not None else None
        if self._path is not None and self._path.exists():
            self._load_existing()

    # ------------------------------------------------------------------ #
    def _load_existing(self) -> None:
        assert self._path is not None
        for line in self._path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            entry = json.loads(line)
            if isinstance(entry, dict):
                self._entries.append(entry)

    def append(self, payload: dict[str, Any]) -> dict[str, Any]:
        """追加一条记录（自动补 seq / timestamp / prev_hash / entry_hash），返回该记录副本。"""
        prev_hash = self._entries[-1]["entry_hash"] if self._entries else GENESIS_HASH
        body = dict(payload)
        for forbidden in ("seq", "timestamp", "prev_hash", "entry_hash"):
            body.pop(forbidden, None)
        record: dict[str, Any] = {
            "seq": len(self._entries),
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            **body,
            "prev_hash": prev_hash,
        }
        record["entry_hash"] = compute_entry_hash(prev_hash, {k: v for k, v in record.items() if k != "entry_hash"})
        self._entries.append(record)
        self._persist(record)
        return dict(record)

    def _persist(self, record: dict[str, Any]) -> None:
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._path, "a", encoding="utf-8") as fh:
            fh.write(_canonical_json(record) + "\n")
            fh.flush()
            try:
                import os

                os.fsync(fh.fileno())
            except OSError:  # pragma: no cover - 平台文件系统差异
                pass

    # ------------------------------------------------------------------ #
    def entries(self) -> list[dict[str, Any]]:
        return [dict(e) for e in self._entries]

    def __len__(self) -> int:
        return len(self._entries)

    def verify(self) -> bool:
        """验证哈希链完整：seq 连续、prev_hash 链接正确、entry_hash 可复算。"""
        prev = GENESIS_HASH
        for index, entry in enumerate(self._entries):
            if not isinstance(entry, dict):
                return False
            if entry.get("seq") != index:
                return False
            if entry.get("prev_hash") != prev:
                return False
            expected = compute_entry_hash(prev, {k: v for k, v in entry.items() if k != "entry_hash"})
            if entry.get("entry_hash") != expected:
                return False
            prev = expected
        return True

    def verify_chain(self) -> dict[str, Any]:
        return {"ok": bool(self.verify()), "entries": len(self._entries), "genesis_hash": GENESIS_HASH}


__all__ = [
    "GENESIS_HASH",
    "ExecutionAuditLog",
    "compute_entry_hash",
    "sha256_hex",
]
