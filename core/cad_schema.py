"""F.R.I.D.A.Y. CAD — design schema validation and sanitization.

The planner (AI model) returns a JSON design document.  Everything in that
document is untrusted input: this module validates field by field, clamps
ranges and strips unknown keys before the geometry worker sees the design.
"""

from __future__ import annotations

import math
import re
from typing import Any

from core.cad_geometry import GeometryError, validate_ops

MAX_PARTS = 12
MAX_INSTANCES = 32
MAX_PARAMETERS = 40
MAX_SUMMARY = 3000
MAX_NAME = 150

_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_PARAM_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_PALETTE = ["#55dfcc", "#b59ae8", "#f0c17d", "#77b9dc", "#a5d799", "#e5a2c1"]
SIMULATION_TYPES = ("none", "spin", "pendulum", "orbit", "gear_train", "spring")
MAX_SIM_NUMBER = 1e6


class DesignValidationError(ValueError):
    """A design failed schema validation; ``errors`` holds safe messages."""

    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors[:4]))


def _text(value: Any, limit: int, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text[:limit]


def _finite(value: Any, default: float | None = None) -> float | None:
    if isinstance(value, bool) or value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _string_list(value: Any, limit: int = 20, max_length: int = 400) -> list[str]:
    if not isinstance(value, list):
        return []
    items: list[str] = []
    for item in value[:limit]:
        text = _text(item, max_length)
        if text:
            items.append(text)
    return items


def _sanitize_parameters(raw: Any, errors: list[str]) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        errors.append("parameters must be a list.")
        return []
    if len(raw) > MAX_PARAMETERS:
        errors.append(f"A design may define at most {MAX_PARAMETERS} parameters.")
        raw = raw[:MAX_PARAMETERS]
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            errors.append(f"Parameter {index + 1} must be an object.")
            continue
        name = _text(item.get("name"), 40).lower()
        if not _PARAM_RE.match(name):
            errors.append(f"Parameter {index + 1} has an invalid name: {name or '(empty)'}.")
            continue
        if name in seen:
            errors.append(f"Duplicate parameter name: {name}.")
            continue
        seen.add(name)
        value = _finite(item.get("value"))
        if value is None:
            errors.append(f"Parameter '{name}' needs a finite numeric value.")
            continue
        if abs(value) > 1e5:
            errors.append(f"Parameter '{name}' value is outside the supported range.")
            continue
        minimum = _finite(item.get("min"))
        maximum = _finite(item.get("max"))
        if minimum is None and maximum is None:
            minimum = max(0.0, value * 0.1) if value > 0 else value - 10.0
            maximum = max(value * 4.0, value + 10.0) if value > 0 else value + 10.0
        elif minimum is None:
            minimum = min(0.0, value * 0.1) if maximum >= 0 else maximum - 10.0
        elif maximum is None:
            maximum = max(value * 2.0, value + 10.0)
        if maximum <= minimum:
            maximum = minimum + max(1.0, abs(minimum) * 0.1)
        value = min(max(value, minimum), maximum)
        if abs(minimum) > 1e5 or abs(maximum) > 1e5:
            errors.append(f"Parameter '{name}' limits are outside the supported range.")
            continue
        step = _finite(item.get("step"), 0.1)
        if step is None or step <= 0:
            step = 0.1
        step = max(0.0001, min(1000.0, step))
        unit = _text(item.get("unit"), 16, "mm")
        label = _text(item.get("label"), 80) or name.replace("_", " ").title()
        out.append({
            "name": name,
            "label": label,
            "value": round(value, 6),
            "min": round(minimum, 6),
            "max": round(maximum, 6),
            "step": round(step, 6),
            "unit": unit,
            "description": _text(item.get("description"), 200),
        })
    return out


def _sanitize_parts(raw: Any, errors: list[str]) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw:
        errors.append("The design must contain at least one part.")
        return []
    if len(raw) > MAX_PARTS:
        errors.append(f"A design may contain at most {MAX_PARTS} unique parts.")
        raw = raw[:MAX_PARTS]
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            errors.append(f"Part {index + 1} must be an object.")
            continue
        part_id = _text(item.get("id"), 40).lower()
        if not _ID_RE.match(part_id):
            errors.append(f"Part {index + 1} has an invalid id: {part_id or '(empty)'}.")
            continue
        if part_id in seen:
            errors.append(f"Duplicate part id: {part_id}.")
            continue
        seen.add(part_id)
        ops = item.get("ops")
        if not isinstance(ops, dict):
            errors.append(f"Part '{part_id}' needs an 'ops' geometry object.")
            continue
        try:
            validate_ops(ops)
        except GeometryError as error:
            errors.append(f"Part '{part_id}': {error}")
            continue
        except RecursionError:
            errors.append(f"Part '{part_id}': geometry operations are nested too deeply.")
            continue
        color = _text(item.get("color"), 16)
        if not _COLOR_RE.match(color):
            color = _PALETTE[len(out) % len(_PALETTE)]
        part = {
            "id": part_id,
            "name": _text(item.get("name"), 100) or part_id.replace("_", " ").title(),
            "material": _text(item.get("material"), 60) or "PLA",
            "color": color,
            "surface": bool(item.get("surface", False)),
            "ops": ops,
            "role": _text(item.get("role"), 60),
        }
        dimensions = item.get("dimensions_mm")
        if isinstance(dimensions, (list, tuple)) and len(dimensions) == 3:
            cleaned: list[Any] = []
            valid = True
            for entry in dimensions:
                if entry is None:
                    cleaned.append(None)
                    continue
                if isinstance(entry, str):
                    ref = entry.strip().lower()
                    if _PARAM_RE.match(ref[1:]) if ref.startswith("$") else False:
                        cleaned.append(ref)
                        continue
                    valid = False
                    break
                number = _finite(entry)
                if number is None or not (0.01 <= number <= 5000):
                    valid = False
                    break
                cleaned.append(round(float(number), 4))
            if valid:
                part["dimensions_mm"] = cleaned
                tolerance = _finite(item.get("dimension_tolerance_mm"), 0.5)
                part["dimension_tolerance_mm"] = max(0.05, min(5.0, tolerance if tolerance is not None else 0.5))
        out.append(part)
    return out


def _sanitize_instances(raw: Any, parts: list[dict[str, Any]], errors: list[str]) -> list[dict[str, Any]]:
    part_ids = [p["id"] for p in parts]
    if raw is None or (isinstance(raw, list) and not raw):
        if len(part_ids) > 1:
            errors.append("Multi-part designs need an 'instances' list that places every part.")
            return []
        return [{"id": f"{part_ids[0]}_1", "part_id": part_ids[0], "position": [0, 0, 0], "rotation": [0, 0, 0]}]
    if not isinstance(raw, list):
        errors.append("instances must be a list.")
        return []
    if len(raw) > MAX_INSTANCES:
        errors.append(f"A design may contain at most {MAX_INSTANCES} assembly instances.")
        raw = raw[:MAX_INSTANCES]
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            errors.append(f"Instance {index + 1} must be an object.")
            continue
        instance_id = _text(item.get("id"), 40).lower()
        if not _ID_RE.match(instance_id):
            errors.append(f"Instance {index + 1} has an invalid id: {instance_id or '(empty)'}.")
            continue
        if instance_id in seen:
            errors.append(f"Duplicate instance id: {instance_id}.")
            continue
        seen.add(instance_id)
        part_id = _text(item.get("part_id"), 40).lower()
        if part_id not in part_ids:
            errors.append(f"Instance '{instance_id}' references an unknown part: {part_id or '(empty)'}.")
            continue
        position = item.get("position", [0, 0, 0])
        rotation = item.get("rotation", [0, 0, 0])
        if (not isinstance(position, list) or len(position) != 3
                or not isinstance(rotation, list) or len(rotation) != 3):
            errors.append(f"Instance '{instance_id}' position and rotation must be [x, y, z].")
            continue
        pos = [_finite(v) for v in position]
        rot = [_finite(v) for v in rotation]
        if any(v is None for v in pos + rot) or any(abs(v) > 5000 for v in pos) or any(abs(v) > 360 for v in rot):
            errors.append(f"Instance '{instance_id}' transform is invalid or out of bounds.")
            continue
        out.append({
            "id": instance_id,
            "part_id": part_id,
            "position": [round(float(v), 4) for v in pos],
            "rotation": [round(float(v), 4) for v in rot],
        })
    # Every defined part must appear in the assembly (matching the reference
    # project's integrity rule so unused parts are not silently built).
    missing = [pid for pid in part_ids if not any(i["part_id"] == pid for i in out)]
    if missing and not errors:
        errors.append("Every part needs at least one instance; missing: " + ", ".join(missing) + ".")
    return out


def _sanitize_simulation(raw: Any, errors: list[str]) -> dict[str, Any]:
    if raw is None:
        return {"type": "none"}
    if not isinstance(raw, dict):
        errors.append("simulation must be an object.")
        return {"type": "none"}
    sim_type = _text(raw.get("type"), 30, "none").lower() or "none"
    if sim_type not in SIMULATION_TYPES:
        errors.append(
            f"Unsupported simulation type '{sim_type}'. Supported types: "
            + ", ".join(SIMULATION_TYPES) + "."
        )
        return {"type": "none"}

    def clean(value: Any, depth: int = 0) -> Any:
        if depth > 6:
            raise DesignValidationError(["simulation configuration is nested too deeply."])
        if isinstance(value, bool) or value is None:
            return value
        if isinstance(value, (int, float)):
            number = float(value)
            if not math.isfinite(number) or abs(number) > MAX_SIM_NUMBER:
                raise DesignValidationError(["simulation numbers must be finite and bounded."])
            return number
        if isinstance(value, str):
            return value[:120]
        if isinstance(value, list):
            return [clean(item, depth + 1) for item in value[:64]]
        if isinstance(value, dict):
            out = {}
            for key, item in list(value.items())[:48]:
                out[str(key)[:40]] = clean(item, depth + 1)
            return out
        raise DesignValidationError(["simulation contains an unsupported value."])

    try:
        result = clean(raw)
    except DesignValidationError as error:
        errors.extend(error.errors)
        return {"type": "none"}
    result["type"] = sim_type
    result["label"] = _text(raw.get("label"), 120)
    result["method"] = _text(raw.get("method"), 300)
    result["notes"] = _text(raw.get("notes"), 600)
    result["verified"] = False
    return result


def sanitize_design(raw: Any) -> dict[str, Any]:
    """Validate and normalize a planner design. Raises DesignValidationError."""
    if not isinstance(raw, dict):
        raise DesignValidationError(["The model plan must be a JSON object."])
    errors: list[str] = []
    name = _text(raw.get("name"), MAX_NAME)
    if not name:
        errors.append("The design needs a name.")
    summary = _text(raw.get("summary"), MAX_SUMMARY)
    parameters = _sanitize_parameters(raw.get("parameters"), errors)
    parts = _sanitize_parts(raw.get("parts"), errors)
    instances = _sanitize_instances(raw.get("instances"), parts, errors) if parts else []
    simulation = _sanitize_simulation(raw.get("simulation"), errors)
    assumptions = _string_list(raw.get("assumptions"))
    missing = _string_list(raw.get("missing_measurements"))
    limitations = _string_list(raw.get("limitations"), max_length=500)
    notes = _text(raw.get("notes"), 2000)
    if errors:
        raise DesignValidationError(errors)
    return {
        "name": name,
        "summary": summary,
        "units": "mm",
        "parameters": parameters,
        "parts": parts,
        "instances": instances,
        "simulation": simulation,
        "assumptions": assumptions,
        "missing_measurements": missing,
        "limitations": limitations,
        "notes": notes,
    }


def resolve_parameter_values(design: dict[str, Any]) -> dict[str, float]:
    return {p["name"]: float(p["value"]) for p in design.get("parameters", [])}
