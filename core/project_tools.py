"""F.R.I.D.A.Y. PROJECTS - shared validated action registry.

Used by both the HTTP action endpoint and FridayBrain tool calls. Every action
is a plain function taking ``(runtime, project_id, args)``. Ownership,
validation and persistence happen in ProjectRuntime / ProjectStore.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import time
import uuid
from typing import Any

from core.project_store import ProjectError

_runtime: Any = None


def set_runtime(runtime: Any) -> None:
    global _runtime
    _runtime = runtime


def get_runtime() -> Any:
    return _runtime


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _require_text(args: dict[str, Any], key: str, label: str | None = None) -> str:
    value = str(args.get(key) or "").strip()
    if not value:
        raise ProjectError(f"{label or key} is required.")
    return value


def _list(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    raise ProjectError("Expected a list.")


# ----------------------------------------------------------------------
# Action handlers
# ----------------------------------------------------------------------


def _act_create_project(runtime, project_id, args):
    name = str(args.get("name") or "").strip() or "Untitled Project"
    brief = str(args.get("brief") or "")
    starter = bool(args.get("starter", True))
    snapshot = runtime.create_project(name, brief, open_project=True, starter=starter)
    return {"project": snapshot}


def _act_open_project(runtime, project_id, args):
    pid = str(project_id or args.get("project_id") or args.get("id") or "").strip()
    if not pid:
        raise ProjectError("project_id is required.")
    return {"project": runtime.open_project(pid)}


def _act_close_project(runtime, project_id, args):
    return runtime.close_project()


def _act_list_projects(runtime, project_id, args):
    return {"active_id": runtime.active_project_id(), "projects": runtime.store.list_projects()}


def _act_get_project(runtime, project_id, args):
    pid = args.get("project_id") or project_id or runtime.active_project_id()
    if not pid:
        raise ProjectError("No project is active.")
    return {"project": runtime.store.get_project(str(pid))}


def _act_update_project(runtime, project_id, args):
    return {
        "project": runtime.store.update_project(
            project_id,
            name=args.get("name") if "name" in args else None,
            status=args.get("status") if "status" in args else None,
            brief=args.get("brief") if "brief" in args else None,
        )
    }


def _act_update_brief(runtime, project_id, args):
    content = str(args.get("content") or "")
    if not content.strip():
        raise ProjectError("Brief content is required.")
    expected = args.get("expected_revision")
    return runtime.store.write_file(project_id, "brief.md", content, expected_revision=int(expected) if expected is not None else None)


def _act_write_plan(runtime, project_id, args):
    content = str(args.get("content") or "")
    if not content.strip():
        raise ProjectError("Plan content is required.")
    expected = args.get("expected_revision")
    return runtime.store.write_file(project_id, "plan.md", content, expected_revision=int(expected) if expected is not None else None)


def _act_save_task(runtime, project_id, args):
    title = _require_text(args, "title", "Task title")
    pool = runtime.store.get_entities(project_id, "tasks.json")
    task_id = str(args.get("id") or "").strip()
    patch = {
        "title": title,
        "detail": str(args.get("detail") or ""),
        "status": args.get("status") if args.get("status") in ("todo", "in_progress", "done", "blocked") else "todo",
        "priority": args.get("priority") if args.get("priority") in ("high", "medium", "low") else "medium",
        "phase": str(args.get("phase") or "General"),
        "depends_on": _list(args.get("depends_on")),
    }
    if task_id and any(t.get("id") == task_id for t in pool):
        return {"task": runtime.store.update_entity(project_id, "tasks.json", task_id, patch)}
    patch["id"] = task_id or uuid.uuid4().hex[:12]
    patch["created_at"] = _now()
    task = runtime.store.add_entity(project_id, "tasks.json", patch)
    runtime.store.activity(project_id, "task", f"Added task: {title}")
    return {"task": task}


def _act_update_task(runtime, project_id, args):
    task_id = _require_text(args, "id", "Task id")
    allowed = ("title", "detail", "status", "priority", "phase", "depends_on", "blocker_note")
    if "status" in args and args["status"] not in ("todo", "in_progress", "done", "blocked"):
        raise ProjectError("Invalid task status.")
    if "priority" in args and args["priority"] not in ("high", "medium", "low"):
        raise ProjectError("Invalid task priority.")
    patch = {k: args[k] for k in allowed if k in args}
    if "depends_on" in patch:
        patch["depends_on"] = _list(patch["depends_on"])
    task = runtime.store.update_entity(project_id, "tasks.json", task_id, patch)
    if patch.get("status") == "done":
        runtime.store.activity(project_id, "task", f"Completed task: {task.get('title', task_id)}")
    return {"task": task}


def _act_delete_task(runtime, project_id, args):
    task_id = _require_text(args, "id", "Task id")
    runtime.store.delete_entity(project_id, "tasks.json", task_id)
    runtime.store.activity(project_id, "task", f"Deleted task {task_id}")
    return {"deleted": task_id}


def _act_complete_task(runtime, project_id, args):
    return _act_update_task(runtime, project_id, {"id": args.get("id"), "status": "done"})


def _act_save_idea(runtime, project_id, args):
    title = _require_text(args, "title", "Idea title")
    idea = {
        "title": title,
        "body": str(args.get("body") or ""),
        "kind": args.get("kind") if args.get("kind") in ("idea", "decision", "note") else "idea",
        "advantages": str(args.get("advantages") or ""),
        "disadvantages": str(args.get("disadvantages") or ""),
        "status": args.get("status") if args.get("status") in ("open", "adopted", "rejected") else "open",
    }
    saved = runtime.store.add_entity(project_id, "ideas.json", idea)
    runtime.store.activity(project_id, "idea", f"Saved idea: {title}")
    return {"idea": saved}


def _act_delete_idea(runtime, project_id, args):
    idea_id = _require_text(args, "id", "Idea id")
    runtime.store.delete_entity(project_id, "ideas.json", idea_id)
    return {"deleted": idea_id}


def _act_promote_idea(runtime, project_id, args):
    idea_id = _require_text(args, "id", "Idea id")
    ideas = runtime.store.get_entities(project_id, "ideas.json")
    idea = next((item for item in ideas if item.get("id") == idea_id), None)
    if not idea:
        raise ProjectError("Idea was not found.")
    task = runtime.store.add_entity(project_id, "tasks.json", {
        "title": str(idea.get("title") or "Task from idea"),
        "detail": str(idea.get("body") or ""),
        "status": "todo",
        "priority": "medium",
        "phase": "General",
        "depends_on": [],
        "from_idea_id": idea_id,
    })
    runtime.store.update_entity(project_id, "ideas.json", idea_id, {"status": "adopted"})
    runtime.store.activity(project_id, "idea", f"Promoted idea to task: {task.get('title')}")
    return {"task": task}


def _act_add_part(runtime, project_id, args):
    name = _require_text(args, "name", "Part name")
    role = args.get("role") if args.get("role") in ("designed", "purchased", "material") else "designed"
    part = {
        "name": name,
        "role": role,
        "spec": str(args.get("spec") or ""),
        "notes": str(args.get("notes") or ""),
        "needed_qty": args.get("needed_qty", 1),
        "owned_qty": None,
        "owned_status": "unknown",
        "status": "draft",
        "cad_ref": args.get("cad_ref") if isinstance(args.get("cad_ref"), dict) else None,
    }
    saved = runtime.store.add_entity(project_id, "parts.json", part)
    runtime.store.activity(project_id, "part", f"Added part: {name}")
    return {"part": saved}


def _act_update_part(runtime, project_id, args):
    part_id = _require_text(args, "id", "Part id")
    allowed = ("name", "spec", "notes", "needed_qty", "cad_ref")
    # Physical inventory fields are handled only by update_part_inventory, which
    # is behind the approval gate for AI use.
    if "owned_qty" in args or "owned_status" in args:
        raise ProjectError("Use update_part_inventory to change physical inventory.")
    patch = {k: args[k] for k in allowed if k in args}
    part = runtime.store.update_entity(project_id, "parts.json", part_id, patch)
    runtime.store.activity(project_id, "part", f"Updated part: {part.get('name', part_id)}")
    return {"part": part}


def _act_update_part_inventory(runtime, project_id, args):
    part_id = _require_text(args, "id", "Part id")
    patch: dict[str, Any] = {}
    if "owned_qty" in args:
        if args["owned_qty"] is None:
            patch["owned_qty"] = None
        else:
            try:
                patch["owned_qty"] = int(args["owned_qty"])
            except (TypeError, ValueError):
                raise ProjectError("Owned quantity must be a number or null.")
    if "owned_status" in args:
        if args["owned_status"] not in ("unknown", "available", "not_available", "ordered"):
            raise ProjectError("Invalid inventory status.")
        patch["owned_status"] = args["owned_status"]
    if not patch:
        raise ProjectError("No inventory change requested.")
    if "owned_qty" in patch and patch["owned_qty"] is not None and "owned_status" not in patch:
        patch["owned_status"] = "available" if patch["owned_qty"] > 0 else "not_available"
    part = runtime.store.update_entity(project_id, "parts.json", part_id, patch)
    runtime.store.activity(project_id, "part", f"Updated physical inventory for: {part.get('name', part_id)}")
    return {"part": part}


def _act_delete_part(runtime, project_id, args):
    part_id = _require_text(args, "id", "Part id")
    runtime.store.delete_entity(project_id, "parts.json", part_id)
    return {"deleted": part_id}


def _act_list_files(runtime, project_id, args):
    return {"files": runtime.store.get_entities(project_id, "files.json")}


def _act_delete_file(runtime, project_id, args):
    file_id = _require_text(args, "id", "File id")
    runtime.store.delete_entity(project_id, "files.json", file_id)
    runtime.store.activity(project_id, "file", f"Removed file record {file_id}")
    return {"deleted": file_id}


def _act_show_view(runtime, project_id, args):
    view = str(args.get("view") or "").strip()
    allowed = ("overview", "brief", "plan", "parts", "files", "ideas", "tasks", "activity", "cad")
    if view not in allowed:
        raise ProjectError("Unknown view.")
    layout = runtime.store.get_layout(project_id)
    layout["active_tab"] = view
    runtime.store.set_layout(project_id, layout)
    return {"active_tab": view}


def _act_update_layout(runtime, project_id, args):
    layout = args.get("layout")
    if not isinstance(layout, dict):
        raise ProjectError("layout object is required.")
    return {"layout": runtime.store.set_layout(project_id, layout)}


def _act_update_visualizer(runtime, project_id, args):
    visualizer = args.get("visualizer")
    if not isinstance(visualizer, dict):
        raise ProjectError("visualizer object is required.")
    return {"visualizer": runtime.store.set_visualizer(project_id, visualizer)}


def _act_adopt_cad_model(runtime, project_id, args):
    cad_id = _require_text(args, "cad_id", "cad_id")
    ref = runtime.adopt_cad_model(project_id, cad_id, object_id=args.get("object_id"))
    return {"ref": ref}


def _export_destination(args):
    destination = str(args.get("destination") or "desktop").strip().lower()
    if destination in ("", "desktop", "my desktop", "windows desktop"):
        return "desktop"
    raise ProjectError("Unsupported export destination. Use desktop.")


def _act_export_project(runtime, project_id, args):
    from core.exports import ExportError, export_project_archive

    pid = str(args.get("project_id") or project_id or runtime.active_project_id() or "").strip()
    if not pid:
        raise ProjectError("No project is active. Open a project before exporting it.")
    if project_id and str(project_id) != pid:
        raise ProjectError("Action project does not match the request project.")
    try:
        return export_project_archive(
            runtime.store, runtime.cad_service, pid,
            destination=_export_destination(args),
            overwrite=bool(args.get("overwrite", False)),
        )
    except ExportError as error:
        raise ProjectError(str(error)) from error


def _act_export_simulation(runtime, project_id, args):
    from core.exports import ExportError, export_simulation_json

    target = (args.get("object") or args.get("object_name") or args.get("name")
              or args.get("object_id") or "")
    try:
        return export_simulation_json(
            runtime.engine, runtime.store,
            target_name=str(target).strip() or None,
            destination=_export_destination(args),
            overwrite=bool(args.get("overwrite", False)),
        )
    except ExportError as error:
        raise ProjectError(str(error)) from error


def _act_export_cad_model(runtime, project_id, args):
    from core.exports import ExportError, export_cad_mesh

    ctx = project_id or runtime.active_project_id()
    try:
        ctx = runtime.cad_context(ctx)
    except Exception as error:
        raise ProjectError(str(error)) from error
    try:
        return export_cad_mesh(
            runtime.cad_service, runtime.engine,
            project_id=ctx,
            cad_id=args.get("cad_id"),
            object_name=args.get("object_name") or args.get("object") or args.get("object_id"),
            fmt=args.get("format") or args.get("fmt") or "stl",
            destination=_export_destination(args),
            overwrite=bool(args.get("overwrite", False)),
        )
    except ExportError as error:
        raise ProjectError(str(error)) from error


def _act_generate_cad(runtime, project_id, args):
    instruction = _require_text(args, "instruction", "instruction")
    if not project_id:
        raise ProjectError("Open a project before generating CAD.")
    # Run the async CAD pipeline in a worker thread so this sync tool can be
    # called from inside FridayBrain's running event loop.
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(asyncio.run, runtime.cad_service.generate(instruction, project_id=project_id)).result()
    if result.get("status") == "SUCCESS":
        runtime.register_generated_cad(project_id, result)
    return result


ACTIONS = {
    "create_project": _act_create_project,
    "open_project": _act_open_project,
    "close_project": _act_close_project,
    "list_projects": _act_list_projects,
    "get_project": _act_get_project,
    "update_project": _act_update_project,
    "update_brief": _act_update_brief,
    "write_plan": _act_write_plan,
    "save_task": _act_save_task,
    "update_task": _act_update_task,
    "delete_task": _act_delete_task,
    "complete_task": _act_complete_task,
    "save_idea": _act_save_idea,
    "delete_idea": _act_delete_idea,
    "promote_idea": _act_promote_idea,
    "add_part": _act_add_part,
    "update_part": _act_update_part,
    "update_part_inventory": _act_update_part_inventory,
    "delete_part": _act_delete_part,
    "list_files": _act_list_files,
    "delete_file": _act_delete_file,
    "show_view": _act_show_view,
    "update_layout": _act_update_layout,
    "update_visualizer": _act_update_visualizer,
    "adopt_cad_model": _act_adopt_cad_model,
    "generate_cad": _act_generate_cad,
    "export_project": _act_export_project,
    "export_simulation": _act_export_simulation,
    "export_cad_model": _act_export_cad_model,
}

GLOBAL_PROJECT_ACTIONS = {"create_project", "list_projects", "close_project"}
# Exports of the live scene / standalone CAD work without an open project.
STANDALONE_OK_ACTIONS = {"export_simulation", "export_cad_model"}


def dispatch_action(runtime, name: str, arguments: dict[str, Any] | None = None, *, project_id: str | None = None) -> Any:
    if not name or name not in ACTIONS:
        raise ProjectError("Unknown project action.")
    args = dict(arguments or {})
    explicit = args.pop("project_id", None)
    if project_id and explicit and str(project_id) != str(explicit):
        raise ProjectError("Action project does not match the request project.")
    target = str(project_id or explicit or "").strip() or (runtime.active_project_id() if name not in GLOBAL_PROJECT_ACTIONS else None)
    if name in STANDALONE_OK_ACTIONS:
        if target:
            runtime.store.get_project(target)  # validates exists and ready
    elif name not in GLOBAL_PROJECT_ACTIONS and name not in ("create_project", "list_projects"):
        if not target:
            raise ProjectError("No project is active. Open or create a project first.")
        runtime.store.get_project(target)  # validates exists and ready
    return ACTIONS[name](runtime, target, args)


# ----------------------------------------------------------------------
# FridayBrain tool bridge
# ----------------------------------------------------------------------


def _tool(name: str):
    def function(**kwargs):
        runtime = get_runtime()
        if runtime is None:
            return {"status": "ERROR", "error": "Project workspace is not ready."}
        try:
            result = dispatch_action(runtime, name, kwargs)
            return {"status": "SUCCESS", "result": result}
        except ProjectError as error:
            return {"status": "ERROR", "error": str(error)}
        except Exception as error:
            return {"status": "ERROR", "error": f"Project action failed: {type(error).__name__}"}

    function.__name__ = name
    return function


def available_tools() -> dict[str, Any]:
    return {name: _tool(name) for name in ACTIONS}


def tool_declarations(types):
    S = {"type": types.Type.STRING}
    N = {"type": types.Type.NUMBER}
    B = {"type": types.Type.BOOLEAN}
    PID = {"project_id": {**S, "description": "Exact project id. Omit to use the active project."}}

    def decl(name, description, properties=None, required=()):
        return types.FunctionDeclaration(
            name=name,
            description=description,
            parameters=types.Schema(type=types.Type.OBJECT, properties={**PID, **(properties or {})}, required=list(required)),
        )

    return [
        decl("create_project", "Create and open a new project. When the user asks to start or build a project, create it immediately with a sensible working title, a brief, provisional brief/plan files, ideas and starter tasks (starter=true). Label assumptions as provisional.", {"name": S, "brief": S, "starter": B}, ["name"]),
        decl("open_project", "Open an existing project by its exact id (use list_projects to find it).", {}, ["project_id"]),
        decl("close_project", "Return to standalone workspace mode; project data stays saved."),
        decl("list_projects", "List saved projects and the active project id."),
        decl("get_project", "Read the active project: brief, plan, tasks, ideas, parts, files and activity."),
        decl("update_project", "Rename a project, change its status (active/archived/completed) or short brief.", {"name": S, "status": S, "brief": S}),
        decl("update_brief", "Update the project brief document (Markdown).", {"content": S, "expected_revision": N}, ["content"]),
        decl("write_plan", "Update the project plan document (Markdown).", {"content": S, "expected_revision": N}, ["content"]),
        decl("save_task", "Create or update a project task. Unknown fields stay empty.", {"id": S, "title": S, "detail": S, "status": S, "priority": S, "phase": S, "depends_on": {"type": types.Type.ARRAY, "items": types.Schema(type=types.Type.STRING)}}, ["title"]),
        decl("update_task", "Update fields of one task by id (status todo/in_progress/done/blocked).", {"id": S, "title": S, "detail": S, "status": S, "priority": S, "phase": S}, ["id"]),
        decl("delete_task", "Delete one task by id.", {"id": S}, ["id"]),
        decl("complete_task", "Mark one task done by id.", {"id": S}, ["id"]),
        decl("save_idea", "Save an idea, note or decision card with trade-offs.", {"title": S, "body": S, "kind": S, "advantages": S, "disadvantages": S}, ["title"]),
        decl("delete_idea", "Delete one idea by id.", {"id": S}, ["id"]),
        decl("promote_idea", "Turn one idea into a task and mark the idea adopted.", {"id": S}, ["id"]),
        decl("add_part", "Add a component record. CAD parts are designed parts only: owned quantity and inventory stay unknown.", {"name": S, "role": S, "spec": S, "notes": S, "needed_qty": N}, ["name"]),
        decl("update_part", "Update a part description or required quantity. Do not set physical inventory here.", {"id": S, "name": S, "spec": S, "notes": S, "needed_qty": N}, ["id"]),
        decl("update_part_inventory", "Change a part's physical ownership (owned quantity/status). Requires explicit user confirmation; only call when the user states what they physically own or have ordered.", {"id": S, "owned_qty": N, "owned_status": S}, ["id"]),
        decl("delete_part", "Delete one part record by id.", {"id": S}, ["id"]),
        decl("list_files", "List the active project's files."),
        decl("delete_file", "Remove one file record by id.", {"id": S}, ["id"]),
        decl("show_view", "Show one project view: overview, brief, plan, parts, files, ideas, tasks, activity or cad.", {"view": S}, ["view"]),
        decl("generate_cad", "Generate a 3D CAD model inside the active project. Use only when the user asks to build/generate a model or part.", {"instruction": S}, ["instruction"]),
        decl("adopt_cad_model", "Attach a legacy standalone CAD model to the active project by cad_id.", {"cad_id": S, "object_id": S}, ["cad_id"]),
        decl("export_project", "Export the ENTIRE active project as a portable ZIP archive to the Windows Desktop. Use when the user says export the project, export the current work/project, or export everything. Includes project metadata, brief, plan, tasks, ideas, files, uploaded files, workspace state and referenced CAD models/revisions. No secrets.", {"destination": {**S, "description": "Destination; use desktop (default)."}}, []),
        decl("export_simulation", "Export the current simulation/workspace state as native JSON to the Windows Desktop. Use for 'export this simulation' or 'export the Torus' when Torus is a simulation object. This is JSON simulation data, NOT a 3D mesh. For a generated CAD model use export_cad_model. For the whole project use export_project.", {"object": {**S, "description": "Optional scene object name or id; omit for the selected object."}, "destination": {**S, "description": "Destination; use desktop (default)."}}, []),
        decl("export_cad_model", "Export a generated CAD model as a real STL or OBJ mesh file to the Windows Desktop. Use only for kind cad_model objects. Provide cad_id or object_name/object_id; omit to use the selected CAD model. Never describe simulation JSON as a mesh export.", {"cad_id": S, "object_name": S, "object_id": S, "format": {**S, "description": "stl or obj."}, "destination": {**S, "description": "Destination; use desktop (default)."}}, []),
    ]


def _scene_context_lines(runtime) -> list[str]:
    """Grounded scene-object context so names like 'Torus' resolve as objects."""
    try:
        state = runtime.engine.public_state()
    except Exception:
        return []
    objects = state.get("objects") or []
    if not objects:
        return ["\nWORKSPACE SCENE: the 3D scene is empty."]
    rows = []
    for obj in objects[:20]:
        oid = obj.get("object_id")
        selected = " [selected]" if oid == state.get("selected") else ""
        rows.append(f"- {obj.get('name') or 'unnamed'} | kind: {obj.get('kind')} | object_id: {oid}{selected}")
    return [
        "\nWORKSPACE SCENE (current 3D scene objects; these are OBJECTS, not project names):",
        *rows,
        "Identity rules: the active project name is separate from scene object names. "
        "Resolve 'the Torus' / 'this simulation' against WORKSPACE SCENE objects. "
        "If a scene object has kind cad_model, it can export STL/OBJ via export_cad_model; "
        "simulation objects (torus, orbital, pendulum, ...) export as simulation JSON via export_simulation; "
        "'the project' exports via export_project.",
    ]


def active_project_context() -> str:
    runtime = get_runtime()
    if runtime is None:
        return ""
    try:
        pid = runtime.active_project_id()
        if not pid:
            projects = runtime.store.list_projects()[:8]
            names = ", ".join(f"{p['id']}={p['name']}" for p in projects) or "none"
            lines = [
                "\n\nPROJECT WORKSPACE: no project is open (standalone workspace mode). "
                f"Saved projects: {names}. If the user asks to start, build or continue a project, "
                "use create_project or open_project immediately."
            ]
            lines.extend(_scene_context_lines(runtime))
            return "\n".join(lines)
        snap = runtime.store.get_project(pid)
        tasks = snap.get("tasks", [])
        open_tasks = [t for t in tasks if t.get("status") != "done"][:4]
        parts = snap.get("parts", [])
        lines = [
            "\n\nPROJECT WORKSPACE (active project):",
            f"Active project id: {pid} — name: {snap.get('name', '')} — status {snap.get('status', 'active')}",
            "Brief: " + (str(snap.get("brief", ""))[:300] or "(empty)"),
            "Open tasks: " + ("; ".join(str(t.get("title", "")) for t in open_tasks) or "none"),
            f"Parts: {len(parts)} record(s). Files: {len(snap.get('files', []))}.",
            f"CAD refs: {len(snap.get('cad_refs', []))}.",
            "Use the project tools to act. Never invent task completion, project progress or physical ownership.",
            "PROJECT DRAFTING — ACT FIRST, REFINE TOGETHER: when the user describes a project, create it immediately and fill a provisional brief, plan, ideas and tasks. Label assumptions as provisional. Ask only when a missing detail would change safety or an important irreversible decision. Never mark designed CAD parts as physically owned; unknown quantities stay unknown.",
        ]
        lines.extend(_scene_context_lines(runtime))
        return "\n".join(lines)
    except Exception:
        return ""
