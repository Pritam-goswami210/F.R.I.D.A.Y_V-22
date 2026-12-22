"""F.R.I.D.A.Y. CAD — orchestration service.

Connects the AI planner, the isolated geometry worker, the workspace engine
and file-backed persistence/exports.

Generation is deliberately explicit: the planner is only called when the user
asks to create or change a 3D model.  Parameter slider changes rebuild geometry
locally in the geometry worker and never call the AI provider.
"""

from __future__ import annotations

import copy
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from config import WORKSPACE_DIR
from core.cad_geometry import GeometryError, validate_ops
from core.cad_planner import CadPlanner, CadPlannerError
from core.cad_schema import DesignValidationError, sanitize_design

MAX_INSTRUCTION = 4000
MAX_IMPORT_BYTES = 8 * 1024 * 1024
MAX_OUTPUT_BYTES = 32 * 1024 * 1024
MAX_MODEL_JSON_BYTES = 8 * 1024 * 1024
MAX_REVISIONS = 20
_WORKER = Path(__file__).with_name("cad_worker.py")

_CAD_REQUEST_PATTERNS = (
    r"\bcad\b",
    r"\b3d\s+(model|object|design|mesh|part|assembly|print)\b",
    r"\bstl\b",
    r"\bobj\s+file\b",
    r"\bgenerate\b",
    r"\bdesign\s+(a|an|me|my|the)\b",
    r"\b(model|mesh)\s+of\b",
    r"\b(build|make|create|generate)\s+(a|an|me|my)\b[^.?!]*\b(model|mesh)\b",
    r"\bmechanical\s+(part|design|assembly)\b",
    # Basic solid shapes that only the CAD engine can build (no legacy
    # simulation kind matches them). "create a red box 20x20x5 mm" etc.
    r"\b(create|build|make|generate)\b[^.?!]*\b(box|cube|cuboid|rectangular\s+prism|block)\b",
    r"\bcube\b",
    # Any other create/build/make request with dimensions in mm/cm/m is a
    # geometry request, not a fixed simulation.
    r"\b(create|build|make|generate)\b[^.?!]*\b\d+(?:\.\d+)?\s*(?:x|by|×)\s*\d+(?:\.\d+)?\s*(?:x|by|×)\s*\d+(?:\.\d+)?\s*(?:mm|cm|m)\b",
    r"\b(create|build|make|generate)\b[^.?!]*\b\d+(?:\.\d+)?\s*(?:mm|cm|m)\b[^.?!]*\b(box|cube|prism|block|plate|bracket)\b",
)


class CadError(RuntimeError):
    """Safe, user-facing CAD error."""


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _rotation_matrix(angles):
    import math

    rx, ry, rz = (math.radians(float(a)) for a in angles)
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)
    return (
        (cz * cy, cz * sy * sx - sz * cx, cz * sy * cx + sz * sx),
        (sz * cy, sz * sy * sx + cz * cx, sz * sy * cx - cz * sx),
        (-sy, cy * sx, cy * cx),
    )


def _transform_point(point, rotation, position):
    matrix = _rotation_matrix(rotation)
    x, y, z = point
    rotated = (
        matrix[0][0] * x + matrix[0][1] * y + matrix[0][2] * z,
        matrix[1][0] * x + matrix[1][1] * y + matrix[1][2] * z,
        matrix[2][0] * x + matrix[2][1] * y + matrix[2][2] * z,
    )
    return (rotated[0] + position[0], rotated[1] + position[1], rotated[2] + position[2])


# ---------------------------------------------------------------------------
# Imported mesh parsing (STL / OBJ)
# ---------------------------------------------------------------------------


def _parse_stl(data: bytes) -> dict[str, Any]:
    # Binary STL: 80-byte header, uint32 triangle count, then 50 bytes/triangle.
    if len(data) >= 84:
        count = struct.unpack_from("<I", data, 80)[0]
        if count > 0 and len(data) >= 84 + count * 50:
            vertices = []
            faces = []
            offset = 84
            for _ in range(count):
                values = struct.unpack_from("<12f", data, offset)
                offset += 50
                base = len(vertices)
                vertices.extend([(values[3], values[4], values[5]),
                                 (values[6], values[7], values[8]),
                                 (values[9], values[10], values[11])])
                faces.append((base, base + 1, base + 2))
            return {"vertices": vertices, "faces": faces}
    try:
        text = data.decode("utf-8", errors="replace")
    except Exception as error:
        raise CadError("The STL file could not be read.") from error
    vertices: list[tuple[float, float, float]] = []
    faces: list[tuple[int, int, int]] = []
    current: list[tuple[float, float, float]] = []
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) >= 4 and parts[0].lower() == "vertex":
            try:
                current.append((float(parts[1]), float(parts[2]), float(parts[3])))
            except ValueError:
                continue
            if len(current) == 3:
                base = len(vertices)
                vertices.extend(current)
                faces.append((base, base + 1, base + 2))
                current = []
    if not faces:
        raise CadError("The STL file contains no triangles.")
    return {"vertices": vertices, "faces": faces}


def _parse_obj(text: str) -> dict[str, Any]:
    vertices: list[tuple[float, float, float]] = []
    faces: list[tuple[int, int, int]] = []
    for line in text.splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        if parts[0] == "v" and len(parts) >= 4:
            try:
                vertices.append((float(parts[1]), float(parts[2]), float(parts[3])))
            except ValueError:
                continue
        elif parts[0] == "f" and len(parts) >= 4:
            indices = []
            for token in parts[1:]:
                value = token.split("/")[0]
                try:
                    index = int(value)
                except ValueError:
                    indices = []
                    break
                indices.append(index - 1 if index > 0 else len(vertices) + index)
            if len(indices) < 3:
                continue
            if any(index < 0 or index >= len(vertices) for index in indices):
                raise CadError("The OBJ file has a face with an invalid vertex index.")
            for i in range(1, len(indices) - 1):
                faces.append((indices[0], indices[i], indices[i + 1]))
    if not faces:
        raise CadError("The OBJ file contains no polygon faces.")
    return {"vertices": vertices, "faces": faces}


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class CadService:
    """Owns the CAD workflow: plan -> build -> validate -> store/export."""

    def __init__(self, workspace_engine, planner: CadPlanner | None = None, *,
                 root_dir: Path | None = None, provider_getter=None) -> None:
        self.engine = workspace_engine
        self.planner = planner or CadPlanner(provider_getter=provider_getter)
        self.root = Path(root_dir) if root_dir else Path(WORKSPACE_DIR, "cad")
        self.models_dir = self.root / "models"
        self.revisions_dir = self.root / "revisions"
        self.imports_dir = self.root / "imports"
        for directory in (self.models_dir, self.revisions_dir, self.imports_dir):
            directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        # Optional callback(cad_id, revision) -> True when a revision must be
        # kept even if it fell out of the rolling history window (for example
        # a revision pinned by a saved project workspace).
        self.revision_protector = None

    def set_revision_protector(self, protector) -> None:
        self.revision_protector = protector

    def _revision_protected(self, cad_id: str, revision: int) -> bool:
        protector = self.revision_protector
        if not callable(protector):
            return False
        try:
            return bool(protector(cad_id, revision))
        except Exception:
            # Fail safe: never prune when the protection check is unsure.
            return True

    @staticmethod
    def _validate_project_id(project_id) -> str | None:
        if project_id is None or project_id == "":
            return None
        value = str(project_id).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
            raise CadError("Invalid project id.")
        return value

    def _require_access(self, record: dict[str, Any] | None, project_id: str | None) -> None:
        """Enforce model ownership inside the service layer.

        - owner None (legacy standalone) is usable only in standalone context.
        - owner <project> is usable only with that exact project context.
        - a missing project context never bypasses ownership.
        """
        owner = None
        if isinstance(record, dict):
            owner = record.get("project_id") or None
        context = self._validate_project_id(project_id)
        if owner is None:
            if context is None:
                return
            raise CadError("This standalone 3D model must be adopted into the project before use.")
        if context != owner:
            raise CadError("This 3D model belongs to another project or requires its project context.")

    # -- public helpers -----------------------------------------------------

    def config(self) -> dict[str, Any]:
        return {
            "planner": self.planner.provider_info(),
            "worker": "isolated subprocess (declarative geometry; no generated Python)",
            "limits": {
                "parts": 12,
                "instances": 32,
                "triangles": 60000,
                "worker_timeout_seconds": self._worker_timeout(),
            },
        }

    def is_cad_request(self, text: str) -> bool:
        lowered = (text or "").lower()
        if any(re.search(pattern, lowered) for pattern in _CAD_REQUEST_PATTERNS):
            return True
        return False

    # -- worker -------------------------------------------------------------

    @staticmethod
    def _worker_timeout() -> float:
        try:
            value = float(os.getenv("FRIDAY_CAD_WORKER_TIMEOUT", "30"))
        except ValueError:
            value = 30.0
        return max(1.0, min(120.0, value))

    def _run_worker(self, design: dict[str, Any]) -> dict[str, Any]:
        timeout = self._worker_timeout()
        with tempfile.TemporaryDirectory(prefix="friday-cad-") as temp:
            temp_dir = Path(temp)
            input_path = temp_dir / "input.json"
            output_path = temp_dir / "output.json"
            input_path.write_text(json.dumps({"design": design}, ensure_ascii=False), encoding="utf-8")
            env = {
                "PYTHONIOENCODING": "utf-8",
                "PYTHONUTF8": "1",
                "TEMP": str(temp_dir),
                "TMP": str(temp_dir),
                "HOME": str(temp_dir),
                "USERPROFILE": str(temp_dir),
            }
            for key in ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "NUMBER_OF_PROCESSORS"):
                value = os.environ.get(key)
                if value:
                    env[key] = value
            command = [sys.executable, "-I", str(_WORKER), str(input_path), str(output_path)]
            kwargs: dict[str, Any] = {
                "cwd": str(temp_dir),
                "env": env,
                "capture_output": True,
                "timeout": timeout,
            }
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            else:
                kwargs["start_new_session"] = True
            try:
                proc = subprocess.run(command, **kwargs)
            except subprocess.TimeoutExpired as error:
                raise CadError(
                    f"The geometry build exceeded the {timeout:g}-second limit. "
                    "Simplify the model or split it into fewer parts."
                ) from error
            except Exception as error:
                raise CadError(f"The geometry worker could not start: {type(error).__name__}.") from error
            if not output_path.exists():
                stderr = (proc.stderr or b"").decode("utf-8", errors="replace")[-500:]
                raise CadError("The geometry worker produced no output." + (f" {stderr}" if stderr else ""))
            if output_path.stat().st_size > MAX_OUTPUT_BYTES:
                raise CadError("The generated geometry is too large for the workspace. Reduce detail.")
            try:
                result = json.loads(output_path.read_text(encoding="utf-8"))
            except Exception as error:
                raise CadError("The geometry worker returned unreadable output.") from error
        if not isinstance(result, dict) or not result.get("ok"):
            errors = result.get("errors") if isinstance(result, dict) else None
            detail = "; ".join(str(e) for e in (errors or ["Unknown geometry error."])[:4])
            raise CadError("Geometry generation failed: " + detail)
        return result

    # -- imports ------------------------------------------------------------

    def _load_import_mesh(self, file_name: Any) -> dict[str, Any]:
        if not isinstance(file_name, str):
            raise CadError("import_mesh needs a file name.")
        name = file_name.strip()
        if not name or len(name) > 120 or re.search(r"[\\/:]|\.\.", name):
            raise CadError("Import file names must be plain names without folders (e.g. bracket.stl).")
        suffix = Path(name).suffix.lower()
        if suffix not in (".stl", ".obj"):
            raise CadError("Only STL and OBJ files can be imported. Place the file in workspace/cad/imports/.")
        path = (self.imports_dir / name).resolve()
        try:
            path.relative_to(self.imports_dir.resolve())
        except ValueError as error:
            raise CadError("Import path is outside the allowed imports folder.") from error
        if not path.exists() or not path.is_file():
            raise CadError(f"Import file '{name}' was not found in workspace/cad/imports/.")
        if path.stat().st_size > MAX_IMPORT_BYTES:
            raise CadError("Import file exceeds the 8 MB limit.")
        data = path.read_bytes()
        if suffix == ".stl":
            mesh = _parse_stl(data)
        else:
            mesh = _parse_obj(data.decode("utf-8", errors="replace"))
        if len(mesh["vertices"]) > 20000 or len(mesh["faces"]) > 40000:
            raise CadError("Imported mesh is too large (limit: 20,000 vertices / 40,000 triangles).")
        return {"op": "mesh", "vertices": [list(v) for v in mesh["vertices"]],
                "faces": [list(f) for f in mesh["faces"]]}

    def _resolve_imports_in_ops(self, node: Any) -> Any:
        if isinstance(node, list):
            return [self._resolve_imports_in_ops(item) for item in node]
        if not isinstance(node, dict):
            return node
        op = str(node.get("op") or "").strip().lower()
        if op == "import_mesh":
            return self._load_import_mesh(node.get("file"))
        out = {}
        for key, value in node.items():
            if key in ("child", "base"):
                out[key] = self._resolve_imports_in_ops(value)
            elif key in ("children", "tools"):
                out[key] = self._resolve_imports_in_ops(value)
            else:
                out[key] = value
        return out

    def _resolve_design_imports(self, design: dict[str, Any]) -> dict[str, Any]:
        resolved = copy.deepcopy(design)
        for part in resolved.get("parts", []):
            try:
                part["ops"] = self._resolve_imports_in_ops(part.get("ops"))
                validate_ops(part["ops"])
            except GeometryError as error:
                raise CadError(f"Imported geometry is invalid: {error}") from error
        return resolved

    # -- object building / persistence -------------------------------------

    def _model_path(self, cad_id: str) -> Path:
        return self.models_dir / f"{cad_id}.json"

    def _revision_path(self, cad_id: str, revision: int) -> Path:
        directory = self.revisions_dir / cad_id
        directory.mkdir(parents=True, exist_ok=True)
        return directory / f"rev_{int(revision):03d}.json"

    def _save_json(self, path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        temp.replace(path)

    def _load_json(self, path: Path) -> dict[str, Any] | None:
        try:
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                return data if isinstance(data, dict) else None
        except Exception:
            return None
        return None

    def _ensure_snapshot(self, cad_id: str, revision: int, record: dict[str, Any]) -> None:
        """Write a revision snapshot if this revision has none yet."""
        if not cad_id or revision is None:
            return
        path = self._revision_path(cad_id, int(revision))
        if path.exists():
            return
        try:
            self._save_json(path, record)
        except CadError:
            pass

    def _persist_object(self, obj: dict[str, Any], keep_revision: bool = True) -> None:
        cad_id = obj.get("cad_id")
        if not cad_id:
            return
        payload = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(payload) > MAX_MODEL_JSON_BYTES:
            raise CadError("The model is too large to store in the workspace. Reduce mesh detail.")
        with self._lock:
            self._save_json(self._model_path(cad_id), obj)
            if keep_revision:
                self._save_json(self._revision_path(cad_id, int(obj.get("revision", 1))), obj)
                # Prune old revision files, but never a revision pinned by a
                # saved project workspace or the current revision.
                history = obj.get("revision_history") or []
                valid = {int(item.get("revision", 0)) for item in history[-MAX_REVISIONS:]}
                current = int(obj.get("revision", 1))
                valid.add(current)
                for file in (self.revisions_dir / cad_id).glob("rev_*.json"):
                    try:
                        number = int(file.stem.split("_")[-1])
                    except ValueError:
                        continue
                    if number not in valid and not self._revision_protected(cad_id, number):
                        file.unlink(missing_ok=True)

    def _simulation_payload(self, design: dict[str, Any]) -> dict[str, Any]:
        sim = copy.deepcopy(design.get("simulation") or {"type": "none"})
        if sim.get("type", "none") == "none":
            return sim
        sim.setdefault("label", "Numerical simulation")
        sim.setdefault("verified", False)
        if not sim.get("method"):
            method = {
                "pendulum": "Numerical integration of the pendulum equation in the viewer",
                "orbit": "Kinematic circular-orbit animation driven by the listed angular speeds",
                "gear_train": "Kinematic rotation at the listed angular speeds",
                "spring": "Simple harmonic/damped oscillator approximation in the viewer",
                "spin": "Kinematic rotation of the selected model or part",
            }.get(sim["type"], "Viewer animation")
            sim["method"] = method
        if not sim.get("notes"):
            sim["notes"] = "Viewer demonstration. It is not a verified engineering simulation."
        return sim

    def _build_object(self, design: dict[str, Any], geometry: dict[str, Any], *,
                      existing: dict[str, Any] | None, instruction: str,
                      project_id: str | None = None) -> dict[str, Any]:
        now = _now()
        revision = int(existing.get("revision", 0)) + 1 if existing else 1
        cad_id = existing.get("cad_id") if existing else None
        if existing is not None:
            project_id = existing.get("project_id") if existing.get("project_id") is not None else project_id
        if not cad_id:
            cad_id = "cad_" + str(int(time.time() * 1000) % 10**10) + "_" + str(os.getpid())[-3:]
        history = list(existing.get("revision_history") or []) if existing else []
        history.append({
            "revision": revision,
            "name": design["name"],
            "summary": design.get("summary", "")[:300],
            "created_at": now,
            "instruction": instruction[:300],
        })
        history = history[-MAX_REVISIONS:]
        params = [
            {
                "name": p["name"], "label": p.get("label") or p["name"],
                "value": p["value"], "min": p["min"], "max": p["max"],
                "step": p["step"], "unit": p.get("unit", "mm"),
                "description": p.get("description", ""),
            }
            for p in design.get("parameters", [])
        ]
        obj = {
            "object_id": existing.get("object_id") if existing else None,
            "kind": "cad_model",
            "type": "cad_model",
            "category": "cad",
            "name": design["name"],
            "description": design.get("summary", ""),
            "parameters": params,
            "design": design,
            "geometry": {
                "parts": geometry.get("parts", []),
                "metrics": geometry.get("metrics", {}),
                "warnings": geometry.get("warnings", []),
            },
            "simulation": self._simulation_payload(design),
            "assumptions": list(design.get("assumptions") or []),
            "limitations": list(design.get("limitations") or []),
            "notes": design.get("notes", ""),
            "cad_id": cad_id,
            "project_id": project_id,
            "revision": revision,
            "revision_history": history,
            "created_at": existing.get("created_at") if existing else now,
            "updated_at": now,
            "source_instruction": instruction[:500],
            "animation": {"enabled": True, "mode": "cad", "speed": 0.3},
            "visualization": {"surface": True, "wireframe": True, "grid": True,
                              "axes": True, "labels": True, "explode": False},
            "layers": ["surface", "wireframe", "grid", "axes", "labels"],
        }
        return obj

    def _reply(self, design: dict[str, Any], geometry: dict[str, Any], revision: int, prefix: str = "Built") -> str:
        metrics = geometry.get("metrics", {})
        components = metrics.get("components", 0)
        triangles = metrics.get("triangles", 0)
        dims = metrics.get("assembly_dimensions_mm") or [0, 0, 0]
        dim_text = " × ".join(f"{value:g}" for value in dims)
        parts_word = "component" if components == 1 else "components"
        reply = (f"{prefix} '{design['name']}' (revision {revision}, {components} {parts_word}, "
                 f"{triangles} triangles, {dim_text} mm). Static mesh checks passed.")
        limitations = design.get("limitations") or []
        if limitations:
            reply += " Limitation: " + str(limitations[0])[:220]
        sim = design.get("simulation") or {}
        if sim.get("type") not in (None, "", "none"):
            reply += (f" Simulation: {sim.get('type')} (viewer numerical/animation model; "
                      "not an engineering validation).")
        assumptions = design.get("assumptions") or []
        if assumptions and not limitations:
            reply += " Assumption: " + str(assumptions[0])[:160]
        return reply

    def _build_and_validate(self, design: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        sanitized = sanitize_design(design)
        resolved = self._resolve_design_imports(sanitized)
        # Validate the resolved op trees too (mesh op limits etc.).
        for part in resolved.get("parts", []):
            try:
                validate_ops(part["ops"])
            except GeometryError as error:
                raise CadError(f"Geometry plan is invalid: {error}") from error
        geometry = self._run_worker(resolved)
        return resolved, geometry

    # -- public operations --------------------------------------------------

    async def generate(self, instruction: str, project_id: str | None = None) -> dict[str, Any]:
        instruction = (instruction or "").strip()
        if not instruction:
            return {"status": "ERROR", "reply": "Describe the 3D model you want.", "state": self.engine.public_state()}
        try:
            context_project = self._validate_project_id(project_id)
        except CadError as error:
            return {"status": "ERROR", "reply": str(error), "state": self.engine.public_state()}
        try:
            planned = await self.planner.plan(instruction[:MAX_INSTRUCTION])
        except CadPlannerError as error:
            return {"status": "ERROR", "reply": str(error), "state": self.engine.public_state()}
        if isinstance(planned, dict) and planned.get("clarification"):
            return {
                "status": "CLARIFICATION",
                "reply": str(planned["clarification"])[:600],
                "clarification": str(planned["clarification"])[:600],
                "missing_measurements": planned.get("missing_measurements") or [],
                "state": self.engine.public_state(),
            }
        try:
            design, geometry = self._build_and_validate(planned)
            obj = self._build_object(design, geometry, existing=None, instruction=instruction, project_id=context_project)
            self._persist_object(obj, keep_revision=True)
        except (CadError, DesignValidationError) as error:
            return {"status": "ERROR", "reply": str(error), "state": self.engine.public_state()}
        if obj.get("object_id"):
            # Placeholder: engine assigns the id below.
            pass
        result = self.engine.add_cad_object(obj)
        if not result.get("ok"):
            return {"status": "ERROR", "reply": result.get("message", "Could not add the model to the workspace."),
                    "state": self.engine.public_state()}
        obj = result["object"]
        try:
            self._persist_object(obj, keep_revision=True)
        except CadError as error:
            return {"status": "ERROR", "reply": str(error), "state": self.engine.public_state()}
        return {
            "status": "SUCCESS",
            "reply": self._reply(design, geometry, obj["revision"]),
            "state": self.engine.public_state(),
            "object_id": obj["object_id"],
            "cad_id": obj["cad_id"],
            "revision": obj["revision"],
            "model": {"name": obj["name"], "parameters": obj["parameters"],
                      "geometry_metrics": geometry.get("metrics", {}),
                      "warnings": geometry.get("warnings", []),
                      "assumptions": obj["assumptions"], "limitations": obj["limitations"],
                      "simulation": obj["simulation"]},
        }

    async def edit(self, object_id: str, instruction: str, project_id: str | None = None) -> dict[str, Any]:
        instruction = (instruction or "").strip()
        if not instruction:
            return {"status": "ERROR", "reply": "Describe the change you want.", "state": self.engine.public_state()}
        existing = self.engine.get_object(object_id)
        if existing is None or existing.get("kind") != "cad_model":
            return {"status": "ERROR", "reply": "Select a generated 3D model to revise.",
                    "state": self.engine.public_state()}
        try:
            self._require_access(existing, project_id)
        except CadError as error:
            return {"status": "ERROR", "reply": str(error), "state": self.engine.public_state()}
        try:
            planned = await self.planner.plan(instruction[:MAX_INSTRUCTION], previous_design=existing["design"])
        except CadPlannerError as error:
            return {"status": "ERROR", "reply": str(error), "state": self.engine.public_state()}
        if isinstance(planned, dict) and planned.get("clarification"):
            return {
                "status": "CLARIFICATION",
                "reply": str(planned["clarification"])[:600],
                "clarification": str(planned["clarification"])[:600],
                "state": self.engine.public_state(),
            }
        try:
            design, geometry = self._build_and_validate(planned)
            self._ensure_snapshot(existing.get("cad_id"), existing.get("revision"), existing)
            obj = self._build_object(design, geometry, existing=existing, instruction=instruction)
            self._persist_object(obj, keep_revision=True)
        except (CadError, DesignValidationError) as error:
            return {"status": "ERROR", "reply": str(error), "state": self.engine.public_state()}
        result = self.engine.replace_cad_object(object_id, obj)
        if not result.get("ok"):
            return {"status": "ERROR", "reply": result.get("message", "Could not replace the model."),
                    "state": self.engine.public_state()}
        obj = result["object"]
        return {
            "status": "SUCCESS",
            "reply": self._reply(design, geometry, obj["revision"], prefix="Revised"),
            "state": self.engine.public_state(),
            "object_id": obj["object_id"],
            "cad_id": obj["cad_id"],
            "revision": obj["revision"],
            "model": {"name": obj["name"], "parameters": obj["parameters"],
                      "geometry_metrics": geometry.get("metrics", {}),
                      "warnings": geometry.get("warnings", []),
                      "assumptions": obj["assumptions"], "limitations": obj["limitations"],
                      "simulation": obj["simulation"]},
        }

    def restore_revision(self, object_id: str, revision: Any, project_id: str | None = None) -> dict[str, Any]:
        existing = self.engine.get_object(object_id)
        if existing is None or existing.get("kind") != "cad_model":
            return {"status": "ERROR", "reply": "Select a generated 3D model first.",
                    "state": self.engine.public_state()}
        try:
            self._require_access(existing, project_id)
        except CadError as error:
            return {"status": "ERROR", "reply": str(error), "state": self.engine.public_state()}
        try:
            revision = int(revision)
        except (TypeError, ValueError):
            return {"status": "ERROR", "reply": "Unknown revision.", "state": self.engine.public_state()}
        cad_id = existing.get("cad_id")
        stored = self._load_json(self._revision_path(cad_id, revision))
        if stored is None:
            return {"status": "ERROR", "reply": f"Revision {revision} is not available on disk.",
                    "state": self.engine.public_state()}
        # A revision snapshot must not change ownership.
        stored_owner = stored.get("project_id") if isinstance(stored, dict) else None
        existing_owner = existing.get("project_id")
        if stored_owner != existing_owner:
            return {"status": "ERROR", "reply": "Revision ownership does not match the model.",
                    "state": self.engine.public_state()}
        restored = copy.deepcopy(stored)
        current_rev = int(existing.get("revision", 1))
        restored["object_id"] = existing["object_id"]
        restored["cad_id"] = existing.get("cad_id")
        restored["project_id"] = existing.get("project_id")
        restored["revision"] = current_rev + 1
        restored["updated_at"] = _now()
        restored["revision_history"] = (list(existing.get("revision_history") or []) + [{
            "revision": current_rev + 1,
            "name": restored.get("name", ""),
            "summary": f"Restored revision {revision}",
            "created_at": restored["updated_at"],
            "instruction": f"restore revision {revision}",
        }])[-MAX_REVISIONS:]
        result = self.engine.replace_cad_object(object_id, restored)
        if not result.get("ok"):
            return {"status": "ERROR", "reply": result.get("message", "Could not restore the revision."),
                    "state": self.engine.public_state()}
        obj = result["object"]
        self._persist_object(obj, keep_revision=True)
        return {
            "status": "SUCCESS",
            "reply": f"Restored revision {revision} as revision {obj['revision']}.",
            "state": self.engine.public_state(),
            "object_id": obj["object_id"],
            "revision": obj["revision"],
        }

    def rebuild_object(self, object_id: str, project_id: str | None = None) -> dict[str, Any]:
        """Rebuild geometry from the object's current parameter values (no AI)."""
        with self._lock:
            existing = self.engine.get_object(object_id)
            if existing is None or existing.get("kind") != "cad_model":
                return {"ok": False, "message": "No matching 3D model."}
            try:
                self._require_access(existing, project_id)
            except CadError as error:
                return {"ok": False, "message": str(error)}
            design = copy.deepcopy(existing.get("design") or {})
            param_values = {p["name"]: p["value"] for p in existing.get("parameters", [])}
            for param in design.get("parameters", []):
                if param["name"] in param_values:
                    param["value"] = param_values[param["name"]]
            try:
                # Drop stale fixed (numeric) planned sizes. They describe the
                # old parameter values. Parameter-reference sizes stay, so
                # the worker checks them against the new values.
                for part in design.get("parts", []):
                    if not isinstance(part, dict):
                        continue
                    dims = part.get("dimensions_mm")
                    if isinstance(dims, list) and len(dims) == 3:
                        if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in dims):
                            part.pop("dimensions_mm", None)
                            part.pop("dimension_tolerance_mm", None)
                sanitized = sanitize_design(design)
                resolved = self._resolve_design_imports(sanitized)
                geometry = self._run_worker(resolved)
            except (CadError, DesignValidationError, GeometryError) as error:
                return {"ok": False, "message": str(error)}
            # Sync stored planned sizes with the rebuilt geometry so later
            # parameter changes start from current values, not stale ones.
            measured_by_part: dict[str, Any] = {}
            for out_part in geometry.get("parts", []):
                pid = out_part.get("part_id")
                dims = (out_part.get("metrics") or {}).get("dimensions_mm")
                if pid and dims:
                    measured_by_part.setdefault(pid, dims)
            for part in resolved.get("parts", []):
                if isinstance(part, dict) and part.get("id") in measured_by_part:
                    if "dimensions_mm" not in part:
                        part["dimensions_mm"] = [round(float(v), 4) for v in measured_by_part[part["id"]]]
                        part.setdefault("dimension_tolerance_mm", 0.5)
            updated = copy.deepcopy(existing)
            updated["design"] = resolved
            updated["geometry"] = {
                "parts": geometry.get("parts", []),
                "metrics": geometry.get("metrics", {}),
                "warnings": geometry.get("warnings", []),
            }
            updated["simulation"] = self._simulation_payload(resolved)
            new_revision = int(existing.get("revision", 1)) + 1
            updated["revision"] = new_revision
            updated["updated_at"] = _now()
            history = list(existing.get("revision_history") or [])
            history.append({
                "revision": new_revision,
                "name": existing.get("name", ""),
                "summary": "Parameter rebuild",
                "created_at": updated["updated_at"],
                "instruction": "parameter rebuild",
            })
            updated["revision_history"] = history[-MAX_REVISIONS:]
            if updated.get("parameters") is not None:
                # Keep workspace parameter metadata aligned with sanitized values.
                by_name = {p["name"]: p for p in resolved.get("parameters", [])}
                for param in updated["parameters"]:
                    if param["name"] in by_name:
                        param["value"] = by_name[param["name"]]["value"]
            result = self.engine.replace_cad_object(object_id, updated, snapshot=False)
            if not result.get("ok"):
                return {"ok": False, "message": result.get("message", "Could not apply parameter change.")}
            updated = result["object"]
            try:
                # Keep the previous revision reconstructable before the file
                # is overwritten, and snapshot the new revision too.
                self._ensure_snapshot(existing.get("cad_id"), existing.get("revision"), existing)
                self._persist_object(updated, keep_revision=True)
            except CadError as error:
                return {"ok": False, "message": str(error)}
            return {"ok": True, "message": "Geometry updated.", "object": updated}

    def scene_object(self, cad_id: str, revision: Any, project_id: str | None = None) -> dict[str, Any]:
        """Return the full stored object for a pinned revision.

        Ownership is validated against the stored model record. A pinned
        revision must be reconstructable; otherwise a CadError is raised
        (never a silent fallback to unrelated geometry).
        """
        context = self._validate_project_id(project_id)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", cad_id or ""):
            raise CadError("Invalid model id.")
        model = self._load_json(self._model_path(cad_id))
        if model is None:
            raise CadError("The saved 3D model file is missing.")
        self._require_access(model, context)
        try:
            wanted = int(revision)
        except (TypeError, ValueError):
            raise CadError("Invalid revision number.")
        record = self._load_json(self._revision_path(cad_id, wanted))
        if record is None:
            current = int(model.get("revision", 0) or 0)
            if current == wanted:
                record = model
            else:
                raise CadError(f"Revision {wanted} is missing from disk.")
        owner = record.get("project_id") if isinstance(record, dict) else None
        if (owner or None) != (model.get("project_id") or None):
            raise CadError("Revision ownership does not match the model.")
        return copy.deepcopy(record)

    def adopt_model(self, cad_id: str, project_id: str, object_id: str | None = None) -> dict[str, Any]:
        """Adopt a legacy standalone model into a project (explicit action)."""
        pid = self._validate_project_id(project_id)
        if pid is None:
            raise CadError("A project is required to adopt a model.")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", cad_id or ""):
            raise CadError("Invalid model id.")
        with self._lock:
            model = self._load_json(self._model_path(cad_id))
            if model is None:
                raise CadError("Model not found.")
            owner = model.get("project_id") or None
            if owner is not None and owner != pid:
                raise CadError("This 3D model belongs to another project.")
            if object_id and not model.get("object_id"):
                model["object_id"] = object_id
            if owner == pid:
                return model
            model["project_id"] = pid
            self._ensure_snapshot(cad_id, int(model.get("revision", 1) or 1), model)
            self._persist_object(model, keep_revision=True)
            return model

    # -- exports ------------------------------------------------------------

    def _model_for_export(self, cad_id: str) -> dict[str, Any] | None:
        obj = self._load_json(self._model_path(cad_id))
        if obj is None:
            for candidate in self.engine.public_state().get("objects", []):
                if candidate.get("cad_id") == cad_id:
                    return candidate
        return obj

    def export_model(self, cad_id: str, fmt: str = "stl", project_id: str | None = None) -> tuple[bytes, str, str]:
        fmt = (fmt or "stl").strip().lower()
        if fmt not in ("stl", "obj"):
            raise CadError("Only STL and OBJ export are supported.")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", cad_id or ""):
            raise CadError("Invalid model id.")
        obj = self._model_for_export(cad_id)
        if obj is None:
            raise CadError("Model not found.")
        self._require_access(obj, project_id)
        parts = (obj.get("geometry") or {}).get("parts") or []
        if not parts:
            raise CadError("This model has no geometry to export.")
        safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", obj.get("name", "model"))[:50] or "model"
        if fmt == "stl":
            return self._export_stl(parts), "model/stl", f"{safe_name}.stl"
        return self._export_obj(parts, obj.get("name", "model")), "text/plain; charset=utf-8", f"{safe_name}.obj"

    def _export_stl(self, parts: list[dict[str, Any]]) -> bytes:
        triangles: list[tuple[tuple[float, float, float], ...]] = []
        for part in parts:
            vertices = part.get("vertices") or []
            faces = part.get("faces") or []
            rotation = part.get("rotation") or [0, 0, 0]
            position = part.get("position") or [0, 0, 0]
            transformed = [_transform_point(v, rotation, position) for v in vertices]
            for face in faces:
                if len(face) == 3:
                    triangles.append((transformed[face[0]], transformed[face[1]], transformed[face[2]]))
        if not triangles:
            raise CadError("This model has no triangles to export.")
        if len(triangles) > 200000:
            raise CadError("Model exceeds the 200,000 triangle export limit.")
        header = b"F.R.I.D.A.Y. CAD export (mm)".ljust(80, b" ")
        chunks = [header, struct.pack("<I", len(triangles))]
        for a, b, c in triangles:
            ux, uy, uz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
            vx, vy, vz = c[0] - a[0], c[1] - a[1], c[2] - a[2]
            nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
            length = (nx * nx + ny * ny + nz * nz) ** 0.5 or 1.0
            nx, ny, nz = nx / length, ny / length, nz / length
            chunks.append(struct.pack("<12fH", nx, ny, nz, *a, *b, *c, 0))
        return b"".join(chunks)

    def _export_obj(self, parts: list[dict[str, Any]], name: str) -> bytes:
        lines = [f"# F.R.I.D.A.Y. CAD export: {name} (units: mm)"]
        offset = 1
        for part in parts:
            vertices = part.get("vertices") or []
            faces = part.get("faces") or []
            rotation = part.get("rotation") or [0, 0, 0]
            position = part.get("position") or [0, 0, 0]
            lines.append(f"o {part.get('id', 'part')}")
            for v in vertices:
                x, y, z = _transform_point(v, rotation, position)
                lines.append(f"v {x:.5f} {y:.5f} {z:.5f}")
            for face in faces:
                if len(face) >= 3:
                    indices = " ".join(str(int(i) + offset) for i in face)
                    lines.append("f " + indices)
            offset += len(vertices)
        return ("\n".join(lines) + "\n").encode("utf-8")
