"""F.R.I.D.A.Y. exports - project archive, simulation JSON, CAD meshes.

All exports write real files through one verified path:

- Desktop is resolved through the Windows Known Folder API (with OneDrive
  redirection fallbacks), never a hardcoded user path.
- Existing filenames are never silently overwritten; a numbered suffix is
  used unless ``overwrite=True`` is explicitly requested.
- Every written file is verified to exist and match the expected byte count
  before a success result is returned.

This module uses only the Python standard library.
"""

from __future__ import annotations

import io
import json
import os
import re
import time
import zipfile
from pathlib import Path
from typing import Any

FORMAT_SIMULATION = "friday-simulation-1"
FORMAT_PROJECT = "friday-project-archive-1"


class ExportError(ValueError):
    """Safe, user-facing export error."""


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def safe_filename(text: str, fallback: str = "export", limit: int = 80) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._ -]+", "_", str(text or "")).strip(" ._-")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return (cleaned[:limit] or fallback).strip(" ._") or fallback


# ---------------------------------------------------------------------------
# Desktop resolution
# ---------------------------------------------------------------------------

def resolve_desktop_dir() -> Path:
    """Resolve the current user's real Desktop folder.

    Windows: SHGetKnownFolderPath(FOLDERID_Desktop) handles custom locations
    and OneDrive redirection. Fallback: OneDrive/Desktop, then USERPROFILE's
    Desktop, then the home folder's Desktop.
    """
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", wintypes.DWORD),
                    ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD),
                    ("Data4", ctypes.c_ubyte * 8),
                ]

            # FOLDERID_Desktop {B4BFCC3A-DB2C-424C-B029-7FE99A87C641}
            folder_id = GUID(0xB4BFCC3A, 0xDB2C, 0x424C, (ctypes.c_ubyte * 8)(
                0xB0, 0x29, 0x7F, 0xE9, 0x9A, 0x87, 0xC6, 0x41))
            path_ptr = ctypes.c_wchar_p()
            shell32 = ctypes.windll.shell32
            ole32 = ctypes.windll.ole32
            result = shell32.SHGetKnownFolderPath(
                ctypes.byref(folder_id), 0, None, ctypes.byref(path_ptr))
            if result == 0 and path_ptr.value:
                resolved = Path(path_ptr.value)
                ole32.CoTaskMemFree(path_ptr)
                if resolved.is_dir():
                    return resolved
            try:
                ole32.CoTaskMemFree(path_ptr)
            except Exception:
                pass
        except Exception:
            pass
        candidates: list[Path] = []
        onedrive = os.environ.get("OneDrive") or os.environ.get("OneDriveConsumer")
        if onedrive:
            candidates.append(Path(onedrive) / "Desktop")
        profile = os.environ.get("USERPROFILE") or str(Path.home())
        candidates.append(Path(profile) / "Desktop")
        for candidate in candidates:
            if candidate.is_dir():
                return candidate
    desktop = Path.home() / "Desktop"
    if desktop.is_dir():
        return desktop
    return desktop


def write_export_file(
    data: bytes,
    filename: str,
    *,
    directory: Path | str | None = None,
    destination: str = "desktop",
    overwrite: bool = False,
) -> dict[str, Any]:
    """Write ``data`` to the destination folder and verify the file on disk."""
    if not isinstance(data, (bytes, bytearray)) or len(data) == 0:
        raise ExportError("Refusing to export an empty file.")
    if directory is not None:
        target_dir = Path(directory)
    elif str(destination or "desktop").strip().lower() in ("desktop", "my desktop", "windows desktop"):
        target_dir = resolve_desktop_dir()
    else:
        raise ExportError("Unsupported export destination. Use desktop.")
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise ExportError(f"Could not access the export folder: {error}") from error
    if not target_dir.is_dir():
        raise ExportError("The export folder does not exist.")
    clean = safe_filename(filename, "export", limit=120)
    stem, suffix = os.path.splitext(clean)
    target = target_dir / clean
    if target.exists() and not overwrite:
        counter = 2
        while True:
            candidate = target_dir / f"{stem} ({counter}){suffix}"
            if not candidate.exists():
                target = candidate
                break
            counter += 1
    temp = target_dir / (target.name + ".part")
    try:
        temp.write_bytes(bytes(data))
        os.replace(temp, target)
    except OSError as error:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise ExportError(f"Could not write the export file: {error}") from error
    if not target.is_file():
        raise ExportError("The export file was not created.")
    size = target.stat().st_size
    if size != len(data) or size == 0:
        raise ExportError("The export file failed verification after writing.")
    return {
        "ok": True,
        "filename": target.name,
        "path": str(target),
        "location": str(target_dir),
        "size": size,
        "exported_at": _now(),
    }


# ---------------------------------------------------------------------------
# Scene object resolution
# ---------------------------------------------------------------------------

def resolve_scene_object(engine: Any, name: str | None) -> dict[str, Any] | None:
    """Resolve a scene object by exact object_id, case-insensitive name, or kind."""
    state = engine.public_state() if hasattr(engine, "public_state") else (engine or {})
    objects = list(state.get("objects") or [])
    if not objects:
        return None
    wanted = str(name or "").strip().lower()
    if not wanted:
        selected = state.get("selected")
        return next((o for o in objects if o.get("object_id") == selected), objects[0])
    exact = [o for o in objects if str(o.get("object_id", "")).lower() == wanted]
    if len(exact) == 1:
        return exact[0]
    named = [o for o in objects if str(o.get("name", "")).strip().lower() == wanted]
    if len(named) == 1:
        return named[0]
    if len(named) > 1:
        raise ExportError(f"Multiple scene objects are named '{name}'. Be more specific.")
    kind = [o for o in objects if str(o.get("kind", "")).lower() == wanted]
    if len(kind) == 1:
        return kind[0]
    partial = [o for o in objects if wanted in str(o.get("name", "")).lower()]
    if len(partial) == 1:
        return partial[0]
    return None


def scene_object_names(engine: Any) -> list[dict[str, Any]]:
    state = engine.public_state() if hasattr(engine, "public_state") else (engine or {})
    return [
        {
            "object_id": o.get("object_id"),
            "name": o.get("name"),
            "kind": o.get("kind"),
            "selected": o.get("object_id") == state.get("selected"),
        }
        for o in (state.get("objects") or [])
    ]


# ---------------------------------------------------------------------------
# Project archive
# ---------------------------------------------------------------------------

def export_project_archive(
    store: Any,
    cad_service: Any,
    project_id: str | None = None,
    *,
    destination: str = "desktop",
    directory: Path | str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Build and write a portable ZIP archive of one project."""
    pid = str(project_id or store.active_project_id() or "").strip()
    if not pid:
        raise ExportError("No project is active. Open a project before exporting it.")
    snapshot = store.get_project(pid)  # validates readable + ready
    project_dir = store._project_dir(pid)
    name = str(snapshot.get("name") or "project")
    manifest_files: list[str] = []
    warnings: list[str] = []

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        # Core project records. Never include .env, keys, .txn, .staging or trash.
        for fname in ("project.json", "brief.md", "plan.md", "parts.json", "tasks.json",
                      "ideas.json", "files.json", "activity.jsonl", "layout.json",
                      "visualizer.json", "workspace.json"):
            path = project_dir / fname
            if path.is_file():
                archive.write(path, fname)
                manifest_files.append(fname)

        # Uploaded project files.
        for entry in store.get_entities(pid, "files.json"):
            if not isinstance(entry, dict):
                continue
            try:
                path, meta = store.get_project_file(pid, str(entry.get("id") or ""))
            except Exception:
                warnings.append(f"Uploaded file missing: {entry.get('name') or entry.get('id')}")
                continue
            arc = f"files/{safe_filename(meta.get('name') or path.name, 'file')}"
            counter = 2
            base_arc = arc
            while arc in manifest_files:
                stem, suffix = os.path.splitext(base_arc)
                arc = f"{stem} ({counter}){suffix}"
                counter += 1
            archive.write(path, arc)
            manifest_files.append(arc)

        # Referenced CAD models and every available revision file.
        models_dir = getattr(cad_service, "models_dir", None) if cad_service else None
        revisions_dir = getattr(cad_service, "revisions_dir", None) if cad_service else None
        referenced: dict[str, set[int]] = {}
        for ref in snapshot.get("cad_refs") or []:
            if not isinstance(ref, dict) or not ref.get("cad_id"):
                continue
            cad_id = str(ref["cad_id"])
            revs = referenced.setdefault(cad_id, set())
            try:
                revs.add(int(ref.get("revision", 1) or 1))
            except (TypeError, ValueError):
                pass
        for obj in (snapshot.get("workspace") or {}).get("objects") or []:
            if isinstance(obj, dict) and obj.get("kind") == "cad_model" and obj.get("cad_id"):
                cad_id = str(obj["cad_id"])
                revs = referenced.setdefault(cad_id, set())
                try:
                    revs.add(int(obj.get("revision", 1) or 1))
                except (TypeError, ValueError):
                    pass
        for cad_id, pinned in referenced.items():
            arc_model = f"cad/models/{cad_id}.json"
            model_path = Path(models_dir) / f"{cad_id}.json" if models_dir else None
            if model_path and model_path.is_file():
                archive.write(model_path, arc_model)
                manifest_files.append(arc_model)
            else:
                warnings.append(f"CAD model record missing: {cad_id}")
            rev_dir = Path(revisions_dir) / cad_id if revisions_dir else None
            found: set[int] = set()
            if rev_dir and rev_dir.is_dir():
                for rev_path in sorted(rev_dir.glob("rev_*.json")):
                    try:
                        number = int(rev_path.stem.split("_")[-1])
                    except ValueError:
                        continue
                    arc_rev = f"cad/revisions/{cad_id}/{rev_path.name}"
                    archive.write(rev_path, arc_rev)
                    manifest_files.append(arc_rev)
                    found.add(number)
            for number in sorted(pinned - found):
                if model_path and model_path.is_file():
                    # Current model may be the only copy of its own revision.
                    try:
                        model_data = json.loads(model_path.read_text(encoding="utf-8"))
                    except Exception:
                        model_data = {}
                    if int(model_data.get("revision", -1) or -1) == number:
                        arc_rev = f"cad/revisions/{cad_id}/rev_{number:03d}.json"
                        archive.write(model_path, arc_rev)
                        manifest_files.append(arc_rev)
                        continue
                warnings.append(f"CAD revision missing: {cad_id}@rev {number}")

        manifest = {
            "format": FORMAT_PROJECT,
            "exported_at": _now(),
            "project": {"id": pid, "name": name, "status": snapshot.get("status")},
            "files": manifest_files,
            "warnings": warnings,
            "note": "Project archive. Contains no API keys or application secrets.",
        }
        archive.writestr("manifest.json", json.dumps(manifest, indent=2))

    filename = f"{safe_filename(name, 'project')}_project_{_stamp()}.zip"
    result = write_export_file(
        buffer.getvalue(), filename,
        directory=directory, destination=destination, overwrite=overwrite)
    result.update({
        "export_type": "project",
        "format": FORMAT_PROJECT,
        "project_id": pid,
        "project_name": name,
        "warnings": warnings,
    })
    return result


# ---------------------------------------------------------------------------
# Simulation export
# ---------------------------------------------------------------------------

def build_simulation_payload(engine: Any, store: Any = None, target: dict[str, Any] | None = None) -> dict[str, Any]:
    state = engine.public_state() if hasattr(engine, "public_state") else dict(engine or {})
    project_info = None
    try:
        pid = store.active_project_id() if store is not None else None
        if pid:
            snap = store.get_project(pid)
            project_info = {"id": pid, "name": snap.get("name"), "status": snap.get("status")}
    except Exception:
        project_info = None
    payload = {
        "format": FORMAT_SIMULATION,
        "exported_at": _now(),
        "project": project_info,
        "target_object_id": (target or {}).get("object_id"),
        "state": state,
        "notes": (
            "Simulation definition and workspace state in Friday's native JSON format. "
            "This is not a 3D mesh; use CAD export (STL/OBJ) for generated CAD models."
        ),
    }
    return payload


def export_simulation_json(
    engine: Any,
    store: Any = None,
    *,
    target_name: str | None = None,
    destination: str = "desktop",
    directory: Path | str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    state = engine.public_state() if hasattr(engine, "public_state") else {}
    objects = state.get("objects") or []
    target = None
    if target_name:
        target = resolve_scene_object(engine, target_name)
        if target is None:
            names = ", ".join(str(o.get("name") or o.get("object_id")) for o in objects) or "none"
            raise ExportError(f"Scene object '{target_name}' was not found. Scene objects: {names}.")
    else:
        target = resolve_scene_object(engine, None)
    payload = build_simulation_payload(engine, store, target)
    data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    label = safe_filename(
        (target or {}).get("name") or ("workspace_simulation" if not objects else "simulation"),
        "simulation")
    filename = f"{label}_simulation_{_stamp()}.json"
    result = write_export_file(
        data, filename, directory=directory, destination=destination, overwrite=overwrite)
    result.update({
        "export_type": "simulation",
        "format": FORMAT_SIMULATION,
        "object_id": (target or {}).get("object_id"),
        "object_name": (target or {}).get("name"),
        "object_count": len(objects),
    })
    return result


# ---------------------------------------------------------------------------
# CAD mesh export
# ---------------------------------------------------------------------------

def export_cad_mesh(
    cad_service: Any,
    engine: Any,
    *,
    project_id: str | None = None,
    cad_id: str | None = None,
    object_name: str | None = None,
    fmt: str = "stl",
    destination: str = "desktop",
    directory: Path | str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    fmt = str(fmt or "stl").strip().lower().lstrip(".")
    if fmt not in ("stl", "obj"):
        raise ExportError("Only STL and OBJ mesh export are supported.")
    target_obj = None
    wanted_cad = str(cad_id or "").strip()
    if not wanted_cad and object_name:
        target_obj = resolve_scene_object(engine, object_name)
        if target_obj is None:
            raise ExportError(f"Scene object '{object_name}' was not found.")
        if target_obj.get("kind") != "cad_model":
            raise ExportError(
                f"'{target_obj.get('name') or target_obj.get('object_id')}' is a {target_obj.get('kind')} simulation object, "
                "not a generated CAD model. Export it as a simulation, or select a CAD model for STL/OBJ.")
        wanted_cad = str(target_obj.get("cad_id") or "")
    if not wanted_cad:
        state = engine.public_state() if hasattr(engine, "public_state") else {}
        selected = resolve_scene_object(engine, None)
        if selected and selected.get("kind") == "cad_model":
            wanted_cad = str(selected.get("cad_id") or "")
            target_obj = selected
        elif selected:
            raise ExportError(
                f"Selected object '{selected.get('name')}' is not a generated CAD model. "
                "Use simulation export for simulation objects.")
    if not wanted_cad:
        state = engine.public_state() if hasattr(engine, "public_state") else {}
        cad_objects = [o for o in (state.get("objects") or []) if o.get("kind") == "cad_model"]
        if len(cad_objects) == 1:
            target_obj = cad_objects[0]
            wanted_cad = str(target_obj.get("cad_id") or "")
        else:
            raise ExportError("No CAD model is selected. Select a generated CAD model first.")
    data, _mimetype, filename = cad_service.export_model(wanted_cad, fmt, project_id=project_id)
    result = write_export_file(
        data, filename, directory=directory, destination=destination, overwrite=overwrite)
    result.update({
        "export_type": "cad_model",
        "format": fmt,
        "cad_id": wanted_cad,
        "object_id": (target_obj or {}).get("object_id"),
        "object_name": (target_obj or {}).get("name"),
    })
    return result


def describe_export_result(result: dict[str, Any]) -> str:
    kind = result.get("export_type", "file")
    label = {
        "project": "Project archive",
        "simulation": "Simulation export",
        "cad_model": f"CAD {str(result.get('format', 'mesh')).upper()} export",
    }.get(kind, "Export")
    suffix = ""
    if kind == "simulation" and result.get("object_name"):
        suffix = f" for {result['object_name']}"
    elif kind == "cad_model" and result.get("object_name"):
        suffix = f" for {result['object_name']}"
    return (
        f"{label}{suffix} written: {result.get('path')} "
        f"({result.get('size')} bytes)."
    )
