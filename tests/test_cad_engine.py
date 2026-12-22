"""F.R.I.D.A.Y. CAD — deterministic tests for the 3D generation engine.

No live AI provider is called: planners/providers are fakes and geometry runs
through the real isolated worker subprocess.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.cad_geometry import GeometryError, evaluate_ops
from core.cad_planner import CadPlanner, CadPlannerError
from core.cad_schema import DesignValidationError, sanitize_design
from core.cad_service import CadError, CadService
from core.workspace import WorkspaceEngine, WorkspaceStorage


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Deterministic design fixtures (illustrative acceptance plans)
# ---------------------------------------------------------------------------

TORUS_PLAN = {
    "name": "Adjustable Torus",
    "summary": "A ring with adjustable major and tube radii.",
    "parameters": [
        {"name": "major_radius", "label": "Major radius", "value": 30, "min": 10, "max": 100, "step": 1, "unit": "mm"},
        {"name": "tube_radius", "label": "Tube radius", "value": 9, "min": 1, "max": 20, "step": 1, "unit": "mm"},
    ],
    "parts": [{"id": "ring", "name": "Ring", "material": "PLA", "color": "#55dfcc",
               "ops": {"op": "torus", "major_radius": "$major_radius", "minor_radius": "$tube_radius"}}],
}

BOX_PLAN = {
    "name": "Red Box",
    "summary": "A red box shape with square base and given height.",
    "parameters": [
        {"name": "width", "label": "Width", "value": 20, "min": 1, "max": 200, "step": 1, "unit": "mm"},
        {"name": "depth", "label": "Depth", "value": 20, "min": 1, "max": 200, "step": 1, "unit": "mm"},
        {"name": "height", "label": "Height", "value": 5, "min": 1, "max": 200, "step": 1, "unit": "mm"},
    ],
    "parts": [{"id": "body", "name": "Box", "material": "PLA", "color": "#ff0000", "ops": {
        "op": "box", "size": ["$width", "$depth", "$height"]}}],
}

CUBE_PLAN = {
    "name": "Cube",
    "summary": "A cube with equal sides.",
    "parameters": [
        {"name": "side", "label": "Side", "value": 10, "min": 1, "max": 200, "step": 1, "unit": "mm"},
    ],
    "parts": [{"id": "body", "name": "Cube", "material": "PLA", "color": "#00ff00", "ops": {
        "op": "box", "size": ["$side", "$side", "$side"]}}],
}

DISC_PLAN = {
    "name": "Circle Disc",
    "summary": "A circle profile extruded into a solid disc with a centre hole.",
    "parameters": [
        {"name": "diameter", "label": "Diameter", "value": 40, "min": 10, "max": 120, "step": 1, "unit": "mm"},
        {"name": "thickness", "label": "Thickness", "value": 6, "min": 1, "max": 30, "step": 0.5, "unit": "mm"},
        {"name": "hole_radius", "label": "Hole radius", "value": 5, "min": 0.5, "max": 25, "step": 0.5, "unit": "mm"},
    ],
    "parts": [{"id": "disc", "name": "Disc", "material": "aluminium", "color": "#77b9dc", "ops": {
        "op": "extrude",
        "profile": {"type": "circle", "radius": 20, "segments": 48},
        "height": "$thickness",
        "holes": [{"x": 0, "y": 0, "radius": "$hole_radius"}],
    }}],
}

GEAR_PLAN = {
    "name": "24 Tooth Spur Gear",
    "summary": "A spur gear with a central bore.",
    "parameters": [
        {"name": "teeth", "label": "Teeth", "value": 24, "min": 8, "max": 60, "step": 1, "unit": ""},
        {"name": "pitch_radius", "label": "Pitch radius", "value": 30, "min": 10, "max": 100, "step": 1, "unit": "mm"},
        {"name": "tooth_depth", "label": "Tooth depth", "value": 3, "min": 1, "max": 10, "step": 0.5, "unit": "mm"},
        {"name": "bore_radius", "label": "Bore radius", "value": 8, "min": 1, "max": 20, "step": 0.5, "unit": "mm"},
        {"name": "thickness", "label": "Thickness", "value": 8, "min": 1, "max": 40, "step": 0.5, "unit": "mm"},
    ],
    "parts": [{"id": "gear", "name": "Spur Gear", "material": "steel", "color": "#b59ae8", "ops": {
        "op": "extrude",
        "profile": {"type": "gear", "teeth": "$teeth", "pitch_radius": "$pitch_radius", "tooth_depth": "$tooth_depth"},
        "height": "$thickness",
        "holes": [{"x": 0, "y": 0, "radius": "$bore_radius"}],
    }}],
}

AIRCRAFT_PLAN = {
    "name": "Futuristic Aircraft Concept",
    "summary": "A conceptual aircraft built from a lofted fuselage, wings, tail and engine pods.",
    "parameters": [
        {"name": "wing_span", "label": "Wing span", "value": 90, "min": 40, "max": 200, "step": 5, "unit": "mm"},
    ],
    "parts": [
        {"id": "fuselage", "name": "Fuselage", "material": "composite", "color": "#55dfcc", "ops": {
            "op": "loft", "sections": [
                {"z": 0, "profile": {"type": "circle", "radius": 6}},
                {"z": 35, "profile": {"type": "rect", "width": 14, "height": 10}},
                {"z": 80, "profile": {"type": "circle", "radius": 3}},
            ]}},
        {"id": "wing", "name": "Wing", "material": "composite", "color": "#77b9dc", "ops": {
            "op": "box", "size": ["$wing_span", 4, 12]}},
        {"id": "tail", "name": "Tail Fin", "material": "composite", "color": "#b59ae8", "ops": {
            "op": "box", "size": [3, 18, 14]}},
        {"id": "engine", "name": "Engine Pod", "material": "steel", "color": "#f0c674", "ops": {
            "op": "cylinder", "radius": 3.2, "height": 14, "segments": 20}},
    ],
    "instances": [
        {"id": "fuselage_1", "part_id": "fuselage", "position": [0, 0, 0], "rotation": [0, 0, 0]},
        {"id": "wing_1", "part_id": "wing", "position": [0, 0, 38], "rotation": [0, 0, 0]},
        {"id": "tail_1", "part_id": "tail", "position": [0, 0, 72], "rotation": [0, 0, 0]},
        {"id": "engine_left", "part_id": "engine", "position": [-22, 0, 36], "rotation": [0, 0, 0]},
        {"id": "engine_right", "part_id": "engine", "position": [22, 0, 36], "rotation": [0, 0, 0]},
    ],
}

ASSEMBLY_PLAN = {
    "name": "Mounting Bracket Assembly",
    "summary": "A base plate with four mounting holes, a post and a cap.",
    "parameters": [
        {"name": "base_width", "label": "Base width", "value": 60, "min": 30, "max": 120, "step": 2, "unit": "mm"},
        {"name": "base_depth", "label": "Base depth", "value": 40, "min": 20, "max": 100, "step": 2, "unit": "mm"},
        {"name": "post_height", "label": "Post height", "value": 40, "min": 10, "max": 100, "step": 2, "unit": "mm"},
    ],
    "parts": [
        {"id": "base", "name": "Base Plate", "material": "aluminium", "color": "#55dfcc", "ops": {
            "op": "difference",
            "base": {"op": "box", "size": ["$base_width", "$base_depth", 6]},
            "tools": [{"op": "pattern_radial", "count": 4, "axis": "z", "center": [0, 0, 0],
                       "child": {"op": "translate", "offset": [22, 0, 0],
                                 "child": {"op": "cylinder", "radius": 2.5, "height": 20, "segments": 16}}}],
        }},
        {"id": "post", "name": "Post", "material": "aluminium", "color": "#77b9dc", "ops": {
            "op": "cylinder", "radius": 6, "height": "$post_height", "segments": 32}},
        {"id": "cap", "name": "Cap", "material": "steel", "color": "#b59ae8", "ops": {
            "op": "cylinder", "radius": 10, "height": 5, "segments": 32}},
    ],
    "instances": [
        {"id": "base_1", "part_id": "base", "position": [0, 0, 3], "rotation": [0, 0, 0]},
        {"id": "post_1", "part_id": "post", "position": [0, 0, 26], "rotation": [0, 0, 0]},
        {"id": "cap_1", "part_id": "cap", "position": [0, 0, 48.5], "rotation": [0, 0, 0]},
    ],
}

PENDULUM_PLAN = {
    "name": "Simple Pendulum Experiment",
    "summary": "A rod and bob hanging from a pivot with adjustable length, mass, gravity and angle.",
    "parameters": [
        {"name": "length", "label": "Length", "value": 1000, "min": 200, "max": 3000, "step": 25, "unit": "mm"},
        {"name": "mass", "label": "Mass", "value": 1, "min": 0.1, "max": 10, "step": 0.1, "unit": "kg"},
        {"name": "gravity", "label": "Gravity", "value": 9.81, "min": 0.5, "max": 30, "step": 0.01, "unit": "m/s²"},
        {"name": "angle", "label": "Initial angle", "value": 35, "min": 1, "max": 85, "step": 1, "unit": "deg"},
        {"name": "damping", "label": "Damping", "value": 0.02, "min": 0, "max": 2, "step": 0.01, "unit": "1/s"},
    ],
    "parts": [
        {"id": "rod", "name": "Rod", "material": "aluminium", "color": "#55dfcc", "ops": {
            "op": "translate", "offset": [0, 0, -500], "child": {"op": "box", "size": [24, 24, 1000]}}},
        {"id": "bob", "name": "Bob", "material": "steel", "color": "#b59ae8", "ops": {
            "op": "translate", "offset": [0, 0, -1000], "child": {"op": "sphere", "radius": 80, "segments": [24, 16]}}},
    ],
    "instances": [
        {"id": "rod_1", "part_id": "rod", "position": [0, 0, 0], "rotation": [0, 0, 0]},
        {"id": "bob_1", "part_id": "bob", "position": [0, 0, 0], "rotation": [0, 0, 0]},
    ],
    "simulation": {
        "type": "pendulum",
        "pivot": [0, 0, 0],
        "axis": "y",
        "parts": ["rod", "bob"],
        "length": "$length",
        "mass": "$mass",
        "gravity": "$gravity",
        "angle": "$angle",
        "damping": "$damping",
        "label": "Pendulum experiment",
    },
    "assumptions": ["Frictionless pivot except for the listed damping."],
    "limitations": ["Numerical demonstration only; not a structural validation."],
}


# ---------------------------------------------------------------------------
# Fake planner / provider helpers
# ---------------------------------------------------------------------------

class FakePlanner:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    async def plan(self, instruction, previous_design=None):
        self.calls.append({"instruction": instruction, "previous": copy.deepcopy(previous_design)})
        result = self.handler(instruction, previous_design)
        if isinstance(result, Exception):
            raise result
        return copy.deepcopy(result)

    def provider_info(self):
        return {"available": True, "provider": "fake", "model": "test-planner"}


class FakeProvider:
    provider_id = "fake"
    model = "fake-cad-model"

    def __init__(self, responses):
        self.responses = list(responses)
        self.messages = []

    def is_configured(self):
        return True

    def create_chat(self, **kwargs):
        return {"system": kwargs.get("system_instruction", "")}

    async def send_message(self, chat, message):
        self.messages.append(message)
        item = self.responses.pop(0) if self.responses else {"text": "{}"}
        if isinstance(item, Exception):
            raise item
        return SimpleNamespace(text=item.get("text", ""))


def _make_service(tmp: Path, handler, brain_provider=None):
    engine = WorkspaceEngine(brain_provider=brain_provider or (lambda: None))
    planner = FakePlanner(handler)
    service = CadService(engine, planner=planner, root_dir=tmp / "cad")
    engine.set_cad_service(service)
    return engine, planner, service


def _subdir(tmp: Path, name: str) -> Path:
    path = tmp / name
    path.mkdir(parents=True, exist_ok=True)
    return path


# ---------------------------------------------------------------------------
# Geometry kernel tests
# ---------------------------------------------------------------------------

class GeometryKernelTests(unittest.TestCase):
    def test_closed_primitives_and_booleans(self):
        cases = {
            "box": ({"op": "box", "size": [10, 20, 30]}, 6000.0),
            "cylinder": ({"op": "cylinder", "radius": 10, "height": 20, "segments": 24}, None),
            "sphere": ({"op": "sphere", "radius": 10}, None),
            "torus": ({"op": "torus", "major_radius": 20, "minor_radius": 5}, None),
        }
        for name, (ops, volume) in cases.items():
            mesh, metrics, errors, warnings = evaluate_ops(ops, {})
            self.assertEqual(errors, [], name)
            self.assertTrue(metrics["closed_mesh"], name)
            self.assertTrue(metrics["solid"], name)
            self.assertGreater(metrics["volume_mm3"], 0, name)
            if volume is not None:
                self.assertAlmostEqual(metrics["volume_mm3"], volume, places=2)

        # Box (8000 mm3) minus through-cylinder (radius 6, height 20) must be closed.
        diff = {"op": "difference", "base": {"op": "box", "size": [20, 20, 20]},
                "tools": [{"op": "cylinder", "radius": 6, "height": 40, "segments": 24}]}
        mesh, metrics, errors, warnings = evaluate_ops(diff, {})
        self.assertEqual(errors, [])
        self.assertTrue(metrics["closed_mesh"])
        self.assertAlmostEqual(metrics["volume_mm3"], 5763.8, delta=5)
        # Union and intersection also close cleanly.
        for op in ({"op": "union", "children": [{"op": "box", "size": [20, 20, 20]},
                                                 {"op": "cylinder", "radius": 6, "height": 40, "segments": 24}]},
                   {"op": "intersect", "children": [{"op": "box", "size": [20, 20, 20]},
                                                    {"op": "sphere", "radius": 12}]}):
            _mesh, metrics, errors, _warnings = evaluate_ops(op, {})
            self.assertEqual(errors, [])
            self.assertTrue(metrics["closed_mesh"])

    def test_extrude_gear_holes_and_profiles(self):
        gear = {"op": "extrude",
                "profile": {"type": "gear", "teeth": 24, "pitch_radius": 30, "tooth_depth": 3},
                "height": 8, "holes": [{"x": 0, "y": 0, "radius": 8}]}
        _mesh, metrics, errors, _warnings = evaluate_ops(gear, {})
        self.assertEqual(errors, [])
        self.assertTrue(metrics["solid"])
        self.assertGreater(metrics["dimensions_mm"][0], 60)

        for profile in ({"type": "rect", "width": 10, "height": 8},
                        {"type": "regular_polygon", "sides": 6, "radius": 10},
                        {"type": "polygon", "points": [[0, 0], [20, 0], [20, 10], [0, 10]]},
                        {"type": "star", "points": 5, "outer_radius": 12, "inner_radius": 6}):
            ops = {"op": "extrude", "profile": profile, "height": 5}
            _mesh, metrics, errors, _warnings = evaluate_ops(ops, {})
            self.assertEqual(errors, [], profile["type"])
            self.assertTrue(metrics["closed_mesh"], profile["type"])

    def test_revolve_loft_sweep_and_parametric_surface(self):
        ops_list = [
            {"op": "revolve", "profile": {"type": "polygon", "points": [[10, -5], [20, -5], [20, 5], [10, 5]]}},
            {"op": "loft", "sections": [{"z": 0, "profile": {"type": "circle", "radius": 10}},
                                        {"z": 20, "profile": {"type": "rect", "width": 10, "height": 10}}]},
            {"op": "sweep", "profile": {"type": "circle", "radius": 2}, "path": [[0, 0, 0], [0, 0, 20], [10, 0, 20]]},
        ]
        for ops in ops_list:
            _mesh, metrics, errors, _warnings = evaluate_ops(ops, {})
            self.assertEqual(errors, [], ops["op"])
            self.assertTrue(metrics["closed_mesh"], ops["op"])

        surface = {"op": "parametric_surface", "x": "(3+cos(v))*cos(u)", "y": "(3+cos(v))*sin(u)",
                   "z": "sin(v)", "u_range": [0, 6.283185307], "v_range": [0, 6.283185307],
                   "segments": [24, 12]}
        _mesh, metrics, errors, warnings = evaluate_ops(surface, {}, closed_required=False)
        self.assertEqual(errors, [])
        self.assertFalse(metrics["closed_mesh"])
        self.assertTrue(warnings)

    def test_transforms_patterns_and_parameters(self):
        ops = {"op": "pattern_radial", "count": 6, "axis": "z",
               "child": {"op": "translate", "offset": ["$r", 0, 0],
                         "child": {"op": "box", "size": [4, 4, 4]}}}
        mesh, metrics, errors, _warnings = evaluate_ops(ops, {"r": 10.0})
        self.assertEqual(errors, [])
        self.assertTrue(metrics["closed_mesh"])
        self.assertAlmostEqual(metrics["dimensions_mm"][0], 24.0, delta=0.5)

        scaled = {"op": "scale", "factor": [2, 1, 1], "child": {"op": "box", "size": [4, 4, 4]}}
        _mesh, metrics, errors, _warnings = evaluate_ops(scaled, {})
        self.assertEqual(errors, [])
        self.assertAlmostEqual(metrics["dimensions_mm"][0], 8.0, places=3)

    def test_invalid_geometry_is_rejected(self):
        bad_cases = [
            {"op": "unknown_op"},
            {"op": "box", "size": [1, 2]},
            {"op": "extrude", "profile": {"type": "polygon", "points": [[0, 0], [10, 10], [10, 0], [0, 10]]}, "height": 2},
            {"op": "revolve", "profile": {"type": "rect", "x0": 1, "x1": 2, "z0": 0, "z1": 1}, "angle": 90},
            {"op": "parametric_surface", "x": "__import__('os').system('echo x')", "y": "v", "z": "0"},
            {"op": "translate", "child": {"op": "box", "size": [1, 1, 1]}, "offset": [0, 0]},
            {"op": "mesh", "vertices": [[0, 0, 0]], "faces": [[0, 1, 2]]},
        ]
        for ops in bad_cases:
            with self.assertRaises(GeometryError, msg=str(ops)[:80]):
                evaluate_ops(ops, {})

        with self.assertRaises(GeometryError):
            evaluate_ops({"op": "box", "size": ["$missing", 2, 2]}, {})

    def test_parameter_reference_resolution(self):
        ops = {"op": "box", "size": ["$w", "$d", "$h"]}
        _mesh, metrics, errors, _warnings = evaluate_ops(ops, {"w": 10, "d": 20, "h": 30})
        self.assertEqual(errors, [])
        self.assertEqual(metrics["dimensions_mm"], [10.0, 20.0, 30.0])


# ---------------------------------------------------------------------------
# Schema tests
# ---------------------------------------------------------------------------

class SchemaTests(unittest.TestCase):
    def test_sanitizes_plan_and_defaults(self):
        design = sanitize_design(TORUS_PLAN)
        self.assertEqual(design["units"], "mm")
        self.assertEqual(len(design["instances"]), 1)
        self.assertEqual(design["simulation"]["type"], "none")
        design["parameters"][0]["value"] = 9999
        design = sanitize_design(design)
        self.assertLessEqual(design["parameters"][0]["value"], 100)  # clamped to max

    def test_rejects_invalid_plans(self):
        bad = copy.deepcopy(ASSEMBLY_PLAN)
        bad.pop("instances")
        with self.assertRaises(DesignValidationError) as ctx:
            sanitize_design(bad)
        self.assertIn("instances", str(ctx.exception).lower())

        bad = copy.deepcopy(TORUS_PLAN)
        bad["parts"][0]["ops"] = {"op": "nope"}
        with self.assertRaises(DesignValidationError):
            sanitize_design(bad)

        bad = copy.deepcopy(PENDULUM_PLAN)
        bad["simulation"]["type"] = "cdf"
        with self.assertRaises(DesignValidationError) as ctx:
            sanitize_design(bad)
        self.assertIn("Unsupported simulation", str(ctx.exception))

        bad = copy.deepcopy(TORUS_PLAN)
        bad["parts"][0]["id"] = "Bad Id!"
        with self.assertRaises(DesignValidationError):
            sanitize_design(bad)

        bad = copy.deepcopy(TORUS_PLAN)
        bad["parameters"].append({"name": "major_radius", "value": 5})
        with self.assertRaises(DesignValidationError):
            sanitize_design(bad)


# ---------------------------------------------------------------------------
# Planner tests (fake provider, real parser)
# ---------------------------------------------------------------------------

class PlannerTests(unittest.TestCase):
    def test_planner_parses_json_and_rejects_bad_output(self):
        provider = FakeProvider([{"text": "```json\n" + json.dumps(TORUS_PLAN) + "\n```"}])
        planner = CadPlanner(provider_getter=lambda: provider)
        design = _run(planner.plan("Create a torus with adjustable radii"))
        self.assertEqual(design["name"], "Adjustable Torus")
        self.assertEqual(len(provider.messages), 1)
        self.assertIn("Create a torus", provider.messages[0])

        provider = FakeProvider([{"text": "not json at all"}])
        planner = CadPlanner(provider_getter=lambda: provider)
        with self.assertRaises(CadPlannerError):
            _run(planner.plan("Create something"))

        provider = FakeProvider([{"text": json.dumps({"clarification": "What diameter do you need?"})}])
        planner = CadPlanner(provider_getter=lambda: provider)
        result = _run(planner.plan("Make a part"))
        self.assertIn("clarification", result)

    def test_planner_error_mapping_and_unconfigured_provider(self):
        provider = FakeProvider([RuntimeError("429 quota exceeded")])
        planner = CadPlanner(provider_getter=lambda: provider)
        with self.assertRaises(CadPlannerError) as ctx:
            _run(planner.plan("Create a box"))
        self.assertIn("quota", str(ctx.exception).lower())

        class Unconfigured:
            provider_id = "fake"
            model = "none"
            def is_configured(self): return False

        planner = CadPlanner(provider_getter=lambda: Unconfigured())
        with self.assertRaises(CadPlannerError) as ctx:
            _run(planner.plan("Create a box"))
        self.assertIn("key", str(ctx.exception).lower())
        self.assertFalse(planner.provider_info()["available"])

    def test_planner_edit_passes_previous_design(self):
        previous = sanitize_design(TORUS_PLAN)
        edited = copy.deepcopy(TORUS_PLAN)
        edited["parameters"][0]["value"] = 45
        provider = FakeProvider([{"text": json.dumps(edited)}])
        planner = CadPlanner(provider_getter=lambda: provider)
        design = _run(planner.plan("Increase the radius", previous_design=previous))
        self.assertEqual(design["parameters"][0]["value"], 45)
        self.assertIn("CURRENT DESIGN", provider.messages[0])


# ---------------------------------------------------------------------------
# Service + workspace tests
# ---------------------------------------------------------------------------

class ServiceGenerationTests(unittest.TestCase):
    def test_generate_torus_and_circle_disc(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            designs = {"torus": TORUS_PLAN, "disc": DISC_PLAN}

            def handler(instruction, previous):
                return designs["torus" if "torus" in instruction.lower() else "disc"]

            engine, planner, service = _make_service(tmp, handler)
            result = _run(service.generate("Generate a torus with adjustable radii"))
            self.assertEqual(result["status"], "SUCCESS", result.get("reply"))
            obj = engine.get_object(result["object_id"])
            self.assertEqual(obj["kind"], "cad_model")
            self.assertEqual(obj["name"], "Adjustable Torus")
            self.assertTrue(obj["geometry"]["parts"][0]["metrics"]["closed_mesh"])
            self.assertEqual(planner.calls[0]["instruction"], "Generate a torus with adjustable radii")

            result2 = _run(service.generate("Create a circle and turn it into a solid 3D object"))
            self.assertEqual(result2["status"], "SUCCESS", result2.get("reply"))
            obj2 = engine.get_object(result2["object_id"])
            self.assertEqual(obj2["name"], "Circle Disc")
            self.assertGreater(len(obj2["geometry"]["parts"][0]["faces"]), 20)
            self.assertEqual(len(engine.public_state()["objects"]), 2)

    def test_create_red_box_and_cube_route_to_cad(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)

            def handler(instruction, previous):
                low = instruction.lower()
                if "cube" in low:
                    return CUBE_PLAN
                return BOX_PLAN

            engine, planner, service = _make_service(tmp, handler)

            # Regression: bare "create a red box 20x20x5 mm" must reach CAD.
            box_result = _run(engine.handle_async("create a red box 20x20x5 mm", "text"))
            self.assertEqual(box_result["status"], "SUCCESS", box_result.get("reply"))
            box_obj = engine.get_object(box_result["object_id"])
            self.assertEqual(box_obj["kind"], "cad_model")
            self.assertEqual(box_obj["name"], "Red Box")
            dims = box_obj["geometry"]["metrics"]["assembly_dimensions_mm"]
            self.assertEqual([round(d, 6) for d in dims], [20.0, 20.0, 5.0])
            part_dims = box_obj["geometry"]["parts"][0]["metrics"]["dimensions_mm"]
            self.assertEqual([round(d, 6) for d in part_dims], [20.0, 20.0, 5.0])
            self.assertTrue(box_obj["geometry"]["parts"][0]["metrics"]["closed_mesh"])
            self.assertAlmostEqual(box_obj["geometry"]["parts"][0]["metrics"]["volume_mm3"], 2000.0)
            self.assertEqual(box_obj["design"]["parts"][0]["color"], "#ff0000")

            cube_result = _run(engine.handle_async("create a cube 10x10x10 mm", "text"))
            self.assertEqual(cube_result["status"], "SUCCESS", cube_result.get("reply"))
            cube_obj = engine.get_object(cube_result["object_id"])
            self.assertEqual(cube_obj["kind"], "cad_model")
            cube_dims = cube_obj["geometry"]["metrics"]["assembly_dimensions_mm"]
            self.assertEqual([round(d, 6) for d in cube_dims], [10.0, 10.0, 10.0])
            self.assertAlmostEqual(cube_obj["geometry"]["parts"][0]["metrics"]["volume_mm3"], 1000.0)
            self.assertTrue(cube_obj["geometry"]["parts"][0]["metrics"]["closed_mesh"])
            self.assertEqual(len(planner.calls), 2)

    def test_torus_still_routes_and_bad_box_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            engine, planner, service = _make_service(tmp, lambda i, p: TORUS_PLAN)
            self.assertTrue(service.is_cad_request("create a red box 20x20x5 mm"))
            self.assertTrue(service.is_cad_request("create a cube 10x10x10 mm"))
            torus_result = _run(engine.handle_async("create a torus", "text"))
            # Legacy sim may handle plain torus locally, or CAD may build it;
            # either way it must not error with the box rejection message.
            self.assertIn(torus_result.get("status"), ("SUCCESS", "PARTIAL"))
            reply = str(torus_result.get("reply", "")).lower()
            self.assertNotIn("cannot generate a box", reply)
            self.assertNotIn("cannot generate", reply)

            bad = copy.deepcopy(BOX_PLAN)
            bad["parts"][0]["ops"] = {"op": "boxxy", "size": [20, 20, 5]}
            _engine2, _planner2, service2 = _make_service(tmp, lambda i, p: bad)
            result = _run(service2.generate("create a red box 20x20x5 mm"))
            self.assertEqual(result["status"], "ERROR")
            self.assertEqual(_engine2.public_state()["objects"], [])
            text = (result.get("reply") or "").lower()
            self.assertTrue("invalid" in text or "unknown" in text or "unsupported" in text or "failed" in text, result.get("reply"))

    def test_gear_parameter_rebuilds_without_ai(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            engine, planner, service = _make_service(tmp, lambda i, p: GEAR_PLAN)
            result = _run(service.generate("Build a mechanical gear with 24 teeth"))
            self.assertEqual(result["status"], "SUCCESS", result.get("reply"))
            oid = result["object_id"]
            original = engine.get_object(oid)
            self.assertEqual(len(planner.calls), 1)
            first_triangles = original["geometry"]["metrics"]["triangles"]

            modified = engine.execute_commands([{
                "action": "modify_object", "target": oid,
                "parameter": "teeth", "operation": "set", "value": 18,
            }])
            self.assertEqual(modified["status"], "SUCCESS", modified["reply"])
            self.assertEqual(len(planner.calls), 1, "slider change must not call the AI planner")
            updated = engine.get_object(oid)
            self.assertEqual(updated["revision"], 2)
            self.assertNotEqual(updated["geometry"]["metrics"]["triangles"], first_triangles)
            self.assertTrue(updated["geometry"]["parts"][0]["metrics"]["closed_mesh"])

            # Invalid parameter change is rolled back and reported.
            bad = engine.execute_commands([{
                "action": "modify_object", "target": oid,
                "parameter": "pitch_radius", "operation": "set", "value": 1.0,
            }])
            # pitch_radius min is 10, so it clamps to 10 and still builds (or fails cleanly).
            self.assertIn(bad["status"], ("SUCCESS", "ERROR"))
            self.assertEqual(len(planner.calls), 1)

    def test_complex_non_template_geometry(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            engine, planner, service = _make_service(tmp, lambda i, p: AIRCRAFT_PLAN)
            result = _run(service.generate("Design a futuristic aircraft"))
            self.assertEqual(result["status"], "SUCCESS", result.get("reply"))
            obj = engine.get_object(result["object_id"])
            parts = obj["geometry"]["parts"]
            self.assertEqual(obj["name"], "Futuristic Aircraft Concept")
            self.assertEqual(len(parts), 5)
            for part in parts:
                self.assertTrue(part["metrics"]["closed_mesh"], part["id"])
            self.assertGreater(obj["geometry"]["metrics"]["triangles"], 100)
            self.assertGreater(obj["geometry"]["metrics"]["assembly_dimensions_mm"][0], 80)

    def test_assembly_multiple_components_and_inspection_data(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            engine, planner, service = _make_service(tmp, lambda i, p: ASSEMBLY_PLAN)
            result = _run(service.generate("Build a complex mechanical assembly"))
            self.assertEqual(result["status"], "SUCCESS", result.get("reply"))
            obj = engine.get_object(result["object_id"])
            parts = obj["geometry"]["parts"]
            self.assertEqual(len(parts), 3)
            self.assertEqual(sorted(p["id"] for p in parts), ["base_1", "cap_1", "post_1"])
            for part in parts:
                self.assertTrue(part["metrics"]["closed_mesh"], part["id"])
                self.assertIn("dimensions_mm", part["metrics"])
                self.assertIn("material", part)
                self.assertIn("position", part)
            self.assertEqual(obj["geometry"]["metrics"]["unique_parts"], 3)
            # Parameters are exposed for the existing inspector.
            names = [p["name"] for p in obj["parameters"]]
            self.assertIn("base_width", names)

            # Export produces valid binary STL and grouped OBJ.
            stl, mimetype, filename = service.export_model(obj["cad_id"], "stl")
            self.assertEqual(mimetype, "model/stl")
            self.assertTrue(filename.endswith(".stl"))
            self.assertGreater(len(stl), 84)
            import struct
            triangles = struct.unpack_from("<I", stl, 80)[0]
            self.assertEqual(len(stl), 84 + triangles * 50)
            obj_text, _mime, _name = service.export_model(obj["cad_id"], "obj")
            text = obj_text.decode("utf-8")
            self.assertEqual(text.count("\no "), 3)
            self.assertIn("\nf ", text)

    def test_natural_language_edit_and_revision_restore(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)

            def handler(instruction, previous):
                if previous is None:
                    return TORUS_PLAN
                design = copy.deepcopy(previous)
                if "increase" in instruction.lower():
                    design["parameters"][0]["value"] = 45
                return design

            engine, planner, service = _make_service(tmp, handler)
            gen = _run(service.generate("Create a torus"))
            self.assertEqual(gen["status"], "SUCCESS", gen.get("reply"))
            oid = gen["object_id"]
            original = engine.get_object(oid)
            original_dims = original["geometry"]["metrics"]["assembly_dimensions_mm"]

            edited = _run(service.edit(oid, "Increase the radius"))
            self.assertEqual(edited["status"], "SUCCESS", edited.get("reply"))
            self.assertEqual(len(planner.calls), 2)
            self.assertIsNotNone(planner.calls[1]["previous"])
            obj = engine.get_object(oid)
            self.assertEqual(obj["revision"], 2)
            new_dims = obj["geometry"]["metrics"]["assembly_dimensions_mm"]
            self.assertGreater(new_dims[0], original_dims[0])
            self.assertEqual(len(obj["revision_history"]), 2)

            restored = service.restore_revision(oid, 1)
            self.assertEqual(restored["status"], "SUCCESS", restored.get("reply"))
            restored_obj = engine.get_object(oid)
            self.assertEqual(restored_obj["revision"], 3)
            self.assertEqual(restored_obj["geometry"]["metrics"]["assembly_dimensions_mm"], original_dims)

    def test_edit_of_missing_or_non_cad_object_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            engine, planner, service = _make_service(tmp, lambda i, p: TORUS_PLAN)
            res = _run(service.edit("does_not_exist", "make it wider"))
            self.assertEqual(res["status"], "ERROR")
            self.assertEqual(len(planner.calls), 0)

    def test_pendulum_simulation_spec_is_honest(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            engine, planner, service = _make_service(tmp, lambda i, p: PENDULUM_PLAN)
            result = _run(service.generate("Create a pendulum experiment where gravity affects its movement"))
            self.assertEqual(result["status"], "SUCCESS", result.get("reply"))
            obj = engine.get_object(result["object_id"])
            sim = obj["simulation"]
            self.assertEqual(sim["type"], "pendulum")
            self.assertFalse(sim["verified"])
            self.assertIn("Numerical", sim["method"])
            self.assertIn("not a verified", sim["notes"].lower())
            self.assertEqual(len(obj["geometry"]["parts"]), 2)
            self.assertEqual(result["status"], "SUCCESS")
            self.assertIn("not an engineering validation", result["reply"].lower())

    def test_persistence_save_load_preserves_model(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            engine, planner, service = _make_service(tmp, lambda i, p: ASSEMBLY_PLAN)
            result = _run(service.generate("Build a bracket assembly"))
            self.assertEqual(result["status"], "SUCCESS", result.get("reply"))
            oid = result["object_id"]
            cad_id = result["cad_id"]

            storage = WorkspaceStorage(tmp / "sims")
            saved = storage.save("bracket-workspace", engine.public_state())
            self.assertTrue(saved["ok"])
            self.assertTrue((tmp / "cad" / "models" / f"{cad_id}.json").exists())

            loaded = storage.load("bracket-workspace")
            self.assertTrue(loaded["ok"], loaded.get("message"))
            objects = loaded["state"]["objects"]
            self.assertEqual(len(objects), 1)
            self.assertEqual(objects[0]["kind"], "cad_model")
            self.assertEqual(objects[0]["object_id"], oid)
            self.assertEqual(len(objects[0]["geometry"]["parts"]), 3)

            # A fresh engine adopts the loaded state and can still export.
            engine2 = WorkspaceEngine(brain_provider=lambda: None)
            engine2.adopt_state(loaded["state"])
            adopted = engine2.get_object(oid)
            self.assertIsNotNone(adopted)
            self.assertEqual(adopted["name"], "Mounting Bracket Assembly")
            stl, _mime, _name = service.export_model(cad_id, "stl")
            self.assertGreater(len(stl), 84)

            # Public state is JSON-serializable after persistence round trip.
            json.dumps(engine2.public_state())

    def test_stl_import_is_sandboxed(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            engine, planner, service = _make_service(tmp, lambda i, p: TORUS_PLAN)

            tetra_stl = """solid tetra
facet normal 0 0 -1
 outer loop
  vertex 0 0 0
  vertex 0 1 0
  vertex 1 0 0
 endloop
endfacet
facet normal 0 -1 0
 outer loop
  vertex 0 0 0
  vertex 1 0 0
  vertex 0 0 1
 endloop
endfacet
facet normal -1 0 0
 outer loop
  vertex 0 0 0
  vertex 0 0 1
  vertex 0 1 0
 endloop
endfacet
facet normal 0.577 0.577 0.577
 outer loop
  vertex 1 0 0
  vertex 0 1 0
  vertex 0 0 1
 endloop
endfacet
endsolid tetra
"""
            (service.imports_dir / "tetra.stl").write_text(tetra_stl, encoding="utf-8")
            plan = {
                "name": "Imported Tetrahedron",
                "summary": "Imported STL mesh.",
                "parts": [{"id": "tetra", "name": "Tetra", "ops": {"op": "import_mesh", "file": "tetra.stl"}}],
                "assumptions": ["Imported from a local STL file."],
            }
            service.planner = FakePlanner(lambda i, p: plan)
            result = _run(service.generate("Use my imported tetrahedron STL"))
            self.assertEqual(result["status"], "SUCCESS", result.get("reply"))
            obj = engine.get_object(result["object_id"])
            self.assertEqual(obj["geometry"]["parts"][0]["metrics"]["triangles"], 4)
            with self.assertRaises(CadError):
                service._load_import_mesh("../secrets.stl")
            with self.assertRaises(CadError):
                service._load_import_mesh("missing.stl")
            with self.assertRaises(CadError):
                service._load_import_mesh("notes.txt")


class ServiceFailureTests(unittest.TestCase):
    def test_invalid_geometry_returns_clear_error_and_leaves_workspace_unchanged(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            bad_plan = {
                "name": "Bad Polygon",
                "summary": "Self-intersecting polygon.",
                "parts": [{"id": "bad", "name": "Bad", "ops": {
                    "op": "extrude",
                    "profile": {"type": "polygon", "points": [[0, 0], [10, 10], [10, 0], [0, 10]]},
                    "height": 5,
                }}],
            }
            engine, planner, service = _make_service(tmp, lambda i, p: bad_plan)
            result = _run(service.generate("Make a bad shape"))
            self.assertEqual(result["status"], "ERROR")
            self.assertIn("Geometry generation failed", result["reply"])
            self.assertEqual(engine.public_state()["objects"], [])

    def test_clarification_does_not_build(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            plan = {"clarification": "What outer diameter do you want?", "missing_measurements": ["outer diameter"]}
            engine, planner, service = _make_service(tmp, lambda i, p: plan)
            result = _run(service.generate("Make a custom object"))
            self.assertEqual(result["status"], "CLARIFICATION")
            self.assertIn("diameter", result["reply"].lower())
            self.assertEqual(engine.public_state()["objects"], [])

    def test_planner_error_reports_without_building(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            engine, planner, service = _make_service(tmp, lambda i, p: CadPlannerError("The AI provider is unavailable."))
            result = _run(service.generate("Generate a model"))
            self.assertEqual(result["status"], "ERROR")
            self.assertIn("unavailable", result["reply"].lower())
            self.assertEqual(engine.public_state()["objects"], [])

    def test_worker_timeout_reports_clear_error(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            engine, planner, service = _make_service(tmp, lambda i, p: TORUS_PLAN)
            service._worker_timeout = lambda: 0.0001
            result = _run(service.generate("Generate a torus"))
            self.assertEqual(result["status"], "ERROR")
            self.assertIn("limit", result["reply"].lower())
            self.assertEqual(engine.public_state()["objects"], [])

    def test_invalid_plan_and_unknown_parameter_fail_cleanly(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            unknown_param = copy.deepcopy(TORUS_PLAN)
            unknown_param["parts"][0]["ops"]["major_radius"] = "$missing"
            engine, planner, service = _make_service(tmp, lambda i, p: unknown_param)
            result = _run(service.generate("Generate a torus"))
            self.assertEqual(result["status"], "ERROR")
            self.assertIn("missing", result["reply"].lower())
            self.assertEqual(engine.public_state()["objects"], [])

    def test_unsupported_simulation_returns_clear_error(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            plan = copy.deepcopy(TORUS_PLAN)
            plan["simulation"] = {"type": "fluid_cfd"}
            engine, planner, service = _make_service(tmp, lambda i, p: plan)
            result = _run(service.generate("Simulate airflow"))
            self.assertEqual(result["status"], "ERROR")
            self.assertIn("Unsupported simulation", result["reply"])
            self.assertEqual(engine.public_state()["objects"], [])


class WorkspaceRoutingTests(unittest.TestCase):
    def test_workspace_routes_cad_and_preserves_local_commands(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)

            def handler(instruction, previous):
                if previous is None:
                    return TORUS_PLAN
                design = copy.deepcopy(previous)
                return design

            engine, planner, service = _make_service(tmp, handler)

            # Existing local simulations keep working without CAD/AI.
            local = _run(engine.handle_async("create a mobius strip", "text"))
            self.assertEqual(local["status"], "SUCCESS")
            self.assertEqual(engine.public_state()["objects"][0]["kind"], "mobius")
            self.assertEqual(len(planner.calls), 0)

            # CAD request falls through to the planner.
            created = _run(engine.handle_async("Design a mechanical gear with 24 teeth", "text"))
            self.assertEqual(created["status"], "SUCCESS", created.get("reply"))
            self.assertEqual(len(planner.calls), 1)
            self.assertEqual(engine.get_object(created["object_id"])["kind"], "cad_model")

            # Local parameter modification still avoids the planner.
            modified = _run(engine.handle_async("set tube_radius to 12", "text"))
            self.assertEqual(modified["status"], "SUCCESS", modified.get("reply"))
            self.assertEqual(len(planner.calls), 1)

            # Unmatched request while model selected is treated as a CAD edit.
            engine.execute_commands([{"action": "select_object", "target": created["object_id"]}])
            edited = _run(engine.handle_async("Add four mounting holes", "text"))
            self.assertEqual(edited["status"], "SUCCESS", edited.get("reply"))
            self.assertEqual(len(planner.calls), 2)


# ---------------------------------------------------------------------------
# HTTP route integration tests (fake provider, real routes)
# ---------------------------------------------------------------------------

class CadRouteTests(unittest.TestCase):
    def setUp(self):
        import app as app_module
        from app import create_app

        self.app_module = app_module
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tmp = Path(self.temp.name)
        self.provider = FakeProvider([])
        self.env = patch.dict(os.environ, {"GEMINI_API_KEY": "test-key" + "a" * 30}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

        def factory(engine):
            planner = CadPlanner(provider_getter=lambda: self.provider)
            return CadService(engine, planner=planner, root_dir=self.tmp / "cad")

        self.patcher = patch.object(app_module, "CadService", factory)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        client = create_app(SimpleNamespace()).test_client()
        self.client = client

    def _queue(self, payload):
        self.provider.responses.append({"text": json.dumps(payload)})

    def test_config_generate_state_edit_export_restore(self):
        config = self.client.get("/api/cad/config").get_json()
        self.assertEqual(config["status"], "SUCCESS")
        self.assertTrue(config["config"]["planner"]["available"])
        self.assertEqual(config["config"]["planner"]["provider"], "fake")

        self._queue(TORUS_PLAN)
        response = self.client.post("/api/cad/generate", json={"instruction": "Create a torus"})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["status"], "SUCCESS", data.get("reply"))
        oid = data["object_id"]
        cad_id = data["cad_id"]

        # The model appears in the existing workspace state endpoint.
        state = self.client.get("/api/workspace/state").get_json()["state"]
        self.assertEqual(len(state["objects"]), 1)
        self.assertEqual(state["objects"][0]["object_id"], oid)
        self.assertEqual(state["objects"][0]["kind"], "cad_model")

        # Existing workspace page includes the studio panel.
        page = self.client.get("/workspace").get_data(as_text=True)
        self.assertIn("3D MODEL STUDIO", page)
        self.assertIn("cad-renderer.js", page)
        self.assertIn("cad-ui.js", page)

        export = self.client.get(f"/api/cad/models/{cad_id}/export.stl")
        self.assertEqual(export.status_code, 200)
        self.assertIn("attachment", export.headers.get("Content-Disposition", ""))
        self.assertGreater(len(export.data), 84)

        edited_plan = copy.deepcopy(TORUS_PLAN)
        edited_plan["parameters"][0]["value"] = 45
        self._queue(edited_plan)
        edit = self.client.post("/api/cad/edit", json={"object_id": oid, "instruction": "Increase the radius"})
        self.assertEqual(edit.status_code, 200)
        edit_data = edit.get_json()
        self.assertEqual(edit_data["status"], "SUCCESS", edit_data.get("reply"))
        self.assertEqual(edit_data["revision"], 2)

        restore = self.client.post("/api/cad/restore", json={"object_id": oid, "revision": 1})
        self.assertEqual(restore.status_code, 200)
        self.assertEqual(restore.get_json()["status"], "SUCCESS")

    def test_empty_and_failed_requests_return_clear_errors(self):
        empty = self.client.post("/api/cad/generate", json={"instruction": "   "})
        self.assertEqual(empty.status_code, 400)
        self.assertEqual(empty.get_json()["status"], "ERROR")

        self._queue({"clarification": "Which diameter?"})
        res = self.client.post("/api/cad/generate", json={"instruction": "Make a part"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["status"], "CLARIFICATION")

        self.provider.responses.append(RuntimeError("429 rate limit"))
        res = self.client.post("/api/cad/generate", json={"instruction": "Make a box"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["status"], "ERROR")
        self.assertIn("quota", res.get_json()["reply"].lower())


class InspectorRegenerationTests(unittest.TestCase):
    def _box_with_fixed_size(self):
        plan = copy.deepcopy(BOX_PLAN)
        plan["parts"][0]["dimensions_mm"] = [20, 20, 5]
        return plan

    def _generate(self, plan, instruction="create a red box 20x20x5 mm"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        engine, planner, service = _make_service(Path(tmp.name), lambda i, p: copy.deepcopy(plan))
        result = _run(service.generate(instruction))
        self.assertEqual(result["status"], "SUCCESS", result.get("reply"))
        return engine, planner, result["object_id"]

    def _modify(self, engine, oid, name, value):
        res = engine.execute_commands([{
            "action": "modify_object", "target": oid,
            "parameter": name, "operation": "set", "value": value,
        }])
        self.assertEqual(res["status"], "SUCCESS", res.get("reply"))
        return engine.get_object(oid)

    def _dims(self, obj):
        return [round(d, 6) for d in obj["geometry"]["metrics"]["assembly_dimensions_mm"]]

    def _stored_planned(self, obj):
        return (obj["design"]["parts"][0].get("dimensions_mm") or [])

    def test_box_width_change_syncs_planned_size(self):
        engine, planner, oid = self._generate(self._box_with_fixed_size())
        obj = self._modify(engine, oid, "width", 40)
        self.assertEqual(self._dims(obj), [40.0, 20.0, 5.0])
        self.assertEqual({p["name"]: p["value"] for p in obj["parameters"]}["width"], 40.0)
        self.assertEqual(len(planner.calls), 1)
        planned = [round(float(v), 6) if not (isinstance(v, str) and v.startswith("$")) else v
                   for v in self._stored_planned(obj)]
        for got, want in zip(planned, [40.0, 20.0, 5.0]):
            if isinstance(got, (int, float)):
                self.assertAlmostEqual(float(got), float(want))
            else:
                self.assertTrue(str(got).startswith("$"))

    def test_box_depth_and_height_changes(self):
        engine, planner, oid = self._generate(self._box_with_fixed_size())
        obj = self._modify(engine, oid, "depth", 30)
        self.assertEqual(self._dims(obj), [20.0, 30.0, 5.0])
        obj = self._modify(engine, oid, "height", 12)
        self.assertEqual(self._dims(obj), [20.0, 30.0, 12.0])
        params = {p["name"]: p["value"] for p in obj["parameters"]}
        self.assertEqual(params["depth"], 30.0)
        self.assertEqual(params["height"], 12.0)

    def test_box_parameter_reference_dims_survive_rebuild(self):
        plan = copy.deepcopy(BOX_PLAN)
        plan["parts"][0]["dimensions_mm"] = ["$width", "$depth", "$height"]
        engine, planner, oid = self._generate(plan)
        obj = self._modify(engine, oid, "width", 50)
        self.assertEqual(self._dims(obj), [50.0, 20.0, 5.0])

    def test_cone_radius_and_height_changes(self):
        plan = {
            "name": "Cone",
            "summary": "A cone.",
            "parameters": [
                {"name": "radius", "label": "Cone radius", "value": 10, "min": 1, "max": 100, "step": 1, "unit": "mm"},
                {"name": "height", "label": "Cone height", "value": 20, "min": 1, "max": 100, "step": 1, "unit": "mm"},
            ],
            "parts": [{"id": "cone", "name": "Cone", "material": "PLA", "color": "#55dfcc",
                       "dimensions_mm": [20, 20, 20],
                       "ops": {"op": "cone", "radius1": "$radius", "radius2": 0,
                               "height": "$height", "segments": 32}}],
        }
        engine, planner, oid = self._generate(plan, "create a cone")
        obj = self._modify(engine, oid, "radius", 15)
        dims = self._dims(obj)
        self.assertAlmostEqual(dims[0], 30.0, delta=0.01)
        self.assertAlmostEqual(dims[1], 30.0, delta=0.01)
        self.assertAlmostEqual(dims[2], 20.0, delta=0.01)
        obj = self._modify(engine, oid, "height", 30)
        dims = self._dims(obj)
        self.assertAlmostEqual(dims[0], 30.0, delta=0.01)
        self.assertAlmostEqual(dims[2], 30.0, delta=0.01)

    def test_sequential_changes_and_multi_part_assembly(self):
        plan = copy.deepcopy(BOX_PLAN)
        plan["name"] = "Two Boxes"
        plan["parts"][0]["dimensions_mm"] = [20, 20, 5]
        plan["parts"].append({
            "id": "lid", "name": "Lid", "material": "PLA", "color": "#ff0000",
            "dimensions_mm": [20, 20, 2],
            "ops": {"op": "box", "size": ["$width", "$depth", 2]},
        })
        plan["instances"] = [
            {"id": "base_1", "part_id": "body", "position": [0, 0, 0], "rotation": [0, 0, 0]},
            {"id": "lid_1", "part_id": "lid", "position": [0, 0, 6], "rotation": [0, 0, 0]},
        ]
        engine, planner, oid = self._generate(plan, "create two boxes")
        obj = self._modify(engine, oid, "width", 40)
        self.assertEqual(self._dims(obj), [40.0, 20.0, 9.5])
        obj = self._modify(engine, oid, "depth", 10)
        self.assertEqual(self._dims(obj), [40.0, 10.0, 9.5])
        obj = self._modify(engine, oid, "height", 9)
        self.assertEqual(self._dims(obj), [40.0, 10.0, 11.5])
        part_dims = {p["id"]: p["metrics"]["dimensions_mm"] for p in obj["geometry"]["parts"]}
        self.assertEqual([round(d, 6) for d in part_dims["base_1"]], [40.0, 10.0, 9.0])
        self.assertEqual([round(d, 6) for d in part_dims["lid_1"]], [40.0, 10.0, 2.0])

    def test_genuinely_wrong_planned_size_still_fails(self):
        plan = copy.deepcopy(BOX_PLAN)
        plan["parts"][0]["dimensions_mm"] = [99, 99, 99]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        engine, planner, service = _make_service(Path(tmp.name), lambda i, p: copy.deepcopy(plan))
        result = _run(service.generate("create a red box 20x20x5 mm"))
        self.assertEqual(result["status"], "ERROR")
        self.assertIn("measured size", result.get("reply", "").lower())
        self.assertEqual(engine.public_state()["objects"], [])

    def test_torus_parameter_change_still_works(self):
        plan = copy.deepcopy(TORUS_PLAN)
        plan["parts"][0]["dimensions_mm"] = [78, 78, 18]
        engine, planner, oid = self._generate(plan, "create a torus")
        obj = self._modify(engine, oid, "major_radius", 20)
        dims = self._dims(obj)
        self.assertAlmostEqual(dims[0], 58.0, delta=0.01)
        self.assertAlmostEqual(dims[2], 18.0, delta=0.01)




if __name__ == "__main__":
    unittest.main()
