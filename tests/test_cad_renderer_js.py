"""JavaScript harness tests for the interactive CAD viewer (`cad-renderer.js`).

Runs the shipped renderer in a Node VM with a minimal Three.js stub, verifying
part selection / hide / isolate / explode / reassemble and the local numerical
viewer simulations (pendulum, orbit, gear train, spring, spin) including their
response to parameter changes and timeline reset/pause.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

from core.cad_geometry import evaluate_ops


_HARNESS = r"""
const vm = require('vm');
const fs = require('fs');
const path = require('path');

class V3 {
  constructor(x, y, z) { this.x = x || 0; this.y = y || 0; this.z = z || 0; }
  set(x, y, z) { this.x = x; this.y = y; this.z = z; return this; }
  copy(v) { this.x = v.x; this.y = v.y; this.z = v.z; return this; }
  clone() { return new V3(this.x, this.y, this.z); }
  add(v) { this.x += v.x; this.y += v.y; this.z += v.z; return this; }
  sub(v) { this.x -= v.x; this.y -= v.y; this.z -= v.z; return this; }
  addScaledVector(v, s) { this.x += v.x * s; this.y += v.y * s; this.z += v.z * s; return this; }
  multiplyScalar(s) { this.x *= s; this.y *= s; this.z *= s; return this; }
  setScalar(s) { this.x = this.y = this.z = s; return this; }
  length() { return Math.sqrt(this.x * this.x + this.y * this.y + this.z * this.z); }
  normalize() { const l = this.length() || 1; return this.multiplyScalar(1 / l); }
}
class Euler {
  constructor() { this.x = 0; this.y = 0; this.z = 0; this.order = 'XYZ'; }
  set(x, y, z) { this.x = x; this.y = y; this.z = z; return this; }
}
class Color {
  constructor(value) { this.value = 0; this.set(value); }
  set(value) {
    if (typeof value === 'number') this.value = value;
    else if (typeof value === 'string') this.value = parseInt(value.replace('#', ''), 16) || 0;
    else if (value && value.value !== undefined) this.value = value.value;
    return this;
  }
  clone() { return new Color(this.value); }
  copy(c) { this.value = c.value; return this; }
  setHex(v) { this.value = v; return this; }
}
class Group {
  constructor() {
    this.children = []; this.position = new V3(); this.rotation = new Euler();
    this.scale = new V3(1, 1, 1); this.userData = {}; this.visible = true; this.name = '';
  }
  add(c) { this.children.push(c); return this; }
  remove(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); return this; }
  traverse(fn) { fn(this); this.children.forEach(c => c.traverse && c.traverse(fn)); }
}
class Mesh extends Group {
  constructor(geometry, material) { super(); this.geometry = geometry; this.material = material; this.isMesh = true; }
}
class Material {
  constructor(opts) {
    Object.assign(this, { opacity: 1 }, opts || {});
    this.color = (this.color instanceof Color) ? this.color : new Color(this.color === undefined ? 0xffffff : this.color);
  }
}
class BufferGeometry {
  constructor() { this.attributes = {}; this.index = null; }
  setAttribute(name, attr) { this.attributes[name] = attr; return this; }
  setIndex(index) { this.index = index; return this; }
  computeVertexNormals() { this.normals = true; return this; }
}
function Float32BufferAttribute(array, size) { this.array = array; this.itemSize = size; }

const THREE = {
  Group, Mesh, MeshBasicMaterial: Material, Color, Vector3: V3, BufferGeometry,
  Float32BufferAttribute, DoubleSide: 2,
};

const base = path.resolve('static/js/workspace');
const sandbox = {
  THREE, Math, Number, String, Array, Object, JSON, Set, Map, console,
  Float32Array, Uint16Array, Uint32Array, parseInt, parseFloat, isFinite, isNaN,
  performance: { now: () => Date.now() },
  document: { getElementById: () => null, addEventListener: () => {} },
  window: {},
};
sandbox.window = sandbox;
let currentGroup = null;
sandbox.WSRenderer = { getObjectGroup: () => currentGroup, focusObject: () => {} };
sandbox.WSCadUI = { renderSelection: () => { sandbox.__uiNotify = (sandbox.__uiNotify || 0) + 1; } };
sandbox.WSSims = { register: (kind, def) => { sandbox.__builder = def.build; sandbox.__kind = kind; } };

const ctx = vm.createContext(sandbox);
new vm.Script(fs.readFileSync(path.join(base, 'cad-renderer.js'), 'utf8'), { filename: 'cad-renderer.js' }).runInContext(ctx);

const objects = JSON.parse(process.env.CAD_TEST_OBJECTS);
const results = {};

function stateAt(elapsed, opts) {
  return Object.assign({ time: { playing: true, speed: 1, elapsed: elapsed, reversed: false }, animation: { enabled: true } }, opts || {});
}
function runFrames(group, frames, dt, elapsedOffset) {
  let elapsed = elapsedOffset || 0;
  for (let i = 0; i < frames; i++) {
    elapsed += dt;
    group.userData.animate(stateAt(elapsed), dt);
  }
  return elapsed;
}

results.kind = sandbox.__kind;

// 1. Pendulum physics, reset, pause, parameter sensitivity.
{
  const g = sandbox.__builder(objects.pendulum);
  currentGroup = g;
  const cad = g.userData.cad;
  const pivot = cad.simState.pivotGroup;
  const initial = cad.simState.theta;
  const earth = runFrames(g, 40, 1 / 60);
  const thetaEarth = pivot.rotation.y;
  const plot = g.userData.plot();
  // Pause: no further movement.
  g.userData.animate(stateAt(earth + 1 / 60, { time: { playing: false, speed: 1, elapsed: earth + 1 / 60 } }), 1 / 60);
  const pausedTheta = pivot.rotation.y;
  // Timeline reset returns to the initial angle.
  g.userData.animate(stateAt(0, { time: { playing: false, speed: 1, elapsed: 0 } }), 1 / 60);
  const resetTheta = pivot.rotation.y;

  const gMars = sandbox.__builder(objects.pendulumMars);
  runFrames(gMars, 40, 1 / 60);
  const thetaMars = gMars.userData.cad.simState.pivotGroup.rotation.y;

  const gShort = sandbox.__builder(objects.pendulumShort);
  runFrames(gShort, 40, 1 / 60);
  const thetaShort = gShort.userData.cad.simState.pivotGroup.rotation.y;

  results.pendulum = {
    initial, thetaEarth, pausedTheta, resetTheta, thetaMars, thetaShort,
    plotCaption: plot && plot.caption, plotPoints: plot && plot.series[0].points.length,
    parts: cad.parts.length,
  };
}

// 2. Assembly view controls and explode/reassemble.
{
  const g = sandbox.__builder(objects.assembly);
  currentGroup = g;
  const cad = g.userData.cad;
  const ids = cad.parts.map(p => p.id);
  sandbox.WSCad.selectPart('asm', 'post');
  const selectedOpacity = cad.parts.find(p => p.id === 'post').material.opacity;
  const otherOpacity = cad.parts.find(p => p.id === 'base').material.opacity;
  sandbox.WSCad.hidePart('asm', 'cap');
  const capVisible = cad.parts.find(p => p.id === 'cap').node.visible;
  sandbox.WSCad.isolatePart('asm', 'base');
  const visibleWhenIsolated = cad.parts.map(p => [p.id, p.node.visible]);
  sandbox.WSCad.showAll('asm');
  const visibleAfterShowAll = cad.parts.map(p => [p.id, p.node.visible]);
  const beforeExplode = cad.parts.map(p => p.node.position.clone());
  sandbox.WSCad.toggleExplode('asm');
  runFrames(g, 90, 1 / 60);
  const exploded = sandbox.WSCad.isExploded('asm');
  const afterExplode = cad.parts.map(p => p.node.position.clone());
  const moved = cad.parts.map((p, i) => afterExplode[i].sub(beforeExplode[i]).length());
  sandbox.WSCad.toggleExplode('asm');
  runFrames(g, 140, 1 / 60);
  const afterReassemble = cad.parts.map((p, i) => p.node.position.clone().sub(beforeExplode[i]).length());
  const view = sandbox.WSCad.getView('asm');
  results.assembly = {
    ids, selectedOpacity, otherOpacity, capVisible, visibleWhenIsolated, visibleAfterShowAll,
    exploded, moved, afterReassemble, view, uiNotify: sandbox.__uiNotify,
  };
}

// 3. Orbit simulation.
{
  const g = sandbox.__builder(objects.orbit);
  currentGroup = g;
  const cad = g.userData.cad;
  const body = cad.parts.find(p => p.id === 'planet1');
  runFrames(g, 30, 1 / 60);
  const t = cad.simState.simTime;
  const expected = [50 * Math.cos(1.0 * t), 50 * Math.sin(1.0 * t)];
  results.orbit = {
    x: body.node.position.x, y: body.node.position.y, z: body.node.position.z,
    expectedX: expected[0], expectedY: expected[1],
    moved: Math.hypot(body.node.position.x - 50, body.node.position.y) > 0.01,
  };
}

// 4. Gear train simulation.
{
  const g = sandbox.__builder(objects.gears);
  currentGroup = g;
  const cad = g.userData.cad;
  runFrames(g, 30, 1 / 60);
  const g1 = cad.parts.find(p => p.id === 'gear1');
  const g2 = cad.parts.find(p => p.id === 'gear2');
  results.gears = { r1: g1.node.rotation.z, r2: g2.node.rotation.z };
}

// 5. Spring simulation.
{
  const g = sandbox.__builder(objects.spring);
  currentGroup = g;
  const cad = g.userData.cad;
  const mass = cad.parts.find(p => p.id === 'mass');
  const homeZ = mass.node.position.z;
  const z0 = [];
  for (let i = 0; i < 30; i++) { g.userData.animate(stateAt(i / 60), 1 / 60); z0.push(mass.node.position.z); }
  const maxOffset = Math.max(...z0.map(z => Math.abs(z - homeZ)));
  results.spring = { homeZ, maxOffset, endZ: mass.node.position.z };
}

// 6. Spin simulation with target and all targets.
{
  const g = sandbox.__builder(objects.spin);
  currentGroup = g;
  runFrames(g, 30, 1 / 60);
  const cad = g.userData.cad;
  const rotor = cad.parts.find(p => p.id === 'rotor');
  results.spin = { rz: rotor.node.rotation.z, hostZ: cad.simHost.rotation.z };
}

// 7. Static model (no simulation) does not move.
{
  const g = sandbox.__builder(objects.staticModel);
  currentGroup = g;
  const cad = g.userData.cad;
  const before = cad.parts.map(p => p.node.position.clone());
  runFrames(g, 30, 1 / 60);
  const moved = cad.parts.map((p, i) => p.node.position.clone().sub(before[i]).length());
  results.staticModel = { moved, plot: g.userData.plot === null || g.userData.plot === undefined };
}

process.stdout.write('CADHARNESS:' + JSON.stringify(results));
process.exit(0);
"""


def _box_part(part_id, name="Part", position=(0, 0, 0), rotation=(0, 0, 0), size=(10, 10, 10), color="#55dfcc"):
    mesh, metrics, errors, _warnings = evaluate_ops({"op": "box", "size": list(size)}, {})
    assert not errors
    return {
        "id": part_id, "name": name, "material": "PLA", "color": color,
        "vertices": mesh["vertices"], "faces": mesh["faces"],
        "position": list(position), "rotation": list(rotation),
        "metrics": metrics, "part_id": part_id,
    }


def _cad_object(cad_id, parts, simulation=None, parameters=None):
    xs, ys, zs = [], [], []
    for part in parts:
        pos = part["position"]
        for v in part["vertices"]:
            xs.append(v[0] + pos[0]); ys.append(v[1] + pos[1]); zs.append(v[2] + pos[2])
    bounds_min = [min(xs), min(ys), min(zs)]
    bounds_max = [max(xs), max(ys), max(zs)]
    total_tris = sum(len(p["faces"]) for p in parts)
    return {
        "object_id": cad_id, "cad_id": cad_id, "kind": "cad_model", "name": cad_id,
        "parameters": parameters or [],
        "simulation": simulation or {"type": "none"},
        "geometry": {
            "parts": parts,
            "metrics": {
                "bounds_min": bounds_min, "bounds_max": bounds_max,
                "triangles": total_tris, "unique_parts": len(parts),
                "assembly_dimensions_mm": [bounds_max[i] - bounds_min[i] for i in range(3)],
            },
        },
    }


def _pendulum_object(cad_id, length_mm=1000.0, gravity=9.81, angle=30.0, damping=0.0):
    parts = [
        _box_part("rod", "Rod", size=(10, 10, 100)),
        _box_part("bob", "Bob", position=(0, 0, -100), size=(12, 12, 12)),
    ]
    params = [
        {"name": "length", "value": length_mm, "unit": "mm"},
        {"name": "gravity", "value": gravity, "unit": "m/s^2"},
        {"name": "angle", "value": angle, "unit": "deg"},
        {"name": "damping", "value": damping, "unit": "1/s"},
    ]
    simulation = {
        "type": "pendulum", "pivot": [0, 0, 0], "axis": "y", "parts": ["rod", "bob"],
        "length": "$length", "gravity": "$gravity", "angle": "$angle", "damping": "$damping",
    }
    return _cad_object(cad_id, parts, simulation, params)


def _build_objects():
    assembly_parts = [
        _box_part("base", "Base", position=(0, 0, 0)),
        _box_part("post", "Post", position=(0, 0, 20)),
        _box_part("cap", "Cap", position=(0, 0, 40)),
    ]
    orbit_parts = [
        _box_part("sun", "Sun", position=(0, 0, 0)),
        _box_part("planet1", "Planet 1", position=(50, 0, 0)),
    ]
    gear_parts = [
        _box_part("gear1", "Gear 1", position=(-12, 0, 0)),
        _box_part("gear2", "Gear 2", position=(12, 0, 0)),
    ]
    return {
        "pendulum": _pendulum_object("pend"),
        "pendulumMars": _pendulum_object("pend_mars", gravity=3.71),
        "pendulumShort": _pendulum_object("pend_short", length_mm=500.0),
        "assembly": _cad_object("asm", assembly_parts),
        "orbit": _cad_object("orb", orbit_parts, {
            "type": "orbit", "axis": "z",
            "bodies": [{"id": "planet1", "radius": 50, "speed": 1.0, "phase": 0}],
        }),
        "gears": _cad_object("gears", gear_parts, {
            "type": "gear_train", "axis": "z",
            "gears": [{"id": "gear1", "speed": 1.0}, {"id": "gear2", "speed": -1.0}],
        }),
        "spring": _cad_object("spring", [_box_part("mass", "Mass", position=(0, 0, 0))], {
            "type": "spring", "part": "mass", "axis": "z", "amplitude": 10, "stiffness": 10, "mass": 1, "damping": 0,
        }, [{"name": "amplitude", "value": 10, "unit": "mm"}]),
        "spin": _cad_object("spin", [_box_part("rotor", "Rotor")], {
            "type": "spin", "axis": "z", "speed": 2.0, "target": "rotor",
        }),
        "staticModel": _cad_object("static", [_box_part("only", "Only")]),
    }


@unittest.skipUnless(shutil.which("node"), "node is required for the CAD renderer JS harness")
class CadRendererJsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        env = dict(os.environ, CAD_TEST_OBJECTS=json.dumps(_build_objects()))
        proc = subprocess.run(["node", "-e", _HARNESS], cwd=str(Path(__file__).resolve().parents[1]),
                              env=env, capture_output=True, text=True, timeout=60)
        if proc.returncode != 0 or "CADHARNESS:" not in proc.stdout:
            raise AssertionError(f"CAD JS harness failed: {proc.stdout} {proc.stderr}")
        marker = "CADHARNESS:" + proc.stdout.split("CADHARNESS:", 1)[1]
        cls.data = json.loads(marker[len("CADHARNESS:"):])

    def test_registered_for_cad_model(self):
        self.assertEqual(self.data["kind"], "cad_model")

    def test_pendulum_simulation_reacts_to_parameters(self):
        p = self.data["pendulum"]
        self.assertEqual(p["parts"], 2)
        self.assertAlmostEqual(p["initial"], 30 * 3.141592653589793 / 180, places=5)
        # Gravity pulls the bob back from 30 degrees within 40 frames (0.67 s).
        self.assertLess(p["thetaEarth"], p["initial"])
        self.assertGreater(p["thetaEarth"], -p["initial"])
        # Pause freezes the angle; the timeline reset restores the initial angle.
        self.assertAlmostEqual(p["pausedTheta"], p["thetaEarth"], places=9)
        self.assertAlmostEqual(p["resetTheta"], p["initial"], places=5)
        # Lower gravity (Mars) and shorter length give different motion.
        self.assertNotAlmostEqual(p["thetaMars"], p["thetaEarth"], places=4)
        self.assertNotAlmostEqual(p["thetaShort"], p["thetaEarth"], places=4)
        self.assertGreater(p["thetaMars"], p["thetaEarth"])  # Mars falls slower => angle stays larger
        self.assertIn("not an engineering validation", p["plotCaption"])
        self.assertGreater(p["plotPoints"], 0)

    def test_selection_hide_isolate_and_explode(self):
        a = self.data["assembly"]
        self.assertEqual(a["ids"], ["base", "post", "cap"])
        self.assertAlmostEqual(a["selectedOpacity"], 0.88)
        self.assertAlmostEqual(a["otherOpacity"], 0.5)
        self.assertFalse(a["capVisible"])
        self.assertEqual(a["visibleWhenIsolated"], [["base", True], ["post", False], ["cap", False]])
        self.assertEqual(a["visibleAfterShowAll"], [["base", True], ["post", True], ["cap", True]])
        self.assertTrue(a["exploded"])
        self.assertTrue(all(d > 0.05 for d in a["moved"]), a["moved"])
        self.assertTrue(all(d < 0.01 for d in a["afterReassemble"]), a["afterReassemble"])
        self.assertEqual(a["view"]["hidden"], [])
        self.assertFalse(a["view"]["exploded"])
        self.assertEqual(a["view"]["parts"], ["base", "post", "cap"])
        self.assertGreater(a["uiNotify"], 0)

    def test_orbit_gear_spring_spin_simulations(self):
        orbit = self.data["orbit"]
        self.assertAlmostEqual(orbit["x"], orbit["expectedX"], places=6)
        self.assertAlmostEqual(orbit["y"], orbit["expectedY"], places=6)
        self.assertTrue(orbit["moved"])

        gears = self.data["gears"]
        self.assertGreater(gears["r1"], 0.1)
        self.assertLess(gears["r2"], -0.1)
        self.assertAlmostEqual(gears["r1"], -gears["r2"], places=6)

        spring = self.data["spring"]
        self.assertGreater(spring["maxOffset"], 1.0)
        self.assertLessEqual(spring["maxOffset"], 10.01)

        spin = self.data["spin"]
        self.assertAlmostEqual(spin["rz"], 2.0 * sum(1 / 60 for _ in range(30)), places=5)

    def test_static_model_stays_put(self):
        static = self.data["staticModel"]
        self.assertTrue(all(d < 1e-9 for d in static["moved"]))
        self.assertTrue(static["plot"])


if __name__ == "__main__":
    unittest.main()
