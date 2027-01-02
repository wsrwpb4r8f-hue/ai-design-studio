"""C7：连接器执行器（真实 build123d 确定性小件，仅本机进程内）。

拆在 ``ais/cloud`` 包外：``ais/cloud/connector_runtime.py`` 保持 Phase 5 冻结的
「纯 stdlib、零 http/socket/urllib、不导入建模引擎」静态边界；本模块才延迟导入
仓内既有 ``build123d`` 并导出 STEP。执行来源诚实标注
``execution_source = "build123d_deterministic_part"``——只在本机 Python 进程内建模，
**不是** SolidWorks / AutoCAD 真机 COM，也**不是**真实云。
"""

from __future__ import annotations

import math
import os
import tempfile
from typing import Any

from ais.cloud.connector_runtime import ConnectorExecutionError, ExecutionContext, _sha256_hex, _spec_task_payload

class Build123dBoxExecutor:
    """真实 build123d 确定性小件：长方体建模 + STEP 导出（仅本机进程内，不是 SolidWorks）。"""

    execution_source = "build123d_deterministic_part"

    def __call__(self, spec: dict[str, Any], ctx: ExecutionContext) -> dict[str, Any]:
        ctx.checkpoint(label="validate", progress=20.0)
        payload = _spec_task_payload(spec)
        length = float(payload.get("length_mm", 40.0))
        width = float(payload.get("width_mm", 30.0))
        height = float(payload.get("height_mm", 10.0))
        for name, value in (("length_mm", length), ("width_mm", width), ("height_mm", height)):
            if not math.isfinite(value) or value <= 0 or value > 2000:
                raise ConnectorExecutionError("INVALID_REQUEST", f"{name} 必须在 (0, 2000] mm 内")

        import build123d as bd  # 延迟导入：仓内既有依赖，仅执行时才加载（非新依赖）

        ctx.checkpoint(label="build", progress=45.0)
        box = bd.Box(length, width, height)
        bbox = box.bounding_box()
        volume = float(box.volume)
        is_valid = bool(box.is_valid)
        solid_count = len(box.solids())
        ctx.checkpoint(label="export_step", progress=75.0)
        with tempfile.TemporaryDirectory(prefix="ais-c7-") as tmpdir:
            step_path = os.path.join(tmpdir, "part.step")
            bd.export_step(box, step_path)
            with open(step_path, "rb") as handle:
                step_bytes = handle.read()
        return {
            "task": "build123d_box",
            "length_mm": length,
            "width_mm": width,
            "height_mm": height,
            "bbox_mm": [float(bbox.size.X), float(bbox.size.Y), float(bbox.size.Z)],
            "volume_mm3": volume,
            "is_valid": is_valid,
            "solid_count": solid_count,
            "step_bytes": len(step_bytes),
            "step_sha256": _sha256_hex(step_bytes),
        }


__all__ = ["Build123dBoxExecutor"]
