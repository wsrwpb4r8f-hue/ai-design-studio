"""Run-directory artifact store with hard resource limits and path containment.

Every deliverable written by an agent goes through :class:`ArtifactStore` so
that the resource guardrails (total bytes + file count), the permission
whitelist (contained relative paths only) and the SHA-256 fingerprint
manifest are enforced at one choke point.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from ais.agents.contracts import (
    ERR_RESOURCE_BYTES,
    ERR_RESOURCE_FILES,
    GuardrailViolation,
    OrchestrationError,
    _jsonable,
    sha256_hex,
)
from ais.agents.guards import PermissionPolicy


@dataclass
class ArtifactRecord:
    path: str
    kind: str
    bytes: int
    sha256: str
    producer_step: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "kind": self.kind,
            "bytes": int(self.bytes),
            "sha256": self.sha256,
            "producer_step": self.producer_step,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ArtifactRecord":
        return cls(
            path=str(data["path"]),
            kind=str(data.get("kind") or "file"),
            bytes=int(data["bytes"]),
            sha256=str(data["sha256"]),
            producer_step=str(data.get("producer_step") or ""),
        )


class ArtifactStore:
    """Contained, budget-enforced artifact writer under ``<run_dir>/artifacts``."""

    def __init__(
        self,
        run_dir: str | os.PathLike[str],
        policy: PermissionPolicy,
        *,
        max_output_bytes: int,
        max_files: int,
    ):
        self.run_dir = Path(run_dir)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.policy = policy
        self.max_output_bytes = int(max_output_bytes)
        self.max_files = int(max_files)
        self._records: dict[str, ArtifactRecord] = {}
        self.order: list[str] = []

    # -- state ----------------------------------------------------------- #
    @property
    def file_count(self) -> int:
        return len(self._records)

    @property
    def total_bytes(self) -> int:
        return sum(r.bytes for r in self._records.values())

    def records(self) -> list[ArtifactRecord]:
        return [self._records[p] for p in self.order]

    def records_dict(self) -> list[dict[str, Any]]:
        return [r.to_dict() for r in self.records()]

    def records_for_step(self, step_id: str) -> list[dict[str, Any]]:
        return [r.to_dict() for r in self.records() if r.producer_step == step_id]

    def get(self, path: str) -> ArtifactRecord | None:
        return self._records.get(path)

    def restore(self, records: Iterable[Mapping[str, Any]]) -> None:
        """Restore records from a verified checkpoint."""
        self._records.clear()
        self.order.clear()
        for raw in records:
            rec = ArtifactRecord.from_dict(raw)
            if rec.path not in self._records:
                self.order.append(rec.path)
            self._records[rec.path] = rec

    # -- write / read ---------------------------------------------------- #
    def write_bytes(self, rel_path: str, data: bytes, *, kind: str, producer_step: str) -> dict[str, Any]:
        payload = bytes(data)
        norm, target = self.policy.resolve_rel_path(self.run_dir, rel_path)
        existing = self._records.get(norm)
        delta = len(payload) - (existing.bytes if existing is not None else 0)
        new_count = self.file_count + (0 if existing is not None else 1)
        if new_count > self.max_files:
            raise GuardrailViolation(
                ERR_RESOURCE_FILES,
                f"artifact file limit exceeded: {new_count} > max_files={self.max_files}",
                would_be_files=new_count,
                max_files=self.max_files,
                path=norm,
            )
        if self.total_bytes + delta > self.max_output_bytes:
            raise GuardrailViolation(
                ERR_RESOURCE_BYTES,
                f"artifact byte limit exceeded: {self.total_bytes + delta} > max_output_bytes={self.max_output_bytes}",
                would_be_bytes=self.total_bytes + delta,
                max_output_bytes=self.max_output_bytes,
                path=norm,
            )
        # last line of defence: the resolved target must still be inside run_dir
        root = self.run_dir.resolve()
        try:
            target.resolve().relative_to(root)
        except ValueError:  # pragma: no cover - resolve_rel_path already checked
            raise GuardrailViolation("PERMISSION_DENIED_PATH", "artifact path escapes the run directory", path=norm) from None
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        with tmp.open("wb") as fh:
            fh.write(payload)
        os.replace(tmp, target)
        rec = ArtifactRecord(
            path=norm,
            kind=str(kind),
            bytes=len(payload),
            sha256=sha256_hex(payload),
            producer_step=str(producer_step),
        )
        if norm not in self._records:
            self.order.append(norm)
        self._records[norm] = rec
        return rec.to_dict()

    def read_bytes(self, rel_path: str) -> bytes:
        norm, target = self.policy.resolve_rel_path(self.run_dir, rel_path)
        if not target.is_file():
            raise OrchestrationError("ARTIFACT_MISSING", f"artifact {norm!r} does not exist on disk", path=norm)
        return target.read_bytes()

    def exists(self, rel_path: str) -> bool:
        try:
            norm, target = self.policy.resolve_rel_path(self.run_dir, rel_path)
        except GuardrailViolation:
            return False
        return norm in self._records and target.is_file()

    def verify_all(self) -> dict[str, Any]:
        """Re-read every artifact from disk and compare bytes + SHA-256."""
        items: list[dict[str, Any]] = []
        all_ok = True
        for rec in self.records():
            try:
                _, target = self.policy.resolve_rel_path(self.run_dir, rec.path)
            except GuardrailViolation:
                items.append({"path": rec.path, "exists": False, "bytes_match": False, "sha256_match": False})
                all_ok = False
                continue
            if not target.is_file():
                items.append({"path": rec.path, "exists": False, "bytes_match": False, "sha256_match": False})
                all_ok = False
                continue
            raw = target.read_bytes()
            digest = sha256_hex(raw)
            bytes_match = len(raw) == rec.bytes
            sha_match = digest == rec.sha256
            ok = bytes_match and sha_match
            all_ok = all_ok and ok
            items.append(
                {
                    "path": rec.path,
                    "exists": True,
                    "bytes_match": bool(bytes_match),
                    "sha256_match": bool(sha_match),
                    "bytes": len(raw),
                    "sha256": digest,
                }
            )
        return {
            "all_ok": bool(all_ok),
            "count": len(items),
            "total_bytes": self.total_bytes,
            "items": items,
        }


__all__ = ["ArtifactRecord", "ArtifactStore"]
