"""3D Workspace repair tests: uploads, exports, orbital simulation, context.

Covers the Phase 4 live-debugging fixes:
- project file validation/persistence,
- project archive / simulation / CAD mesh exports (and Desktop resolution),
- simplified Sun-Earth orbital simulation and its JS animation,
- active project + scene object identity context and export tool routing,
- Gemini interpretation error reporting and parameter editor wiring.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core import exports, project_tools
from core.brain import FridayBrain
from core.cad_service import CadService
from core.exports import ExportError
from core.project_runtime import ProjectRuntime
from core.project_store import ProjectError, ProjectStore
from core.simulations import SimulationRegistry, parameters_dict
from core.workspace import WorkspaceEngine

from tests.test_cad_engine import BOX_PLAN, FakePlanner, TORUS_PLAN


def _run(coro):
    return asyncio.run(coro)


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
        self.runtime.startup()
        project_tools.set_runtime(self.runtime)
        self.addCleanup(project_tools.set_runtime, None)
        self.out = self.base / "Desktop"
        self.out.mkdir()

    def _generate(self, project_id=None, plan=None):
        self.planner.handler = (lambda instruction, previous=None: plan) if plan is not None else (lambda i, p=None: BOX_PLAN)
        result = _run(self.cad.generate("Make a box", project_id=project_id))
        self.assertEqual(result["status"], "SUCCESS", result.get("reply"))
        return result

    def _create_torus(self, name="Torus"):
        sim = SimulationRegistry.create("torus", {"object_id": "torus_001"})
        sim["name"] = name
        result = self.engine.execute_commands([{"action": "create_object", "kind": "torus", "params": {}}])
        self.assertEqual(result["status"], "SUCCESS", result)
        return self.engine.public_state()["objects"][-1]


class OrbitalSimulationTests(_Base):
    def test_orbital_kind_registered_with_parameters_and_honest_label(self):
        self.assertIn("orbital", SimulationRegistry.available())
        sim = SimulationRegistry.create("orbital")
        params = parameters_dict(sim)
        for name in ("sun_radius", "earth_radius", "orbit_radius", "orbital_speed"):
            self.assertIn(name, params)
        self.assertTrue(sim["visualization"]["orbit"])
        description = (sim.get("description", "") + " " + " ".join(sim.get("limitations", []))).lower()
        self.assertIn("not", description)
        self.assertIn("n-body", description)

    def test_natural_language_sun_earth_request_builds_orbital_scene(self):
        result = _run(self.engine.handle_async(
            "Create a simulation of two spheres. One will represent the Sun and the other "
            "will represent the Earth. The Earth will revolve continuously around the Sun."))
        self.assertEqual(result["status"], "SUCCESS")
        objects = result["state"]["objects"]
        self.assertEqual(len(objects), 1)
        self.assertEqual(objects[0]["kind"], "orbital")
        self.assertEqual(result["understood"]["source"], "local")

    def test_pendulum_gears_and_projectile_still_map(self):
        for text, kind in (
            ("create a pendulum", "pendulum"),
            ("create a gear assembly", "gear_assembly"),
            ("create a projectile", "projectile"),
        ):
            engine = WorkspaceEngine(brain_provider=lambda: None)
            out = _run(engine.handle_async(text))
            self.assertEqual(out["state"]["objects"][-1]["kind"], kind, text)

    def test_orbital_controls_update_parameters(self):
        self.engine.execute_commands([{"action": "create_object", "kind": "orbital"}])
        obj = self.engine.public_state()["objects"][0]
        oid = obj["object_id"]
        res = self.engine.execute_commands([
            {"action": "modify_object", "target": oid, "parameter": "orbital_speed", "operation": "set", "value": 2.5},
            {"action": "modify_object", "target": oid, "parameter": "orbit_radius", "operation": "set", "value": 6.0},
            {"action": "time", "operation": "pause"},
        ])
        self.assertEqual(res["status"], "SUCCESS")
        state = self.engine.public_state()
        params = parameters_dict(state["objects"][0])
        self.assertAlmostEqual(params["orbital_speed"], 2.5)
        self.assertAlmostEqual(params["orbit_radius"], 6.0)
        self.assertFalse(state["time"]["playing"])
        self.engine.execute_commands([{"action": "time", "operation": "play"},
                                      {"action": "time", "operation": "set_speed", "value": 2.0}])
        state = self.engine.public_state()
        self.assertTrue(state["time"]["playing"])
        self.assertAlmostEqual(state["time"]["speed"], 2.0)

    @unittest.skipUnless(shutil.which("node"), "node is required")
    def test_orbital_js_animation_moves_earth_and_respects_pause_and_speed(self):
        harness = r"""
const vm = require('vm');
const fs = require('fs');
const canvas = { width: 0, height: 0, getContext: () => ({
  fillStyle: '', strokeStyle: '', font: '', textAlign: '', textBaseline: '',
  fillRect() {}, strokeRect() {}, fillText() {}
}) };
class V3 { constructor(x,y,z){this.x=x||0;this.y=y||0;this.z=z||0;} set(x,y,z){this.x=x;this.y=y;this.z=z;return this;} }
class Geo { constructor(){} setFromPoints(p){this.points=p;return this;} setAttribute(){return this;} setIndex(){return this;} computeVertexNormals(){} }
class Obj { constructor(){ this.position = new V3(); this.rotation = new V3(); this.userData = {}; this.children = []; }
  add(c){this.children.push(c);return this;} remove(){} traverse(f){f(this);this.children.forEach(c=>c.traverse&&c.traverse(f));} }
const THREE = {
  Group: Obj, Mesh: class extends Obj { constructor(g,m){super();this.geometry=g;this.material=m;} },
  Line: class extends Obj { constructor(g,m){super();this.geometry=g;this.material=m;} },
  SphereGeometry: Geo, BufferGeometry: Geo, LineBasicMaterial: class { constructor(o){Object.assign(this,o);} },
  MeshBasicMaterial: class { constructor(o){Object.assign(this,o);} },
  CanvasTexture: class {}, SpriteMaterial: class {}, Sprite: class extends Obj { constructor(){ super(); this.scale = { set(){} }; } },
  Vector3: V3, DoubleSide: 2, AdditiveBlending: 2
};
const sandbox = { THREE, Math, Number, String, Array, Object, JSON, Set, Map, console,
  document: { createElement: () => canvas }, window: {} };
sandbox.window = sandbox;
const ctx = vm.createContext(sandbox);
new vm.Script(fs.readFileSync('static/js/workspace/simulation-registry.js', 'utf8'), { filename: 'simulation-registry.js' }).runInContext(ctx);
const def = vm.runInContext('WSSims', ctx).get('orbital');
const obj = { kind: 'orbital', name: 'Sun-Earth Orbit', parameters: [
  {name:'sun_radius', value:1}, {name:'earth_radius', value:0.3},
  {name:'orbit_radius', value:4}, {name:'orbital_speed', value:1}
], visualization: { orbit: true }, animation: { enabled: true, speed: 1 } };
const group = def.build(obj);
const earth = group.children.find(c => c.userData && c.userData.isSelectable && c.material && c.material.color === 0x4aa8ff);
const line = group.children.find(c => c.userData && c.userData.orbit);
const state = (playing, speed) => ({ time: { playing, speed: speed === undefined ? 1 : speed, reversed: false },
  animation: obj.animation, layers: { orbit: true }, visualization: obj.visualization });
group.userData.animate(state(true, 1), 0.1);
const p1 = { x: earth.position.x, z: earth.position.z };
group.userData.animate(state(true, 1), 0.1);
const p2 = { x: earth.position.x, z: earth.position.z };
group.userData.animate(state(false, 1), 0.1);
const p3 = { x: earth.position.x, z: earth.position.z };
group.userData.animate(state(true, 2), 0.1);
const p4 = { x: earth.position.x, z: earth.position.z };
group.userData.animate({ ...state(true, 1), layers: { orbit: false } }, 0.01);
const orbitHidden = line.visible === false;
process.stdout.write(JSON.stringify({ p1, p2, p3, p4, orbitHidden, distance: Math.hypot(p2.x, p2.z) }));
"""
        proc = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=60,
                              cwd=Path(__file__).resolve().parents[1])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertNotAlmostEqual(data["p1"]["x"], data["p2"]["x"], places=4)
        self.assertAlmostEqual(data["p2"]["x"], data["p3"]["x"], places=9)
        self.assertAlmostEqual(data["p2"]["z"], data["p3"]["z"], places=9)
        # Faster speed advances the angle further in the same frame.
        self.assertGreater(abs(data["p4"]["x"] - data["p3"]["x"]), abs(data["p2"]["x"] - data["p1"]["x"]))
        self.assertAlmostEqual(data["distance"], 4.0, places=5)
        self.assertTrue(data["orbitHidden"])


class FileUploadTests(_Base):
    def test_upload_text_image_and_document_are_stored_and_listed(self):
        pid = self.runtime.create_project("Uploader")["id"]
        samples = [
            ("notes.txt", b"hello project", "text/plain"),
            ("diagram.png", b"\x89PNG\r\n\x1a\n" + b"0" * 32, "image/png"),
            ("spec.md", b"# Spec\nbody", "text/markdown"),
        ]
        for name, data, mime in samples:
            entry = self.store.store_project_file(pid, name, data, mime)
            self.assertEqual(entry["name"], name)
            self.assertEqual(entry["size"], len(data))
            path, meta = self.store.get_project_file(pid, entry["id"])
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(meta["name"], name)
        reopened = self.store.get_project(pid)
        self.assertEqual([f["name"] for f in reopened["files"]], ["notes.txt", "diagram.png", "spec.md"])
        # Raw file also on disk in project files/.
        files_dir = self.store._project_dir(pid) / "files"
        self.assertEqual(len(list(files_dir.iterdir())), 3)

    def test_upload_rejects_executable_and_oversized_with_clear_errors(self):
        pid = self.runtime.create_project("Uploader")["id"]
        with self.assertRaises(ProjectError) as ctx:
            self.store.store_project_file(pid, "malware.exe", b"MZ", "application/octet-stream")
        self.assertIn("not supported", str(ctx.exception).lower())
        with self.assertRaises(ProjectError) as ctx:
            self.store.store_project_file(pid, "huge.txt", b"x" * (20 * 1024 * 1024 + 1), "text/plain")
        self.assertIn("too large", str(ctx.exception).lower())
        with self.assertRaises(ProjectError) as ctx:
            self.store.store_project_file(pid, "", b"data", "text/plain")
        self.assertIn("choose a file", str(ctx.exception).lower())


class ExportTests(_Base):
    def test_project_archive_contains_required_data_and_no_secrets(self):
        pid = self.runtime.create_project("TEST PROJECT", starter=True)["id"]
        self.runtime.open_project(pid)
        self.store.store_project_file(pid, "notes.txt", b"project notes", "text/plain")
        result = self._generate(project_id=pid)
        self.runtime.register_generated_cad(pid, result)
        self.store.write_file(pid, "brief.md", "# TEST PROJECT brief")
        out = exports.export_project_archive(
            self.store, self.cad, pid, destination="desktop", directory=self.out)
        self.assertTrue(Path(out["path"]).is_file())
        self.assertGreater(out["size"], 0)
        self.assertEqual(out["filename"][-4:], ".zip")
        with zipfile.ZipFile(out["path"]) as archive:
            names = set(archive.namelist())
            self.assertIn("project.json", names)
            self.assertIn("brief.md", names)
            self.assertIn("plan.md", names)
            self.assertIn("tasks.json", names)
            self.assertIn("ideas.json", names)
            self.assertIn("files.json", names)
            self.assertIn("workspace.json", names)
            self.assertIn("manifest.json", names)
            self.assertTrue(any(n.startswith("files/") and n.endswith("notes.txt") for n in names))
            self.assertIn(f"cad/models/{result['cad_id']}.json", names)
            self.assertTrue(any(f"cad/revisions/{result['cad_id']}/" in n for n in names))
            self.assertNotIn(".env", names)
            self.assertFalse(any(".txn" in n or "session.json" in n for n in names))
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest["format"], exports.FORMAT_PROJECT)
            self.assertEqual(manifest["project"]["name"], "TEST PROJECT")

    def test_simulation_export_is_valid_json_with_parameters(self):
        pid = self.runtime.create_project("TEST PROJECT")["id"]
        self.runtime.open_project(pid)
        torus = self._create_torus("Torus")
        out = exports.export_simulation_json(
            self.engine, self.store, target_name="Torus", destination="desktop", directory=self.out)
        path = Path(out["path"])
        self.assertTrue(path.is_file())
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["format"], exports.FORMAT_SIMULATION)
        self.assertEqual(payload["target_object_id"], torus["object_id"])
        obj = next(o for o in payload["state"]["objects"] if o["object_id"] == torus["object_id"])
        self.assertEqual(obj["kind"], "torus")
        names = {p["name"]: p["value"] for p in obj["parameters"]}
        self.assertAlmostEqual(names["R"], 2.0)
        self.assertNotEqual(payload["project"]["name"], "Torus")

    def test_cad_export_writes_real_stl_and_rejects_simulation_object(self):
        pid = self.runtime.create_project("TEST PROJECT")["id"]
        self.runtime.open_project(pid)
        result = self._generate(project_id=pid)
        self.runtime.register_generated_cad(pid, result)
        out = exports.export_cad_mesh(
            self.cad, self.engine, project_id=pid, object_name=result["model"]["name"],
            fmt="stl", destination="desktop", directory=self.out)
        path = Path(out["path"])
        self.assertTrue(path.is_file())
        self.assertEqual(path.suffix, ".stl")
        self.assertGreater(out["size"], 84)
        self.assertEqual(out["export_type"], "cad_model")
        self._create_torus("Torus")
        with self.assertRaises(ExportError) as ctx:
            exports.export_cad_mesh(
                self.cad, self.engine, project_id=pid, object_name="Torus", fmt="stl",
                destination="desktop", directory=self.out)
        self.assertIn("simulation", str(ctx.exception).lower())

    def test_desktop_resolution_used_and_existing_filename_is_not_overwritten(self):
        with patch.object(exports, "resolve_desktop_dir", return_value=self.out) as resolver:
            first = exports.write_export_file(b"one", "report.txt", destination="desktop")
            second = exports.write_export_file(b"two", "report.txt", destination="desktop")
        self.assertGreaterEqual(resolver.call_count, 2)
        self.assertEqual(Path(first["path"]).read_bytes(), b"one")
        self.assertNotEqual(first["filename"], second["filename"])
        self.assertTrue(second["filename"].startswith("report (2)"))
        self.assertEqual(Path(second["path"]).read_bytes(), b"two")
        self.assertGreater(Path(second["path"]).stat().st_size, 0)

    def test_real_desktop_directory_resolves_to_existing_folder(self):
        desktop = exports.resolve_desktop_dir()
        self.assertTrue(desktop.is_dir(), f"Desktop folder not found: {desktop}")
        self.assertNotIn("<", str(desktop))

    def test_workspace_export_commands_route_to_correct_export_type(self):
        pid = self.runtime.create_project("TEST PROJECT", starter=True)["id"]
        self.runtime.open_project(pid)
        self._create_torus("Torus")
        with patch.object(exports, "resolve_desktop_dir", return_value=self.out):
            torus = _run(self.engine.handle_async("Export the Torus"))
            sim = _run(self.engine.handle_async("Export this simulation to my Desktop"))
            project = _run(self.engine.handle_async("Export the current project to my Desktop"))
            ambiguous = _run(self.engine.handle_async("export this"))
        self.assertEqual(torus["status"], "SUCCESS", torus)
        self.assertEqual(torus["export"]["export_type"], "simulation")
        self.assertEqual(torus["export"]["object_name"], "Torus")
        self.assertEqual(project["export"]["export_type"], "project")
        self.assertTrue(project["export"]["filename"].endswith(".zip"))
        self.assertEqual(sim["export"]["export_type"], "simulation")
        self.assertEqual(ambiguous["status"], "PARTIAL")
        self.assertIn("active project archive", ambiguous["reply"].lower())
        for result in (torus, sim, project):
            self.assertTrue(Path(result["export"]["path"]).is_file())
            self.assertGreater(result["export"]["size"], 0)


class IdentityAndContextTests(_Base):
    def test_active_project_context_and_scene_objects_are_grounded(self):
        pid = self.runtime.create_project("TEST PROJECT", starter=True)["id"]
        self.runtime.open_project(pid)
        torus = self._create_torus("Torus")
        ctx = project_tools.active_project_context()
        self.assertIn("TEST PROJECT", ctx)
        self.assertIn(pid, ctx)
        self.assertIn("Torus", ctx)
        self.assertIn(torus["object_id"], ctx)
        self.assertIn("OBJECTS, not project names", ctx)
        self.assertIn("export_simulation", ctx)

    def test_export_tools_resolve_project_vs_object_names(self):
        pid = self.runtime.create_project("TEST PROJECT")["id"]
        self.runtime.open_project(pid)
        torus = self._create_torus("Torus")
        with patch.object(exports, "resolve_desktop_dir", return_value=self.out):
            sim = project_tools.dispatch_action(self.runtime, "export_simulation", {"object": "Torus"})
            proj = project_tools.dispatch_action(self.runtime, "export_project", {})
        self.assertEqual(sim["export_type"], "simulation")
        self.assertEqual(sim["object_id"], torus["object_id"])
        self.assertEqual(sim["object_name"], "Torus")
        self.assertEqual(proj["export_type"], "project")
        self.assertEqual(proj["project_name"], "TEST PROJECT")
        self.assertTrue(Path(proj["path"]).is_file())

    def test_export_tool_declarations_and_functions_exist(self):
        class Types:
            class Type:
                STRING = "string"
                NUMBER = "number"
                BOOLEAN = "boolean"
                OBJECT = "object"
                ARRAY = "array"
            class Schema:
                def __init__(self, **kwargs):
                    self.__dict__.update(kwargs)
            class FunctionDeclaration:
                def __init__(self, **kwargs):
                    self.__dict__.update(kwargs)

        names = {d.name for d in project_tools.tool_declarations(Types)}
        self.assertTrue({"export_project", "export_simulation", "export_cad_model"} <= names)
        tools = project_tools.available_tools()
        self.assertIn("export_project", tools)
        self.assertIn("export_simulation", tools)

    def test_gemini_error_reports_real_underlying_failure(self):
        class BrokenBrain:
            async def interpret_workspace_command(self, text, summary=None):
                try:
                    raise RuntimeError("429 RESOURCE_EXHAUSTED: quota exceeded for model gemini-x")
                except RuntimeError as error:
                    raise RuntimeError("Gemini interpretation failed: " + str(error)) from error

            _friendly_error = FridayBrain._friendly_error

        engine = WorkspaceEngine(brain_provider=lambda: BrokenBrain())
        result = _run(engine.handle_async("do something not locally understood"))
        self.assertEqual(result["status"], "PARTIAL")
        self.assertIn("quota", result["reply"].lower())
        self.assertNotIn("interaction/interruption", result["reply"].lower())
        cancelled = FridayBrain._friendly_error(asyncio.CancelledError("boom"))
        self.assertIn("cancelled or interrupted", cancelled.lower())
        self.assertIn("boom", cancelled)


class ParameterEditorTests(_Base):
    def test_template_exposes_parameter_editor_and_numeric_controls(self):
        html = Path("templates/workspace.html").read_text(encoding="utf-8")
        self.assertIn('id="ws-panel-inspector"', html)
        self.assertIn('id="ws-inspector"', html)
        self.assertIn('id="ws-inspector-empty"', html)
        inspector = Path("static/js/workspace/inspector.js").read_text(encoding="utf-8")
        self.assertIn("param-number", inspector)
        self.assertIn("type=\"number\"", inspector.replace("type=\\\"number\\\"", "type=\"number\""))

    def test_parameter_changes_update_state_and_survive_project_reopen(self):
        pid = self.runtime.create_project("TEST PROJECT")["id"]
        self.runtime.open_project(pid)
        torus = self._create_torus("Torus")
        oid = torus["object_id"]
        result = self.engine.execute_commands([
            {"action": "modify_object", "target": oid, "parameter": "R", "operation": "set", "value": 3.5},
            {"action": "modify_object", "target": oid, "parameter": "r", "operation": "set", "value": 0.9},
        ])
        self.assertEqual(result["status"], "SUCCESS", result)
        self.assertAlmostEqual(parameters_dict(self.engine.public_state()["objects"][0])["R"], 3.5)
        self.runtime.autosave()
        # Fresh engine/runtime reopened the same project from disk.
        engine2 = WorkspaceEngine(brain_provider=lambda: None)
        cad2 = CadService(engine2, planner=self.planner, root_dir=self.cad_root)
        engine2.set_cad_service(cad2)
        runtime2 = ProjectRuntime(self.store, engine2, cad2)
        runtime2.startup()
        opened = runtime2.open_project(pid)
        self.assertEqual(opened["id"], pid)
        params = parameters_dict(engine2.public_state()["objects"][0])
        self.assertAlmostEqual(params["R"], 3.5)
        self.assertAlmostEqual(params["r"], 0.9)

    def test_cad_parameter_change_rebuilds_geometry_locally(self):
        pid = self.runtime.create_project("TEST PROJECT")["id"]
        self.runtime.open_project(pid)
        result = self._generate(project_id=pid)
        self.runtime.register_generated_cad(pid, result)
        obj = self.engine.public_state()["objects"][0]
        param = (obj.get("parameters") or [None])[0]
        self.assertIsNotNone(param)
        new_value = param["max"] if abs(param["value"] - param["max"]) > 1e-6 else param["min"]
        res = self.engine.execute_commands([{
            "action": "modify_object", "target": obj["object_id"],
            "parameter": param["name"], "operation": "set", "value": new_value,
        }])
        self.assertEqual(res["status"], "SUCCESS", res)
        updated = self.engine.public_state()["objects"][0]
        updated_param = next(p for p in updated["parameters"] if p["name"] == param["name"])
        self.assertAlmostEqual(updated_param["value"], new_value)


if __name__ == "__main__":
    unittest.main()
