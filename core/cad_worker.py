"""F.R.I.D.A.Y. CAD — isolated geometry worker.

Run as a separate Python process by ``core/cad_service.py``:

    python -I cad_worker.py <input.json> <output.json>

The worker only reads the input path it is given and writes one output file.
It never executes model-authored code: the input is a declarative geometry
program evaluated by :mod:`core.cad_geometry`.  The parent process applies a
timeout and file-size limit, scrubs environment variables (no API keys) and
uses a temporary working directory.
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from cad_geometry import (  # noqa: E402
    MAX_FACES_PER_MODEL,
    MAX_VERTICES_PER_MODEL,
    GeometryError,
    evaluate_ops,
)


def _apply_limit_soft():
    """Best-effort POSIX resource limits; Windows relies on the parent timeout."""
    try:
        import resource  # type: ignore

        resource.setrlimit(resource.RLIMIT_CPU, (45, 50))
        resource.setrlimit(resource.RLIMIT_AS, (2 * 1024**3, 2 * 1024**3))
        resource.setrlimit(resource.RLIMIT_FSIZE, (32 * 1024**2, 32 * 1024**2))
    except Exception:
        pass


def _rotate_point(point, angles):
    rx, ry, rz = (math.radians(float(a)) for a in angles)
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)
    x, y, z = point
    y, z = y * cx - z * sx, y * sx + z * cx
    x, z = x * cy + z * sy, -x * sy + z * cy
    x, y = x * cz - y * sz, x * sz + y * cz
    return (x, y, z)


def _round_vertex(v):
    return [round(float(c), 4) + 0.0 for c in v]


def _check_dimensions(part, metrics, params=None):
    expected = part.get("dimensions_mm")
    if not expected:
        return None
    if not isinstance(expected, list) or len(expected) != 3:
        return f"{part['id']}: dimensions_mm must contain three numbers."
    params = params or {}
    resolved: list[float | None] = []
    for entry in expected:
        if entry is None:
            resolved.append(None)
            continue
        if isinstance(entry, str) and entry.strip().startswith("$") and len(entry.strip()) > 1:
            name = entry.strip()[1:].strip().lower()
            if name not in params:
                return f"{part['id']}: dimensions_mm references unknown parameter ${name}."
            try:
                value = float(params[name])
            except (TypeError, ValueError):
                return f"{part['id']}: dimensions_mm parameter ${name} is not a number."
            resolved.append(value)
            continue
        try:
            resolved.append(float(entry))
        except (TypeError, ValueError):
            return f"{part['id']}: dimensions_mm must contain three numbers."
    tolerance = part.get("dimension_tolerance_mm", 0.5)
    try:
        tolerance = max(0.05, min(5.0, float(tolerance)))
    except (TypeError, ValueError):
        tolerance = 0.5
    actual = metrics.get("dimensions_mm") or [0, 0, 0]
    for axis, (a, exp) in enumerate(zip(actual, resolved)):
        if exp is None:
            continue
        if abs(float(a) - float(exp)) > tolerance:
            display = [round(float(v), 4) if v is not None else None for v in resolved]
            return (f"{part['id']}: measured size {actual} mm differs from the planned size "
                    f"{display} mm (tolerance {tolerance:g} mm).")
    return None


def build_model(design):
    if not isinstance(design, dict):
        raise GeometryError("The design must be a JSON object.")
    parts_def = design.get("parts")
    if not isinstance(parts_def, list) or not parts_def:
        raise GeometryError("The design has no parts.")
    params = {}
    for param in design.get("parameters") or []:
        if isinstance(param, dict) and param.get("name"):
            params[str(param["name"])] = float(param.get("value", 0.0))
    errors = []
    warnings = []
    part_outputs = {}
    total_faces = 0
    total_vertices = 0
    for part in parts_def:
        if not isinstance(part, dict) or not part.get("id"):
            errors.append("A part is missing its id.")
            continue
        part_id = str(part["id"])
        ops = part.get("ops")
        if ops is None:
            errors.append(f"{part_id}: part has no geometry operations.")
            continue
        surface = bool(part.get("surface", False))
        try:
            mesh, metrics, part_errors, part_warnings = evaluate_ops(
                ops, params, closed_required=not surface)
        except GeometryError as error:
            errors.append(f"{part_id}: {error}")
            continue
        except Exception as error:  # keep the worker alive on unexpected failures
            errors.append(f"{part_id}: geometry failed ({type(error).__name__}: {error})")
            continue
        errors.extend(f"{part_id}: {message}" for message in part_errors)
        warnings.extend(f"{part_id}: {message}" for message in part_warnings)
        dimension_error = _check_dimensions(part, metrics, params)
        if dimension_error:
            errors.append(dimension_error)
        total_faces += len(mesh["faces"])
        total_vertices += len(mesh["vertices"])
        part_outputs[part_id] = {
            "part_id": part_id,
            "name": str(part.get("name") or part_id),
            "material": str(part.get("material") or "PLA"),
            "color": str(part.get("color") or "#55dfcc"),
            "surface": surface,
            "metrics": metrics,
            "vertices": [_round_vertex(v) for v in mesh["vertices"]],
            "faces": [list(face) for face in mesh["faces"]],
        }
    if total_faces > MAX_FACES_PER_MODEL:
        errors.append(f"Model has {total_faces} triangles; the limit is {MAX_FACES_PER_MODEL}.")
    if total_vertices > MAX_VERTICES_PER_MODEL:
        errors.append(f"Model has {total_vertices} vertices; the limit is {MAX_VERTICES_PER_MODEL}.")
    if errors:
        return {"ok": False, "errors": errors[:20], "warnings": warnings[:20]}

    # Instances place part geometry into the assembled model.  If the design
    # has no instances, every part is placed at the origin.
    instances = design.get("instances")
    if not isinstance(instances, list) or not instances:
        instances = [{"id": f"{p['id']}_1", "part_id": p["id"], "position": [0, 0, 0], "rotation": [0, 0, 0]}
                     for p in parts_def if p.get("id")]
    rendered_parts = []
    global_min = [float("inf")] * 3
    global_max = [float("-inf")] * 3
    for instance in instances:
        if not isinstance(instance, dict):
            errors.append("An assembly instance is malformed.")
            continue
        instance_id = str(instance.get("id") or "")
        part_id = str(instance.get("part_id") or "")
        source = part_outputs.get(part_id)
        if source is None:
            errors.append(f"Instance {instance_id or '?'} references an unknown part: {part_id}.")
            continue
        position = instance.get("position", [0, 0, 0])
        rotation = instance.get("rotation", [0, 0, 0])
        if (not isinstance(position, (list, tuple)) or len(position) != 3
                or not isinstance(rotation, (list, tuple)) or len(rotation) != 3):
            errors.append(f"Instance {instance_id}: position and rotation must be [x, y, z].")
            continue
        try:
            pos = [float(c) for c in position]
            rot = [float(c) for c in rotation]
        except (TypeError, ValueError):
            errors.append(f"Instance {instance_id}: position and rotation must be numbers.")
            continue
        if any(abs(c) > 5000 for c in pos) or any(abs(c) > 360 for c in rot):
            errors.append(f"Instance {instance_id}: transform exceeds supported bounds.")
            continue
        for vertex in source["vertices"]:
            rotated = _rotate_point(vertex, rot)
            world = [rotated[i] + pos[i] for i in range(3)]
            for k in range(3):
                global_min[k] = min(global_min[k], world[k])
                global_max[k] = max(global_max[k], world[k])
        rendered_parts.append({
            **source,
            "id": instance_id or f"{part_id}_{len(rendered_parts) + 1}",
            "instance_id": instance_id or f"{part_id}_{len(rendered_parts) + 1}",
            "part_id": part_id,
            "position": [round(c, 4) for c in pos],
            "rotation": [round(c, 4) for c in rot],
        })
    if errors:
        return {"ok": False, "errors": errors[:20], "warnings": warnings[:20]}
    if not rendered_parts:
        return {"ok": False, "errors": ["The design produced no renderable components."], "warnings": warnings[:20]}
    dimensions = [round(global_max[i] - global_min[i], 4) for i in range(3)]
    warnings.append(
        "Checks cover static mesh geometry only (closed meshes, finite coordinates, size). "
        "They do not prove strength, fit, motion or printability."
    )
    if design.get("assumptions"):
        warnings.append("Assumptions: " + "; ".join(str(a) for a in design["assumptions"])[:800])
    return {
        "ok": True,
        "parts": rendered_parts,
        "metrics": {
            "components": len(rendered_parts),
            "unique_parts": len(part_outputs),
            "triangles": total_faces,
            "vertices": total_vertices,
            "bounds_min": [round(c, 4) for c in global_min],
            "bounds_max": [round(c, 4) for c in global_max],
            "assembly_dimensions_mm": dimensions,
        },
        "warnings": warnings[:20],
        "parameters": params,
    }


def main():
    _apply_limit_soft()
    if len(sys.argv) != 3:
        print("usage: cad_worker.py <input.json> <output.json>", file=sys.stderr)
        return 2
    input_path = Path(sys.argv[1])
    output_path = Path(sys.argv[2])
    try:
        payload = json.loads(input_path.read_text(encoding="utf-8"))
        design = payload.get("design") if isinstance(payload, dict) else None
        result = build_model(design)
    except GeometryError as error:
        result = {"ok": False, "errors": [str(error)]}
    except Exception as error:
        result = {"ok": False, "errors": [f"Geometry worker failed: {type(error).__name__}: {str(error)[:300]}"]}
    output_path.write_text(json.dumps(result, allow_nan=False), encoding="utf-8")
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
