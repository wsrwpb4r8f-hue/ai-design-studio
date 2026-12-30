"""Local project store: directory + JSON files (no deletion, versions preserved).

Layout (docs/ARCHITECTURE.md §2, §11)::

    data/projects/{project_id}/
      project.json
      spec.json
      versions/v{n}/
        spec.json, script.py, part.step, part.stl, measure.json, check.json,
        repair_log.json, version_meta.json

Deleting files is an approval-gated red line (ApprovalGate.delete_file); this
store intentionally has no delete method. Versions are append-only: failed
attempts stay on disk too so the UI can show the full history and the last
usable version is never overwritten.
"""

from __future__ import annotations

import json
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

_SAFE_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_\-]{0,63}$")

ARTIFACT_FILES: dict[str, str] = {
    "step": "part.step",
    "stl": "part.stl",
    "measure": "measure.json",
    "check": "check.json",
    "repair_log": "repair_log.json",
    "spec": "spec.json",
    "script": "script.py",
    "meta": "version_meta.json",
}


def _dump(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _load(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


class ProjectStore:
    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir)
        self.projects_dir = self.data_dir / "projects"

    # -- paths -------------------------------------------------------------
    def _project_dir(self, project_id: str) -> Path:
        if not isinstance(project_id, str) or not _SAFE_ID.match(project_id):
            raise ValueError(f"invalid project_id {project_id!r}")
        return self.projects_dir / project_id

    def project_dir(self, project_id: str) -> Path:
        return self._project_dir(project_id)

    @staticmethod
    def _check_version(version: int) -> int:
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise ValueError(f"invalid version {version!r}")
        return version

    # -- project CRUD ------------------------------------------------------
    def create_project(self, title: str, project_id: str | None = None) -> dict[str, Any]:
        pid = project_id or f"prj_{uuid.uuid4().hex[:10]}"
        pdir = self._project_dir(pid)
        if (pdir / "project.json").exists():
            raise FileExistsError(f"project {pid} already exists")
        pdir.mkdir(parents=True, exist_ok=True)
        now = time.time()
        meta = {
            "project_id": pid,
            "title": title,
            "created_at": now,
            "updated_at": now,
            "current_version": 0,
            "last_good_version": 0,
            "latest_version": 0,
            "state": "IDLE",
            "versions": [],
            "agent": {},
        }
        _dump(pdir / "project.json", meta)
        return meta

    def project_exists(self, project_id: str) -> bool:
        try:
            return (self._project_dir(project_id) / "project.json").exists()
        except ValueError:
            return False

    def load_project(self, project_id: str) -> dict[str, Any]:
        pdir = self._project_dir(project_id)
        return json.loads((pdir / "project.json").read_text(encoding="utf-8"))

    def update_project(self, project_id: str, **fields: Any) -> dict[str, Any]:
        meta = self.load_project(project_id)
        meta.update(fields)
        meta["updated_at"] = time.time()
        _dump(self._project_dir(project_id) / "project.json", meta)
        return meta

    def list_projects(self) -> list[dict[str, Any]]:
        if not self.projects_dir.exists():
            return []
        out: list[dict[str, Any]] = []
        for child in self.projects_dir.iterdir():
            if child.is_dir() and (child / "project.json").exists():
                try:
                    out.append(json.loads((child / "project.json").read_text(encoding="utf-8")))
                except Exception:  # pragma: no cover - corrupt entry is skipped, not deleted
                    continue
        out.sort(key=lambda m: float(m.get("updated_at") or m.get("created_at") or 0), reverse=True)
        return out

    # -- spec draft (root spec.json; also written by save_version) ----------
    def write_spec(self, project_id: str, spec: dict[str, Any]) -> Path:
        pdir = self._project_dir(project_id)
        if not (pdir / "project.json").exists():
            raise FileNotFoundError(f"project {project_id} does not exist")
        path = pdir / "spec.json"
        _dump(path, spec)
        return path

    def read_spec(self, project_id: str) -> dict[str, Any] | None:
        return _load(self._project_dir(project_id) / "spec.json")

    # -- versions ----------------------------------------------------------
    def _latest_number(self, meta: dict[str, Any]) -> int:
        versions = [int(v) for v in meta.get("versions", [])]
        return max(
            [0, int(meta.get("current_version", 0)), int(meta.get("latest_version", 0))] + versions
        )

    def next_version(self, project_id: str) -> int:
        meta = self.load_project(project_id)
        return self._latest_number(meta) + 1

    def save_version(
        self,
        project_id: str,
        version: int,
        *,
        spec: dict[str, Any],
        script: str,
        artifacts: dict[str, str] | None = None,
        measure: dict[str, Any] | None = None,
        checks: list[dict[str, Any]] | None = None,
        repair_log: dict[str, Any] | None = None,
        version_meta: dict[str, Any] | None = None,
        extra: dict[str, Any] | None = None,
        advance_current: bool = True,
    ) -> Path:
        """Persist one version directory. ``advance_current=False`` keeps the last good version current."""
        pdir = self._project_dir(project_id)
        if not (pdir / "project.json").exists():
            raise FileNotFoundError(f"project {project_id} does not exist")
        self._check_version(version)
        vdir = pdir / "versions" / f"v{version}"
        vdir.mkdir(parents=True, exist_ok=True)
        _dump(vdir / "spec.json", spec)
        _dump(pdir / "spec.json", spec)
        (vdir / "script.py").write_text(script, encoding="utf-8")
        for _name, src in (artifacts or {}).items():
            if src and Path(src).exists():
                shutil.copy2(src, vdir / Path(src).name)
        if measure is not None:
            _dump(vdir / "measure.json", measure)
        if checks is not None:
            _dump(vdir / "check.json", checks)
        if repair_log is not None:
            _dump(vdir / "repair_log.json", repair_log)
        if version_meta is not None:
            _dump(vdir / "version_meta.json", version_meta)
        if extra is not None:
            _dump(vdir / "extra.json", extra)

        meta = self.load_project(project_id)
        meta["latest_version"] = max(version, self._latest_number(meta))
        versions = meta.setdefault("versions", [])
        if version not in versions:
            versions.append(version)
        if advance_current:
            meta["current_version"] = max(version, int(meta.get("current_version", 0)))
        meta["updated_at"] = time.time()
        _dump(pdir / "project.json", meta)
        return vdir

    def list_versions(self, project_id: str) -> list[int]:
        return list(self.load_project(project_id).get("versions", []))

    def version_dir(self, project_id: str, version: int) -> Path:
        self._check_version(version)
        return self._project_dir(project_id) / "versions" / f"v{version}"

    def version_exists(self, project_id: str, version: int) -> bool:
        try:
            return self.version_dir(project_id, version).is_dir()
        except ValueError:
            return False

    def artifact_path(self, project_id: str, version: int, kind: str) -> Path:
        """Whitelist-only resolution of a version artifact (no path traversal possible)."""
        if kind not in ARTIFACT_FILES:
            raise ValueError(f"artifact kind {kind!r} is not allowed; allowed: {sorted(ARTIFACT_FILES)}")
        vdir = self.version_dir(project_id, version)
        path = (vdir / ARTIFACT_FILES[kind]).resolve()
        base = vdir.resolve()
        if base not in path.parents:
            raise ValueError("artifact path escapes version directory")
        return path

    def version_meta(self, project_id: str, version: int) -> dict[str, Any]:
        vdir = self.version_dir(project_id, version)
        data = _load(vdir / "version_meta.json")
        if data is None:
            data = {"version": version, "status": "unknown"}
        data.setdefault("version", version)
        data["artifacts"] = {k: (vdir / fname).exists() for k, fname in ARTIFACT_FILES.items()}
        return data

    def version_view(self, project_id: str, version: int) -> dict[str, Any]:
        """Complete read-only view of one version (for history / rollback inspection)."""
        vdir = self.version_dir(project_id, version)
        if not vdir.is_dir():
            raise FileNotFoundError(f"version v{version} not found in project {project_id}")
        return {
            "version": version,
            "meta": self.version_meta(project_id, version),
            "spec": _load(vdir / "spec.json"),
            "checks": _load(vdir / "check.json"),
            "measure": _load(vdir / "measure.json"),
            "repair_log": _load(vdir / "repair_log.json"),
            "script": (vdir / "script.py").read_text(encoding="utf-8") if (vdir / "script.py").exists() else None,
        }

    def list_version_meta(self, project_id: str) -> list[dict[str, Any]]:
        out = []
        for v in sorted(self.list_versions(project_id)):
            if self.version_exists(project_id, v):
                out.append(self.version_meta(project_id, v))
        return out
