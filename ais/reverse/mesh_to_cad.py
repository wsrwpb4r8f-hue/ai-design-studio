"""C4：三角网格 → CAD 逆向的原型模块（体检 + 高置信度基本体拟合 + 可选 B-rep STEP 回读）。

设计目标只有一个字：**诚实**。本模块只对**高置信度的规则基本体**给出解析拟合结果，绝不把
带孔安装板、L 形支架、多孔法兰或自由曲面硬“捏”成长方体 / 圆柱。

能力边界
--------
1. **网格体检** ``inspect_mesh``：顶点/三角面/边计数、boundary 边、非流形边、绕序不一致边、
   连通分量、退化面、表面积、带符号体积、包围盒、体积质心、主惯性轴与主轴对齐角度。
2. **基本体拟合** ``fit_primitive``：
   * 仅两种解析基本体：``box``（长方体）与 ``cylinder``（有限圆柱）；
   * ``box``：从大平面法向聚类中取 3 个互相正交的方向构造定向包围盒；置信门禁 =
     法向对齐面积占比 ≥ 0.995、顶点到盒面最大残差 ≤ max(0.05 mm, 1e-3·对角线)、
     顶点 RMS 残差 ≤ 0.5×最大残差门限、体积相对误差 ≤ 0.2%、综合置信度 ≥ 0.90；
   * ``cylinder``：从大平面法向聚类取候选轴（端盖法向）；横向面法向须垂直于轴、
     端盖面法向须平行于轴（对齐面积占比 ≥ 0.995），对横向顶点做 Kåsa 代数最小二乘圆拟合；
     门禁 = 径向最大残差 ≤ max(0.05 mm, 1e-3·直径)、径向 RMS 残差 ≤ 0.5×最大残差门限、
     端盖平面度 ≤ 最大残差门限、横向顶点最大角间隙 ≤ 30°、体积相对误差 ≤ 0.5%、置信度 ≥ 0.90；
   * 任何门禁不过 → ``status="unsupported"``、``fit_type="unsupported"``、
     ``reason="freeform_or_insufficient_confidence"``；拓扑不合格的网格单独给出
     ``mesh_not_watertight`` / ``mesh_non_manifold`` / ``mesh_invalid_volume`` /
     ``multiple_components`` 等原因，同样不拟合。
   每个被评估的候选体都会留在 ``candidate_diagnostics`` 里（含失败原因与实测指标），方便审计。
3. **B-rep STEP 导出与回读** ``export_fitted_step``：仅当拟合被接受时，用 build123d 参数化
   重建 box / cylinder，``transform_shape`` 刚体变换到拟合位姿，导出 STEP 再用
   ``build123d.import_step`` 回读，报告体积误差、包围盒误差、实体/面计数与面几何类型。

零新依赖：仅 stdlib + 仓内既有 ``numpy`` / ``trimesh``（读网格）/ ``build123d``（STEP 导出回读）。
零外呼、零密钥、零费用。
"""

from __future__ import annotations

import hashlib
import math
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from ais import __version__

MODULE_NAME = "reverse_mesh_to_cad"
SCHEMA_VERSION = "1.0"
GENERATOR = f"AI Design Studio {__version__}"

SUPPORTED_MESH_SUFFIXES: tuple[str, ...] = (".stl", ".obj", ".3mf")
MAX_MESH_BYTES = 32 * 1024 * 1024
MAX_TRIANGLES = 500_000

# --- 通用门禁 -----------------------------------------------------------------
ANGLE_TOL_DEG = 1.0  # 平面法向对齐 / 法向聚类的角度容差
MIN_AXIS_CLUSTER_AREA_FRACTION = 0.005  # 法向聚类候选轴的最小面积占比（0.5%）
MAX_CYLINDER_CANDIDATE_AXES = 4  # 最多评估的候选轴数量（按聚类面积降序）
RESID_FLOOR_MM = 0.05  # 残差绝对下限（mm）；与 STEP 默认 0.05 mm 三角化容差同量级
RESID_REL_FRACTION = 1e-3  # 残差相对尺度系数（× 对角线 / 直径）
MIN_CONFIDENCE = 0.90
CONF_W_NORM = 0.45
CONF_W_RESID = 0.35
CONF_W_VOLUME = 0.20

BOX_MIN_NORMAL_AREA_FRACTION = 0.995
BOX_MAX_VOLUME_REL_ERR = 0.002
BOX_RESID_FLOOR_MM = RESID_FLOOR_MM

CYL_MIN_NORMAL_AREA_FRACTION = 0.995
CYL_MAX_VOLUME_REL_ERR = 0.005
CYL_RESID_FLOOR_MM = RESID_FLOOR_MM
CYL_MAX_ANGULAR_GAP_DEG = 30.0

_HONESTY_NOTE = (
    "本模块仅对高置信度的纯长方体 / 纯圆柱给出解析拟合；带孔、圆角、L 形、多半径同轴等"
    "复杂零件会诚实返回 status=unsupported，绝不把外观网格当作精密 CAD。"
)


# =========================================================================== #
# 错误类型
# =========================================================================== #
class MeshReverseError(ValueError):
    """结构化失败：``code`` / ``message`` / ``status_code`` / ``details``。"""

    def __init__(self, code: str, message: str, *, status_code: int = 400, **details: Any) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.status_code = int(status_code)
        self.details = dict(details)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        out.update(self.details)
        return out


# =========================================================================== #
# 小工具
# =========================================================================== #
def _r(x: Any, n: int = 6) -> float:
    """把 numpy / float 统一成有限 JSON 浮点数（None / NaN / inf → None）。"""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None  # type: ignore[return-value]
    if not math.isfinite(v):
        return None  # type: ignore[return-value]
    if v == 0.0:
        return 0.0
    return float(round(v, n))


def _rv(values: Sequence[Any], n: int = 6) -> list[float]:
    return [_r(x, n) for x in values]  # type: ignore[misc]


def _unit(vec: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(vec))
    if n <= 1e-15:
        return np.zeros(3, dtype=np.float64)
    return np.asarray(vec, dtype=np.float64) / n


def _safe_basename(name: str | None) -> str | None:
    if not name:
        return None
    base = Path(str(name).replace("\\", "/")).name.strip()
    base = "".join(ch for ch in base if ch.isprintable() and ch not in "\x00")
    return base[:120] or None


def _default_thresholds() -> dict[str, Any]:
    return {
        "angle_tolerance_deg": ANGLE_TOL_DEG,
        "min_axis_cluster_area_fraction": MIN_AXIS_CLUSTER_AREA_FRACTION,
        "min_confidence": MIN_CONFIDENCE,
        "confidence_weights": {
            "normal_alignment": CONF_W_NORM,
            "residual": CONF_W_RESID,
            "volume": CONF_W_VOLUME,
        },
        "box": {
            "min_normal_area_fraction": BOX_MIN_NORMAL_AREA_FRACTION,
            "max_volume_relative_error": BOX_MAX_VOLUME_REL_ERR,
            "resid_floor_mm": BOX_RESID_FLOOR_MM,
            "resid_diagonal_fraction": RESID_REL_FRACTION,
        },
        "cylinder": {
            "min_normal_area_fraction": CYL_MIN_NORMAL_AREA_FRACTION,
            "max_volume_relative_error": CYL_MAX_VOLUME_REL_ERR,
            "resid_floor_mm": CYL_RESID_FLOOR_MM,
            "resid_diameter_fraction": RESID_REL_FRACTION,
            "max_lateral_angular_gap_deg": CYL_MAX_ANGULAR_GAP_DEG,
        },
    }


# =========================================================================== #
# 网格读入
# =========================================================================== #
def _clean_arrays(vertices: Any, faces: Any) -> tuple[np.ndarray, np.ndarray, int]:
    """校验并清理顶点/面数组；丢弃零面积退化三角面并如实计数。"""
    v = np.asarray(vertices, dtype=np.float64)
    f = np.asarray(faces, dtype=np.int64)
    if v.ndim != 2 or v.shape[1] != 3:
        raise MeshReverseError("INVALID_MESH", "vertices must be an (N, 3) array", status_code=422)
    if f.ndim != 2 or f.shape[1] != 3:
        raise MeshReverseError("INVALID_MESH", "faces must be an (M, 3) triangle array", status_code=422)
    if f.shape[0] == 0 or v.shape[0] < 4:
        raise MeshReverseError("EMPTY_MESH", "mesh has no triangles or too few vertices", status_code=422)
    if f.shape[0] > MAX_TRIANGLES:
        raise MeshReverseError(
            "MESH_TOO_LARGE",
            f"mesh has too many triangles ({int(f.shape[0])} > {MAX_TRIANGLES})",
            status_code=413,
            triangles=int(f.shape[0]),
            limit=MAX_TRIANGLES,
        )
    if not np.all(np.isfinite(v)):
        raise MeshReverseError("INVALID_MESH", "mesh contains NaN/inf vertex coordinates", status_code=422)
    if int(f.min()) < 0 or int(f.max()) >= v.shape[0]:
        raise MeshReverseError("INVALID_MESH", "face index out of vertex range", status_code=422)

    tri = v[f]
    cr = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    area2 = np.linalg.norm(cr, axis=1)
    keep = area2 > 1e-12
    dropped = int(np.count_nonzero(~keep))
    if not np.any(keep):
        raise MeshReverseError("EMPTY_MESH", "all triangles are degenerate (zero area)", status_code=422)
    f_clean = np.ascontiguousarray(f[keep], dtype=np.int64)
    # 去掉未被任何面引用的孤立顶点，保持索引一致
    used = np.unique(f_clean)
    remap = -np.ones(v.shape[0], dtype=np.int64)
    remap[used] = np.arange(used.shape[0], dtype=np.int64)
    v_clean = np.ascontiguousarray(v[used], dtype=np.float64)
    f_clean = np.ascontiguousarray(remap[f_clean], dtype=np.int64)
    if f_clean.shape[0] > MAX_TRIANGLES:
        raise MeshReverseError(
            "MESH_TOO_LARGE",
            f"mesh has too many triangles ({int(f_clean.shape[0])} > {MAX_TRIANGLES})",
            status_code=413,
        )
    return v_clean, f_clean, dropped


def _validate_suffix(filename: str | None) -> str:
    base = _safe_basename(filename)
    if not base:
        raise MeshReverseError(
            "UNSUPPORTED_FORMAT",
            "filename is required and must end with .stl, .obj or .3mf",
            status_code=422,
        )
    suffix = Path(base).suffix.lower()
    if suffix not in SUPPORTED_MESH_SUFFIXES:
        shown = suffix or "(none)"
        raise MeshReverseError(
            "UNSUPPORTED_FORMAT",
            f"unsupported mesh format {shown!r}; supported: {', '.join(SUPPORTED_MESH_SUFFIXES)}",
            status_code=422,
        )
    return suffix


def _load_with_trimesh(raw: bytes, suffix: str) -> tuple[np.ndarray, np.ndarray]:
    try:
        import trimesh  # 仓内既有依赖
    except Exception:  # pragma: no cover - trimesh 是 pyproject 运行时依赖
        raise MeshReverseError(
            "MESH_LOADER_UNAVAILABLE",
            "trimesh is not importable in this environment",
            status_code=503,
        ) from None
    with tempfile.TemporaryDirectory(prefix="ais-c4-mesh-") as tmp:
        p = Path(tmp) / f"input{suffix}"
        p.write_bytes(raw)
        try:
            loaded = trimesh.load(str(p), force="mesh", process=True)
        except Exception:
            raise MeshReverseError(
                "MESH_LOAD_FAILED",
                f"failed to parse {suffix} mesh content",
                status_code=422,
                format=suffix.lstrip("."),
            ) from None
    if loaded is None:
        raise MeshReverseError("MESH_LOAD_FAILED", "mesh loader returned no geometry", status_code=422)
    if isinstance(loaded, trimesh.Scene):
        geoms = [g for g in loaded.geometry.values() if isinstance(g, trimesh.Trimesh)]
        if not geoms:
            raise MeshReverseError("EMPTY_MESH", "scene contains no triangle mesh", status_code=422)
        loaded = trimesh.util.concatenate(geoms)
    if not isinstance(loaded, trimesh.Trimesh):
        raise MeshReverseError("INVALID_MESH", "loaded geometry is not a triangle mesh", status_code=422)
    # OBJ 常按 v/vn/vt 组合复制顶点；按坐标焊合后才是可用于拓扑体检的流形拓扑
    try:
        loaded.merge_vertices(digits_vertex=9)
    except Exception:
        pass
    return np.asarray(loaded.vertices, dtype=np.float64), np.asarray(loaded.faces, dtype=np.int64)


def load_mesh_bytes(
    raw: bytes | bytearray | memoryview,
    filename: str,
    *,
    max_bytes: int = MAX_MESH_BYTES,
) -> tuple[np.ndarray, np.ndarray, dict[str, Any]]:
    """从内存字节读入 STL / OBJ / 3MF 网格（经 trimesh 解析并焊合顶点）。"""
    suffix = _validate_suffix(filename)
    data = bytes(raw)
    if len(data) == 0:
        raise MeshReverseError("EMPTY_FILE", "uploaded mesh is empty", status_code=422)
    if len(data) > int(max_bytes):
        raise MeshReverseError(
            "FILE_TOO_LARGE",
            f"mesh file exceeds limit ({len(data)} > {int(max_bytes)} bytes)",
            status_code=413,
            limit_bytes=int(max_bytes),
        )
    vertices, faces = _load_with_trimesh(data, suffix)
    v, f, dropped = _clean_arrays(vertices, faces)
    meta = {
        "format": suffix.lstrip("."),
        "basename": _safe_basename(filename),
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "degenerate_faces_dropped": dropped,
    }
    return v, f, meta


def load_mesh_file(path: str | Path, *, max_bytes: int = MAX_MESH_BYTES) -> tuple[np.ndarray, np.ndarray, dict[str, Any]]:
    """从本地路径读入网格文件（错误消息只含 basename，不回显目录）。"""
    p = Path(path)
    base = _safe_basename(p.name) or "mesh"
    if not p.is_file():
        raise MeshReverseError("FILE_NOT_FOUND", f"mesh file not found: {base}", status_code=404)
    size = p.stat().st_size
    if size > int(max_bytes):
        raise MeshReverseError(
            "FILE_TOO_LARGE",
            f"mesh file exceeds limit ({size} > {int(max_bytes)} bytes)",
            status_code=413,
            limit_bytes=int(max_bytes),
        )
    return load_mesh_bytes(p.read_bytes(), base, max_bytes=max_bytes)


# =========================================================================== #
# 网格体检
# =========================================================================== #
class _UnionFind:
    __slots__ = ("parent",)

    def __init__(self, n: int) -> None:
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        p = self.parent
        while p[x] != x:
            p[x] = p[p[x]]
            x = p[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            if ra < rb:
                self.parent[rb] = ra
            else:
                self.parent[ra] = rb


def _count_components(n_vertices: int, faces: np.ndarray) -> int:
    uf = _UnionFind(n_vertices)
    for a, b, c in faces.tolist():
        uf.union(a, b)
        uf.union(b, c)
    return len({uf.find(i) for i in range(n_vertices)})


def _face_geometry(vertices: np.ndarray, faces: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """返回 ``(areas_mm2, unit_normals)``；退化面已在上游剔除。"""
    tri = vertices[faces]
    cr = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    area2 = np.linalg.norm(cr, axis=1)
    areas = 0.5 * area2
    normals = cr / np.maximum(area2[:, None], 1e-30)
    return areas, normals


def _edge_topology(faces: np.ndarray, n_vertices: int) -> dict[str, int]:
    """统计无向边重数、边界边、非流形边与绕序不一致边（纯 numpy）。"""
    m = faces.shape[0]
    fr = faces.reshape(-1)
    to = faces[:, [1, 2, 0]].reshape(-1)
    lo = np.minimum(fr, to)
    hi = np.maximum(fr, to)
    key = lo.astype(np.int64) * int(n_vertices) + hi.astype(np.int64)
    sign = np.where(fr < to, 1, -1).astype(np.int64)
    uniq, inv, counts = np.unique(key, return_inverse=True, return_counts=True)
    sign_sum = np.bincount(inv, weights=sign, minlength=uniq.shape[0])
    boundary = int(np.count_nonzero(counts == 1))
    non_manifold = int(np.count_nonzero(counts > 2))
    inconsistent = int(np.count_nonzero((counts == 2) & (np.abs(sign_sum) > 0)))
    boundary_or_multi = counts != 2
    return {
        "edge_count": int(uniq.shape[0]),
        "boundary_edge_count": boundary,
        "non_manifold_edge_count": non_manifold,
        "inconsistent_winding_edge_count": inconsistent,
        "directed_edge_count": int(3 * m),
        "open_or_multi_edge_count": int(np.count_nonzero(boundary_or_multi)),
    }


def inspect_mesh(vertices: Any, faces: Any, *, dropped_degenerate: int = 0) -> dict[str, Any]:
    """对真实三角网格做体检（拓扑 + 度量 + 主轴）。"""
    v = np.ascontiguousarray(vertices, dtype=np.float64)
    f = np.ascontiguousarray(faces, dtype=np.int64)
    if v.ndim != 2 or v.shape[1] != 3 or f.ndim != 2 or f.shape[1] != 3 or f.shape[0] == 0:
        raise MeshReverseError("INVALID_MESH", "inspect_mesh expects cleaned (N,3) vertices and (M,3) faces", status_code=422)
    n_v = int(v.shape[0])
    n_f = int(f.shape[0])
    areas, normals = _face_geometry(v, f)
    total_area = float(areas.sum())
    tri = v[f]
    signed_volume = float(np.einsum("ij,ij->i", tri[:, 0], np.cross(tri[:, 1], tri[:, 2])).sum() / 6.0)
    topo = _edge_topology(f, n_v)
    components = _count_components(n_v, f)

    bmin = v.min(axis=0)
    bmax = v.max(axis=0)
    bsize = bmax - bmin

    # 精确面积加权曲面二阶矩（与三角化对角线走向无关）
    tri_f = v[f]
    s_tri = tri_f.sum(axis=1)  # (M,3)
    e_xx = np.zeros((3, 3), dtype=np.float64)
    for k in range(3):
        e_xx += np.einsum("i,ij,ik->jk", areas, tri_f[:, k], tri_f[:, k])
    e_xx += np.einsum("i,ij,ik->jk", areas, s_tri, s_tri)
    e_xx /= 12.0 * max(total_area, 1e-30)
    mean = (areas[:, None] * (s_tri / 3.0)).sum(axis=0) / max(total_area, 1e-30)
    cov = e_xx - np.outer(mean, mean)
    eigvals, eigvecs = np.linalg.eigh(cov)  # 升序
    order = np.argsort(eigvals)[::-1]
    eigvals = eigvals[order]
    eigvecs = eigvecs[:, order]
    axes = eigvecs.T  # 每行一个主轴（最大方差方向在前）
    # 统一符号（最大绝对分量取正）以便确定性输出
    axes = axes.copy()
    for i in range(3):
        k = int(np.argmax(np.abs(axes[i])))
        if axes[i, k] < 0:
            axes[i] = -axes[i]
    extents = np.ptp(v @ axes.T, axis=0)
    # 病态/退化特征值（如圆柱两个横向特征值相等）：该特征向量不唯一，不做“偏离世界轴角度”判断
    lam_max = float(eigvals[0]) if eigvals.size else 0.0
    degenerate = [False, False, False]
    for i in range(3):
        gaps = []
        if i > 0:
            gaps.append(abs(float(eigvals[i] - eigvals[i - 1])))
        if i < 2:
            gaps.append(abs(float(eigvals[i] - eigvals[i + 1])))
        degenerate[i] = bool(gaps and min(gaps) <= 1e-6 * max(lam_max, 1e-30))
    off_angles_raw: list[float | None] = []
    for i in range(3):
        if degenerate[i]:
            off_angles_raw.append(None)
            continue
        max_abs_comp = float(np.max(np.abs(axes[i])))
        off_angles_raw.append(float(np.degrees(np.arccos(min(1.0, max_abs_comp)))))
    off_valid = [a for a in off_angles_raw if a is not None]
    max_off: float | None = max(off_valid) if off_valid else None
    # 主轴与世界坐标轴对齐的稳健判据：世界系协方差矩阵非对角项相对最大对角项可忽略
    diag = np.diag(cov)
    max_diag = float(np.max(diag)) if diag.size else 0.0
    off_diag = float(np.max(np.abs(cov - np.diag(diag)))) if diag.size else 0.0
    offdiag_ratio = off_diag / max(max_diag, 1e-30)
    axis_aligned = bool(offdiag_ratio <= math.sin(math.radians(ANGLE_TOL_DEG)))

    # 体积质心（四面体分解，以原点为参考）
    tet_vol = np.einsum("ij,ij->i", tri[:, 0], np.cross(tri[:, 1], tri[:, 2])) / 6.0
    if abs(signed_volume) > 1e-12:
        tet_cent = (tri[:, 0] + tri[:, 1] + tri[:, 2]) / 4.0
        vol_centroid = (tet_vol[:, None] * tet_cent).sum(axis=0) / signed_volume
    else:
        vol_centroid = mean

    watertight = bool(
        topo["boundary_edge_count"] == 0
        and topo["non_manifold_edge_count"] == 0
        and topo["inconsistent_winding_edge_count"] == 0
        and n_f >= 4
    )
    winding_consistent = bool(topo["inconsistent_winding_edge_count"] == 0)
    euler = int(n_v - topo["edge_count"] + n_f)
    genus: int | None = None
    if watertight and components == 1:
        g2 = 2 - euler
        if g2 >= 0 and g2 % 2 == 0:
            genus = int(g2 // 2)

    issues: list[str] = []
    if topo["boundary_edge_count"] > 0:
        issues.append("boundary_edges_present")
    if topo["non_manifold_edge_count"] > 0:
        issues.append("non_manifold_edges_present")
    if topo["inconsistent_winding_edge_count"] > 0:
        issues.append("inconsistent_winding")
    if signed_volume < 0:
        issues.append("negative_signed_volume")
    if components != 1:
        issues.append("multiple_components")
    if dropped_degenerate > 0:
        issues.append("degenerate_faces_dropped")
    if not axis_aligned:
        issues.append("principal_axes_not_axis_aligned")

    return {
        "vertex_count": n_v,
        "face_count": n_f,
        "triangle_count": n_f,
        "edge_count": topo["edge_count"],
        "boundary_edge_count": topo["boundary_edge_count"],
        "non_manifold_edge_count": topo["non_manifold_edge_count"],
        "inconsistent_winding_edge_count": topo["inconsistent_winding_edge_count"],
        "watertight": watertight,
        "winding_consistent": winding_consistent,
        "connected_components": int(components),
        "degenerate_faces_dropped": int(dropped_degenerate),
        "euler_characteristic": euler,
        "genus": genus,
        "surface_area_mm2": _r(total_area, 6),
        "volume_mm3": _r(abs(signed_volume), 6),
        "signed_volume_mm3": _r(signed_volume, 6),
        "volume_centroid_mm": _rv(vol_centroid, 6),
        "surface_centroid_mm": _rv(mean, 6),
        "bbox": {
            "min_mm": _rv(bmin, 6),
            "max_mm": _rv(bmax, 6),
            "size_mm": _rv(bsize, 6),
        },
        "principal_axes": [[_r(x, 9) for x in row] for row in axes.tolist()],
        "principal_extents_mm": _rv(extents, 6),
        "principal_axis_off_angles_deg": [_r(a, 6) if a is not None else None for a in off_angles_raw],
        "principal_axis_max_off_angle_deg": _r(max_off, 6) if max_off is not None else None,
        "principal_axis_degenerate": degenerate,
        "covariance_offdiag_ratio": _r(offdiag_ratio, 9),
        "axis_aligned": axis_aligned,
        "issues": issues,
    }


# =========================================================================== #
# 法向聚类与基本体拟合
# =========================================================================== #
def _cluster_face_normals(
    normals: np.ndarray, areas: np.ndarray, *, cos_tol: float
) -> list[dict[str, Any]]:
    """按面积降序贪心聚类单位法向（1° 容差），返回面积加权均值与面积占比。"""
    total = float(areas.sum())
    if total <= 0:
        return []
    # 只聚类面积 ≥ 0.2% 总面积的较大三角面；小面（如圆柱侧面细条、球面三角）不参与候选轴，
    # 但仍参与后续「法向对齐面积占比」统计。
    big_mask = areas >= 0.002 * total
    idx = np.flatnonzero(big_mask)
    if idx.size == 0:
        return []
    if idx.size > 4000:
        idx = idx[np.argsort(areas[idx])[::-1][:4000]]
    idx = idx[np.argsort(areas[idx])[::-1]]
    clusters: list[dict[str, Any]] = []
    for i in idx.tolist():
        n = normals[i]
        a = float(areas[i])
        placed = False
        for cl in clusters:
            if float(np.dot(n, cl["normal"])) >= cos_tol:
                cl["sum_vec"] = cl["sum_vec"] + n * a
                cl["area"] += a
                norm = float(np.linalg.norm(cl["sum_vec"]))
                if norm > 0:
                    cl["normal"] = cl["sum_vec"] / norm
                placed = True
                break
        if not placed:
            clusters.append({"normal": n.copy(), "sum_vec": n * a, "area": a})
    for cl in clusters:
        cl["area_fraction"] = cl["area"] / total
    clusters.sort(key=lambda c: c["area"], reverse=True)
    return clusters


def _unique_axes(clusters: list[dict[str, Any]], *, cos_tol: float, min_fraction: float) -> list[dict[str, Any]]:
    """把带符号聚类方向去重为无向轴（±v 合并），按面积降序。"""
    axes: list[dict[str, Any]] = []
    for cl in clusters:
        if cl["area_fraction"] < min_fraction:
            continue
        n = cl["normal"]
        merged = False
        for ax in axes:
            if abs(float(np.dot(n, ax["normal"]))) >= cos_tol:
                ax["area"] += cl["area"]
                ax["area_fraction"] += cl["area_fraction"]
                merged = True
                break
        if not merged:
            axes.append({"normal": n.copy(), "area": cl["area"], "area_fraction": cl["area_fraction"]})
    axes.sort(key=lambda a: a["area"], reverse=True)
    return axes


def _box_frame_from_axes(
    axes: list[dict[str, Any]], *, cos_tol: float, sin_tol: float
) -> list[np.ndarray] | None:
    """从无向候选轴里找 3 个互相正交的方向（按面积乘积最大优先）。"""
    if len(axes) < 3:
        return None
    best: tuple[float, list[np.ndarray]] | None = None
    for i in range(len(axes)):
        for j in range(i + 1, len(axes)):
            a1, a2 = axes[i]["normal"], axes[j]["normal"]
            if abs(float(np.dot(a1, a2))) > sin_tol:
                continue
            # 严格正交化：法向聚类均值可能只到 1° 容差，而 OCCT 刚体变换要求严格正交矩阵
            o1 = _unit(a1)
            o2 = _unit(a2 - float(np.dot(a2, o1)) * o1)
            if float(np.linalg.norm(o2)) < 0.5:
                continue
            a3 = _unit(np.cross(o1, o2))
            # 必须有第三个已聚类方向与 a3 对齐（±）
            for k in range(len(axes)):
                if k in (i, j):
                    continue
                if abs(float(np.dot(a3, axes[k]["normal"]))) >= cos_tol:
                    frame = np.vstack([o1, o2, a3])
                    if np.linalg.det(frame) < 0:
                        frame[2] = -frame[2]
                    score = float(axes[i]["area"] + axes[j]["area"] + axes[k]["area"])
                    if best is None or score > best[0]:
                        best = (score, frame)
                    break
    return best[1] if best is not None else None


def _vertex_weights(vertices: np.ndarray, faces: np.ndarray, areas: np.ndarray) -> np.ndarray:
    w = np.zeros(vertices.shape[0], dtype=np.float64)
    for k in range(3):
        np.add.at(w, faces[:, k], areas / 3.0)
    return w


def _weighted_rms(dist: np.ndarray, weights: np.ndarray) -> float:
    s = float(weights.sum())
    if s <= 0:
        return float(np.sqrt(np.mean(dist * dist))) if dist.size else 0.0
    return float(np.sqrt(float((weights * dist * dist).sum()) / s))


def _score(normal_frac: float, max_resid: float, gate_resid: float, vol_err: float, gate_vol: float) -> dict[str, float]:
    norm_score = max(0.0, min(1.0, normal_frac))
    res_score = max(0.0, min(1.0, 1.0 - (max_resid / gate_resid if gate_resid > 0 else 1.0)))
    vol_score = max(0.0, min(1.0, 1.0 - (vol_err / gate_vol if gate_vol > 0 else 1.0)))
    conf = CONF_W_NORM * norm_score + CONF_W_RESID * res_score + CONF_W_VOLUME * vol_score
    return {
        "normal_alignment_score": _r(norm_score, 6),
        "residual_score": _r(res_score, 6),
        "volume_score": _r(vol_score, 6),
        "confidence": _r(conf, 6),
    }


def _box_world_bbox(axes: np.ndarray, center: np.ndarray, size: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    half = size / 2.0
    corners = np.array(
        [[sx * half[0], sy * half[1], sz * half[2]] for sx in (-1, 1) for sy in (-1, 1) for sz in (-1, 1)],
        dtype=np.float64,
    )
    world = corners @ axes + center
    return world.min(axis=0), world.max(axis=0)


def _evaluate_box(
    v: np.ndarray,
    f: np.ndarray,
    normals: np.ndarray,
    areas: np.ndarray,
    weights: np.ndarray,
    mesh_volume: float,
    mesh_bbox_min: np.ndarray,
    mesh_bbox_max: np.ndarray,
    axes: np.ndarray,
) -> dict[str, Any]:
    proj = v @ axes.T  # 局部坐标 (N,3)
    lo = proj.min(axis=0)
    hi = proj.max(axis=0)
    size = hi - lo
    center_local = (lo + hi) / 2.0
    center = center_local @ axes
    volume_box = float(np.prod(size))
    area_box = float(2.0 * (size[0] * size[1] + size[0] * size[2] + size[1] * size[2]))

    cos_tol = math.cos(math.radians(ANGLE_TOL_DEG))
    maxdot = np.max(np.abs(normals @ axes.T), axis=1)
    aligned = maxdot >= cos_tol
    normal_frac = float(areas[aligned].sum() / max(float(areas.sum()), 1e-30))

    half = size / 2.0
    absl = np.abs(proj - center_local)
    excess = np.maximum(absl - half, 0.0)
    outside = excess.max(axis=1) > 0.0
    dist = np.empty(v.shape[0], dtype=np.float64)
    if np.any(outside):
        dist[outside] = np.linalg.norm(excess[outside], axis=1)
    if np.any(~outside):
        dist[~outside] = np.min(half - absl[~outside], axis=1)
    max_resid = float(dist.max())
    rms_resid = _weighted_rms(dist, weights)

    diag = float(np.linalg.norm(size))
    gate_resid = max(BOX_RESID_FLOOR_MM, RESID_REL_FRACTION * diag)
    gate_rms = 0.5 * gate_resid
    vol_err = abs(volume_box - mesh_volume) / max(mesh_volume, 1e-30)
    area_err = abs(area_box - float(areas.sum())) / max(float(areas.sum()), 1e-30)
    wmin, wmax = _box_world_bbox(axes, center, size)
    bbox_err = float(np.max(np.abs(np.concatenate([wmin - mesh_bbox_min, wmax - mesh_bbox_max]))))

    sc = _score(normal_frac, max_resid, gate_resid, vol_err, BOX_MAX_VOLUME_REL_ERR)
    reasons: list[str] = []
    if normal_frac < BOX_MIN_NORMAL_AREA_FRACTION:
        reasons.append("normal_area_fraction_below_gate")
    if max_resid > gate_resid:
        reasons.append("max_vertex_residual_above_gate")
    if rms_resid > gate_rms:
        reasons.append("rms_vertex_residual_above_gate")
    if vol_err > BOX_MAX_VOLUME_REL_ERR:
        reasons.append("volume_relative_error_above_gate")
    if sc["confidence"] < MIN_CONFIDENCE:
        reasons.append("confidence_below_gate")
    accepted = not reasons

    return {
        "fit_type": "box",
        "accepted": bool(accepted),
        "confidence": sc["confidence"],
        "rejection_reasons": reasons,
        "gates": {
            "min_normal_area_fraction": BOX_MIN_NORMAL_AREA_FRACTION,
            "max_vertex_residual_mm": _r(gate_resid, 6),
            "max_rms_residual_mm": _r(gate_rms, 6),
            "max_volume_relative_error": BOX_MAX_VOLUME_REL_ERR,
            "min_confidence": MIN_CONFIDENCE,
        },
        "metrics": {
            "normal_area_fraction": _r(normal_frac, 6),
            "max_vertex_residual_mm": _r(max_resid, 9),
            "rms_vertex_residual_mm": _r(rms_resid, 9),
            "bbox_max_error_mm": _r(bbox_err, 9),
            "volume_relative_error": _r(vol_err, 9),
            "surface_area_relative_error": _r(area_err, 9),
            "scores": sc,
        },
        "parameters": {
            "size_mm": _rv(size, 6),
            "center_mm": _rv(center, 6),
            "axes": [[_r(x, 9) for x in row] for row in axes.tolist()],
            "volume_mm3": _r(volume_box, 6),
            "surface_area_mm2": _r(area_box, 6),
            "aabb_min_mm": _rv(wmin, 6),
            "aabb_max_mm": _rv(wmax, 6),
            "aabb_size_mm": _rv(wmax - wmin, 6),
            "bbox_mesh_aabb_size_mm": _rv(mesh_bbox_max - mesh_bbox_min, 6),
        },
    }


def _fit_circle_2d(xy: np.ndarray) -> tuple[np.ndarray, float]:
    """Kåsa 代数最小二乘圆拟合：x²+y² = A·x + B·y + C → 圆心 (A/2,B/2), 半径 √(C+cx²+cy²)。"""
    x = xy[:, 0]
    y = xy[:, 1]
    a_mat = np.column_stack([x, y, np.ones_like(x)])
    b_vec = x * x + y * y
    sol, *_ = np.linalg.lstsq(a_mat, b_vec, rcond=None)
    cx = float(sol[0] / 2.0)
    cy = float(sol[1] / 2.0)
    c = float(sol[2])
    r2 = c + cx * cx + cy * cy
    radius = float(math.sqrt(max(r2, 0.0)))
    return np.array([cx, cy], dtype=np.float64), radius


def _perpendicular_basis(axis: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    ref = np.array([1.0, 0.0, 0.0]) if abs(axis[0]) < 0.9 else np.array([0.0, 1.0, 0.0])
    e1 = _unit(np.cross(axis, ref))
    e2 = _unit(np.cross(axis, e1))
    return e1, e2


def _cylinder_surface_distance(points: np.ndarray, center: np.ndarray, axis: np.ndarray, radius: float, height: float) -> np.ndarray:
    """点到有限圆柱表面的欧氏距离（解析）。"""
    rel = points - center
    s = rel @ axis
    radial_vec = rel - np.outer(s, axis)
    r = np.linalg.norm(radial_vec, axis=1)
    h2 = height / 2.0
    abs_s = np.abs(s)
    dr = r - radius
    ds = np.maximum(abs_s - h2, 0.0)
    dist = np.empty(points.shape[0], dtype=np.float64)
    # 侧壁外侧
    side_out = (r > radius) & (abs_s <= h2)
    dist[side_out] = dr[side_out]
    # 侧壁外且高出端面：到棱边距离
    rim_out = (r > radius) & (abs_s > h2)
    dist[rim_out] = np.sqrt(dr[rim_out] ** 2 + ds[rim_out] ** 2)
    # 半径内：端面（含内部实体最近面）
    inside_r = r <= radius
    out_axial = inside_r & (abs_s > h2)
    dist[out_axial] = ds[out_axial]
    in_solid = inside_r & (abs_s <= h2)
    dist[in_solid] = np.minimum(h2 - abs_s[in_solid], radius - r[in_solid])
    return dist


def _evaluate_cylinder(
    v: np.ndarray,
    f: np.ndarray,
    normals: np.ndarray,
    areas: np.ndarray,
    weights: np.ndarray,
    mesh_volume: float,
    mesh_bbox_min: np.ndarray,
    mesh_bbox_max: np.ndarray,
    axis: np.ndarray,
) -> dict[str, Any]:
    axis = _unit(axis)
    cos_tol = math.cos(math.radians(ANGLE_TOL_DEG))
    sin_tol = math.sin(math.radians(ANGLE_TOL_DEG))
    dots = np.abs(normals @ axis)
    cap_like = dots >= cos_tol
    lateral_like = dots <= sin_tol
    ok = cap_like | lateral_like
    normal_frac = float(areas[ok].sum() / max(float(areas.sum()), 1e-30))

    # 每个顶点是否属于横向面（用于圆拟合）
    lat_face_idx = np.flatnonzero(lateral_like)
    if lat_face_idx.size == 0:
        return {
            "fit_type": "cylinder",
            "axis": [_r(x, 9) for x in axis.tolist()],
            "accepted": False,
            "confidence": 0.0,
            "rejection_reasons": ["no_lateral_faces_perpendicular_to_axis"],
            "metrics": {"normal_area_fraction": _r(normal_frac, 6)},
            "parameters": None,
        }
    lat_vertices = np.unique(f[lat_face_idx].reshape(-1))
    e1, e2 = _perpendicular_basis(axis)
    pts = v[lat_vertices]
    xy = np.column_stack([pts @ e1, pts @ e2])
    center2, radius = _fit_circle_2d(xy)
    if not math.isfinite(radius) or radius <= 1e-9:
        return {
            "fit_type": "cylinder",
            "axis": [_r(x, 9) for x in axis.tolist()],
            "accepted": False,
            "confidence": 0.0,
            "rejection_reasons": ["circle_fit_degenerate"],
            "metrics": {"normal_area_fraction": _r(normal_frac, 6)},
            "parameters": None,
        }
    s_all = v @ axis
    smin, smax = float(s_all.min()), float(s_all.max())
    height = smax - smin
    if height <= 1e-9:
        return {
            "fit_type": "cylinder",
            "axis": [_r(x, 9) for x in axis.tolist()],
            "accepted": False,
            "confidence": 0.0,
            "rejection_reasons": ["zero_axial_height"],
            "metrics": {"normal_area_fraction": _r(normal_frac, 6)},
            "parameters": None,
        }
    center = e1 * center2[0] + e2 * center2[1] + axis * ((smin + smax) / 2.0)

    # 径向残差（横向顶点）
    radial_vals = np.linalg.norm(xy - center2, axis=1)
    radial_resid = np.abs(radial_vals - radius)
    max_radial = float(radial_resid.max())
    rms_radial = _weighted_rms(radial_resid, weights[lat_vertices])

    # 横向顶点最大角间隙（圆度覆盖）
    angles = np.degrees(np.arctan2(xy[:, 1] - center2[1], xy[:, 0] - center2[0]))
    angles = np.sort(np.mod(angles, 360.0))
    if angles.size <= 1:
        max_gap = 360.0
    else:
        gaps = np.diff(np.concatenate([angles, [angles[0] + 360.0]]))
        max_gap = float(gaps.max())

    # 端盖平面度：属于端盖面的顶点轴向坐标应落在 ±height/2
    cap_face_idx = np.flatnonzero(cap_like)
    if cap_face_idx.size > 0:
        cap_vertices = np.unique(f[cap_face_idx].reshape(-1))
        s_cap = (v[cap_vertices] - center) @ axis
        cap_flat = np.abs(np.abs(s_cap) - height / 2.0)
        max_cap_flat = float(cap_flat.max())
    else:
        max_cap_flat = 0.0

    surf_dist = _cylinder_surface_distance(v, center, axis, radius, height)
    max_surf = float(surf_dist.max())
    rms_surf = _weighted_rms(surf_dist, weights)

    gate_resid = max(CYL_RESID_FLOOR_MM, RESID_REL_FRACTION * 2.0 * radius)
    gate_rms = 0.5 * gate_resid
    analytic_volume = math.pi * radius * radius * height
    analytic_area = 2.0 * math.pi * radius * radius + 2.0 * math.pi * radius * height
    vol_err = abs(analytic_volume - mesh_volume) / max(mesh_volume, 1e-30)
    area_err = abs(analytic_area - float(areas.sum())) / max(float(areas.sum()), 1e-30)

    # 解析 AABB：圆柱 = 圆盘 ⊕ 轴线段 的 Minkowski 和
    extent = 2.0 * radius * np.sqrt(np.maximum(0.0, 1.0 - axis * axis)) + height * np.abs(axis)
    wmin = center - extent / 2.0
    wmax = center + extent / 2.0
    bbox_err = float(np.max(np.abs(np.concatenate([wmin - mesh_bbox_min, wmax - mesh_bbox_max]))))

    sc = _score(normal_frac, max_radial, gate_resid, vol_err, CYL_MAX_VOLUME_REL_ERR)
    reasons: list[str] = []
    if normal_frac < CYL_MIN_NORMAL_AREA_FRACTION:
        reasons.append("normal_area_fraction_below_gate")
    if max_radial > gate_resid:
        reasons.append("max_radial_residual_above_gate")
    if rms_radial > gate_rms:
        reasons.append("rms_radial_residual_above_gate")
    if max_cap_flat > gate_resid:
        reasons.append("cap_flatness_above_gate")
    if max_surf > gate_resid:
        reasons.append("max_vertex_surface_residual_above_gate")
    if max_gap > CYL_MAX_ANGULAR_GAP_DEG:
        reasons.append("lateral_angular_gap_above_gate")
    if vol_err > CYL_MAX_VOLUME_REL_ERR:
        reasons.append("volume_relative_error_above_gate")
    if sc["confidence"] < MIN_CONFIDENCE:
        reasons.append("confidence_below_gate")
    accepted = not reasons

    return {
        "fit_type": "cylinder",
        "axis": [_r(x, 9) for x in axis.tolist()],
        "accepted": bool(accepted),
        "confidence": sc["confidence"],
        "rejection_reasons": reasons,
        "gates": {
            "min_normal_area_fraction": CYL_MIN_NORMAL_AREA_FRACTION,
            "max_residual_mm": _r(gate_resid, 6),
            "max_rms_residual_mm": _r(gate_rms, 6),
            "max_lateral_angular_gap_deg": CYL_MAX_ANGULAR_GAP_DEG,
            "max_volume_relative_error": CYL_MAX_VOLUME_REL_ERR,
            "min_confidence": MIN_CONFIDENCE,
        },
        "metrics": {
            "normal_area_fraction": _r(normal_frac, 6),
            "max_radial_residual_mm": _r(max_radial, 9),
            "rms_radial_residual_mm": _r(rms_radial, 9),
            "max_vertex_surface_residual_mm": _r(max_surf, 9),
            "rms_vertex_surface_residual_mm": _r(rms_surf, 9),
            "cap_flatness_max_mm": _r(max_cap_flat, 9),
            "lateral_angular_gap_deg": _r(max_gap, 6),
            "bbox_max_error_mm": _r(bbox_err, 9),
            "volume_relative_error": _r(vol_err, 9),
            "surface_area_relative_error": _r(area_err, 9),
            "lateral_vertex_count": int(lat_vertices.size),
            "scores": sc,
        },
        "parameters": {
            "radius_mm": _r(radius, 6),
            "diameter_mm": _r(2.0 * radius, 6),
            "height_mm": _r(height, 6),
            "axis_unit": [_r(x, 9) for x in axis.tolist()],
            "center_mm": _rv(center, 6),
            "volume_mm3": _r(analytic_volume, 6),
            "surface_area_mm2": _r(analytic_area, 6),
            "aabb_min_mm": _rv(wmin, 6),
            "aabb_max_mm": _rv(wmax, 6),
            "aabb_size_mm": _rv(wmax - wmin, 6),
            "bbox_mesh_aabb_size_mm": _rv(mesh_bbox_max - mesh_bbox_min, 6),
        },
    }


def fit_primitive(
    vertices: Any,
    faces: Any,
    *,
    health: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """对已清理网格做高置信度基本体拟合；不达标诚实返回 ``unsupported``。"""
    v = np.ascontiguousarray(vertices, dtype=np.float64)
    f = np.ascontiguousarray(faces, dtype=np.int64)
    if health is None:
        health = inspect_mesh(v, f)
    base: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "module": MODULE_NAME,
        "status": "unsupported",
        "fit_type": "unsupported",
        "reason": None,
        "confidence": 0.0,
        "thresholds": _default_thresholds(),
        "mesh": {
            "face_count": int(health["face_count"]),
            "vertex_count": int(health["vertex_count"]),
            "watertight": bool(health["watertight"]),
            "volume_mm3": health["volume_mm3"],
            "surface_area_mm2": health["surface_area_mm2"],
            "bbox_size_mm": list(health["bbox"]["size_mm"]),
        },
        "parameters": None,
        "errors": None,
        "candidate_diagnostics": [],
        "honesty_note": _HONESTY_NOTE,
    }

    # 拓扑 / 有效性前置门禁
    if int(health["face_count"]) < 4:
        base["reason"] = "mesh_too_few_faces"
        return base
    if int(health["non_manifold_edge_count"]) > 0:
        base["reason"] = "mesh_non_manifold"
        return base
    if int(health["boundary_edge_count"]) > 0 or not bool(health["winding_consistent"]):
        base["reason"] = "mesh_not_watertight"
        return base
    if float(health["signed_volume_mm3"]) <= 0.0:
        base["reason"] = "mesh_invalid_volume"
        return base
    if int(health["connected_components"]) != 1:
        base["reason"] = "multiple_components"
        return base

    areas, normals = _face_geometry(v, f)
    weights = _vertex_weights(v, f, areas)
    mesh_volume = float(health["volume_mm3"])
    bmin = np.asarray(health["bbox"]["min_mm"], dtype=np.float64)
    bmax = np.asarray(health["bbox"]["max_mm"], dtype=np.float64)

    cos_tol = math.cos(math.radians(ANGLE_TOL_DEG))
    sin_tol = math.sin(math.radians(ANGLE_TOL_DEG))
    clusters = _cluster_face_normals(normals, areas, cos_tol=cos_tol)
    axes = _unique_axes(clusters, cos_tol=cos_tol, min_fraction=MIN_AXIS_CLUSTER_AREA_FRACTION)

    diagnostics: list[dict[str, Any]] = []

    # --- box 候选 ---
    frame = _box_frame_from_axes(axes, cos_tol=cos_tol, sin_tol=sin_tol)
    if frame is None:
        diagnostics.append(
            {
                "fit_type": "box",
                "accepted": False,
                "confidence": 0.0,
                "rejection_reasons": ["no_three_orthogonal_plane_directions"],
                "metrics": {
                    "clustered_axis_count": len(axes),
                    "top_axis_area_fractions": [_r(a["area_fraction"], 6) for a in axes[:4]],
                },
                "parameters": None,
            }
        )
    else:
        diagnostics.append(
            _evaluate_box(v, f, normals, areas, weights, mesh_volume, bmin, bmax, frame)
        )

    # --- cylinder 候选 ---
    cyl_axes = [a["normal"] for a in axes[:MAX_CYLINDER_CANDIDATE_AXES]]
    if not cyl_axes:
        diagnostics.append(
            {
                "fit_type": "cylinder",
                "accepted": False,
                "confidence": 0.0,
                "rejection_reasons": ["no_planar_axis_candidate"],
                "metrics": {"clustered_axis_count": 0},
                "parameters": None,
            }
        )
    else:
        for ax in cyl_axes:
            diagnostics.append(
                _evaluate_cylinder(v, f, normals, areas, weights, mesh_volume, bmin, bmax, ax)
            )

    base["candidate_diagnostics"] = diagnostics
    accepted = [d for d in diagnostics if d.get("accepted")]
    if not accepted:
        base["status"] = "unsupported"
        base["fit_type"] = "unsupported"
        base["reason"] = "freeform_or_insufficient_confidence"
        base["confidence"] = max((float(d.get("confidence") or 0.0) for d in diagnostics), default=0.0)
        return base

    winner = max(accepted, key=lambda d: float(d.get("confidence") or 0.0))
    fit_type = winner["fit_type"]
    base["status"] = "fitted"
    base["fit_type"] = fit_type
    base["reason"] = None
    base["confidence"] = winner["confidence"]
    base["parameters"] = {fit_type: winner["parameters"]}
    base["errors"] = {
        "volume_relative_error": winner["metrics"]["volume_relative_error"],
        "volume_error_mm3": _r(
            abs(float(winner["parameters"]["volume_mm3"]) - mesh_volume), 6
        ),
        "surface_area_relative_error": winner["metrics"]["surface_area_relative_error"],
        "bbox_max_error_mm": winner["metrics"]["bbox_max_error_mm"],
        "bbox_mesh_aabb_size_mm": winner["parameters"]["bbox_mesh_aabb_size_mm"],
        "bbox_fitted_aabb_size_mm": winner["parameters"]["aabb_size_mm"],
        "max_residual_mm": winner["metrics"].get(
            "max_vertex_residual_mm", winner["metrics"].get("max_radial_residual_mm")
        ),
        "rms_residual_mm": winner["metrics"].get(
            "rms_vertex_residual_mm", winner["metrics"].get("rms_radial_residual_mm")
        ),
    }
    return base


# =========================================================================== #
# 高层分析入口
# =========================================================================== #
def _analyze_arrays(
    v: np.ndarray,
    f: np.ndarray,
    meta: dict[str, Any],
) -> dict[str, Any]:
    health = inspect_mesh(v, f, dropped_degenerate=int(meta.get("degenerate_faces_dropped", 0)))
    fit = fit_primitive(v, f, health=health)
    return {
        "schema_version": SCHEMA_VERSION,
        "module": MODULE_NAME,
        "generator": GENERATOR,
        "source": meta,
        "health": health,
        "fit": fit,
    }


def analyze_mesh_bytes(
    raw: bytes | bytearray | memoryview,
    filename: str,
    *,
    max_bytes: int = MAX_MESH_BYTES,
) -> dict[str, Any]:
    """字节流 → 体检 + 拟合（不落盘、不联网）。"""
    v, f, meta = load_mesh_bytes(raw, filename, max_bytes=max_bytes)
    return _analyze_arrays(v, f, meta)


def analyze_mesh_file(path: str | Path, *, max_bytes: int = MAX_MESH_BYTES) -> dict[str, Any]:
    """本地网格文件 → 体检 + 拟合。"""
    v, f, meta = load_mesh_file(path, max_bytes=max_bytes)
    return _analyze_arrays(v, f, meta)


# =========================================================================== #
# B-rep STEP 导出与回读
# =========================================================================== #
def _rotation_z_to_axis(axis: np.ndarray) -> np.ndarray:
    z = np.array([0.0, 0.0, 1.0])
    a = _unit(axis)
    v = np.cross(z, a)
    s = float(np.linalg.norm(v))
    c = float(np.dot(z, a))
    if s < 1e-12:
        if c > 0:
            return np.eye(3, dtype=np.float64)
        return np.diag([1.0, -1.0, -1.0]).astype(np.float64)
    vx = np.array([[0.0, -v[2], v[1]], [v[2], 0.0, -v[0]], [-v[1], v[0], 0.0]], dtype=np.float64)
    return np.eye(3) + vx + (vx @ vx) * ((1.0 - c) / (s * s))


def _build_brep_shape(bd: Any, fit: Mapping[str, Any]) -> Any:
    fit_type = fit.get("fit_type")
    params = (fit.get("parameters") or {}).get(fit_type) if fit_type else None
    if fit_type == "box":
        size = np.asarray(params["size_mm"], dtype=np.float64)
        raw_axes = np.asarray(params["axes"], dtype=np.float64)
        center = np.asarray(params["center_mm"], dtype=np.float64)
        # 参数在 JSON 里可能被舍入（9 位小数），OCCT gp_GTrsf→gp_Trsf 要求严格正交，再做一次 Gram-Schmidt
        a1 = _unit(raw_axes[0])
        a2 = _unit(raw_axes[1] - float(np.dot(raw_axes[1], a1)) * a1)
        a3 = _unit(np.cross(a1, a2))
        axes = np.vstack([a1, a2, a3])
        shape = bd.Box(float(size[0]), float(size[1]), float(size[2]))
        m = np.zeros((3, 4), dtype=np.float64)
        m[:, :3] = axes.T
        m[:, 3] = center
        return shape.transform_shape(bd.Matrix(m.tolist()))
    if fit_type == "cylinder":
        radius = float(params["radius_mm"])
        height = float(params["height_mm"])
        axis = np.asarray(params["axis_unit"], dtype=np.float64)
        center = np.asarray(params["center_mm"], dtype=np.float64)
        shape = bd.Cylinder(radius, height)
        rot = _rotation_z_to_axis(axis)
        m = np.zeros((3, 4), dtype=np.float64)
        m[:, :3] = rot
        m[:, 3] = center
        return shape.transform_shape(bd.Matrix(m.tolist()))
    raise MeshReverseError("FIT_NOT_ACCEPTED", "fit has no supported primitive to export", status_code=422)


def export_fitted_step(
    fit: Mapping[str, Any],
    *,
    out_path: str | Path | None = None,
    stem: str = "fitted_part",
) -> dict[str, Any]:
    """把已接受的基本体拟合导出为真实 build123d B-rep STEP，并独立回读对比误差。

    仅当 ``fit["status"] == "fitted"`` 时可用；否则结构化拒绝 ``FIT_NOT_ACCEPTED``。
    返回 ``step_bytes`` 与 ``metrics``（不回显任何本机目录路径）。
    """
    if not isinstance(fit, Mapping) or fit.get("status") != "fitted":
        raise MeshReverseError(
            "FIT_NOT_ACCEPTED",
            "refusing to export STEP: fit status is not 'fitted'",
            status_code=422,
            reason=(fit or {}).get("reason") if isinstance(fit, Mapping) else None,
        )
    try:
        import build123d as bd
    except Exception:  # pragma: no cover - build123d 是 pyproject 运行时依赖
        raise MeshReverseError(
            "STEP_BACKEND_UNAVAILABLE",
            "build123d/OCCT backend is not importable in this environment",
            status_code=503,
        ) from None

    shape = _build_brep_shape(bd, fit)

    with tempfile.TemporaryDirectory(prefix="ais-c4-step-") as tmp:
        if out_path is not None:
            target = Path(out_path)
            target.parent.mkdir(parents=True, exist_ok=True)
        else:
            clean = "".join(ch for ch in str(stem) if ch.isalnum() or ch in "._-")[:60] or "fitted_part"
            target = Path(tmp) / f"{clean}.step"
        ok = bd.export_step(shape, str(target))
        if not ok or not target.is_file():
            raise MeshReverseError("STEP_EXPORT_FAILED", "build123d failed to write STEP", status_code=500)
        step_bytes = target.read_bytes()
        readback = bd.import_step(str(target))

    solids = list(readback.solids())
    faces = list(readback.faces())
    bb = readback.bounding_box()
    vol_step = float(sum(float(s.volume) for s in solids)) if solids else float(readback.volume)
    bb_min = np.array([float(bb.min.X), float(bb.min.Y), float(bb.min.Z)], dtype=np.float64)
    bb_max = np.array([float(bb.max.X), float(bb.max.Y), float(bb.max.Z)], dtype=np.float64)
    bb_size = bb_max - bb_min
    geom_types: list[str] = []
    for fc in faces:
        gt = getattr(fc, "geom_type", None)
        name = getattr(gt, "name", str(gt)) if gt is not None else "UNKNOWN"
        if name not in geom_types:
            geom_types.append(str(name))
    geom_types.sort()

    fit_type = str(fit.get("fit_type"))
    params = (fit.get("parameters") or {}).get(fit_type) or {}
    vol_analytic = float(params.get("volume_mm3") or 0.0)
    vol_mesh = float((fit.get("mesh") or {}).get("volume_mm3") or 0.0)
    aabb_analytic_size = np.asarray(params.get("aabb_size_mm") or [0.0, 0.0, 0.0], dtype=np.float64)
    aabb_mesh_size = np.asarray(params.get("bbox_mesh_aabb_size_mm") or [0.0, 0.0, 0.0], dtype=np.float64)

    metrics = {
        "fit_type": fit_type,
        "step_bytes": len(step_bytes),
        "step_sha256": hashlib.sha256(step_bytes).hexdigest(),
        "step_header_ok": bool(step_bytes.lstrip().startswith(b"ISO-10303-21")),
        "is_valid": bool(readback.is_valid),
        "solid_count": len(solids),
        "face_count": len(faces),
        "face_geom_types": geom_types,
        "volume_step_mm3": _r(vol_step, 6),
        "volume_analytic_mm3": _r(vol_analytic, 6),
        "volume_mesh_mm3": _r(vol_mesh, 6),
        "step_vs_analytic_volume_rel_error": _r(abs(vol_step - vol_analytic) / max(abs(vol_analytic), 1e-30), 9),
        "step_vs_mesh_volume_rel_error": _r(abs(vol_step - vol_mesh) / max(abs(vol_mesh), 1e-30), 9),
        "bbox_step_size_mm": _rv(bb_size, 6),
        "bbox_analytic_size_mm": _rv(aabb_analytic_size, 6),
        "bbox_mesh_size_mm": _rv(aabb_mesh_size, 6),
        "bbox_step_vs_analytic_max_error_mm": _r(float(np.max(np.abs(bb_size - aabb_analytic_size))), 9),
        "bbox_step_vs_mesh_max_error_mm": _r(float(np.max(np.abs(bb_size - aabb_mesh_size))), 9),
        "bbox_step_min_mm": _rv(bb_min, 6),
        "bbox_step_max_mm": _rv(bb_max, 6),
    }
    return {"step_bytes": step_bytes, "metrics": metrics}


__all__ = [
    "ANGLE_TOL_DEG",
    "BOX_MAX_VOLUME_REL_ERR",
    "BOX_MIN_NORMAL_AREA_FRACTION",
    "BOX_RESID_FLOOR_MM",
    "CYL_MAX_ANGULAR_GAP_DEG",
    "CYL_MAX_VOLUME_REL_ERR",
    "CYL_MIN_NORMAL_AREA_FRACTION",
    "CYL_RESID_FLOOR_MM",
    "GENERATOR",
    "MAX_MESH_BYTES",
    "MAX_TRIANGLES",
    "MIN_CONFIDENCE",
    "MODULE_NAME",
    "MeshReverseError",
    "SCHEMA_VERSION",
    "SUPPORTED_MESH_SUFFIXES",
    "analyze_mesh_bytes",
    "analyze_mesh_file",
    "export_fitted_step",
    "fit_primitive",
    "inspect_mesh",
    "load_mesh_bytes",
    "load_mesh_file",
]
