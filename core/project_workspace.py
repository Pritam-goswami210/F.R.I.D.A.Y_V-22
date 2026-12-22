"""F.R.I.D.A.Y. PROJECT WORKSPACE - scene conversion helpers.

Converts between the live WorkspaceEngine public state and the lightweight
``workspace.json`` scene stored per project. CAD objects become references
(``cad_id`` + pinned ``revision``); full geometry stays in the CAD store.
"""

from __future__ import annotations

import copy
from typing import Any, Callable

from core.cad_service import CadError
from core.workspace import GLOBAL_LAYERS

SCENE_KEYS = ("selected", "layers", "camera", "time", "mode", "split_view")


def serialize_scene(public_state: dict[str, Any]) -> dict[str, Any]:
    """Turn engine public state into a lightweight scene.

    Undo/redo versions and the session history are not persisted; the engine
    rebuilds them on load. CAD models keep only their reference.
    """
    scene: dict[str, Any] = {
        "objects": [],
        "selected": public_state.get("selected"),
        "layers": dict(public_state.get("layers") or GLOBAL_LAYERS),
        "camera": dict(public_state.get("camera") or {}),
        "time": dict(public_state.get("time") or {}),
        "mode": public_state.get("mode", "standard"),
        "split_view": bool(public_state.get("split_view", False)),
    }
    for obj in public_state.get("objects") or []:
        if not isinstance(obj, dict):
            continue
        if obj.get("kind") == "cad_model":
            scene["objects"].append(
                {
                    "kind": "cad_model",
                    "object_id": obj.get("object_id"),
                    "cad_id": obj.get("cad_id"),
                    "revision": int(obj.get("revision", 1) or 1),
                    "name": obj.get("name", "3D model"),
                }
            )
        else:
            # Simulations are small; keep their public record so the scene
            # can be restored without rebuilding geometry.
            scene["objects"].append(copy.deepcopy(obj))
    return scene


def restore_scene(
    scene: dict[str, Any] | None,
    cad_loader: Callable[[str, int], dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Rebuild an engine state dict from a lightweight scene.

    Returns ``(state, missing)``. Missing/unreadable CAD references are
    reported in ``missing`` and left out of the state; nothing is replaced
    with unrelated geometry.
    """
    scene = scene if isinstance(scene, dict) else {}
    state: dict[str, Any] = {
        "objects": [],
        "selected": None,
        "layers": dict(scene.get("layers") or GLOBAL_LAYERS),
        "camera": dict(scene.get("camera") or {"view": "isometric", "focus": None, "zoom": 1.0}),
        "time": dict(scene.get("time") or {"playing": True, "speed": 1.0, "elapsed": 0.0, "reversed": False}),
        "mode": scene.get("mode", "standard") if scene.get("mode") in ("standard", "presentation") else "standard",
        "split_view": bool(scene.get("split_view", False)),
    }
    missing: list[dict[str, Any]] = []
    for item in scene.get("objects") or []:
        if not isinstance(item, dict):
            continue
        if item.get("kind") == "cad_model":
            cad_id = str(item.get("cad_id") or "")
            try:
                revision = int(item.get("revision", 1) or 1)
            except (TypeError, ValueError):
                revision = 1
            if cad_loader is None or not cad_id:
                missing.append({"cad_id": cad_id, "revision": revision, "reason": "CAD service unavailable"})
                continue
            try:
                record = cad_loader(cad_id, revision)
            except CadError as error:
                missing.append({"cad_id": cad_id, "revision": revision, "reason": str(error)})
                continue
            if not isinstance(record, dict):
                missing.append({"cad_id": cad_id, "revision": revision, "reason": "revision data unreadable"})
                continue
            record = copy.deepcopy(record)
            record.setdefault("object_id", item.get("object_id"))
            if item.get("object_id"):
                record["object_id"] = item["object_id"]
            record["kind"] = "cad_model"
            state["objects"].append(record)
        else:
            state["objects"].append(copy.deepcopy(item))
    # Validate selection against the restored objects.
    ids = [obj.get("object_id") for obj in state["objects"]]
    selected = scene.get("selected")
    state["selected"] = selected if selected in ids else (ids[0] if ids else None)
    return state, missing


def revision_in_use(store: Any, cad_id: str, revision: int) -> bool:
    """True when any project scene/ref pins this CAD revision.

    ``store`` is a ProjectStore. Any read failure returns True (fail safe:
    do not prune when unsure).
    """
    try:
        root = store.root
        if not root.is_dir():
            return False
        for directory in root.iterdir():
            if not directory.is_dir() or directory.name.startswith("."):
                continue
            workspace = store._read_project_json(directory.name, "workspace.json", None)
            if isinstance(workspace, dict):
                for obj in workspace.get("objects") or []:
                    if isinstance(obj, dict) and obj.get("cad_id") == cad_id:
                        if int(obj.get("revision", 1) or 1) == int(revision):
                            return True
            meta = store._read_project_json(directory.name, "project.json", None)
            if isinstance(meta, dict):
                for ref in meta.get("cad_refs") or []:
                    if isinstance(ref, dict) and ref.get("cad_id") == cad_id:
                        if int(ref.get("revision", 1) or 1) == int(revision):
                            return True
        return False
    except Exception:
        return True
