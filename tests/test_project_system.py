"""F.R.I.D.A.Y. Project Workspace — CAD integration, runtime, tools, routes."""

from __future__ import annotations

import asyncio
import copy
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core import project_tools
from core.cad_service import CadError, CadService
from core.project_runtime import ProjectRuntime
from core.project_store import ProjectError, ProjectStore
from core.project_workspace import restore_scene, serialize_scene
from core.workspace import WorkspaceEngine

from tests.test_cad_engine import BOX_PLAN, FakePlanner, TORUS_PLAN


def _run(coro):
    return asyncio.run(coro)


class _BytesProvider:
    provider_id = "fake"
    model = "fake-model"

    def __init__(self, responses):
        self.responses = list(responses)

    def is_configured(self):
        return True

    def create_chat(self, **kwargs):
        return {}

    async def send_message(self, chat, message):
        item = self.responses.pop(0) if self.responses else {"text": "{}"}
        if isinstance(item, Exception):
            raise item
        return SimpleNamespace(text=json.dumps(item) if isinstance(item, dict) else item)


class _Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.cad_root = self.base / "cad"
        self.engine = WorkspaceEngine(brain_provider=lambda: None)
        self.planner = FakePlanner(lambda instruction, previous=None: BOX_PLAN)
        self.cad = CadService(self.engine, planner=self.planner, root_dir=self.cad_root)
        self.engine.set_cad_service(self.cad)
        self.store = ProjectStore(workspace_dir=self.base, cad_root=self.cad_root)
        self.runtime = ProjectRuntime(self.store, self.engine, self.cad)
        project_tools.set_runtime(self.runtime)
        self.addCleanup(project_tools.set_runtime, None)

    def _generate(self, project_id=None, plan=None):
        self.planner.handler = (lambda instruction, previous=None: plan) if plan is not None else (lambda i, p=None: BOX_PLAN)
        result = _run(self.cad.generate("Make a box", project_id=project_id))
        self.assertEqual(result["status"], "SUCCESS", result.get("reply"))
        return result


class CadOwnershipTests(_Base):
    def test_project_model_requires_owning_context_for_every_operation(self):
        pid = self.runtime.create_project("Motor")["id"]
        result = self._generate(pid)
        cad_id, object_id = result["cad_id"], result["object_id"]
        model_path = self.cad._model_path(cad_id)
        self.assertEqual(json.loads(model_path.read_text(encoding="utf-8"))["project_id"], pid)

        # Unscoped and wrong-project access is rejected inside the service.
        self.assertEqual(_run(self.cad.edit(object_id, "make it bigger"))["status"], "ERROR")
        self.assertEqual(self.cad.restore_revision(object_id, 1)["status"], "ERROR")
        self.assertFalse(self.cad.rebuild_object(object_id)["ok"])
        with self.assertRaises(CadError):
            self.cad.export_model(cad_id, "stl")
        with self.assertRaises(CadError):
            self.cad.scene_object(cad_id, 1, None)
        with self.assertRaises(CadError):
            self.cad.scene_object(cad_id, 1, "anotherproject")
        # Correct context works.
        with self.assertRaises(CadError):
            self.cad.export_model(cad_id, "stl", project_id="anotherproject")
        data, _mime, _name = self.cad.export_model(cad_id, "stl", project_id=pid)
        self.assertGreater(len(data), 84)

    def test_legacy_standalone_model_is_standalone_only_and_adoption_is_explicit(self):
        legacy = self._generate(None)
        cad_id, object_id = legacy["cad_id"], legacy["object_id"]
        # Standalone operations work with no context.
        self.assertTrue(self.cad.export_model(cad_id, "stl")[0])
        # A project context cannot silently use a legacy standalone model.
        pid = self.runtime.create_project("New Project")["id"]
        with self.assertRaises(CadError):
            self.cad.export_model(cad_id, "stl", project_id=pid)
        denied = _run(self.cad.edit(object_id, "change it", project_id=pid))
        self.assertEqual(denied["status"], "ERROR")
        # Explicit adoption transfers ownership; model cannot belong to two projects.
        model = self.cad.adopt_model(cad_id, pid)
        self.assertEqual(model["project_id"], pid)
        other = self.runtime.create_project("Other")["id"]
        with self.assertRaises(CadError):
            self.cad.adopt_model(cad_id, other)
        with self.assertRaises(CadError):
            self.cad.export_model(cad_id, "stl")  # no longer standalone
        self.assertTrue(self.cad.export_model(cad_id, "stl", project_id=pid)[0])
        # Idempotent re-adopt by same project.
        self.assertEqual(self.cad.adopt_model(cad_id, pid)["project_id"], pid)

    def test_legacy_embedded_scene_does_not_bypass_ownership(self):
        # A legacy standalone scene embedded a CAD object copy.
        legacy = self._generate(None)
        cad_id, object_id = legacy["cad_id"], legacy["object_id"]
        legacy_scene = serialize_scene(self.engine.public_state())
        pid = self.runtime.create_project("Owner")["id"]
        self.cad.adopt_model(cad_id, pid)
        # Reopening the legacy standalone scene must not reconnect the now
        # project-owned model as editable standalone geometry.
        state, missing = restore_scene(legacy_scene, self.runtime._scene_loader(None))
        self.assertEqual(state["objects"], [])
        self.assertEqual(len(missing), 1)
        self.assertEqual(missing[0]["cad_id"], cad_id)
        # Ordinary simulation objects still restore normally.
        sim_scene = {"objects": [{"object_id": "sim1", "kind": "body", "name": "Cube"}]}
        sim_state, sim_missing = restore_scene(sim_scene, self.runtime._scene_loader(None))
        self.assertEqual(sim_missing, [])
        self.assertEqual(sim_state["objects"][0]["object_id"], "sim1")

    def test_revision_snapshots_rebuild_restore(self):
        pid = self.runtime.create_project("Motor")["id"]
        gen = self._generate(pid)
        cad_id, object_id = gen["cad_id"], gen["object_id"]
        width = next(p for p in gen["model"]["parameters"] if p["name"] == "width")

        plan2 = copy.deepcopy(BOX_PLAN)
        plan2["parameters"][0]["value"] = 35
        self.planner.handler = lambda i, p=None: plan2
        edit = _run(self.cad.edit(object_id, "wider", project_id=pid))
        self.assertEqual(edit["status"], "SUCCESS", edit.get("reply"))
        self.assertEqual(edit["revision"], 2)
        rev1_path = self.cad.revisions_dir / cad_id / "rev_001.json"
        rev2_path = self.cad.revisions_dir / cad_id / "rev_002.json"
        self.assertTrue(rev1_path.is_file() and rev2_path.is_file())
        self.assertNotEqual(rev1_path.read_bytes(), rev2_path.read_bytes())

        # Parameter rebuild without AI creates another snapshot.
        obj = self.engine.get_object(object_id)
        obj["parameters"][0]["value"] = 48
        rebuilt = self.cad.rebuild_object(object_id, project_id=pid)
        self.assertTrue(rebuilt["ok"], rebuilt.get("message"))
        self.assertEqual(rebuilt["object"]["revision"], 3)
        self.assertTrue((self.cad.revisions_dir / cad_id / "rev_003.json").is_file())

        # Restoring an old revision creates a new revision and keeps snapshots.
        restored = self.cad.restore_revision(object_id, 1, project_id=pid)
        self.assertEqual(restored["status"], "SUCCESS", restored.get("reply"))
        self.assertEqual(restored["revision"], 4)
        self.assertTrue((self.cad.revisions_dir / cad_id / "rev_004.json").is_file())
        scene_obj = self.cad.scene_object(cad_id, 1, project_id=pid)
        self.assertEqual(scene_obj["revision"], 1)

    def test_referenced_revision_is_never_pruned(self):
        pid = self.runtime.create_project("Motor")["id"]
        gen = self._generate(pid)
        cad_id, object_id = gen["cad_id"], gen["object_id"]
        # Pin revision 1 in the saved project scene.
        scene = serialize_scene(self.engine.public_state())
        scene["objects"][0]["revision"] = 1
        self.store.set_workspace(pid, scene)

        plan2 = copy.deepcopy(BOX_PLAN)
        plan2["parameters"][0]["value"] = 25
        self.planner.handler = lambda i, p=None: plan2

        with patch("core.cad_service.MAX_REVISIONS", 2):
            for _ in range(2):
                res = _run(self.cad.edit(object_id, "change", project_id=pid))
                self.assertEqual(res["status"], "SUCCESS", res.get("reply"))
            # rev1 is outside the rolling window but still pinned by workspace.
            self.assertTrue((self.cad.revisions_dir / cad_id / "rev_001.json").is_file())

            # Unpin rev1: it can now be pruned once it falls out of the window.
            scene["objects"][0]["revision"] = 2
            self.store.set_workspace(pid, scene)
            res = _run(self.cad.edit(object_id, "change again", project_id=pid))
            self.assertEqual(res["status"], "SUCCESS", res.get("reply"))
            self.assertFalse((self.cad.revisions_dir / cad_id / "rev_001.json").exists())
            self.assertTrue((self.cad.revisions_dir / cad_id / "rev_003.json").is_file())
            self.assertTrue((self.cad.revisions_dir / cad_id / "rev_004.json").is_file())

    def test_missing_or_corrupt_revision_is_reported_not_substituted(self):
        pid = self.runtime.create_project("Motor")["id"]
        gen = self._generate(pid)
        cad_id, object_id = gen["cad_id"], gen["object_id"]
        self.runtime.register_generated_cad(pid, gen)
        # Pin rev1, then create rev2 and corrupt rev1.
        plan2 = copy.deepcopy(BOX_PLAN)
        plan2["parameters"][0]["value"] = 30
        self.planner.handler = lambda i, p=None: plan2
        self.assertEqual(_run(self.cad.edit(object_id, "change", project_id=pid))["status"], "SUCCESS")
        rev1_path = self.cad.revisions_dir / cad_id / "rev_001.json"
        rev1_path.write_text("{corrupt", encoding="utf-8")
        self.runtime.close_project()
        scene = serialize_scene(self.engine.public_state())
        scene = {"objects": [{"kind": "cad_model", "object_id": object_id, "cad_id": cad_id, "revision": 1, "name": "Box"}]}
        self.store.set_workspace(pid, scene)
        self.assertEqual(self.engine.public_state()["objects"], [])
        snap = self.runtime.open_project(pid)
        self.assertTrue(any(m["reason"] for m in snap["missing"]))
        self.assertEqual(self.engine.public_state()["objects"], [])

    def test_failed_project_registration_rolls_back_new_cad_files(self):
        pid = self.runtime.create_project("Motor")["id"]
        gen = self._generate(pid)
        cad_id, object_id = gen["cad_id"], gen["object_id"]
        with patch.object(self.store, "run_transaction", side_effect=ProjectError("disk full")):
            with self.assertRaises(ProjectError):
                self.runtime.register_generated_cad(pid, gen)
        self.assertFalse(self.cad._model_path(cad_id).exists())
        self.assertFalse((self.cad.revisions_dir / cad_id).exists())
        self.assertIsNone(self.engine.get_object(object_id))
        # Project metadata must not reference the failed model.
        self.assertEqual(self.store.get_cad_refs(pid), [])
        self.assertEqual(self.store.get_entities(pid, "parts.json"), [])


class ProjectRuntimeLifecycleTests(_Base):
    def test_standalone_to_project_a_to_b_to_standalone_no_leakage(self):
        # Standalone simulation scene.
        self.engine.adopt_state({"objects": [{"object_id": "sim-standalone", "kind": "body", "name": "Cube", "position": [0, 0, 0]}]})
        self.runtime.autosave()
        self.assertIsNotNone(self.store.read_standalone())

        a = self.runtime.create_project("Project A", starter=True)
        aid = a["id"]
        self.assertEqual(self.runtime.active_project_id(), aid)
        # Project A scene starts empty (contains no standalone object).
        self.assertEqual(self.engine.public_state()["objects"], [])
        gen = self._generate(aid)
        self.runtime.register_generated_cad(aid, gen)
        state_a = self.engine.public_state()
        state_a["objects"].append({"object_id": "sim-a", "kind": "body", "name": "A"})
        self.engine.adopt_state(state_a)
        self.runtime.save_active_workspace()

        b = self.runtime.create_project("Project B", starter=True)
        bid = b["id"]
        self.assertEqual(self.runtime.active_project_id(), bid)
        self.assertEqual(self.engine.public_state()["objects"], [])
        self.engine.adopt_state({"objects": [{"object_id": "sim-b", "kind": "body", "name": "B"}]})
        self.runtime.save_active_workspace()

        # Close returns the original standalone scene.
        closed = self.runtime.close_project()
        self.assertEqual(closed["mode"], "standalone")
        ids = [o["object_id"] for o in self.engine.public_state()["objects"]]
        self.assertEqual(ids, ["sim-standalone"])
        # Reopen A: its CAD model is restored from pinned revision, not B's sim.
        self.runtime.open_project(aid)
        ids = [o.get("object_id") for o in self.engine.public_state()["objects"]]
        self.assertIn(gen["object_id"], ids)
        self.assertNotIn("sim-b", ids)
        # Reopen B independent.
        self.runtime.open_project(bid)
        ids = [o.get("object_id") for o in self.engine.public_state()["objects"]]
        self.assertEqual(ids, ["sim-b"])

    def test_pending_session_transition_recovers_to_target(self):
        a = self.runtime.create_project("A", starter=True)
        aid = a["id"]
        self._generate(aid)
        self.runtime.autosave()
        self.runtime.close_project()
        # Simulate a crash during transition to A.
        self.store.write_session("standalone", None, {
            "from": {"mode": "standalone", "project_id": None},
            "to": {"mode": "project", "project_id": aid},
            "phase": "target_loading",
        })
        fresh_engine = WorkspaceEngine(brain_provider=lambda: None)
        fresh_cad = CadService(fresh_engine, planner=FakePlanner(lambda i, p=None: BOX_PLAN), root_dir=self.cad_root)
        fresh_engine.set_cad_service(fresh_cad)
        fresh_runtime = ProjectRuntime(self.store, fresh_engine, fresh_cad)
        fresh_runtime.startup()
        self.assertEqual(fresh_runtime.active_project_id(), aid)
        session = self.store.read_session()
        self.assertEqual(session["mode"], "project")
        self.assertIsNone(session["pending_transition"])

    def test_pending_transition_with_missing_target_falls_back(self):
        self.store.write_session("standalone", None, {
            "from": {"mode": "standalone", "project_id": None},
            "to": {"mode": "project", "project_id": "ghostproject"},
        })
        self.runtime.startup()
        self.assertEqual(self.store.read_session()["mode"], "standalone")
        self.assertIsNone(self.store.read_session()["pending_transition"])

    def test_startup_with_corrupt_active_project_falls_back_to_standalone(self):
        a = self.runtime.create_project("A")["id"]
        self.runtime.close_project()
        self.store.write_session("project", a, None)
        (self.store.root / a / "project.json").write_text("{broken", encoding="utf-8")
        self.runtime.startup()
        session = self.store.read_session()
        self.assertEqual(session["mode"], "standalone")
        self.assertIsNone(session["active_project_id"])

    def test_adopt_via_runtime_and_orphan_scan(self):
        legacy = self._generate(None)
        aid = self.runtime.create_project("Owner")["id"]
        # While project is active, legacy standalone model is not part of scene.
        self.runtime.close_project()
        self.runtime.open_project(aid)
        ref = self.runtime.adopt_cad_model(aid, legacy["cad_id"])
        self.assertEqual(ref["cad_id"], legacy["cad_id"])
        self.assertEqual(self.store.get_cad_refs(aid)[0]["cad_id"], legacy["cad_id"])
        self.assertEqual(self.runtime.orphan_models(), [])
        # Remove ref manually to simulate orphan.
        self.store.update_cad_refs(aid, [])
        orphans = self.runtime.orphan_models()
        self.assertEqual(orphans[0]["cad_id"], legacy["cad_id"])


class ProjectToolsTests(_Base):
    def test_available_tools_and_declarations_are_in_existing_tool_architecture(self):
        names = set(project_tools.available_tools().keys())
        for expected in ("create_project", "open_project", "update_brief", "save_task", "add_part", "generate_cad", "adopt_cad_model"):
            self.assertIn(expected, names)

        from google.genai import types
        decls = project_tools.tool_declarations(types)
        decl_names = {d.name for d in decls}
        self.assertIn("create_project", decl_names)
        self.assertIn("update_part_inventory", decl_names)

        from core import tools as core_tools
        self.assertIn("get_weather", core_tools.available_tools())
        self.assertIn("create_project", core_tools.available_tools())

    def test_natural_language_project_creation_tool_act_first(self):
        tools = project_tools.available_tools()
        created = tools["create_project"](name="Small Electric Motor", brief="Build a small electric motor", starter=True)
        self.assertEqual(created["status"], "SUCCESS", created)
        snap = self.store.get_project(created["result"]["project"]["id"])
        self.assertIn("provisional", snap["brief_md"].lower())
        self.assertIn("provisional", snap["plan_md"].lower())
        self.assertGreaterEqual(len(snap["tasks"]), 3)
        self.assertGreaterEqual(len(snap["ideas"]), 2)
        context = project_tools.active_project_context()
        self.assertIn("Small Electric Motor", context)
        self.assertIn("provisional", context.lower())

        # Task add/complete through tools.
        task = tools["save_task"](title="Wind prototype")["result"]["task"]
        completed = tools["complete_task"](id=task["id"])["result"]["task"]
        self.assertEqual(completed["status"], "done")
        plan = tools["write_plan"](content="# Plan\n\nUpdated plan.")["result"]
        self.assertIn("Updated plan", plan["content"])

        # Parts and physical inventory rules.
        part = tools["add_part"](name="Housing", role="designed")["result"]["part"]
        self.assertIsNone(part["owned_qty"])
        self.assertEqual(part["owned_status"], "unknown")
        rejected = tools["update_part"](id=part["id"], owned_qty=1)
        self.assertEqual(rejected["status"], "ERROR")
        owned = tools["update_part_inventory"](id=part["id"], owned_qty=2)
        self.assertEqual(owned["status"], "SUCCESS", owned)
        self.assertEqual(owned["result"]["part"]["owned_status"], "available")

    def test_generate_cad_tool_registers_refs_and_designed_part(self):
        pid = self.runtime.create_project("Motor")["id"]
        self.planner.handler = lambda i, p=None: TORUS_PLAN
        result = project_tools.dispatch_action(self.runtime, "generate_cad", {"instruction": "Make a torus"})
        self.assertEqual(result["status"], "SUCCESS", result.get("reply"))
        refs = self.store.get_cad_refs(pid)
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["cad_id"], result["cad_id"])
        part = self.store.get_entities(pid, "parts.json")[0]
        self.assertEqual(part["cad_ref"]["cad_id"], result["cad_id"])
        self.assertEqual(part["role"], "designed")
        self.assertIsNone(part["owned_qty"])
        self.assertEqual(part["owned_status"], "unknown")
        scene = self.store.get_workspace(pid)
        self.assertEqual(scene["objects"][0]["cad_id"], result["cad_id"])

    def test_open_project_tool_uses_explicit_id(self):
        aid = self.runtime.create_project("Alpha", open_project=False)["id"]
        bid = self.runtime.create_project("Beta", open_project=False)["id"]
        self.runtime.open_project(bid)
        opened = project_tools.available_tools()["open_project"](project_id=aid)
        self.assertEqual(opened["status"], "SUCCESS", opened)
        self.assertEqual(self.runtime.active_project_id(), aid)


class ProjectRouteTests(unittest.TestCase):
    def setUp(self):
        import app as app_module
        from app import create_app

        self.app_module = app_module
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.provider = _BytesProvider([])
        self.env = patch.dict(os.environ, {"GEMINI_API_KEY": "test-key" + "a" * 30}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

        def factory(engine):
            planner = self._planner()
            return CadService(engine, planner=planner, root_dir=self.base / "cad")

        self.patcher = patch.object(app_module, "CadService", factory)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.app = create_app(SimpleNamespace())
        self.client = self.app.test_client()
        boot = self.client.get("/api/session/bootstrap").get_json()
        self.secret = boot["client_secret"]
        self.headers = {"X-Friday-Client": self.secret}

    def _planner(self):
        from core.cad_planner import CadPlanner
        return CadPlanner(provider_getter=lambda: self.provider)

    def _queue(self, payload):
        self.provider.responses.append(payload)

    def test_project_routes_lifecycle_and_security(self):
        boot = self.client.get("/api/session/bootstrap").get_json()
        self.assertEqual(boot["status"], "SUCCESS")
        self.assertEqual(boot["mode"], "standalone")
        # Host/origin checks.
        self.assertEqual(self.client.get("/api/session/bootstrap", headers={"Origin": "https://evil.example"}).status_code, 403)

        created = self.client.post("/api/projects", json={"name": "Motor", "starter": True})
        self.assertEqual(created.status_code, 200)
        data = created.get_json()
        pid = data["project"]["id"]
        self.assertIn("state", data)
        listed = self.client.get("/api/projects").get_json()
        self.assertEqual(listed["active_id"], pid)
        self.assertEqual(listed["projects"][0]["name"], "Motor")

        # PATCH rename.
        patched = self.client.patch(f"/api/projects/{pid}", json={"name": "Motor v2"})
        self.assertEqual(patched.status_code, 200)
        self.assertEqual(patched.get_json()["project"]["name"], "Motor v2")

        # Action adds task and persists.
        act = self.client.post(f"/api/projects/{pid}/action", json={"name": "save_task", "arguments": {"title": "Route task"}})
        self.assertEqual(act.status_code, 200)
        self.assertEqual(self.client.get(f"/api/projects/{pid}").get_json()["project"]["tasks"][-1]["title"], "Route task")

        # File upload/download.
        upload = self.client.post(
            f"/api/projects/{pid}/files",
            data={"file": (io.BytesIO(b"notes"), "notes.txt")},
            content_type="multipart/form-data",
        )
        self.assertEqual(upload.status_code, 200, upload.get_json())
        fid = upload.get_json()["file"]["id"]
        got = self.client.get(f"/api/projects/{pid}/files/{fid}")
        self.assertEqual(got.status_code, 200)
        self.assertEqual(got.data, b"notes")

        # Invalid project id.
        self.assertEqual(self.client.get("/api/projects/..%2F..%2Fetc").status_code, 404)
        self.assertEqual(self.client.open(f"/api/projects/{pid}", method="DELETE").status_code, 428)

        # Deletion requires client secret + server-side confirmation token.
        self.assertEqual(self.client.post(f"/api/projects/{pid}/delete/prepare").status_code, 403)
        self.assertEqual(
            self.client.post(f"/api/projects/{pid}/delete/prepare", headers={"X-Friday-Client": "wrong"}).status_code, 403
        )
        prepared = self.client.post(f"/api/projects/{pid}/delete/prepare", headers=self.headers).get_json()
        cid = prepared["confirmation_id"]
        # Client saying confirmed:true is never trusted.
        self.assertEqual(
            self.client.post("/api/projects/confirm-delete", json={"confirmed": True}, headers=self.headers).status_code,
            400,
        )
        # Action mismatch / bad target.
        self.assertEqual(self.client.post("/api/projects/confirm-purge", json={"confirmation_id": cid}).status_code, 403)
        self.assertEqual(
            self.client.post("/api/projects/confirm-purge", json={"confirmation_id": cid}, headers=self.headers).status_code,
            400,
        )
        # Rename between prepare and confirm invalidates the fingerprint.
        self.client.patch(f"/api/projects/{pid}", json={"name": "Changed"})
        stale = self.client.post("/api/projects/confirm-delete", json={"confirmation_id": cid}, headers=self.headers)
        self.assertEqual(stale.status_code, 400)
        # Fresh prepare + confirm works.
        cid2 = self.client.post(f"/api/projects/{pid}/delete/prepare", headers=self.headers).get_json()["confirmation_id"]
        deleted = self.client.post("/api/projects/confirm-delete", json={"confirmation_id": cid2}, headers=self.headers)
        self.assertEqual(deleted.status_code, 200, deleted.get_json())
        # Single use.
        reused = self.client.post("/api/projects/confirm-delete", json={"confirmation_id": cid2}, headers=self.headers)
        self.assertEqual(reused.status_code, 400)
        # Restore from trash.
        trash = self.client.get("/api/projects/trash").get_json()["trash"]
        self.assertEqual(trash[0]["project_id"], pid)
        restored = self.client.post(f"/api/projects/trash/{trash[0]['trash_name']}/restore")
        self.assertEqual(restored.status_code, 200)
        self.assertEqual(restored.get_json()["project"]["id"], pid)

    def test_cad_routes_project_ownership_and_registration(self):
        pid = self.client.post("/api/projects", json={"name": "Motor"}).get_json()["project"]["id"]
        # Queued box plan returns one design per generate/edit.
        self._queue(BOX_PLAN)
        gen = self.client.post("/api/cad/generate", json={"instruction": "Make a box"}).get_json()
        self.assertEqual(gen["status"], "SUCCESS", gen.get("reply"))
        cad_id, oid = gen["cad_id"], gen["object_id"]
        project = self.client.get(f"/api/projects/{pid}").get_json()["project"]
        self.assertEqual(project["cad_refs"][0]["cad_id"], cad_id)
        self.assertEqual(project["parts"][0]["cad_ref"]["cad_id"], cad_id)
        self.assertIsNone(project["parts"][0]["owned_qty"])
        self.assertEqual(project["workspace"]["objects"][0]["cad_id"], cad_id)

        # Export works with active project context.
        exp = self.client.get(f"/api/cad/models/{cad_id}/export.stl")
        self.assertEqual(exp.status_code, 200)
        # Close project -> unscoped export is rejected.
        closed = self.client.post("/api/projects/close")
        self.assertEqual(closed.status_code, 200)
        denied = self.client.get(f"/api/cad/models/{cad_id}/export.stl")
        self.assertIn(denied.status_code, (400, 404))
        self.assertEqual(denied.get_json()["status"], "ERROR")

        # Legacy standalone model then explicit adoption route.
        self._queue(BOX_PLAN)
        legacy = self.client.post("/api/cad/generate", json={"instruction": "Make a box"}).get_json()
        self.assertEqual(legacy["status"], "SUCCESS", legacy.get("reply"))
        adopted = self.client.post(
            f"/api/projects/{pid}/cad/adopt",
            json={"cad_id": legacy["cad_id"], "object_id": legacy["object_id"]},
        )
        self.assertEqual(adopted.status_code, 200, adopted.get_json())
        self.assertEqual(adopted.get_json()["ref"]["cad_id"], legacy["cad_id"])
        # Now the adopted model also cannot be exported unscoped.
        self.assertIn(self.client.get(f"/api/cad/models/{legacy['cad_id']}/export.stl").status_code, (400, 404))
        orphans = self.client.get("/api/projects/cad/orphans").get_json()["orphans"]
        self.assertEqual(orphans, [])

    def test_workspace_page_includes_project_panels(self):
        page = self.client.get("/workspace").get_data(as_text=True)
        self.assertIn("project-panels.js", page)
        self.assertIn("ws-project-select", page)
        self.assertIn("ws-panel-parts", page)
        self.assertIn("cad-renderer.js", page)
        script = self.client.get("/static/js/workspace/project-panels.js")
        self.assertEqual(script.status_code, 200)
        self.assertIn("WSProjects", script.get_data(as_text=True))

    def test_purge_requires_confirmation_and_removes_owned_cad(self):
        pid = self.client.post("/api/projects", json={"name": "Motor"}).get_json()["project"]["id"]
        self._queue(BOX_PLAN)
        gen = self.client.post("/api/cad/generate", json={"instruction": "Make a box"}).get_json()
        self.assertEqual(gen["status"], "SUCCESS", gen.get("reply"))
        cad_id = gen["cad_id"]
        self.client.post("/api/projects/close")
        self.assertEqual(self.client.post(f"/api/projects/{pid}/purge/prepare").status_code, 403)
        prep = self.client.post(f"/api/projects/{pid}/purge/prepare", headers=self.headers).get_json()
        self.assertEqual(prep["status"], "SUCCESS")
        confirm = self.client.post(
            "/api/projects/confirm-purge", json={"confirmation_id": prep["confirmation_id"]}, headers=self.headers
        )
        self.assertEqual(confirm.status_code, 200, confirm.get_json())
        self.assertEqual(confirm.get_json()["removed_cad_ids"], [cad_id])
        self.assertFalse((self.base / "cad" / "models" / f"{cad_id}.json").exists())


if __name__ == "__main__":
    unittest.main()
