"""F.R.I.D.A.Y. WORKSPACE — backend tests for the workspace engine.

Hermetic: the engine's local interpreter handles every command below and
execute_commands is fully local, so no Gemini API key is required. The
tests exercise the same structured command schema the frontend sends.
"""
from __future__ import annotations

import asyncio
import json
import unittest

from core.simulations import (
    SimulationRegistry,
    parameters_dict,
    rebuild_with_params,
    set_param_value,
)
from core.workspace import WorkspaceEngine, WorkspaceStorage
from core.calc_engine import safe_calculate, distance_3d, angle_between

import math


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class RegistryContentTests(unittest.TestCase):
    def test_five_demo_kinds_registered(self):
        names = SimulationRegistry.available()
        for want in ("mobius", "pendulum", "projectile", "vector_field", "turbine"):
            self.assertIn(want, names, f"{want} missing from registry")

    def test_mobius_schema(self):
        sim = rebuild_with_params("mobius", {}, {"object_id": "surface_001"})
        self.assertEqual(sim["type"], "parametric_surface")
        self.assertEqual(sim["object_id"], "surface_001")
        names = parameters_dict(sim)
        self.assertAlmostEqual(names["radius"], 3.0)
        self.assertAlmostEqual(names["width"], 1.0)
        self.assertAlmostEqual(names["twist"], 0.5)
        self.assertTrue(sim["equations"])
        self.assertIn("layers", sim)

    def test_rebuild_applies_params(self):
        sim = rebuild_with_params("mobius", {"width": 2.0}, {"object_id": "m_002"})
        self.assertAlmostEqual(parameters_dict(sim)["width"], 2.0)
        self.assertEqual(sim["object_id"], "m_002")

    def test_unknown_kind_raises(self):
        with self.assertRaises(ValueError):
            rebuild_with_params("definitely_not_a_sim", {}, {})

    def test_set_param_clamps(self):
        sim = rebuild_with_params("mobius", {}, {})
        self.assertTrue(set_param_value(sim, "radius", 999.0))
        self.assertLessEqual(parameters_dict(sim)["radius"], 10.0)
        self.assertFalse(set_param_value(sim, "nope", 1.0))

    def test_turbine_marked_conceptual(self):
        sim = SimulationRegistry.create("turbine")
        self.assertIsNotNone(sim)
        self.assertTrue(sim.get("conceptual_model"))
        self.assertNotIn("engineering validated", sim.get("description", "").lower())


class EngineStateTests(unittest.TestCase):
    def setUp(self):
        self.engine = WorkspaceEngine(brain_provider=lambda: None)

    def test_public_state_keys(self):
        state = self.engine.public_state()
        for key in ("objects", "selected", "mode", "camera", "time", "layers",
                    "split_view", "history", "versions", "version_index"):
            self.assertIn(key, state)

    def test_public_state_is_json_serializable(self):
        self.engine.execute_commands([{"action": "create_object", "kind": "mobius"}])
        payload = json.dumps(self.engine.public_state())
        parsed = json.loads(payload)
        self.assertEqual(len(parsed["objects"]), 1)

    def test_reset_clears_objects(self):
        _run(self.engine.handle_async("create a mobius strip", "text"))
        self.assertGreaterEqual(len(self.engine.public_state()["objects"]), 1)
        self.engine.reset()
        self.assertEqual(len(self.engine.public_state()["objects"]), 0)


class StructuredCommandTests(unittest.TestCase):
    def setUp(self):
        self.engine = WorkspaceEngine(brain_provider=lambda: None)

    def test_create_modify_undo_redo(self):
        res = self.engine.execute_commands([{"action": "create_object", "kind": "mobius"}])
        self.assertEqual(res["status"], "SUCCESS")
        self.assertIn("object_id", res["results"][0], res["reply"])
        obj_id = res["results"][0]["object_id"]

        res = self.engine.execute_commands([
            {"action": "modify_object", "target": obj_id,
             "parameter": "width", "operation": "set", "value": 2.0}
        ])
        self.assertEqual(res["status"], "SUCCESS")
        obj = next(o for o in self.engine.public_state()["objects"]
                   if o["object_id"] == obj_id)
        self.assertAlmostEqual(next(p["value"] for p in obj["parameters"]
                                    if p["name"] == "width"), 2.0)

        self.engine.execute_commands([{"action": "undo"}])
        obj = next(o for o in self.engine.public_state()["objects"]
                   if o["object_id"] == obj_id)
        self.assertAlmostEqual(next(p["value"] for p in obj["parameters"]
                                    if p["name"] == "width"), 1.0)

        self.engine.execute_commands([{"action": "redo"}])
        obj = next(o for o in self.engine.public_state()["objects"]
                   if o["object_id"] == obj_id)
        self.assertAlmostEqual(next(p["value"] for p in obj["parameters"]
                                    if p["name"] == "width"), 2.0)

    def test_layers_and_visualization(self):
        res = self.engine.execute_commands([{"action": "create_object", "kind": "mobius"}])
        obj_id = res["results"][0]["object_id"]
        res = self.engine.execute_commands([
            {"action": "set_layer", "layer": "grid", "enabled": False},
            {"action": "set_visualization", "target": obj_id,
             "key": "wireframe", "enabled": False},
        ])
        self.assertEqual(res["status"], "SUCCESS", res["results"])
        self.assertFalse(self.engine.public_state()["layers"].get("grid", True))

    def test_camera_and_mode(self):
        self.engine.execute_commands([{"action": "camera", "operation": "top"}])
        self.assertEqual(self.engine.public_state()["camera"]["view"], "top")
        self.engine.execute_commands([{"action": "set_mode", "mode": "presentation"}])
        self.assertEqual(self.engine.public_state()["mode"], "presentation")
        self.engine.execute_commands([{"action": "split_view", "enabled": True}])
        self.assertTrue(self.engine.public_state()["split_view"])

    def test_unknown_action_is_reported_not_fatal(self):
        res = self.engine.execute_commands([{"action": "fly_to_the_moon"}])
        self.assertEqual(res["status"], "ERROR")
        self.assertIn("Unknown action", res["reply"])

    def test_modify_missing_target_errors_cleanly(self):
        res = self.engine.execute_commands([
            {"action": "modify_object", "target": "ghost_001",
             "parameter": "width", "operation": "set", "value": 1}
        ])
        self.assertEqual(res["status"], "ERROR")
        self.assertIn("No matching object", res["reply"])

    def test_time_controls(self):
        self.engine.execute_commands([{"action": "time", "operation": "pause"}])
        self.assertFalse(self.engine.public_state()["time"]["playing"])
        self.engine.execute_commands([{"action": "time", "operation": "play"}])
        self.assertTrue(self.engine.public_state()["time"]["playing"])


class LocalInterpreterTests(unittest.TestCase):
    """Natural-language commands handled without any AI (spec #52)."""

    def setUp(self):
        self.engine = WorkspaceEngine(brain_provider=lambda: None)

    def test_create_mobius(self):
        res = _run(self.engine.handle_async("create a mobius strip", "text"))
        self.assertEqual(res["status"], "SUCCESS")
        self.assertEqual(len(self.engine.public_state()["objects"]), 1)

    def test_create_pendulum_with_gravity(self):
        res = _run(self.engine.handle_async(
            "create a double pendulum with gravity 9.81", "voice"))
        self.assertEqual(res["status"], "SUCCESS")
        sim = self.engine.public_state()["objects"][0]
        self.assertAlmostEqual(parameters_dict(sim)["gravity"], 9.81)

    def test_modify_width_via_words(self):
        _run(self.engine.handle_async("create a mobius strip", "text"))
        res = _run(self.engine.handle_async("increase the width to 2", "text"))
        self.assertEqual(res["status"], "SUCCESS")
        sim = self.engine.public_state()["objects"][0]
        self.assertAlmostEqual(parameters_dict(sim)["width"], 2.0)

    def test_layer_toggle_by_voice(self):
        _run(self.engine.handle_async("create a mobius strip", "text"))
        res = _run(self.engine.handle_async("turn off the grid", "text"))
        self.assertEqual(res["status"], "SUCCESS")
        self.assertFalse(self.engine.public_state()["layers"].get("grid", True))

    def test_camera_by_voice(self):
        _run(self.engine.handle_async("create a mobius strip", "text"))
        for view in ("top", "front", "side", "isometric"):
            res = _run(self.engine.handle_async(f"{view} view", "text"))
            self.assertEqual(res["status"], "SUCCESS")
            self.assertEqual(self.engine.public_state()["camera"]["view"], view)

    def test_mode_by_voice(self):
        _run(self.engine.handle_async("create a mobius strip", "text"))
        _run(self.engine.handle_async("presentation mode", "text"))
        self.assertEqual(self.engine.public_state()["mode"], "presentation")
        _run(self.engine.handle_async("exit presentation mode", "text"))
        self.assertEqual(self.engine.public_state()["mode"], "standard")

    def test_time_by_voice(self):
        _run(self.engine.handle_async("create a mobius strip", "text"))
        _run(self.engine.handle_async("pause", "text"))
        self.assertFalse(self.engine.public_state()["time"]["playing"])
        _run(self.engine.handle_async("resume", "text"))
        self.assertTrue(self.engine.public_state()["time"]["playing"])

    def test_reset_workspace_by_voice(self):
        _run(self.engine.handle_async("create a mobius strip", "text"))
        _run(self.engine.handle_async("reset the workspace", "text"))
        self.assertEqual(len(self.engine.public_state()["objects"]), 0)

    def test_unknown_command_falls_back_to_ai_or_error(self):
        res = _run(self.engine.handle_async("zzz qwerty gibberish", "text"))
        # No brain configured: must return a graceful error, never crash.
        self.assertIn(res.get("status"), ("ERROR", "PARTIAL"))
        self.assertTrue(res.get("reply"))


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.storage = WorkspaceStorage()
        self.engine = WorkspaceEngine(brain_provider=lambda: None)
        self.engine.execute_commands([{"action": "create_object", "kind": "mobius"}])

    def test_save_list_load_roundtrip(self):
        state = self.engine.public_state()
        saved = self.storage.save("unit_test_roundtrip", state)
        self.assertTrue(saved.get("ok"), saved)
        names = [item["name"] for item in self.storage.list_saved()]
        self.assertIn("unit_test_roundtrip", names)
        loaded = self.storage.load("unit_test_roundtrip")
        self.assertTrue(loaded.get("ok"), loaded)
        self.assertEqual(len(loaded["state"]["objects"]), len(state["objects"]))

    def test_load_missing_name(self):
        res = self.storage.load("no_such_workspace_zz")
        self.assertFalse(res.get("ok"))

    def test_save_sanitizes_name(self):
        saved = self.storage.save("  ../evil name!  ", {"objects": []})
        if saved.get("ok"):
            # Name must be safe for the filesystem: no traversal, no leading dots.
            self.assertFalse(saved["name"].startswith("."))
            self.assertNotIn("/", saved["name"])
            self.assertNotIn("\\", saved["name"])


class CalcEngineTests(unittest.TestCase):
    def test_arithmetic(self):
        res = safe_calculate("2 + 3 * 4")
        self.assertTrue(res["ok"], res)
        self.assertAlmostEqual(res["value"], 14.0)
        res = safe_calculate("(2 + 3) * 4")
        self.assertAlmostEqual(res["value"], 20.0)

    def test_power_caret(self):
        res = safe_calculate("2 ^ 10")
        self.assertTrue(res["ok"], res)
        self.assertAlmostEqual(res["value"], 1024.0)

    def test_functions(self):
        res = safe_calculate("sqrt(2)")
        self.assertAlmostEqual(res["value"], math.sqrt(2))
        res = safe_calculate("sin(pi / 2)")
        self.assertAlmostEqual(res["value"], 1.0)
        res = safe_calculate("max(3, 7)")
        self.assertAlmostEqual(res["value"], 7.0)

    def test_rejects_attribute_access(self):
        res = safe_calculate("__import__('os').system('dir')")
        self.assertFalse(res["ok"])
        res = safe_calculate("open('secret')")
        # bare name 'open' is not defined in the safe namespace
        self.assertFalse(res["ok"])

    def test_geometry_helpers(self):
        res = distance_3d([0, 0, 0], [3, 4, 0])
        self.assertTrue(res["ok"], res)
        self.assertAlmostEqual(res["value"], 5.0)
        res = angle_between([1, 0, 0], [0, 1, 0])
        self.assertTrue(res["ok"], res)
        self.assertAlmostEqual(res["radians"], math.pi / 2)


class UniquenessTests(unittest.TestCase):
    def test_two_sims_get_unique_ids(self):
        engine = WorkspaceEngine(brain_provider=lambda: None)
        r1 = engine.execute_commands([{"action": "create_object", "kind": "mobius"}])
        r2 = engine.execute_commands([{"action": "create_object", "kind": "mobius"}])
        id1 = r1["results"][0]["object_id"]
        id2 = r2["results"][0]["object_id"]
        self.assertNotEqual(id1, id2)
        self.assertEqual(len(engine.public_state()["objects"]), 2)


if __name__ == "__main__":
    unittest.main()
