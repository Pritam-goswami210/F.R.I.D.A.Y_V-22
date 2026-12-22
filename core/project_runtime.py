"""F.R.I.D.A.Y. PROJECTS - runtime context switching and HTTP routes.

Owns the connection between ProjectStore, WorkspaceEngine and CadService:

- Saves and restores standalone/project scene state on context switches.
- Resolves the effective CAD project context on the server.
- Wraps project file/parts/CAD updates in one transaction.
- Exposes the project HTTP API. Destructive operations require a server
  issued, single use confirmation record plus the local client header.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

from flask import Response, jsonify, request

from core.cad_service import CadError
from core.project_store import ProjectError, ProjectStore, _slug_safe
from core.project_workspace import restore_scene, revision_in_use, serialize_scene


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


class ProjectRuntime:
    def __init__(self, store: ProjectStore, engine: Any, cad_service: Any) -> None:
        self.store = store
        self.engine = engine
        self.cad_service = cad_service
        self.last_missing: list[dict[str, Any]] = []
        self.recovery_issues: list[dict[str, Any]] = []
        try:
            cad_service.set_revision_protector(lambda cad_id, rev: revision_in_use(store, cad_id, rev))
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Context helpers
    # ------------------------------------------------------------------

    def active_project_id(self) -> str | None:
        return self.store.active_project_id()

    def cad_context(self, explicit: Any = None) -> str | None:
        """Resolve the project context used for CAD ownership checks."""
        if explicit is not None and str(explicit) != "":
            value = str(explicit).strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
                raise ProjectError("Invalid project id.")
            return value
        return self.store.active_project_id()

    def _scene_loader(self, project_id: str | None):
        def loader(cad_id: str, revision: int) -> dict[str, Any]:
            return self.cad_service.scene_object(cad_id, revision, project_id)
        return loader

    def _activate_context(self, ctx: dict[str, Any], *, log: bool = True) -> None:
        mode = ctx.get("mode")
        project_id = ctx.get("project_id")
        self.last_missing = []
        if mode == "project":
            if not project_id:
                raise ProjectError("Project context is missing an id.")
            self.store.get_project(str(project_id))  # validate readable and ready
            scene = self.store.get_workspace(str(project_id))
            state, missing = restore_scene(scene, self._scene_loader(str(project_id)))
            self.engine.adopt_state(state)
            self.engine.set_project_id(str(project_id))
            self.last_missing = missing
            if missing and log:
                self.store.activity(
                    str(project_id),
                    "recovery",
                    "Missing CAD revisions: " + ", ".join(f"{m.get('cad_id')}@{m.get('revision')}" for m in missing[:5]),
                )
            return
        # standalone
        snapshot = self.store.read_standalone()
        scene = (snapshot or {}).get("scene") if isinstance(snapshot, dict) else None
        state, missing = restore_scene(scene, self._scene_loader(None))
        self.engine.adopt_state(state)
        self.engine.set_project_id(None)
        self.last_missing = missing

    def save_active_workspace(self) -> None:
        pid = self.store.active_project_id()
        if not pid:
            return
        scene = serialize_scene(self.engine.public_state())
        self.store.set_workspace(pid, scene)

    def save_standalone_snapshot(self, *, force: bool = False) -> None:
        scene = serialize_scene(self.engine.public_state())
        if not force and not scene.get("objects") and not self.store.standalone_path.is_file():
            return
        self.store.write_standalone(scene)

    def autosave(self) -> None:
        """Persist the current scene after a workspace mutation."""
        try:
            if self.store.active_project_id():
                self.save_active_workspace()
            else:
                self.save_standalone_snapshot()
        except Exception:
            pass

    def after_workspace_command(self, result: dict[str, Any]) -> None:
        """Persist the result of a workspace command.

        A CAD generation/edit triggered through the workspace command bar in
        project mode must also register project refs and parts in the same
        transaction boundary.
        """
        pid = self.store.active_project_id()
        if (
            pid
            and isinstance(result, dict)
            and result.get("status") == "SUCCESS"
            and result.get("cad_id")
        ):
            try:
                self.register_generated_cad(pid, result)
                return
            except Exception:
                pass
        self.autosave()

    # ------------------------------------------------------------------
    # Startup recovery
    # ------------------------------------------------------------------

    def startup(self) -> list[dict[str, Any]]:
        issues = self.store.recover_all()
        self.recovery_issues = issues
        session = self.store.read_session()
        pending = session.get("pending_transition")
        target_mode = session.get("mode", "standalone")
        target_id = session.get("active_project_id")
        if isinstance(pending, dict):
            to_ctx = pending.get("to") if isinstance(pending.get("to"), dict) else {"mode": "standalone", "project_id": None}
            from_ctx = pending.get("from") if isinstance(pending.get("from"), dict) else {"mode": "standalone", "project_id": None}
            try:
                self._activate_context(to_ctx)
                mode, pid = to_ctx.get("mode", "standalone"), to_ctx.get("project_id")
            except Exception:
                try:
                    self._activate_context(from_ctx)
                    mode, pid = from_ctx.get("mode", "standalone"), from_ctx.get("project_id")
                except Exception:
                    self._activate_context({"mode": "standalone", "project_id": None}, log=False)
                    mode, pid = "standalone", None
            self.store.write_session(mode, pid, None)
            return issues
        try:
            self._activate_context({"mode": target_mode, "project_id": target_id}, log=False)
        except Exception:
            try:
                self._activate_context({"mode": "standalone", "project_id": None}, log=False)
            except Exception:
                self.engine.adopt_state({"objects": []})
                self.engine.set_project_id(None)
            self.store.write_session("standalone", None, None)
        return issues

    # ------------------------------------------------------------------
    # Context transitions
    # ------------------------------------------------------------------

    def open_project(self, project_id: str) -> dict[str, Any]:
        pid = self.store._validate_id(project_id)
        self.store.get_project(pid)
        current = self.store.active_project_id()
        if current == pid:
            return self.store.get_project(pid)
        if current:
            self.save_active_workspace()
            from_ctx = {"mode": "project", "project_id": current}
        else:
            self.save_standalone_snapshot()
            from_ctx = {"mode": "standalone", "project_id": None}
        to_ctx = {"mode": "project", "project_id": pid}
        self.store.write_session(from_ctx["mode"], from_ctx["project_id"], {
            "from": from_ctx, "to": to_ctx, "phase": "target_loading", "started_at": _now(),
        })
        try:
            self._activate_context(to_ctx)
            self.store.write_session("project", pid, None)
        except Exception:
            try:
                self._activate_context(from_ctx)
                self.store.write_session(from_ctx["mode"], from_ctx["project_id"], None)
            except Exception:
                pass
            raise
        self.store.activity(pid, "opened", "Project opened")
        snapshot = self.store.get_project(pid)
        snapshot["missing"] = list(self.last_missing)
        return snapshot

    def close_project(self) -> dict[str, Any]:
        current = self.store.active_project_id()
        if not current:
            return {"mode": "standalone", "state": self.engine.public_state()}
        self.save_active_workspace()
        from_ctx = {"mode": "project", "project_id": current}
        to_ctx = {"mode": "standalone", "project_id": None}
        self.store.write_session("project", current, {
            "from": from_ctx, "to": to_ctx, "phase": "target_loading", "started_at": _now(),
        })
        try:
            self._activate_context(to_ctx)
        except Exception:
            try:
                self._activate_context(from_ctx)
                self.store.write_session("project", current, None)
            except Exception:
                pass
            raise
        self.store.write_session("standalone", None, None)
        self.store.activity(current, "closed", "Project closed")
        return {"mode": "standalone", "state": self.engine.public_state(), "missing": list(self.last_missing)}

    def create_project(self, name: str | None = None, brief: str = "", *, open_project: bool = True, starter: bool = False) -> dict[str, Any]:
        snapshot = self.store.create_project(name, brief)
        pid = snapshot["id"]
        if starter:
            self.populate_starter(pid, snapshot["name"], brief)
        if open_project:
            snapshot = self.open_project(pid)
        return snapshot

    def delete_project(self, project_id: str) -> dict[str, Any]:
        pid = self.store._validate_id(project_id)
        if self.store.active_project_id() == pid:
            self.close_project()
        result = self.store.delete_project(pid)
        self.store.invalidate_confirmations(pid)
        return result

    def purge_project(self, project_id: str) -> list[str]:
        pid = self.store._validate_id(project_id)
        if self.store.active_project_id() == pid:
            self.close_project()
        removed = self.store.purge_project(pid)
        self.store.invalidate_confirmations(pid)
        return removed

    # ------------------------------------------------------------------
    # Starter drafting (act first, clearly provisional)
    # ------------------------------------------------------------------

    def populate_starter(self, project_id: str, name: str, brief: str = "") -> None:
        topic = (brief or name or "this project").strip()
        brief_md = (
            f"# {name}\n\n"
            f"## Objective\nDraft a working starting point for: {topic}\n\n"
            "## Requirements (provisional — please confirm or edit)\n"
            "- Define the main function and success criteria.\n"
            "- Identify key constraints (size, power, materials, budget).\n"
            "- Decide the first deliverable.\n\n"
            "## Assumptions (provisional)\n"
            "- The scope above is a reasonable first interpretation of the request.\n"
            "- Details not stated by the user are assumptions until confirmed.\n\n"
            "## Open questions\n"
            "- What is the most important outcome for the first version?\n"
        )
        plan_md = (
            f"# {name} — Plan\n\n"
            "## Strategy\nStart with a small, testable first version, then refine based on results.\n\n"
            "## Phases\n"
            "1. Define requirements and constraints.\n"
            "2. Design the first version.\n"
            "3. Build and test a prototype.\n"
            "4. Review and iterate.\n\n"
            "## Notes\nThis plan is a provisional draft generated when the project was created.\n"
        )
        tasks = [
            {"title": "Confirm project requirements", "detail": "Review the provisional brief and confirm key constraints.", "status": "todo", "priority": "high", "phase": "Planning", "depends_on": []},
            {"title": "Sketch the initial design", "detail": "Outline the first practical design direction.", "status": "todo", "priority": "medium", "phase": "Design", "depends_on": []},
            {"title": "Build a small prototype", "detail": "Build the smallest useful version to test the main idea.", "status": "todo", "priority": "medium", "phase": "Build", "depends_on": []},
        ]
        ideas = [
            {"title": "Baseline approach", "body": "The simplest direct design that meets the stated goal.", "kind": "idea", "advantages": "Simple, fast to test.", "disadvantages": "May need refinement later.", "status": "open"},
            {"title": "Alternative approach", "body": "A more flexible design with room to extend.", "kind": "idea", "advantages": "Extensible.", "disadvantages": "More work to build.", "status": "open"},
        ]
        for task in tasks:
            self.store.add_entity(project_id, "tasks.json", task)
        for idea in ideas:
            self.store.add_entity(project_id, "ideas.json", idea)
        self.store.write_file(project_id, "brief.md", brief_md)
        self.store.write_file(project_id, "plan.md", plan_md)
        self.store.activity(project_id, "drafted", "Friday drafted a provisional brief, plan, ideas and tasks")

    # ------------------------------------------------------------------
    # CAD project integration
    # ------------------------------------------------------------------

    def _project_meta(self, project_id: str) -> dict[str, Any]:
        meta = self.store._read_project_json(project_id, "project.json", None)
        if not isinstance(meta, dict):
            raise ProjectError("Project was not found.")
        return meta

    def _upsert_ref(self, refs: list[dict[str, Any]], ref: dict[str, Any]) -> list[dict[str, Any]]:
        out = [dict(item) for item in refs if isinstance(item, dict) and item.get("cad_id") != ref.get("cad_id")]
        out.append(ref)
        return out

    def _new_designed_part(self, obj: dict[str, Any]) -> dict[str, Any]:
        dims = (obj.get("geometry") or {}).get("metrics", {}).get("assembly_dimensions_mm")
        return {
            "name": obj.get("name", "3D model"),
            "role": "designed",
            "status": "draft",
            "needed_qty": 1,
            "owned_qty": None,
            "owned_status": "unknown",
            "spec": "",
            "notes": "Designed component from CAD. Physical ownership is unknown.",
            "dimensions_mm": dims if isinstance(dims, list) else None,
            "cad_ref": {"cad_id": obj.get("cad_id"), "object_id": obj.get("object_id"), "part_id": None},
        }

    def register_generated_cad(self, project_id: str, result: dict[str, Any]) -> None:
        """Persist project refs/parts/workspace for a generated model in one txn."""
        if not project_id or result.get("status") != "SUCCESS":
            return
        cad_id = result.get("cad_id")
        object_id = result.get("object_id")
        revision = int(result.get("revision", 1) or 1)
        if not cad_id:
            return
        meta = self._project_meta(project_id)
        refs = self._upsert_ref(meta.get("cad_refs") or [], {
            "cad_id": cad_id,
            "object_id": object_id,
            "name": (result.get("model") or {}).get("name", "3D model"),
            "revision": revision,
            "added_at": _now(),
        })
        parts_payload = self.store._read_project_json(project_id, "parts.json", {"parts": []})
        parts = list(parts_payload.get("parts") or [])
        existing_cad = next((p for p in parts if isinstance(p, dict) and (p.get("cad_ref") or {}).get("cad_id") == cad_id), None)
        obj = self.engine.get_object(object_id) if object_id else None
        if existing_cad is None and obj is not None:
            part = self._new_designed_part(obj)
            part["id"] = uuid.uuid4().hex[:12]
            part["created_at"] = _now()
            part["updated_at"] = _now()
            parts.append(part)
        elif existing_cad is not None and obj is not None:
            existing_cad["cad_ref"] = {"cad_id": cad_id, "object_id": object_id, "part_id": None}
            existing_cad["updated_at"] = _now()
        meta["cad_refs"] = refs
        meta["updated_at"] = _now()
        meta["revision"] = int(meta.get("revision", 1)) + 1
        scene = serialize_scene(self.engine.public_state())
        writes = {
            "project.json": json.dumps(meta, ensure_ascii=False, indent=2),
            "parts.json": json.dumps({"schema_version": 1, "parts": parts}, ensure_ascii=False, indent=2),
            "workspace.json": json.dumps({**scene, "schema_version": 1, "format": "friday-project-workspace-1"}, ensure_ascii=False, indent=2),
        }
        try:
            self.store.run_transaction(project_id, writes)
        except Exception:
            # Compensate: remove the new CAD model files and roll the engine
            # object back so nothing appears committed.
            try:
                model_path = self.cad_service._model_path(cad_id)
                model_path.unlink(missing_ok=True)
                rev_dir = self.cad_service.revisions_dir / cad_id
                if rev_dir.is_dir():
                    import shutil

                    shutil.rmtree(rev_dir, ignore_errors=True)
            except Exception:
                pass
            try:
                if object_id:
                    self.engine.execute_commands([{"action": "delete_object", "target": object_id}])
            except Exception:
                pass
            raise
        self.store.activity(project_id, "cad", f"Generated CAD model {cad_id} revision {revision}")

    def register_cad_update(self, project_id: str, object_id: str, result: dict[str, Any]) -> None:
        if not project_id or result.get("status") != "SUCCESS":
            return
        existing = self.engine.get_object(object_id)
        if existing is None:
            return
        cad_id = existing.get("cad_id")
        revision = int(existing.get("revision", 1) or 1)
        meta = self._project_meta(project_id)
        refs = self._upsert_ref(meta.get("cad_refs") or [], {
            "cad_id": cad_id,
            "object_id": object_id,
            "name": existing.get("name", "3D model"),
            "revision": revision,
            "added_at": _now(),
        })
        meta["cad_refs"] = refs
        meta["updated_at"] = _now()
        meta["revision"] = int(meta.get("revision", 1)) + 1
        scene = serialize_scene(self.engine.public_state())
        writes = {
            "project.json": json.dumps(meta, ensure_ascii=False, indent=2),
            "workspace.json": json.dumps({**scene, "schema_version": 1, "format": "friday-project-workspace-1"}, ensure_ascii=False, indent=2),
        }
        self.store.run_transaction(project_id, writes)
        self.store.activity(project_id, "cad", f"Updated CAD model {cad_id} revision {revision}")

    def adopt_cad_model(self, project_id: str, cad_id: str, object_id: str | None = None) -> dict[str, Any]:
        model = self.cad_service.adopt_model(cad_id, project_id, object_id=object_id)
        ref = {
            "cad_id": cad_id,
            "object_id": model.get("object_id") or object_id,
            "name": model.get("name", "3D model"),
            "revision": int(model.get("revision", 1) or 1),
            "added_at": _now(),
        }
        meta = self._project_meta(project_id)
        meta["cad_refs"] = self._upsert_ref(meta.get("cad_refs") or [], ref)
        meta["updated_at"] = _now()
        meta["revision"] = int(meta.get("revision", 1)) + 1
        self.store.run_transaction(project_id, {"project.json": json.dumps(meta, ensure_ascii=False, indent=2)})
        # Update a matching in-memory object if present.
        for obj in self.engine.public_state().get("objects") or []:
            if obj.get("cad_id") == cad_id:
                updated = self.engine.get_object(obj.get("object_id"))
                if updated is not None:
                    updated = dict(updated)
                    updated["project_id"] = project_id
                    self.engine.replace_cad_object(updated["object_id"], updated, snapshot=False)
                break
        self.store.activity(project_id, "cad", f"Adopted legacy CAD model {cad_id}")
        return ref

    def orphan_models(self) -> list[dict[str, Any]]:
        """Report CAD models owned by a project but not referenced by it."""
        orphans: list[dict[str, Any]] = []
        models_dir = self.cad_service.models_dir
        if not models_dir.is_dir():
            return orphans
        for path in sorted(models_dir.glob("*.json")):
            model = self.store._read_json(path) if hasattr(self.store, "_read_json") else None
            if not isinstance(model, dict):
                try:
                    model = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    continue
            owner = model.get("project_id")
            if not owner:
                continue
            try:
                refs = self.store.get_cad_refs(str(owner))
            except Exception:
                refs = []
            cad_id = model.get("cad_id") or path.stem
            if not any((ref or {}).get("cad_id") == cad_id for ref in refs):
                orphans.append({"cad_id": cad_id, "project_id": owner, "name": model.get("name", "")})
        return orphans


# ----------------------------------------------------------------------
# HTTP routes
# ----------------------------------------------------------------------

_PUBLIC_ACTIONS = {"create_project", "list_projects", "get_project", "open_project", "close_project"}


def register_project_routes(app, runtime: ProjectRuntime, *, get_brain=None) -> None:
    store = runtime.store

    def _host_ok() -> bool:
        host = (request.host or "").split(":")[0].strip("[]").lower()
        return host in ("127.0.0.1", "localhost", "::1", "testserver")

    def _origin_ok() -> bool:
        origin = request.headers.get("Origin") or request.headers.get("Referer") or ""
        if not origin:
            return True
        return bool(re.match(r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?(/|$)", origin, re.I))

    def _client_ok() -> bool:
        if not _host_ok():
            return False
        if not _origin_ok():
            return False
        supplied = request.headers.get("X-Friday-Client", "")
        import hmac

        return bool(supplied) and hmac.compare_digest(supplied, store.client_secret())

    def _error(error: Exception, status: int = 400):
        return jsonify({"status": "ERROR", "message": str(error)}), status

    @app.get("/api/session/bootstrap")
    def project_session_bootstrap():
        if not _host_ok() or not _origin_ok():
            return jsonify({"status": "ERROR", "message": "Forbidden."}), 403
        return jsonify({
            "status": "SUCCESS",
            "client_secret": store.client_secret(),
            "mode": store.read_session().get("mode", "standalone"),
            "active_project_id": store.active_project_id(),
        })

    @app.get("/api/projects")
    def projects_list():
        try:
            session = store.read_session()
            return jsonify({
                "status": "SUCCESS",
                "active_id": store.active_project_id(),
                "mode": session.get("mode", "standalone"),
                "projects": store.list_projects(),
                "recovery_issues": store.recovery_issues(),
                "missing": list(runtime.last_missing),
            })
        except Exception as error:
            return _error(error, 500)

    @app.post("/api/projects")
    def projects_create():
        payload = request.get_json(silent=True) or {}
        try:
            name = str(payload.get("name") or "").strip()
            brief = str(payload.get("brief") or "")
            starter = bool(payload.get("starter", False))
            do_open = payload.get("open", True)
            snapshot = runtime.create_project(name, brief, open_project=bool(do_open), starter=starter)
            return jsonify({"status": "SUCCESS", "project": snapshot, "state": runtime.engine.public_state()})
        except ProjectError as error:
            return _error(error, 400)
        except Exception:
            return jsonify({"status": "ERROR", "message": "Could not create project."}), 500

    @app.get("/api/projects/<project_id>")
    def projects_get(project_id: str):
        try:
            return jsonify({"status": "SUCCESS", "project": store.get_project(project_id)})
        except ProjectError as error:
            return _error(error, 404)

    @app.patch("/api/projects/<project_id>")
    def projects_patch(project_id: str):
        payload = request.get_json(silent=True) or {}
        try:
            snapshot = store.update_project(
                project_id,
                name=payload.get("name") if "name" in payload else None,
                status=payload.get("status") if "status" in payload else None,
                brief=payload.get("brief") if "brief" in payload else None,
            )
            store.invalidate_confirmations(project_id)
            return jsonify({"status": "SUCCESS", "project": snapshot})
        except ProjectError as error:
            return _error(error, 404 if "not found" in str(error).lower() else 400)

    @app.delete("/api/projects/<project_id>")
    def projects_delete_direct(project_id: str):
        return jsonify({
            "status": "ERROR",
            "message": "Deletion requires the confirmation flow (delete/prepare then confirm-delete).",
        }), 428

    @app.post("/api/projects/<project_id>/open")
    def projects_open(project_id: str):
        try:
            snapshot = runtime.open_project(project_id)
            return jsonify({"status": "SUCCESS", "project": snapshot, "state": runtime.engine.public_state()})
        except ProjectError as error:
            return _error(error, 404 if "not found" in str(error).lower() else 400)

    @app.post("/api/projects/close")
    def projects_close():
        try:
            result = runtime.close_project()
            return jsonify({"status": "SUCCESS", **result})
        except ProjectError as error:
            return _error(error, 400)

    @app.get("/api/projects/trash")
    def projects_trash_list():
        return jsonify({"status": "SUCCESS", "trash": store.list_trash()})

    @app.post("/api/projects/trash/<trash_name>/restore")
    def projects_trash_restore(trash_name: str):
        try:
            snapshot = store.restore_project(trash_name)
            return jsonify({"status": "SUCCESS", "project": snapshot})
        except ProjectError as error:
            return _error(error, 400)

    @app.post("/api/projects/<project_id>/delete/prepare")
    def projects_delete_prepare(project_id: str):
        if not _client_ok():
            return jsonify({"status": "ERROR", "message": "Forbidden."}), 403
        try:
            snapshot = store.get_project(project_id)
            fingerprint = store.project_fingerprint(project_id)
            record = store.prepare_confirmation("delete_project", project_id, snapshot["name"], fingerprint)
            return jsonify({
                "status": "SUCCESS",
                "confirmation_id": record["confirmation_id"],
                "question": f"Delete project '{snapshot['name']}'? It will move to trash and can be restored.",
                "expires_at": record["expires_at"],
            })
        except ProjectError as error:
            return _error(error, 404)

    @app.post("/api/projects/confirm-delete")
    def projects_confirm_delete():
        if not _client_ok():
            return jsonify({"status": "ERROR", "message": "Forbidden."}), 403
        payload = request.get_json(silent=True) or {}
        cid = str(payload.get("confirmation_id") or "")
        try:
            record = store.peek_confirmation(cid, "delete_project")
            expected = store.project_fingerprint(record["target_id"])
            if expected != record["fingerprint"]:
                store.invalidate_confirmations(record["target_id"])
                raise ProjectError("The project changed after confirmation was requested. Ask again.")
            store.consume_confirmation(cid, action="delete_project", target_id=record["target_id"], fingerprint=expected)
            result = runtime.delete_project(record["target_id"])
            return jsonify({"status": "SUCCESS", "deleted": result, "active_id": store.active_project_id()})
        except ProjectError as error:
            return _error(error, 400)

    @app.post("/api/projects/<project_id>/purge/prepare")
    def projects_purge_prepare(project_id: str):
        if not _client_ok():
            return jsonify({"status": "ERROR", "message": "Forbidden."}), 403
        try:
            snapshot = store.get_project(project_id)
            fingerprint = store.project_fingerprint(project_id)
            record = store.prepare_confirmation("purge_project", project_id, snapshot["name"], fingerprint)
            return jsonify({
                "status": "SUCCESS",
                "confirmation_id": record["confirmation_id"],
                "question": f"Permanently delete project '{snapshot['name']}' and its project-owned CAD files? This cannot be undone.",
                "expires_at": record["expires_at"],
            })
        except ProjectError as error:
            return _error(error, 404)

    @app.post("/api/projects/confirm-purge")
    def projects_confirm_purge():
        if not _client_ok():
            return jsonify({"status": "ERROR", "message": "Forbidden."}), 403
        payload = request.get_json(silent=True) or {}
        cid = str(payload.get("confirmation_id") or "")
        try:
            record = store.peek_confirmation(cid, "purge_project")
            expected = store.project_fingerprint(record["target_id"])
            if expected != record["fingerprint"]:
                store.invalidate_confirmations(record["target_id"])
                raise ProjectError("The project changed after confirmation was requested. Ask again.")
            store.consume_confirmation(cid, action="purge_project", target_id=record["target_id"], fingerprint=expected)
            removed = runtime.purge_project(record["target_id"])
            return jsonify({"status": "SUCCESS", "removed_cad_ids": removed, "active_id": store.active_project_id()})
        except ProjectError as error:
            return _error(error, 400)

    @app.post("/api/projects/<project_id>/action")
    def projects_action(project_id: str):
        from core.project_tools import dispatch_action

        payload = request.get_json(silent=True) or {}
        name = str(payload.get("name") or "").strip()
        arguments = payload.get("arguments")
        if not isinstance(arguments, dict):
            arguments = {}
        try:
            result = dispatch_action(runtime, name, arguments, project_id=project_id)
            return jsonify({"status": "SUCCESS", "result": result})
        except ProjectError as error:
            return _error(error, 400)
        except Exception:
            return jsonify({"status": "ERROR", "message": "Action failed."}), 500

    @app.post("/api/projects/<project_id>/files")
    def projects_file_upload(project_id: str):
        if "file" in request.files:
            upload = request.files["file"]
            data = upload.read(20 * 1024 * 1024 + 1)
            filename = upload.filename or "file"
            content_type = upload.mimetype or ""
        else:
            data = request.get_data() or b""
            filename = request.args.get("name") or "file"
            content_type = request.content_type or ""
        try:
            if len(data) > 20 * 1024 * 1024:
                raise ProjectError("File is too large (20 MB limit).")
            entry = store.store_project_file(project_id, filename, data, content_type)
            return jsonify({"status": "SUCCESS", "file": entry})
        except ProjectError as error:
            return _error(error, 400)

    @app.get("/api/projects/<project_id>/files/<file_id>")
    def projects_file_get(project_id: str, file_id: str):
        try:
            path, entry = store.get_project_file(project_id, file_id)
            return Response(
                path.read_bytes(),
                mimetype=entry.get("content_type") or "application/octet-stream",
                headers={"Content-Disposition": f'inline; filename="{_slug_safe(entry.get("name", "file"))}"'},
            )
        except ProjectError as error:
            return _error(error, 404)

    @app.post("/api/projects/<project_id>/cad/adopt")
    def projects_cad_adopt(project_id: str):
        payload = request.get_json(silent=True) or {}
        cad_id = str(payload.get("cad_id") or "").strip()
        if not cad_id:
            return jsonify({"status": "ERROR", "message": "cad_id is required."}), 400
        try:
            ref = runtime.adopt_cad_model(project_id, cad_id, object_id=payload.get("object_id"))
            return jsonify({"status": "SUCCESS", "ref": ref})
        except (ProjectError, CadError) as error:
            return _error(error, 400)

    @app.get("/api/projects/cad/orphans")
    def projects_cad_orphans():
        return jsonify({"status": "SUCCESS", "orphans": runtime.orphan_models()})
