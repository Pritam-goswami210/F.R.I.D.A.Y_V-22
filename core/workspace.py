"""F.R.I.D.A.Y. WORKSPACE — engine, state, and command pipeline.

Owns the WorkspaceState (objects, layers, camera, time, versions), validates
every structured command against explicit allow-lists, records version
snapshots for undo/redo, and persists workspaces to
``workspace/simulations/*.json``.

Command pipeline (spec #12/#30/#52):

    voice/text -> local interpreter (fast, offline) -> validated commands
                -> (only when ambiguous) Gemini interpreter -> same commands
                -> execute -> state update -> renderer updates locally

Gemini is never called for slider/parameter changes: those arrive as
structured commands from the frontend inspector and are applied directly.
If Gemini is unavailable the local interpreter and local controls keep
working — only open-ended natural-language interpretation degrades.
"""

from __future__ import annotations

import copy
import json
import re
import threading
import time as time_module
from pathlib import Path
from typing import Any, Callable

from config import WORKSPACE_DIR
from core import calc_engine
from core.api_hub import redact_sensitive_text
from core.simulations import (
    SimulationRegistry,
    param_value,
    parameters_dict,
    rebuild_with_params,
    set_param_value,
    sim_to_public,
)

# Global holographic layers (spec #17). Each object also carries its own
# visualization flags; the global layer switch controls shared overlays.
GLOBAL_LAYERS: dict[str, bool] = {
    "grid": True,
    "axes": True,
    "labels": True,
    "vectors": False,
    "normals": False,
    "trajectory": True,
    "flow": True,
    "particles": False,
    "measurements": False,
    "orbit": True,
}

_VALID_CAMERA_OPS = frozenset({"reset", "top", "front", "side", "isometric", "zoom_in", "zoom_out", "focus"})
_VALID_TIME_OPS = frozenset({"play", "pause", "reset", "step", "reverse", "set_speed"})
_MAX_OBJECTS = 12
_MAX_VERSIONS = 25
_MAX_LOG = 120
_MAX_TEXT = 500

_OP_VERBS = {"set": "set to", "increase": "increased to", "decrease": "decreased to",
             "multiply": "scaled to"}

# kind aliases for the local interpreter ("make a gear" -> gear_assembly).
_KIND_ALIASES: dict[str, str] = {
    "mobius strip": "mobius", "moebius": "mobius", "mobius": "mobius", "strip": "mobius",
    "vector field": "vector_field", "vectorfield": "vector_field", "field": "vector_field",
    "double pendulum": "pendulum", "pendulum": "pendulum",
    "projectile motion": "projectile", "projectile": "projectile", "ballistics": "projectile",
    "trajectory": "projectile", "cannon": "projectile",
    "gear assembly": "gear_assembly", "gears": "gear_assembly", "gear": "gear_assembly",
    "jet engine": "turbine", "turbine": "turbine", "engine": "turbine",
    "hyperbolic paraboloid": "saddle", "paraboloid": "saddle", "saddle": "saddle",
    "donut": "torus", "doughnut": "torus", "torus": "torus",
    "orbital simulation": "orbital", "orbital": "orbital", "solar system": "orbital",
    "sun and earth": "orbital", "sun-earth": "orbital", "earth orbit": "orbital",
    "orbit": "orbital", "two-body": "orbital", "revolve around": "orbital",
    "revolving around": "orbital",
}

# parameter aliases per kind ("make it wider" -> width).
_PARAM_ALIASES: dict[str, dict[str, str]] = {
    "mobius": {"width": "width", "radius": "radius", "size": "radius", "twist": "twist",
               "resolution": "resolution"},
    "torus": {"radius": "R", "major radius": "R", "thickness": "r", "minor radius": "r",
              "tube": "r", "resolution": "resolution"},
    "saddle": {"curvature": "curvature", "extent": "extent", "size": "extent",
               "resolution": "resolution"},
    "vector_field": {"density": "density", "scale": "scale", "particles": "particles"},
    "projectile": {"speed": "initial_speed", "velocity": "initial_speed", "angle": "angle",
                   "gravity": "gravity", "drag": "drag"},
    "pendulum": {"gravity": "gravity", "length": "l1", "length 1": "l1", "length 2": "l2",
                 "l1": "l1", "l2": "l2", "mass": "m1", "mass 1": "m1", "mass 2": "m2",
                 "m1": "m1", "m2": "m2"},
    "gear_assembly": {"teeth": "teeth1", "teeth 1": "teeth1", "teeth 2": "teeth2",
                      "driver teeth": "teeth1", "driven teeth": "teeth2",
                      "module": "module", "speed": "speed"},
    "turbine": {"speed": "speed"},
    "orbital": {"sun radius": "sun_radius", "sun size": "sun_radius", "sun": "sun_radius",
                "earth radius": "earth_radius", "earth size": "earth_radius", "earth": "earth_radius",
                "orbit radius": "orbit_radius", "orbital radius": "orbit_radius", "distance": "orbit_radius",
                "orbital speed": "orbital_speed", "orbit speed": "orbital_speed", "speed": "orbital_speed"},
}

# plain-English adjectives -> parameter words, merged into the lookup.
_ADJ_ALIASES: dict[str, str] = {
    "wide": "width", "wider": "width", "thick": "width", "thickness": "width",
    "big": "radius", "bigger": "radius", "large": "radius", "larger": "radius",
    "small": "radius", "smaller": "radius", "fast": "speed", "faster": "speed",
    "slow": "speed", "slower": "speed", "heavy": "mass", "heavier": "mass",
    "light": "mass", "lighter": "mass", "long": "length", "longer": "length",
    "short": "length", "shorter": "length", "high": "gravity", "gravity": "gravity",
    "g": "gravity", "curvature": "curvature", "twist": "twist", "dense": "density",
}

_LAYER_WORDS: dict[str, str] = {
    "grid": "grid", "axes": "axes", "axis": "axes", "labels": "labels", "label": "labels",
    "equations": "labels", "equation": "labels", "vectors": "vectors", "vector": "vectors",
    "normals": "normals", "normal": "normals", "trajectory": "trajectory", "path": "trajectory",
    "flow": "flow", "particles": "particles", "measurements": "measurements",
    "measurement": "measurements", "orbit": "orbit", "orbits": "orbit", "orbital path": "orbit",
}

_NUMBER_WORD: dict[str, float] = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "twenty": 20, "thirty": 30,
    "fifty": 50, "hundred": 100, "quarter": 0.25, "half": 0.5, "double": 2,
}

_VALUE_WORDS = r"(-?\d+\.?\d*|half|double|quarter|one|two|three|four|five|six|seven|eight|nine|ten|twenty|thirty|fifty|hundred)"


def _number_from(text: str) -> float | None:
    text = str(text).strip().replace(",", "")
    if text in _NUMBER_WORD:
        return float(_NUMBER_WORD[text])
    if re.fullmatch(r"[-+]?\d*\.?\d+(?:e[-+]?\d+)?", text):
        try:
            return float(text)
        except ValueError:
            return None
    return None


class WorkspaceEngine:
    """Serializable workspace state + validated command execution."""

    def __init__(self, brain_provider: Callable[[], Any] | None = None,
                 save_dir: Path | None = None, cad_service: Any | None = None) -> None:
        # RLock: undo/redo handlers re-enter the lock from execute_commands.
        self._lock = threading.RLock()
        self._brain_provider = brain_provider
        self._save_dir = Path(save_dir) if save_dir else Path(WORKSPACE_DIR, "simulations")
        self._cad_service = cad_service
        self._object_counter = 0
        # Active project context for CAD ownership checks. None = standalone.
        self.project_id: str | None = None
        self.state: dict[str, Any] = self._fresh_state()

    def set_cad_service(self, cad_service: Any | None) -> None:
        self._cad_service = cad_service

    def set_project_id(self, project_id: str | None) -> None:
        self.project_id = project_id or None

    # ------------------------------------------------------------------
    # Generated CAD objects (created by core.cad_service, not the fixed
    # simulation registry).  Geometry is stored in the object so workspace
    # save/load and reopen keep the model available.
    # ------------------------------------------------------------------

    def get_object(self, object_id: Any) -> dict[str, Any] | None:
        with self._lock:
            for obj in self.state["objects"]:
                if obj.get("object_id") == object_id:
                    return copy.deepcopy(obj)
            return None

    def add_cad_object(self, obj: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if len(self.state["objects"]) >= _MAX_OBJECTS:
                return {"ok": False, "message": "Workspace is full; remove an object first."}
            if not isinstance(obj, dict) or obj.get("kind") != "cad_model":
                return {"ok": False, "message": "Only 3D model objects can be added here."}
            if not obj.get("object_id"):
                obj["object_id"] = self._next_object_id("cad")
            self.state["objects"].append(obj)
            self.state["selected"] = obj["object_id"]
            self._snapshot(f"Created {obj.get('name') or '3D model'}")
            self._log(f"CAD model created: {obj.get('name')} ({obj['object_id']})")
            return {"ok": True, "object": copy.deepcopy(obj), "object_id": obj["object_id"],
                    "state": self.public_state()}

    def replace_cad_object(self, object_id: str, obj: dict[str, Any], snapshot: bool = True) -> dict[str, Any]:
        with self._lock:
            for index, current in enumerate(self.state["objects"]):
                if current.get("object_id") == object_id:
                    obj["object_id"] = object_id
                    self.state["objects"][index] = obj
                    if snapshot:
                        self._snapshot(f"Revised {obj.get('name') or '3D model'}")
                    self._log(f"CAD model updated: {obj.get('name')} ({object_id}) revision {obj.get('revision', 1)}")
                    return {"ok": True, "object": copy.deepcopy(obj), "object_id": object_id,
                            "state": self.public_state()}
            return {"ok": False, "message": "No matching 3D model in the workspace."}

    # ------------------------------------------------------------------
    # State
    # ------------------------------------------------------------------

    def _fresh_state(self) -> dict[str, Any]:
        return {
            "objects": [],
            "selected": None,
            "layers": dict(GLOBAL_LAYERS),
            "camera": {"view": "isometric", "focus": None, "zoom": 1.0},
            "time": {"playing": True, "speed": 1.0, "elapsed": 0.0, "reversed": False},
            "history": [],
            "versions": [],
            "version_index": -1,
            "mode": "standard",  # standard | presentation
            "split_view": False,
        }

    def reset(self) -> dict[str, Any]:
        """Clear everything back to an empty lab."""
        with self._lock:
            self._object_counter = 0
            self.state = self._fresh_state()
            self._log("Workspace reset")
            return self.public_state()

    def adopt_state(self, state: dict[str, Any]) -> None:
        """Replace the live state with a previously saved/validated one."""
        with self._lock:
            fresh = self._fresh_state()
            fresh["objects"] = state.get("objects", [])
            fresh["layers"] = {**GLOBAL_LAYERS, **(state.get("layers") or {})}
            camera = state.get("camera")
            if isinstance(camera, dict):
                fresh["camera"].update({k: camera[k] for k in ("view", "focus", "zoom") if k in camera})
            clock = state.get("time")
            if isinstance(clock, dict):
                fresh["time"].update({k: clock[k] for k in ("playing", "speed", "elapsed", "reversed") if k in clock})
            fresh["mode"] = state.get("mode", "standard") if state.get("mode") in ("standard", "presentation") else "standard"
            fresh["split_view"] = bool(state.get("split_view", False))
            self.state = fresh
            # Selection must reference a real object in the adopted state.
            selected = state.get("selected")
            ids = [obj.get("object_id") for obj in fresh["objects"]]
            fresh["selected"] = selected if selected in ids else (ids[0] if ids else None)
            self._snapshot("Loaded workspace")
            self._log("Workspace state adopted")

    def public_state(self) -> dict[str, Any]:
        """JSON-safe state for the frontend renderer."""
        with self._lock:
            return {
                "objects": [sim_to_public(obj) for obj in self.state["objects"]],
                "selected": self.state["selected"],
                "layers": dict(self.state["layers"]),
                "camera": dict(self.state["camera"]),
                "time": dict(self.state["time"]),
                "history": list(self.state["history"][-20:]),
                "versions": [{k: v for k, v in version.items() if k != "snapshot"}
                             for version in self.state["versions"]],
                "version_index": self.state["version_index"],
                "mode": self.state["mode"],
                "split_view": self.state["split_view"],
                "available_simulations": SimulationRegistry.available(),
            }

    def _log(self, message: str) -> None:
        entry = {"t": time_module.strftime("%H:%M:%S"), "message": str(message)[:200]}
        self.state["history"].append(entry)
        del self.state["history"][:-_MAX_LOG]

    # ------------------------------------------------------------------
    # Version history (undo/redo/restore) — spec #24
    # ------------------------------------------------------------------

    def _snapshot(self, label: str) -> None:
        """Record a restorable snapshot after every major state change."""
        snapshot = {
            "objects": copy.deepcopy(self.state["objects"]),
            "layers": dict(self.state["layers"]),
            "camera": copy.deepcopy(self.state["camera"]),
            "time": copy.deepcopy(self.state["time"]),
        }
        versions = self.state["versions"]
        del versions[self.state["version_index"] + 1:]  # truncate redo tail
        versions.append({"index": len(versions) + 1, "label": label, "snapshot": snapshot})
        del versions[:-_MAX_VERSIONS]
        self.state["version_index"] = len(versions) - 1

    def _apply_snapshot(self, version: dict[str, Any]) -> None:
        snapshot = version.get("snapshot") or {}
        self.state["objects"] = copy.deepcopy(snapshot.get("objects", []))
        self.state["layers"] = dict(snapshot.get("layers", GLOBAL_LAYERS))
        self.state["camera"] = copy.deepcopy(snapshot.get("camera", self.state["camera"]))
        self.state["time"] = copy.deepcopy(snapshot.get("time", self.state["time"]))
        selected = self.state["selected"]
        if selected and not any(obj["object_id"] == selected for obj in self.state["objects"]):
            self.state["selected"] = self.state["objects"][0]["object_id"] if self.state["objects"] else None

    def undo(self) -> dict[str, Any]:
        with self._lock:
            index = self.state["version_index"]
            if index <= 0:
                return {"ok": False, "message": "Nothing to undo."}
            self.state["version_index"] = index - 1
            self._apply_snapshot(self.state["versions"][index - 1])
            self._log(f"Undo -> version {index:02d}")
            return {"ok": True, "message": f"Reverted to version {index:02d}."}

    def redo(self) -> dict[str, Any]:
        with self._lock:
            index = self.state["version_index"]
            if index >= len(self.state["versions"]) - 1:
                return {"ok": False, "message": "Nothing to redo."}
            self.state["version_index"] = index + 1
            self._apply_snapshot(self.state["versions"][index + 1])
            self._log(f"Redo -> version {index + 2:02d}")
            return {"ok": True, "message": f"Restored version {index + 2:02d}."}

    def restore_version(self, index: Any) -> dict[str, Any]:
        try:
            index = int(index)
        except (TypeError, ValueError):
            return {"ok": False, "message": f"Unknown version: {index!r}"}
        with self._lock:
            if not (1 <= index <= len(self.state["versions"])):
                return {"ok": False, "message": f"Unknown version: {index}"}
            self.state["version_index"] = index - 1
            self._apply_snapshot(self.state["versions"][index - 1])
            self._log(f"Restored version {index:02d}")
            return {"ok": True, "message": f"Restored version {index:02d}."}

    # ------------------------------------------------------------------
    # Command execution
    # ------------------------------------------------------------------

    def execute_commands(self, commands: list[dict[str, Any]], source_label: str = "command") -> dict[str, Any]:
        """Run a batch of validated commands; returns a frontend-friendly result."""
        results: list[dict[str, Any]] = []
        reply_bits: list[str] = []
        with self._lock:
            for command in (commands or [])[:8]:
                result = self._execute_one(command)
                results.append(result)
                if result.get("message"):
                    reply_bits.append(result["message"])
            status = "SUCCESS" if all(r.get("ok") for r in results) else (
                "ERROR" if not any(r.get("ok") for r in results) else "PARTIAL")
            self._log(f"{source_label}: " + " | ".join(reply_bits)[:160])
        return {
            "status": status,
            "reply": ". ".join(reply_bits) or "No changes applied.",
            "results": results,
            "state": self.public_state(),
        }

    def _execute_one(self, command: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(command, dict):
            return {"ok": False, "message": "Malformed command."}
        action = str(command.get("action", "")).strip().lower()
        handler = {
            "create_object": self._cmd_create,
            "modify_object": self._cmd_modify,
            "delete_object": self._cmd_delete,
            "select_object": self._cmd_select,
            "set_layer": self._cmd_set_layer,
            "set_visualization": self._cmd_set_visualization,
            "set_animation": self._cmd_set_animation,
            "camera": self._cmd_camera,
            "time": self._cmd_time,
            "calculate": self._cmd_calculate,
            "explain": self._cmd_explain,
            "reset": self._cmd_reset,
            "undo": lambda _cmd: self.undo(),
            "redo": lambda _cmd: self.redo(),
            "restore_version": self._cmd_restore_version,
            "set_mode": self._cmd_set_mode,
            "split_view": self._cmd_split_view,
            "create_simulation": self._cmd_create,
        }.get(action)
        if handler is None:
            return {"ok": False, "message": f"Unknown action: {action or '(empty)'}"}
        try:
            return handler(command)
        except Exception as error:  # a bad command must never kill the workspace
            return {"ok": False, "message": f"Command failed: {error}"}

    # -- individual actions ------------------------------------------------

    def _cmd_create(self, command: dict[str, Any]) -> dict[str, Any]:
        kind = str(command.get("kind") or command.get("simulation") or "").strip().lower()
        kind = _KIND_ALIASES.get(kind, kind)
        if not SimulationRegistry.has(kind):
            known = ", ".join(SimulationRegistry.available())
            return {"ok": False, "message": f"I can't build '{kind}'. Available: {known}."}
        if len(self.state["objects"]) >= _MAX_OBJECTS:
            return {"ok": False, "message": "Workspace is full; remove an object first."}
        params = command.get("params") if isinstance(command.get("params"), dict) else {}
        sim = rebuild_with_params(kind, params, {"object_id": self._next_object_id(kind)})
        self.state["objects"].append(sim)
        self.state["selected"] = sim["object_id"]
        self._snapshot(f"Created {sim['name']}")
        self._log(f"Simulation created: {sim['name']} ({sim['object_id']})")
        return {"ok": True, "message": f"{sim['name']} initialized.",
                "object_id": sim["object_id"], "created": sim_to_public(sim)}

    def _cmd_modify(self, command: dict[str, Any]) -> dict[str, Any]:
        target = self._resolve_target(command.get("target"))
        if target is None:
            return {"ok": False, "message": "No matching object to modify."}
        parameter = str(command.get("parameter") or "").strip()
        if not parameter:
            return {"ok": False, "message": "Which parameter should I change?"}
        operation = str(command.get("operation") or "set").strip().lower()
        if operation not in _OP_VERBS:
            return {"ok": False, "message": f"Unsupported parameter operation: {operation}"}
        try:
            value = float(command.get("value"))
        except (TypeError, ValueError):
            return {"ok": False, "message": "Parameter value must be a number."}
        try:
            current = float(param_value(target, parameter))
        except KeyError:
            available = ", ".join(p["name"] for p in target.get("parameters", []))
            if available:
                return {"ok": False, "message": f"'{parameter}' is not a parameter of {target['name']}. Available: {available}."}
            return {"ok": False, "message": f"{target['name']} has no tunable parameters."}
        new_value = {
            "set": value,
            "increase": current + value,
            "decrease": current - value,
            "multiply": current * value,
        }[operation]
        if not set_param_value(target, parameter, new_value):
            return {"ok": False, "message": f"Could not set {parameter}."}
        actual = float(param_value(target, parameter))
        unit = next((p.get("unit", "") for p in target.get("parameters", []) if p["name"] == parameter), "")
        suffix = f" {unit}" if unit else ""
        if target.get("kind") == "cad_model":
            service = self._cad_service
            if service is None or not hasattr(service, "rebuild_object"):
                set_param_value(target, parameter, current)
                return {"ok": False, "message": "The 3D geometry service is unavailable."}
            if abs(actual - current) <= 1e-12:
                return {"ok": True, "message": f"{parameter} is already at its limit ({actual:g}{suffix})."}
            try:
                rebuild = service.rebuild_object(target["object_id"], project_id=self.project_id)
            except TypeError:
                rebuild = service.rebuild_object(target["object_id"])
            if not rebuild.get("ok"):
                set_param_value(target, parameter, current)
                return {"ok": False, "message": rebuild.get("message", "Could not rebuild geometry.")}
            updated = self.get_object(target["object_id"]) or target
            self._snapshot(f"{updated.get('name', '3D model')}: {parameter} = {actual:g}")
            self._log(f"Parameter {parameter} = {actual:g} on {target['object_id']} (geometry rebuilt)")
            return {"ok": True, "message": f"{parameter} {_OP_VERBS[operation]} {actual:g}{suffix}; geometry rebuilt."}
        self._snapshot(f"{target['name']}: {parameter} = {actual:g}")
        self._log(f"Parameter {parameter} = {actual:g} on {target['object_id']}")
        if abs(actual - current) <= 1e-12:
            return {"ok": True, "message": f"{parameter} is already at its limit ({actual:g}{suffix})."}
        return {"ok": True, "message": f"{parameter} {_OP_VERBS[operation]} {actual:g}{suffix}."}

    def _cmd_delete(self, command: dict[str, Any]) -> dict[str, Any]:
        target = self._resolve_target(command.get("target"))
        if target is None:
            return {"ok": False, "message": "No matching object to delete."}
        self.state["objects"].remove(target)
        if self.state["selected"] == target["object_id"]:
            self.state["selected"] = self.state["objects"][-1]["object_id"] if self.state["objects"] else None
        self._snapshot(f"Deleted {target['name']}")
        self._log(f"Object removed: {target['object_id']}")
        return {"ok": True, "message": f"{target['name']} removed."}

    def _cmd_select(self, command: dict[str, Any]) -> dict[str, Any]:
        target = self._resolve_target(command.get("target"))
        if target is None:
            return {"ok": False, "message": "No matching object to select."}
        self.state["selected"] = target["object_id"]
        self._log(f"Selected {target['object_id']}")
        return {"ok": True, "message": f"{target['name']} selected.", "object_id": target["object_id"]}

    def _cmd_set_layer(self, command: dict[str, Any]) -> dict[str, Any]:
        layer = _LAYER_WORDS.get(str(command.get("layer") or "").strip().lower())
        if layer is None:
            known = ", ".join(sorted(GLOBAL_LAYERS))
            return {"ok": False, "message": f"Unknown layer. Layers: {known}."}
        enabled = bool(command.get("enabled", True))
        self.state["layers"][layer] = enabled
        self._log(f"Layer {layer} {'on' if enabled else 'off'}")
        return {"ok": True, "message": f"{layer.capitalize()} layer {'enabled' if enabled else 'disabled'}."}

    def _cmd_set_visualization(self, command: dict[str, Any]) -> dict[str, Any]:
        target = self._resolve_target(command.get("target"))
        if target is None:
            return {"ok": False, "message": "No matching object."}
        key = str(command.get("key") or command.get("parameter") or "").strip().lower()
        visualization = target.get("visualization")
        if not isinstance(visualization, dict) or key not in visualization:
            return {"ok": False, "message": f"'{key}' is not a visualization option for {target['name']}."}
        enabled = bool(command.get("enabled", True))
        visualization[key] = enabled
        layer_word = _LAYER_WORDS.get(key)
        if layer_word in self.state["layers"]:
            self.state["layers"][layer_word] = enabled
        self._snapshot(f"{target['name']}: {key} {'on' if enabled else 'off'}")
        self._log(f"Visualization {key} = {enabled} on {target['object_id']}")
        return {"ok": True, "message": f"{key.capitalize()} {'shown' if enabled else 'hidden'} on {target['name']}."}

    def _cmd_set_animation(self, command: dict[str, Any]) -> dict[str, Any]:
        target = self._resolve_target(command.get("target"))
        if target is None:
            return {"ok": False, "message": "No matching object."}
        animation = target.setdefault("animation", {"enabled": True, "mode": "spin", "speed": 0.2})
        if "enabled" in command:
            animation["enabled"] = bool(command["enabled"])
        if command.get("speed") is not None:
            try:
                animation["speed"] = min(5.0, max(0.0, float(command["speed"])))
            except (TypeError, ValueError):
                return {"ok": False, "message": "Speed must be a number."}
        self._log(f"Animation updated on {target['object_id']}")
        return {"ok": True, "message": f"Animation {'running' if animation.get('enabled') else 'stopped'} on {target['name']}."}

    def _cmd_camera(self, command: dict[str, Any]) -> dict[str, Any]:
        operation = str(command.get("operation") or "").strip().lower()
        if operation not in _VALID_CAMERA_OPS:
            return {"ok": False, "message": f"Unknown camera operation: {operation}"}
        if operation == "focus":
            target = self._resolve_target(command.get("target"))
            if target is None:
                return {"ok": False, "message": "Nothing to focus on."}
            self.state["camera"]["focus"] = target["object_id"]
            message = f"Camera focused on {target['name']}."
        else:
            if operation == "reset":
                self.state["camera"].update({"view": "isometric", "focus": None, "zoom": 1.0})
            elif operation in ("zoom_in", "zoom_out"):
                factor = 0.8 if operation == "zoom_in" else 1.25
                zoom = self.state["camera"].get("zoom", 1.0) * factor
                self.state["camera"]["zoom"] = min(4.0, max(0.25, zoom))
            else:
                self.state["camera"]["view"] = operation
            message = f"Camera: {operation.replace('_', ' ')}."
        self._log(f"Camera {operation}")
        return {"ok": True, "message": message}

    def _cmd_time(self, command: dict[str, Any]) -> dict[str, Any]:
        operation = str(command.get("operation") or "").strip().lower()
        if operation not in _VALID_TIME_OPS:
            return {"ok": False, "message": f"Unknown time operation: {operation}"}
        clock = self.state["time"]
        if operation == "play":
            clock["playing"] = True
        elif operation == "pause":
            clock["playing"] = False
        elif operation == "reset":
            clock["elapsed"] = 0.0
            clock["playing"] = True
        elif operation == "reverse":
            clock["reversed"] = not clock.get("reversed", False)
        elif operation == "step":
            try:
                clock["elapsed"] = round(clock.get("elapsed", 0.0) + float(command.get("value", 0.1)), 3)
            except (TypeError, ValueError):
                return {"ok": False, "message": "Step value must be a number."}
        elif operation == "set_speed":
            try:
                speed = float(command.get("value", 1.0))
            except (TypeError, ValueError):
                return {"ok": False, "message": "Speed must be a number."}
            clock["speed"] = min(10.0, max(0.05, speed))
            clock["playing"] = True
        self._log(f"Time {operation}")
        return {"ok": True, "message": f"Simulation {'running' if clock['playing'] else 'paused'} — speed {clock['speed']:g}x."}

    def _cmd_calculate(self, command: dict[str, Any]) -> dict[str, Any]:
        payload = dict(command.get("payload")) if isinstance(command.get("payload"), dict) else dict(command)
        payload.pop("action", None)
        result = calc_engine.run_calculation(payload)
        if result.get("ok"):
            self._log(f"Calculation: {result.get('formatted', '')}")
            return {"ok": True, "message": f"Calculation complete: {result.get('formatted', '')}", "calculation": result}
        return {"ok": False, "message": result.get("error", "Calculation failed."), "calculation": result}

    def _cmd_explain(self, _command: dict[str, Any]) -> dict[str, Any]:
        explanation = self.explain_state()
        return {"ok": True, "message": explanation["summary"], "explanation": explanation}

    def _cmd_reset(self, command: dict[str, Any]) -> dict[str, Any]:
        scope = str(command.get("scope") or "workspace").lower()
        if scope == "time":
            self.state["time"]["elapsed"] = 0.0
            self._log("Time reset")
            return {"ok": True, "message": "Simulation time reset."}
        self._object_counter = 0
        self.state = self._fresh_state()
        self._log("Workspace reset")
        return {"ok": True, "message": "Workspace cleared."}

    def _cmd_restore_version(self, command: dict[str, Any]) -> dict[str, Any]:
        return self.restore_version(command.get("index"))

    def _cmd_set_mode(self, command: dict[str, Any]) -> dict[str, Any]:
        mode = str(command.get("mode") or command.get("value") or "standard").strip().lower()
        if mode not in ("standard", "presentation"):
            return {"ok": False, "message": "Mode must be 'standard' or 'presentation'."}
        self.state["mode"] = mode
        self._log(f"Mode: {mode}")
        return {"ok": True, "message": "Presentation mode activated." if mode == "presentation" else "Standard mode restored."}

    def _cmd_split_view(self, command: dict[str, Any]) -> dict[str, Any]:
        enabled = bool(command.get("enabled", not self.state["split_view"]))
        self.state["split_view"] = enabled
        self._log(f"Split view {'on' if enabled else 'off'}")
        return {"ok": True, "message": f"Split view {'enabled' if enabled else 'disabled'}."}

    # ------------------------------------------------------------------
    # Object helpers
    # ------------------------------------------------------------------

    def _next_object_id(self, kind: str) -> str:
        self._object_counter += 1
        return f"{kind}_{self._object_counter:03d}"

    def _resolve_target(self, target: Any) -> dict[str, Any] | None:
        """Find an object by id, by kind/name, or fall back to the selection."""
        objects = self.state["objects"]
        if not objects:
            return None
        if isinstance(target, str) and target.strip():
            wanted = target.strip().lower()
            for obj in objects:
                if obj["object_id"].lower() == wanted:
                    return obj
            for obj in objects:
                if obj.get("kind") == wanted or obj["name"].lower() == wanted:
                    return obj
            # "remove the gear assembly" should hit kind gear_assembly.
            wanted_kind = wanted.replace(" ", "_")
            for obj in objects:
                if obj.get("kind") and (obj["kind"] in wanted_kind or wanted_kind in obj["kind"]):
                    return obj
            for obj in objects:
                if wanted in obj["object_id"].lower():
                    return obj
            return None
        if self.state["selected"]:
            for obj in objects:
                if obj["object_id"] == self.state["selected"]:
                    return obj
        return objects[-1]

    def explain_state(self) -> dict[str, Any]:
        """Grounded summary built ONLY from real state values (spec #22/#49)."""
        with self._lock:
            objects = self.state["objects"]
            if not objects:
                return {
                    "summary": "The lab is empty. Ask me to create a simulation — a Möbius strip, a double pendulum, projectile motion, a vector field, gears, or a turbine.",
                    "objects": [],
                    "system": "empty",
                }
            lines: list[str] = []
            for obj in objects:
                params = parameters_dict(obj)
                description = f"{obj['name']} ({obj['object_id']})"
                if params:
                    description += " — " + ", ".join(f"{key}={value:g}" for key, value in params.items())
                if obj.get("conceptual_model"):
                    description += " [conceptual model — not a validated engineering design]"
                lines.append(description)
            clock = self.state["time"]
            status = "running" if clock["playing"] else "paused"
            summary = (f"Current system: {'; '.join(lines)}. Simulation time "
                       f"{clock.get('elapsed', 0):.2f}s, {status} at {clock.get('speed', 1.0):g}x speed.")
            return {"summary": summary, "objects": [sim_to_public(o) for o in objects], "system": "active"}

    # ------------------------------------------------------------------
    # Natural-language entry point
    # ------------------------------------------------------------------

    def _try_export(self, text: str) -> dict[str, Any] | None:
        """Handle explicit export requests (project archive, simulation, CAD mesh)."""
        lowered = (text or "").lower().strip()
        if not re.search(r"\bexport\b", lowered):
            return None
        try:
            from core import exports as ex
            from core.project_tools import get_runtime
        except Exception:
            return None
        runtime = get_runtime()
        if runtime is None:
            return {"status": "ERROR", "reply": "Export is unavailable: the workspace runtime is not ready."}
        try:
            objects = self.public_state().get("objects") or []
            matched = None
            for obj in objects:
                tokens = [obj.get("name"), obj.get("object_id"), obj.get("kind")]
                for token in tokens:
                    token = str(token or "").strip().lower()
                    if token and re.search(rf"\b{re.escape(token)}\b", lowered):
                        matched = obj
                        break
                if matched:
                    break
            asks_project = bool(re.search(r"\b(project|everything|current work|whole work|entire work)\b", lowered))
            asks_sim = bool(re.search(r"\b(simulation|scene|workspace)\b", lowered))
            if matched is not None:
                if matched.get("kind") == "cad_model":
                    fmt = "obj" if re.search(r"\bobj\b", lowered) else "stl"
                    result = ex.export_cad_mesh(
                        runtime.cad_service, self, project_id=self.project_id,
                        cad_id=matched.get("cad_id"), fmt=fmt)
                else:
                    result = ex.export_simulation_json(
                        self, runtime.store, target_name=str(matched.get("object_id") or ""))
                return {"status": "SUCCESS", "reply": ex.describe_export_result(result), "export": result}
            if asks_project:
                pid = runtime.active_project_id()
                if not pid:
                    return {"status": "ERROR", "reply": "No project is active. Open a project before exporting it."}
                result = ex.export_project_archive(runtime.store, runtime.cad_service, pid)
                return {"status": "SUCCESS", "reply": ex.describe_export_result(result), "export": result}
            if asks_sim:
                result = ex.export_simulation_json(
                    self, runtime.store, target_name=str(self.state.get("selected") or "") or None)
                return {"status": "SUCCESS", "reply": ex.describe_export_result(result), "export": result}
            pid = runtime.active_project_id()
            if pid and objects:
                return {"status": "PARTIAL", "reply": "Do you want the active project archive or the current simulation? Say 'export the project' or 'export the simulation'."}
            if pid:
                result = ex.export_project_archive(runtime.store, runtime.cad_service, pid)
                return {"status": "SUCCESS", "reply": ex.describe_export_result(result), "export": result}
            if objects:
                result = ex.export_simulation_json(
                    self, runtime.store, target_name=str(self.state.get("selected") or "") or None)
                return {"status": "SUCCESS", "reply": ex.describe_export_result(result), "export": result}
            return {"status": "ERROR", "reply": "There is nothing to export yet."}
        except Exception as error:
            return {"status": "ERROR", "reply": f"Export failed: {error}"}

    def handle(self, text: str, source: str = "text") -> dict[str, Any]:
        """Local-only interpretation (offline path; Flask uses handle_async)."""
        text = (text or "").strip()[:_MAX_TEXT]
        if not text:
            return {"status": "ERROR", "reply": "Give me a command.", "state": self.public_state()}
        exported = self._try_export(text)
        if exported is not None:
            exported.setdefault("state", self.public_state())
            exported.setdefault("understood", {"source": "local", "commands": []})
            return exported
        commands, reply, understood_by = self._local_interpret(text)
        if commands is None:
            return {
                "status": "PARTIAL",
                "reply": "I couldn't interpret that locally. Try a direct command like 'create a mobius strip' or 'set width to 2'.",
                "understood": {"source": "none", "commands": []},
                "state": self.public_state(),
            }
        result = self.execute_commands(commands, source_label=source)
        result["understood"] = {"source": understood_by, "commands": commands}
        if reply:
            result["reply"] = reply
        return result

    async def handle_async(self, text: str, source: str = "text") -> dict[str, Any]:
        """Async variant used by the Flask layer (brain calls are async)."""
        text = (text or "").strip()[:_MAX_TEXT]
        if not text:
            return {"status": "ERROR", "reply": "Give me a command.", "state": self.public_state()}
        exported = self._try_export(text)
        if exported is not None:
            exported.setdefault("state", self.public_state())
            exported.setdefault("understood", {"source": "local", "commands": []})
            return exported
        commands, reply, understood_by = self._local_interpret(text)
        if commands is None:
            cad_service = self._cad_service
            if cad_service is not None:
                selected = self.get_object(self.state.get("selected"))
                if selected is not None and selected.get("kind") == "cad_model" and hasattr(cad_service, "edit"):
                    # Unmatched request while a generated model is selected:
                    # revise the model instead of falling back to the old
                    # fixed-simulation command interpreter.
                    try:
                        return await cad_service.edit(selected["object_id"], text, project_id=self.project_id)
                    except TypeError:
                        return await cad_service.edit(selected["object_id"], text)
                if hasattr(cad_service, "is_cad_request") and cad_service.is_cad_request(text) and hasattr(cad_service, "generate"):
                    try:
                        return await cad_service.generate(text, project_id=self.project_id)
                    except TypeError:
                        return await cad_service.generate(text)
            brain = None
            try:
                brain = self._brain_provider() if self._brain_provider else None
            except Exception:
                brain = None
            if brain is None or not hasattr(brain, "interpret_workspace_command"):
                return {
                    "status": "PARTIAL",
                    "reply": "I couldn't interpret that locally and the AI interpreter is offline. Local controls, parameters, and saved workspaces still work.",
                    "understood": {"source": "none", "commands": []},
                    "state": self.public_state(),
                }
            try:
                ai_result = await brain.interpret_workspace_command(text, self._ai_state_summary())
            except Exception as error:
                detail = None
                cause = getattr(error, "__cause__", None) or error
                friendly = getattr(brain, "_friendly_error", None)
                if callable(friendly):
                    try:
                        detail = friendly(cause)
                    except Exception:
                        detail = None
                if not detail:
                    detail = f"{type(cause).__name__}: {cause}"
                detail = redact_sensitive_text(str(detail))
                if len(detail) > 280:
                    detail = detail[:280] + "…"
                return {
                    "status": "PARTIAL",
                    "reply": f"AI interpretation failed: {detail} Local controls still work — try 'set width to 2'.",
                    "understood": {"source": "none", "commands": []},
                    "state": self.public_state(),
                }
            commands = ai_result.get("commands") or []
            reply = ai_result.get("reply") or ""
            understood_by = "ai"
        result = self.execute_commands(commands, source_label=source)
        result["understood"] = {"source": understood_by, "commands": commands}
        if reply:
            result["reply"] = reply
        return result

    @staticmethod
    def _short_error(error: Exception) -> str:
        text = str(error)
        return (text[:120] + "…") if len(text) > 120 else text

    def _ai_state_summary(self) -> dict[str, Any]:
        """Compact, grounded state for the Gemini interpreter."""
        project_name = None
        if self.project_id:
            try:
                from core.project_tools import get_runtime
                runtime = get_runtime()
                if runtime is not None:
                    project_name = runtime.store.get_project(self.project_id).get("name")
            except Exception:
                project_name = None
        with self._lock:
            selected = next((obj for obj in self.state["objects"]
                             if obj.get("object_id") == self.state["selected"]), None)
            return {
                "project_id": self.project_id,
                "project_name": project_name,
                "objects": [
                    {"object_id": obj["object_id"], "kind": obj.get("kind"),
                     "name": obj.get("name"), "parameters": parameters_dict(obj)}
                    for obj in self.state["objects"]
                ],
                "selected": self.state["selected"],
                "selected_object": ({"object_id": selected.get("object_id"),
                                     "kind": selected.get("kind"),
                                     "name": selected.get("name")} if selected else None),
                "layers": self.state["layers"],
                "time": self.state["time"],
                "available_kinds": SimulationRegistry.available(),
            }

    # ------------------------------------------------------------------
    # Local interpreter (offline natural language, spec #52)
    # ------------------------------------------------------------------

    def _local_interpret(self, text: str) -> tuple[list[dict[str, Any]] | None, str, str]:
        """Return (commands, reply, source), or (None, '', '') when unsure."""
        lowered = text.lower().strip().rstrip("?").strip()

        # --- undo / redo / version restore -----------------------------
        if re.fullmatch(r"(undo|undo that|go back|revert)( please)?", lowered):
            result = self.undo()
            return [], result["message"], "local"
        if re.fullmatch(r"(redo|redo that|go forward)( please)?", lowered):
            result = self.redo()
            return [], result["message"], "local"
        restore = re.fullmatch(r"(?:go back to |restore |return to )?(?:version |v )?(\d{1,2})", lowered)
        if restore and self.state["versions"]:
            result = self.restore_version(restore.group(1))
            return [], result["message"], "local"

        # --- camera -----------------------------------------------------
        for pattern, operation in (
            (r"reset( the)? camera|camera reset", "reset"),
            (r"top view|view from (the )?top|bird'?s.?eye", "top"),
            (r"front view|view from (the )?front", "front"),
            (r"side view|view from (the )?side", "side"),
            (r"iso(metric)?( view)?", "isometric"),
            (r"zoom in", "zoom_in"),
            (r"zoom out", "zoom_out"),
        ):
            if re.search(pattern, lowered):
                return [{"action": "camera", "operation": operation}], "", "local"

        # --- time controls ----------------------------------------------
        if re.fullmatch(r"(pause|stop|halt)( the (simulation|animation))?", lowered):
            return [{"action": "time", "operation": "pause"}], "", "local"
        if re.fullmatch(r"(play|resume|run|continue)( the (simulation|animation))?", lowered):
            return [{"action": "time", "operation": "play"}], "", "local"
        if re.fullmatch(r"reset( the)?( simulation| time| clock)?", lowered) and "workspace" not in lowered and "clear" not in lowered and "start" not in lowered:
            return [{"action": "time", "operation": "reset"}], "", "local"
        if re.search(r"half speed|half the speed", lowered):
            return [{"action": "time", "operation": "set_speed", "value": 0.5}], "Running at half speed.", "local"
        speed_value = re.search(r"(?:run|play|speed)(?: it)?(?: at)? (\d+\.?\d*)\s*(?:x)?(?: speed)?", lowered)
        if speed_value and "speed" in lowered:
            value = _number_from(speed_value.group(1))
            if value:
                return [{"action": "time", "operation": "set_speed", "value": value}], "", "local"
        advance = re.search(r"advance (\d+\.?\d*) ?(seconds|s\b)", lowered)
        if advance:
            return [{"action": "time", "operation": "step", "value": float(advance.group(1))}], "", "local"

        # --- presentation / split view -----------------------------------
        if "presentation mode" in lowered or re.fullmatch(r"present(ation)?", lowered):
            enable = not re.search(r"(exit|leave|off|disable|standard)", lowered)
            return [{"action": "set_mode", "mode": "presentation" if enable else "standard"}], "", "local"
        if re.fullmatch(r"(exit|leave) (presentation|lab) mode", lowered):
            return [{"action": "set_mode", "mode": "standard"}], "", "local"
        if "split view" in lowered or "split screen" in lowered:
            enable = not re.search(r"(off|disable|exit|close|remove)", lowered)
            return [{"action": "split_view", "enabled": enable}], "", "local"

        # --- reset workspace ---------------------------------------------
        if re.search(r"reset (the )?workspace|clear (the )?workspace|start (over|fresh)", lowered):
            return [{"action": "reset", "scope": "workspace"}], "Workspace cleared. The lab is empty.", "local"

        # --- layer toggles (before create: "show the grid" is not a sim) ---
        layer_toggle = re.search(
            r"\b(show|hide|turn (?:on|off)|enable|disable|add|remove)\b.*?\b"
            r"(grid|axes?|labels?|equations?|vectors?|normals?|trajectory|path|flow|particles?|measurements?|orbits?|orbital path)\b"
            r"(?!\s*(?:field|around))",
            lowered,
        )
        if layer_toggle:
            verb = layer_toggle.group(1)
            enabled = verb in ("show", "turn on", "enable", "add")
            return [{"action": "set_layer", "layer": layer_toggle.group(2), "enabled": enabled}], "", "local"

        # --- equations / parameterization ---------------------------------
        if re.search(r"\b(show|display)\b.*\b(parameterization|parametric equations?|equations?)\b", lowered) or \
           re.fullmatch(r"(show|display) (the )?math( only)?", lowered):
            return ([{"action": "set_layer", "layer": "labels", "enabled": True}],
                    "Displaying the governing equations.", "local")
        if re.search(r"\b(hide|remove)\b.*\b(parameterization|equations?)\b", lowered):
            return [{"action": "set_layer", "layer": "labels", "enabled": False}], "", "local"

        # --- rotation / animation of the active object ----------------------
        if re.search(r"(stop|freeze|halt)( the)? (rotation|spinning|spin|animation)", lowered):
            target = self._resolve_target(None)
            command = {"action": "set_animation", "enabled": False}
            if target is not None:
                command["target"] = target["object_id"]
            return [command], "Rotation stopped.", "local"
        if re.search(r"(rotate|spin)\b", lowered) and "camera" not in lowered:
            target = self._resolve_target(None)
            command = {"action": "set_animation", "enabled": True,
                       "speed": 0.1 if re.search(r"slow", lowered) else 0.3}
            if target is not None:
                command["target"] = target["object_id"]
            return [command], "Rotating.", "local"

        # --- parameter modification (before create: "make it wider" etc.) ---
        modify = self._local_modify(lowered)
        if modify:
            return modify, "", "local"

        # --- common composite descriptions (sun + orbiting earth, etc.) ---
        if re.search(r"\b(create|build|make|add|simulate|show|display|spawn|construct|give me)\b", lowered) and (
            re.search(r"\b(sun|earth|planet|planets|orbital?|revolv\w*|orbit\w*)\b", lowered)
            or ("sphere" in lowered and re.search(r"\b(two|2|around|around the other|second)\b", lowered))
        ):
            params = self._extract_inline_params("orbital", lowered)
            command = {"action": "create_object", "kind": "orbital"}
            if params:
                command["params"] = params
            return [command], "", "local"

        # --- create -------------------------------------------------------
        create_match = re.search(
            r"\b(create|build|make|add|show|display|spawn|construct|simulate|give me|visualize|plot)\b"
            r"(?: me)? (?:an? |the )?(.+)",
            lowered,
        )
        if create_match:
            phrase = create_match.group(2).strip(" .")
            kind = self._match_kind(phrase)
            if kind:
                params = self._extract_inline_params(kind, lowered)
                command = {"action": "create_object", "kind": kind}
                if params:
                    command["params"] = params
                return [command], "", "local"

        # --- delete -------------------------------------------------------
        if re.search(r"\b(delete|remove|destroy|get rid of)\b", lowered):
            if re.search(r"\b(it|that|this|them)\b", lowered):
                target = self._resolve_target(None)
            else:
                target = self._resolve_target(lowered) or self._match_kind_object(lowered)
            if target is not None:
                return [{"action": "delete_object", "target": target["object_id"]}], "", "local"

        # --- calculate ------------------------------------------------------
        calc_match = re.search(r"\b(?:calculate|compute|evaluate|what(?:'s| is)|how much is)\b (.+)", lowered)
        if calc_match:
            expression = calc_match.group(1).strip(" ?")
            expression = expression.replace("×", "*").replace("÷", "/")
            if re.fullmatch(r"[-+*/^().\d\s]+", expression):
                return [{"action": "calculate", "calculation": "expression", "expression": expression}], "", "local"
            convert_match = re.match(r"(-?[\d.]+) ?([a-z/°]+) (?:to|in) ([a-z/°]+)", expression)
            if convert_match:
                return [{"action": "calculate", "calculation": "convert",
                         "value": float(convert_match.group(1)), "from": convert_match.group(2),
                         "to": convert_match.group(3)}], "", "local"

        # --- explain ---------------------------------------------------------
        if re.search(r"\b(explain|what am i looking at|describe|what is this|status report|analyze)\b", lowered) or \
           re.fullmatch(r"(status|report)", lowered):
            explanation = self.explain_state()
            return [], explanation["summary"], "local"

        # Not confidently understood -> AI path (or graceful PARTIAL).
        return None, "", ""

    def _match_kind_object(self, lowered: str) -> dict[str, Any] | None:
        """Find an existing object whose kind is named anywhere in the text."""
        kind = self._match_kind(lowered)
        if kind is None:
            return None
        for obj in self.state["objects"]:
            if obj.get("kind") == kind:
                return obj
        return None

    def _match_kind(self, phrase: str) -> str | None:
        phrase = (phrase or "").strip()
        for alias, kind in sorted(_KIND_ALIASES.items(), key=lambda item: -len(item[0])):
            if alias in phrase:
                return kind
        return None

    def _extract_inline_params(self, kind: str, text: str) -> dict[str, Any]:
        """Pull 'with gravity 3.71' / '24 teeth' style params out of a phrase."""
        params: dict[str, Any] = {}
        aliases = _PARAM_ALIASES.get(kind, {})
        for name in sorted(aliases, key=len, reverse=True):
            match = re.search(rf"(?:with |, )?{re.escape(name)} (?:of |= ?)?(\d+\.?\d*)", text)
            if match:
                value = _number_from(match.group(1))
                if value is not None:
                    params[aliases[name]] = value
        return params

    def _local_modify(self, lowered: str) -> list[dict[str, Any]] | None:
        """Patterns like 'increase the width to 2' / 'make it twice as wide'."""
        target = self._resolve_target(None)
        kind = target.get("kind") if target else None
        aliases = dict(_PARAM_ALIASES.get(kind or "", {}))
        for adjective, param_word in _ADJ_ALIASES.items():
            aliases.setdefault(adjective, param_word)

        # Relative/absolute change: increase/decrease/set <param> [to|by] <value>
        # "to" means an absolute set, "by" means a relative change.
        match = re.search(
            rf"\b(increase|raise|decrease|lower|reduce|set|change)\b(?: the)? ?([a-z0-9_ ]+?) "
            rf"(to|by) ?{_VALUE_WORDS}",
            lowered,
        )
        if match:
            verb, param_text, preposition, value_text = (match.group(1), match.group(2).strip(),
                                                          match.group(3), match.group(4))
            param = self._match_param(param_text, aliases, target)
            value = _number_from(value_text)
            if param and value is not None and target is not None:
                if preposition == "to":
                    operation = "set"
                else:
                    operation = {"increase": "increase", "raise": "increase", "decrease": "decrease",
                                 "lower": "decrease", "reduce": "decrease", "set": "set",
                                 "change": "set"}[verb]
                return [{"action": "modify_object", "target": target["object_id"],
                         "parameter": param, "operation": operation, "value": value}]

        # 'make it bigger/smaller/wider/faster/...'
        scale_match = re.search(
            r"\bmake (it|them|the .+?) (bigger|larger|smaller|wider|thinner|narrower|faster|slower|heavier|lighter|longer|shorter)\b",
            lowered,
        )
        if scale_match and target is not None:
            direction = scale_match.group(2)
            factor = 1.25 if direction in ("bigger", "larger", "wider", "faster", "heavier", "longer") else 0.8
            mapping = {
                "bigger": ("radius", "extent", "R", "initial_speed"), "larger": ("radius", "extent", "R", "initial_speed"),
                "smaller": ("radius", "extent", "R"), "wider": ("width",), "thinner": ("width",),
                "narrower": ("width",), "faster": ("speed", "initial_speed"), "slower": ("speed", "initial_speed"),
                "heavier": ("m1", "m2"), "lighter": ("m1", "m2"),
                "longer": ("l1", "l2"), "shorter": ("l1", "l2"),
            }
            available = parameters_dict(target)
            keywords = {
                "bigger": ("radius", "extent", "R", "initial_speed", "size", "width", "length", "height", "scale"),
                "larger": ("radius", "extent", "R", "initial_speed", "size", "width", "length", "height", "scale"),
                "smaller": ("radius", "extent", "R", "size", "width", "length", "height", "scale"),
                "wider": ("width", "span", "radius", "extent"), "thinner": ("width", "thickness", "radius"),
                "narrower": ("width", "span", "radius"), "faster": ("speed", "initial_speed", "frequency"),
                "slower": ("speed", "initial_speed", "frequency"),
                "heavier": ("m1", "m2", "mass"), "lighter": ("m1", "m2", "mass"),
                "longer": ("l1", "l2", "length", "height"), "shorter": ("l1", "l2", "length", "height"),
            }
            chosen = None
            for candidate in mapping.get(direction, ()):
                if candidate in available:
                    chosen = candidate
                    break
            if chosen is None:
                for candidate in keywords.get(direction, ()):
                    for name in available:
                        if candidate.lower() in name.lower():
                            chosen = name
                            break
                    if chosen:
                        break
            if chosen:
                return [{"action": "modify_object", "target": target["object_id"],
                         "parameter": chosen, "operation": "multiply", "value": factor}]

        # 'twice as wide' / 'half the radius'
        twice_match = re.search(r"\b(twice|double|half|three times) as ([a-z ]+?)\b", lowered)
        if twice_match and target is not None:
            factor = {"twice": 2.0, "double": 2.0, "half": 0.5, "three times": 3.0}[twice_match.group(1)]
            param = self._match_param(twice_match.group(2), aliases, target)
            if param:
                return [{"action": "modify_object", "target": target["object_id"],
                         "parameter": param, "operation": "multiply", "value": factor}]

        # Named gravity constants.
        for names, value in ((r"mars|martian", 3.71), (r"moon|lunar", 1.62), (r"earth|normal|default", 9.81)):
            if re.search(rf"(?:gravity|g) (?:to ?|= ?|at )?(?:{names})(?: gravity)?", lowered) and target is not None:
                if "gravity" in parameters_dict(target):
                    return [{"action": "modify_object", "target": target["object_id"],
                             "parameter": "gravity", "operation": "set", "value": value}]
        return None

    def _match_param(self, text: str, aliases: dict[str, str], target: dict[str, Any] | None) -> str | None:
        text = (text or "").strip().lower()
        if not text or target is None:
            return None
        available = parameters_dict(target)
        if text in aliases and aliases[text] in available:
            return aliases[text]
        normalized_text = text.replace("_", " ").replace("-", " ")
        for name in available:
            normalized_name = name.lower().replace("_", " ").replace("-", " ")
            if name == text or name in text or text in name:
                return name
            if normalized_name == normalized_text or normalized_name in normalized_text or normalized_text in normalized_name:
                return name
        return None


# ---------------------------------------------------------------------------
# Persistence (save / load / list) — spec #25
# ---------------------------------------------------------------------------

def _safe_slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "_", (name or "").strip().lower()).strip("_")
    return slug[:60] or "workspace"


class WorkspaceStorage:
    """File-backed workspace save/load under workspace/simulations/."""

    def __init__(self, save_dir: Path | None = None) -> None:
        self.save_dir = Path(save_dir) if save_dir else Path(WORKSPACE_DIR, "simulations")

    def _path_for(self, name: str) -> Path:
        return self.save_dir / f"{_safe_slug(name)}.json"

    def save(self, name: str, state: dict[str, Any]) -> dict[str, Any]:
        name = (name or "").strip()[:80]
        if not name:
            return {"ok": False, "message": "A name is required to save."}
        if not isinstance(state, dict) or not isinstance(state.get("objects"), list):
            return {"ok": False, "message": "Refusing to save: state has no object list."}
        payload = {
            "name": name,
            "saved_at": time_module.strftime("%Y-%m-%d %H:%M:%S"),
            "format": "friday-workspace-1",
            "state": state,
        }
        try:
            self.save_dir.mkdir(parents=True, exist_ok=True)
            path = self._path_for(name)
            path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        except OSError as error:
            return {"ok": False, "message": f"Could not save: {error}"}
        return {"ok": True, "message": f"Workspace saved as '{name}'.", "file": path.name,
                # Echo the slugified name: safe to feed straight back to load().
                "name": path.stem}

    def load_validated(self, state: dict[str, Any]) -> dict[str, Any]:
        """Validate a raw state dict (import path) without touching disk."""
        if not isinstance(state, dict) or not isinstance(state.get("objects"), list):
            return {"ok": False, "message": "State must include an objects list."}
        validated_objects: list[dict[str, Any]] = []
        for obj in state["objects"][:_MAX_OBJECTS]:
            if not isinstance(obj, dict):
                continue
            kind = obj.get("kind")
            if kind == "cad_model":
                # Generated CAD objects carry their own validated design and
                # geometry; preserve them so saved models survive reload.
                if (isinstance(obj.get("design"), dict)
                        and isinstance(obj.get("geometry"), dict)
                        and isinstance(obj["geometry"].get("parts"), list)):
                    fresh = copy.deepcopy(obj)
                    fresh["object_id"] = obj.get("object_id") or "cad_model"
                    validated_objects.append(fresh)
                continue
            if not SimulationRegistry.has(kind):
                continue
            overrides = {key: value for key, value in obj.items()
                         if key not in ("kind", "parameters")}
            try:
                fresh = rebuild_with_params(kind, parameters_dict(obj), overrides)
                fresh["object_id"] = obj.get("object_id") or fresh["object_id"]
                validated_objects.append(fresh)
            except Exception:
                continue
        state = dict(state)
        state["objects"] = validated_objects
        state.setdefault("layers", dict(GLOBAL_LAYERS))
        return {"ok": True, "state": state}

    def load(self, name: str) -> dict[str, Any]:
        path = self._path_for((name or "").strip())
        if not path.is_file():
            return {"ok": False, "message": f"No saved workspace named '{name}'."}
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            return {"ok": False, "message": f"Saved workspace is unreadable: {error}"}
        state = payload.get("state")
        if not isinstance(state, dict) or not isinstance(state.get("objects"), list):
            return {"ok": False, "message": "Saved workspace has no valid state."}
        # Validate every object against the registry: unknown kinds are dropped,
        # known ones are rebuilt so parameter schemas stay canonical.
        validated_objects: list[dict[str, Any]] = []
        for obj in state["objects"][:_MAX_OBJECTS]:
            if not isinstance(obj, dict):
                continue
            kind = obj.get("kind")
            if kind == "cad_model":
                if (isinstance(obj.get("design"), dict)
                        and isinstance(obj.get("geometry"), dict)
                        and isinstance(obj["geometry"].get("parts"), list)):
                    fresh = copy.deepcopy(obj)
                    fresh["object_id"] = obj.get("object_id") or "cad_model"
                    validated_objects.append(fresh)
                continue
            if not SimulationRegistry.has(kind):
                continue
            overrides = {key: value for key, value in obj.items()
                         if key not in ("kind",) and key != "parameters"}
            try:
                fresh = rebuild_with_params(kind, parameters_dict(obj), overrides)
                fresh["object_id"] = obj.get("object_id") or fresh["object_id"]
                validated_objects.append(fresh)
            except Exception:
                continue
        state["objects"] = validated_objects
        state.setdefault("layers", dict(GLOBAL_LAYERS))
        return {"ok": True, "name": payload.get("name", name), "state": state}

    def list_saved(self) -> list[dict[str, Any]]:
        if not self.save_dir.is_dir():
            return []
        entries: list[dict[str, Any]] = []
        for path in sorted(self.save_dir.glob("*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                entries.append({
                    "name": payload.get("name", path.stem),
                    "file": path.name,
                    "saved_at": payload.get("saved_at", ""),
                    "objects": len((payload.get("state") or {}).get("objects") or []),
                })
            except (OSError, json.JSONDecodeError):
                continue
        return entries
