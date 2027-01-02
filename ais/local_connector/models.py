"""E3 本地连接器：真实模型「打开校验 → 原子保存 → 导出」闭环（STEP / STL / OBJ / GLB）。

  * **打开校验**：魔数嗅探（STEP ``ISO-10303-21;`` / GLB ``glTF`` v2 / STL ASCII/binary /
    OBJ）、后缀与内容一致性、真实几何解析（包围盒 + 体积 + 是否水密）、大小与尺寸越界拦截；
    损坏 / 越界 / 格式不符一律结构化错误（``MAGIC_MISMATCH`` / ``FORMAT_MISMATCH`` /
    ``CORRUPTED_MODEL`` / ``DIMENSION_OUT_OF_BOUNDS`` / ``EMPTY_FILE`` / ``FILE_TOO_LARGE``）；
  * **原子保存**：先在内存完成格式 + 几何校验，再写同目录临时文件 + fsync + ``os.replace``；
    任何失败不触碰原文件；
  * **导出**：真实格式转换——STEP→STL（build123d/OCCT 真实三角化导出）、STEP→OBJ/GLB
    （真实三角化 + trimesh 导出）、STL/OBJ/GLB 互转（trimesh 真实读写）、同格式规范化；
    mesh→STEP 未实现，诚实 ``UNSUPPORTED_CONVERSION``；
  * 所有字节结果返回真实 ``content`` / ``size_bytes`` / ``sha256``；所有路径必须位于调用方
    给定的允许根目录内（相对路径），拒绝穿越与符号链接；错误消息不回显本机目录。
"""

from __future__ import annotations

import os
import struct
import tempfile
from typing import Any

from ais.local_connector.errors import (
    ConnectorError,
    CORRUPTED_MODEL,
    DIMENSION_OUT_OF_BOUNDS,
    EMPTY_FILE,
    EXPORT_FAILED,
    FILE_NOT_FOUND,
    FILE_TOO_LARGE,
    FORMAT_MISMATCH,
    GEOMETRY_EMPTY,
    GEOMETRY_LOAD_FAILED,
    INVALID_REQUEST,
    MAGIC_MISMATCH,
    SAVE_FAILED,
    UNSUPPORTED_CONVERSION,
    UNSUPPORTED_FORMAT,
)
from ais.local_connector.pathsafe import ensure_within_root, relative_inside_root
from ais.local_connector.audit import sha256_hex

CANONICAL_FORMATS: tuple[str, ...] = ("step", "stl", "obj", "glb")
SUFFIX_TO_FORMAT: dict[str, str] = {
    ".step": "step",
    ".stp": "step",
    ".stl": "stl",
    ".obj": "obj",
    ".glb": "glb",
}
FORMAT_TO_SUFFIX: dict[str, str] = {"step": ".step", "stl": ".stl", "obj": ".obj", "glb": ".glb"}

MAX_MODEL_BYTES = 64 * 1024 * 1024
MAX_MODEL_DIMENSION_MM = 10_000.0
MAX_MESH_TRIANGLES = 2_000_000
DEFAULT_STL_TOLERANCE_MM = 0.05
DEFAULT_STL_ANGULAR_TOLERANCE_RAD = 0.2
STEP_MAGIC = b"ISO-10303-21;"
GLB_MAGIC = b"glTF"


def canonical_format(name: str) -> str:
    """格式名归一（支持 ``.stp`` / ``STEP`` / ``stl`` 等）；未知格式抛 ``UNSUPPORTED_FORMAT``。"""
    if not isinstance(name, str) or not name.strip():
        raise ConnectorError(UNSUPPORTED_FORMAT, "format must be a non-empty string", reasons=["missing_format"])
    key = name.strip().lower()
    if key.startswith("."):
        key = key[1:]
    if key == "stp":
        key = "step"
    if key not in CANONICAL_FORMATS:
        raise ConnectorError(
            UNSUPPORTED_FORMAT,
            f"unsupported model format {name!r}; supported: {list(CANONICAL_FORMATS)}",
            details={"supported": list(CANONICAL_FORMATS)},
        )
    return key


def format_from_filename(filename: str) -> str:
    """按文件后缀判定格式；无后缀/未知后缀 → ``UNSUPPORTED_FORMAT``（只回显 basename）。"""
    if not isinstance(filename, str) or not filename.strip():
        raise ConnectorError(UNSUPPORTED_FORMAT, "filename must be non-empty", reasons=["missing_filename"])
    base = filename.replace("\\", "/").rsplit("/", 1)[-1]
    _, ext = os.path.splitext(base)
    fmt = SUFFIX_TO_FORMAT.get(ext.lower())
    if fmt is None:
        raise ConnectorError(
            UNSUPPORTED_FORMAT,
            f"unsupported model file extension {ext or '(none)'!r}; supported: {sorted(SUFFIX_TO_FORMAT)}",
            details={"name": base, "supported": sorted(SUFFIX_TO_FORMAT)},
        )
    return fmt


def _looks_like_text_stl(head_lower: bytes, tail_lower: bytes) -> bool:
    return head_lower.lstrip().startswith(b"solid") and b"facet" in head_lower + tail_lower and (
        b"endsolid" in head_lower + tail_lower or b"facet normal" in head_lower + tail_lower
    )


def sniff_format(data: bytes) -> str | None:
    """按内容魔数/结构嗅探真实格式（``step`` / ``glb`` / ``stl`` / ``obj`` / None）。"""
    if not isinstance(data, (bytes, bytearray)) or len(data) == 0:
        return None
    raw = bytes(data)
    stripped = raw[:64].lstrip(b"\xef\xbb\xbf \t\r\n")
    if stripped.startswith(STEP_MAGIC):
        return "step"
    if len(raw) >= 12 and raw[:4] == GLB_MAGIC:
        return "glb"
    head = raw[:2048]
    tail = raw[-2048:]
    head_lower = head.lower()
    if _looks_like_text_stl(head_lower, tail.lower()):
        return "stl"
    # 文本类（OBJ）先于二进制 STL 判断：OBJ 是 ASCII，不含 NUL 字节。
    try:
        text_head = raw[:65536].decode("utf-8")
        is_text = "\x00" not in text_head
    except UnicodeDecodeError:
        text_head = ""
        is_text = False
    if is_text:
        has_v = any(line.startswith("v ") for line in text_head.splitlines())
        has_f = any(line.startswith("f ") for line in text_head.splitlines())
        if has_v and has_f:
            return "obj"
    if len(raw) >= 84:
        # 二进制 STL 无魔数：80 字节头 + uint32 三角面计数 + 50 字节/面。
        tri_count = struct.unpack("<I", raw[80:84])[0]
        expected = 84 + 50 * tri_count
        if tri_count > 0 and (len(raw) == expected or len(raw) < expected):
            return "stl"
    return None


def validate_model_bytes(data: Any, expected_format: str, *, max_bytes: int | None = None) -> dict[str, Any]:
    """只做格式层校验（大小 / 非空 / 魔数 / 后缀一致性 / GLB 头完整），不解析几何。"""
    fmt = canonical_format(expected_format)
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise ConnectorError(INVALID_REQUEST, "model content must be bytes", reasons=["not_bytes"])
    raw = bytes(data)
    limit = int(max_bytes) if max_bytes is not None else MAX_MODEL_BYTES
    if len(raw) == 0:
        raise ConnectorError(EMPTY_FILE, "model content is empty", details={"format": fmt})
    if len(raw) > limit:
        raise ConnectorError(
            FILE_TOO_LARGE,
            f"model content is too large ({len(raw)} bytes > limit {limit})",
            details={"size_bytes": len(raw), "limit": limit},
        )
    detected = sniff_format(raw)
    if detected is None:
        raise ConnectorError(
            MAGIC_MISMATCH,
            f"content does not match any supported model magic; declared format was {fmt!r}",
            reasons=["magic_not_recognized"],
            details={"declared_format": fmt},
        )
    if detected != fmt:
        raise ConnectorError(
            FORMAT_MISMATCH,
            f"declared format {fmt!r} does not match detected content format {detected!r}",
            reasons=["suffix_content_mismatch"],
            details={"declared_format": fmt, "detected_format": detected},
        )
    if fmt == "glb":
        if len(raw) < 12:
            raise ConnectorError(CORRUPTED_MODEL, "GLB header is truncated", reasons=["glb_header_truncated"])
        version, declared_length = struct.unpack("<II", raw[4:12])
        if version != 2:
            raise ConnectorError(
                CORRUPTED_MODEL,
                f"unsupported GLB container version {version}; glTF 2.0 binary expects version 2",
                reasons=["glb_version_not_2"],
                details={"glb_version": version},
            )
        if declared_length != len(raw):
            raise ConnectorError(
                CORRUPTED_MODEL,
                f"GLB declared length {declared_length} does not match actual size {len(raw)}",
                reasons=["glb_length_mismatch"],
                details={"declared_length": declared_length, "size_bytes": len(raw)},
            )
    if fmt == "stl":
        is_ascii = _looks_like_text_stl(raw[:2048].lower(), raw[-2048:].lower())
        if not is_ascii:
            if len(raw) < 84:
                raise ConnectorError(CORRUPTED_MODEL, "binary STL header is truncated", reasons=["stl_header_truncated"])
            tri_count = struct.unpack("<I", raw[80:84])[0]
            expected = 84 + 50 * tri_count
            if tri_count == 0:
                raise ConnectorError(CORRUPTED_MODEL, "binary STL declares zero triangles", reasons=["stl_zero_triangles"])
            if len(raw) != expected:
                raise ConnectorError(
                    CORRUPTED_MODEL,
                    f"binary STL size {len(raw)} does not match declared {tri_count} triangles ({expected} bytes)",
                    reasons=["stl_length_mismatch"],
                    details={"declared_triangles": tri_count, "expected_bytes": expected, "size_bytes": len(raw)},
                )
    return {"format": fmt, "detected_format": detected, "size_bytes": len(raw), "sha256": sha256_hex(raw)}


def _check_bbox(bbox_min: list[float], bbox_max: list[float], max_dimension_mm: float) -> dict[str, list[float]]:
    size = [float(bbox_max[i]) - float(bbox_min[i]) for i in range(3)]
    for value in [*bbox_min, *bbox_max, *size]:
        if value != value or value in (float("inf"), float("-inf")):
            raise ConnectorError(CORRUPTED_MODEL, "bounding box contains NaN/inf", reasons=["nonfinite_bbox"])
    if any(s <= 0 for s in size):
        raise ConnectorError(
            CORRUPTED_MODEL,
            "bounding box is degenerate (zero extent on at least one axis)",
            reasons=["degenerate_bbox"],
            details={"bbox_size_mm": size},
        )
    max_extent = max(size)
    if max_dimension_mm is not None and max_extent > float(max_dimension_mm):
        raise ConnectorError(
            DIMENSION_OUT_OF_BOUNDS,
            f"model extent {max_extent:.6g} mm exceeds limit {float(max_dimension_mm):.6g} mm",
            reasons=["bbox_exceeds_limit"],
            details={"max_extent_mm": max_extent, "limit_mm": float(max_dimension_mm)},
        )
    return {
        "min": [float(v) for v in bbox_min],
        "max": [float(v) for v in bbox_max],
        "size": size,
    }


def _load_mesh_geometry(path: str, fmt: str, max_dimension_mm: float) -> dict[str, Any]:
    import numpy as np
    import trimesh

    try:
        mesh = trimesh.load(path, file_type=fmt, force="mesh", process=True)
    except Exception as exc:  # noqa: BLE001
        raise ConnectorError(
            CORRUPTED_MODEL,
            f"failed to parse {fmt.upper()} geometry: {type(exc).__name__}",
            reasons=["geometry_parse_error"],
        ) from None
    if not isinstance(mesh, trimesh.Trimesh) or len(mesh.faces) == 0:
        raise ConnectorError(GEOMETRY_EMPTY, f"{fmt.upper()} file contains no triangles", reasons=["no_triangles"])
    vertices = np.asarray(mesh.vertices, dtype=np.float64)
    faces = np.asarray(mesh.faces, dtype=np.int64)
    if vertices.size == 0 or not np.isfinite(vertices).all():
        raise ConnectorError(CORRUPTED_MODEL, "mesh vertices are empty or contain NaN/inf", reasons=["invalid_vertices"])
    if int(faces.shape[0]) > MAX_MESH_TRIANGLES:
        raise ConnectorError(
            FILE_TOO_LARGE,
            f"mesh has too many triangles ({int(faces.shape[0])} > {MAX_MESH_TRIANGLES})",
            details={"triangle_count": int(faces.shape[0]), "limit": MAX_MESH_TRIANGLES},
        )
    bbox_min = [float(v) for v in vertices.min(axis=0)]
    bbox_max = [float(v) for v in vertices.max(axis=0)]
    bbox = _check_bbox(bbox_min, bbox_max, max_dimension_mm)
    try:
        volume = float(mesh.volume)
    except Exception:  # noqa: BLE001
        volume = 0.0
    if volume != volume or volume in (float("inf"), float("-inf")):
        raise ConnectorError(CORRUPTED_MODEL, "mesh volume is not finite", reasons=["nonfinite_volume"])
    watertight = bool(mesh.is_watertight)
    return {
        "bbox_mm": bbox,
        "volume_mm3": round(abs(volume), 6),
        "volume_reliable": watertight,
        "is_valid": bool(len(faces) > 0 and vertices.shape[0] >= 3),
        "watertight": watertight,
        "triangle_count": int(faces.shape[0]),
        "vertex_count": int(vertices.shape[0]),
        "solid_count": None,
    }


def _load_step_geometry(path: str, max_dimension_mm: float) -> dict[str, Any]:
    try:
        from build123d import import_step
    except Exception:  # noqa: BLE001
        raise ConnectorError(
            UNSUPPORTED_FORMAT,
            "STEP geometry parser (build123d) is not available in this environment",
            reasons=["build123d_not_installed"],
        ) from None
    try:
        shape = import_step(path)
    except Exception as exc:  # noqa: BLE001
        raise ConnectorError(
            CORRUPTED_MODEL,
            f"failed to parse STEP geometry: {type(exc).__name__}",
            reasons=["step_parse_error"],
        ) from None
    try:
        face_count = len(shape.faces()) if shape is not None else 0
        solid_count = len(shape.solids()) if shape is not None else 0
    except Exception:  # noqa: BLE001
        face_count = 0
        solid_count = 0
    if face_count == 0:
        raise ConnectorError(
            CORRUPTED_MODEL,
            "STEP file contains no B-rep faces (corrupt or non-solid STEP)",
            reasons=["step_no_faces"],
        )
    try:
        bb = shape.bounding_box()
        bbox_min = [float(bb.min.X), float(bb.min.Y), float(bb.min.Z)]
        bbox_max = [float(bb.max.X), float(bb.max.Y), float(bb.max.Z)]
        bbox = _check_bbox(bbox_min, bbox_max, max_dimension_mm)
        volume = float(shape.volume)
        is_valid = bool(shape.is_valid)
    except ConnectorError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ConnectorError(
            CORRUPTED_MODEL,
            f"STEP geometry measurement failed: {type(exc).__name__}",
            reasons=["step_measure_error"],
        ) from None
    if volume != volume or volume in (float("inf"), float("-inf")):
        raise ConnectorError(CORRUPTED_MODEL, "STEP volume is not finite", reasons=["nonfinite_volume"])
    return {
        "bbox_mm": bbox,
        "volume_mm3": round(abs(volume), 6),
        "volume_reliable": True,
        "is_valid": is_valid,
        "watertight": None,
        "triangle_count": None,
        "vertex_count": None,
        "solid_count": int(solid_count),
        "face_count": int(face_count),
    }


def _parse_geometry_file(path: str, fmt: str, max_dimension_mm: float) -> dict[str, Any]:
    if fmt == "step":
        return _load_step_geometry(path, max_dimension_mm)
    return _load_mesh_geometry(path, fmt, max_dimension_mm)


def open_model_bytes(
    data: bytes,
    *,
    format: str | None = None,
    name: str | None = None,
    max_dimension_mm: float | None = None,
    max_bytes: int | None = None,
) -> dict[str, Any]:
    """从内存字节打开并校验真实模型（魔数 + 包围盒 + 体积），返回结构化摘要（含 content/sha256）。"""
    fmt_arg = format if format is not None else (format_from_filename(name) if name else None)
    if fmt_arg is None:
        raise ConnectorError(UNSUPPORTED_FORMAT, "format or filename is required to open model bytes")
    fmt = canonical_format(fmt_arg)
    meta = validate_model_bytes(data, fmt, max_bytes=max_bytes)
    raw = bytes(data)
    dim_limit = MAX_MODEL_DIMENSION_MM if max_dimension_mm is None else float(max_dimension_mm)
    tmpdir = tempfile.mkdtemp(prefix="ais-e3-open-")
    try:
        tmp_path = os.path.join(tmpdir, f"model{FORMAT_TO_SUFFIX[fmt]}")
        with open(tmp_path, "wb") as fh:
            fh.write(raw)
        geom = _parse_geometry_file(tmp_path, fmt, dim_limit)
    finally:
        try:
            import shutil

            shutil.rmtree(tmpdir, ignore_errors=True)
        except Exception:  # pragma: no cover
            pass
    shown = name.replace("\\", "/").rsplit("/", 1)[-1] if isinstance(name, str) and name.strip() else f"model{FORMAT_TO_SUFFIX[fmt]}"
    return {
        "ok": True,
        "operation": "open_model",
        "http_status": 200,
        "format": fmt,
        "detected_format": meta["detected_format"],
        "name": shown,
        "size_bytes": meta["size_bytes"],
        "sha256": meta["sha256"],
        "magic_ok": True,
        "content": raw,
        "limits": {"max_bytes": int(max_bytes) if max_bytes is not None else MAX_MODEL_BYTES, "max_dimension_mm": dim_limit},
        **geom,
    }


def open_model(
    path: str,
    *,
    root: str | os.PathLike[str],
    max_dimension_mm: float | None = None,
    max_bytes: int | None = None,
) -> dict[str, Any]:
    """在允许根目录内打开真实模型文件并校验（拒绝穿越 / 符号链接 / 损坏 / 越界 / 格式不符）。"""
    resolved = ensure_within_root(root, path, must_exist=True)
    shown = os.path.basename(resolved)
    fmt = format_from_filename(shown)
    limit = int(max_bytes) if max_bytes is not None else MAX_MODEL_BYTES
    try:
        size = os.path.getsize(resolved)
    except OSError:
        raise ConnectorError(FILE_NOT_FOUND, f"file not found: {shown!r}", details={"name": shown}) from None
    if size == 0:
        raise ConnectorError(EMPTY_FILE, f"model file is empty: {shown!r}", details={"name": shown})
    if size > limit:
        raise ConnectorError(
            FILE_TOO_LARGE,
            f"model file {shown!r} is too large ({size} bytes > limit {limit})",
            details={"name": shown, "size_bytes": size, "limit": limit},
        )
    try:
        with open(resolved, "rb") as fh:
            raw = fh.read()
    except OSError:
        raise ConnectorError(FILE_NOT_FOUND, f"failed to read model file: {shown!r}", details={"name": shown}) from None
    meta = validate_model_bytes(raw, fmt, max_bytes=limit)
    dim_limit = MAX_MODEL_DIMENSION_MM if max_dimension_mm is None else float(max_dimension_mm)
    geom = _parse_geometry_file(resolved, fmt, dim_limit)
    return {
        "ok": True,
        "operation": "open_model",
        "http_status": 200,
        "format": fmt,
        "detected_format": meta["detected_format"],
        "name": shown,
        "relative_path": relative_inside_root(root, resolved),
        "size_bytes": meta["size_bytes"],
        "sha256": meta["sha256"],
        "magic_ok": True,
        "content": raw,
        "limits": {"max_bytes": limit, "max_dimension_mm": dim_limit},
        **geom,
    }


def save_model(
    content: bytes,
    *,
    root: str | os.PathLike[str],
    destination: str,
    format: str | None = None,
    max_dimension_mm: float | None = None,
    max_bytes: int | None = None,
) -> dict[str, Any]:
    """校验后把模型字节**原子保存**到允许根目录内的相对路径（临时文件 + fsync + os.replace）。"""
    if not isinstance(content, (bytes, bytearray, memoryview)):
        raise ConnectorError(INVALID_REQUEST, "model content must be bytes", reasons=["not_bytes"])
    raw = bytes(content)
    target_expect = ensure_within_root(root, destination)
    shown_rel = relative_inside_root(root, target_expect)
    suffix_fmt = format_from_filename(shown_rel)
    if format is not None:
        fmt = canonical_format(format)
        if fmt != suffix_fmt:
            raise ConnectorError(
                FORMAT_MISMATCH,
                f"declared format {fmt!r} does not match destination extension format {suffix_fmt!r}",
                reasons=["format_extension_mismatch"],
                details={"declared_format": fmt, "extension_format": suffix_fmt},
            )
    else:
        fmt = suffix_fmt

    # 先做完整校验（格式 + 魔数 + 真实几何 + 越界），失败时绝不产生/覆盖任何文件。
    opened = open_model_bytes(raw, format=fmt, name=shown_rel, max_dimension_mm=max_dimension_mm, max_bytes=max_bytes)

    parent = os.path.dirname(target_expect)
    tmp_path: str | None = None
    try:
        os.makedirs(parent, exist_ok=True)
        # 建目录后再次确认没有通过新建目录引入的符号链接/逃逸。
        target_expect = ensure_within_root(root, destination)
        fd, tmp_path = tempfile.mkstemp(prefix=".ais-e3-tmp-", dir=parent)
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        # 落盘后复算 SHA-256，确保写入字节与内存一致。
        with open(tmp_path, "rb") as fh:
            written = fh.read()
        if sha256_hex(written) != opened["sha256"]:
            raise ConnectorError(SAVE_FAILED, "written bytes do not match validated content hash", reasons=["write_hash_mismatch"])
        os.replace(tmp_path, target_expect)
        tmp_path = None
    except ConnectorError:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise
    except OSError as exc:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise ConnectorError(SAVE_FAILED, f"atomic save failed: {type(exc).__name__}", reasons=["atomic_save_io_error"]) from None

    return {
        "ok": True,
        "operation": "save_model",
        "http_status": 200,
        "format": fmt,
        "destination": shown_rel,
        "size_bytes": len(raw),
        "sha256": opened["sha256"],
        "atomic": True,
        "validated": {
            "bbox_mm": opened["bbox_mm"],
            "volume_mm3": opened["volume_mm3"],
            "is_valid": opened["is_valid"],
        },
        "bytes_written": len(raw),
    }


def _tmp_export_dir():
    return tempfile.mkdtemp(prefix="ais-e3-export-")


def _export_step_to_mesh_bytes(raw_step: bytes, target: str, tolerance_mm: float, angular_rad: float) -> bytes:
    import numpy as np
    import trimesh
    from build123d import import_step

    tmpdir = _tmp_export_dir()
    try:
        src = os.path.join(tmpdir, "source.step")
        with open(src, "wb") as fh:
            fh.write(raw_step)
        try:
            shape = import_step(src)
            vertices, triangles = shape.tessellate(tolerance_mm, angular_rad)
        except Exception as exc:  # noqa: BLE001
            raise ConnectorError(CORRUPTED_MODEL, f"STEP tessellation failed: {type(exc).__name__}", reasons=["step_tessellate_error"]) from None
        if not triangles:
            raise ConnectorError(GEOMETRY_EMPTY, "STEP tessellation produced no triangles", reasons=["empty_tessellation"])
        verts = np.asarray([[float(v.X), float(v.Y), float(v.Z)] for v in vertices], dtype=np.float64)
        faces = np.asarray(triangles, dtype=np.int64)
        if target == "stl":
            out = os.path.join(tmpdir, "out.stl")
            try:
                from build123d import export_stl

                export_stl(shape, out, tolerance=tolerance_mm, angular_tolerance=angular_rad)
                with open(out, "rb") as fh:
                    return fh.read()
            except Exception as exc:  # noqa: BLE001
                raise ConnectorError(EXPORT_FAILED, f"STEP→STL export failed: {type(exc).__name__}", reasons=["step_stl_export_error"]) from None
        mesh = trimesh.Trimesh(vertices=verts, faces=faces, process=False)
        data = mesh.export(file_type=target)
        return data.encode("utf-8") if isinstance(data, str) else bytes(data)
    finally:
        try:
            import shutil

            shutil.rmtree(tmpdir, ignore_errors=True)
        except Exception:  # pragma: no cover
            pass


def _export_mesh_to_mesh_bytes(raw: bytes, source_format: str, target: str) -> bytes:
    import trimesh

    tmpdir = _tmp_export_dir()
    try:
        src = os.path.join(tmpdir, f"source{FORMAT_TO_SUFFIX[source_format]}")
        with open(src, "wb") as fh:
            fh.write(raw)
        try:
            mesh = trimesh.load(src, file_type=source_format, force="mesh", process=True)
        except Exception as exc:  # noqa: BLE001
            raise ConnectorError(CORRUPTED_MODEL, f"failed to parse {source_format.upper()} for export: {type(exc).__name__}") from None
        if not isinstance(mesh, trimesh.Trimesh) or len(mesh.faces) == 0:
            raise ConnectorError(GEOMETRY_EMPTY, "source mesh contains no triangles", reasons=["no_triangles"])
        data = mesh.export(file_type=target)
        return data.encode("utf-8") if isinstance(data, str) else bytes(data)
    finally:
        try:
            import shutil

            shutil.rmtree(tmpdir, ignore_errors=True)
        except Exception:  # pragma: no cover
            pass


def export_model_bytes(
    data: bytes,
    source_format: str,
    target_format: str,
    *,
    max_dimension_mm: float | None = None,
    tolerance_mm: float = DEFAULT_STL_TOLERANCE_MM,
    angular_tolerance_rad: float = DEFAULT_STL_ANGULAR_TOLERANCE_RAD,
) -> dict[str, Any]:
    """把真实模型字节导出为另一格式（真实转换 + 输出回读校验），返回 content/sha256。"""
    src_fmt = canonical_format(source_format)
    tgt_fmt = canonical_format(target_format)
    # 源校验（真实解析，确保不导出脏数据）
    opened = open_model_bytes(data, format=src_fmt, max_dimension_mm=max_dimension_mm)
    raw = bytes(data)

    if src_fmt == tgt_fmt:
        out_bytes = raw
        conversion = f"{src_fmt}→{tgt_fmt}:passthrough_validated"
    elif src_fmt == "step" and tgt_fmt in ("stl", "obj", "glb"):
        out_bytes = _export_step_to_mesh_bytes(raw, tgt_fmt, float(tolerance_mm), float(angular_tolerance_rad))
        conversion = f"step→{tgt_fmt}:build123d_tessellate/trimesh" if tgt_fmt != "stl" else "step→stl:build123d_occt_export_stl"
    elif src_fmt in ("stl", "obj", "glb") and tgt_fmt in ("stl", "obj", "glb"):
        out_bytes = _export_mesh_to_mesh_bytes(raw, src_fmt, tgt_fmt)
        conversion = f"{src_fmt}→{tgt_fmt}:trimesh_real_export"
    else:
        raise ConnectorError(
            UNSUPPORTED_CONVERSION,
            f"conversion {src_fmt}→{tgt_fmt} is not implemented (mesh→STEP B-rep reconstruction is not claimed)",
            reasons=["conversion_not_implemented"],
            details={"source_format": src_fmt, "target_format": tgt_fmt},
        )

    # 输出回读独立校验（真实几何）
    verify = open_model_bytes(out_bytes, format=tgt_fmt, max_dimension_mm=max_dimension_mm)
    return {
        "ok": True,
        "operation": "export_model",
        "http_status": 200,
        "source_format": src_fmt,
        "target_format": tgt_fmt,
        "conversion": conversion,
        "size_bytes": len(out_bytes),
        "sha256": sha256_hex(out_bytes),
        "content": bytes(out_bytes),
        "source_sha256": opened["sha256"],
        "bbox_mm": verify["bbox_mm"],
        "volume_mm3": verify["volume_mm3"],
        "is_valid": verify["is_valid"],
        "output_verified": True,
    }


__all__ = [
    "CANONICAL_FORMATS",
    "DEFAULT_STL_ANGULAR_TOLERANCE_RAD",
    "DEFAULT_STL_TOLERANCE_MM",
    "FORMAT_TO_SUFFIX",
    "MAX_MESH_TRIANGLES",
    "MAX_MODEL_BYTES",
    "MAX_MODEL_DIMENSION_MM",
    "STEP_MAGIC",
    "SUFFIX_TO_FORMAT",
    "canonical_format",
    "export_model_bytes",
    "format_from_filename",
    "open_model",
    "open_model_bytes",
    "save_model",
    "sniff_format",
    "validate_model_bytes",
]
