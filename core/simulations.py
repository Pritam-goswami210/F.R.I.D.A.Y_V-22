"""F.R.I.D.A.Y. WORKSPACE — simulation registry.

Structured, serializable simulation definitions. The Gemini interpreter and
the frontend both speak this schema; the frontend renderer interprets it
locally, so a parameter change never needs an AI round-trip.

Everything here is plain data (dicts/numbers/strings): safe to serialize to
JSON for save/load, and safe to validate field-by-field on the way in. No
arbitrary code is stored or executed — the frontend renders predefined
simulation *types* and only the parameters vary.
"""

from __future__ import annotations

import copy
from typing import Any, Callable


class SimulationRegistry:
    """Name -> factory registry for structured simulation definitions."""

    _factories: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {}

    @classmethod
    def register(cls, name: str):
        def decorator(factory: Callable[[dict[str, Any]], dict[str, Any]]):
            cls._factories[name] = factory
            return factory
        return decorator

    @classmethod
    def create(cls, name: str, overrides: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Build a fresh simulation definition, optionally overriding params."""
        factory = cls._factories.get(name)
        if factory is None:
            return None
        sim = factory(overrides or {})
        sim.setdefault("object_id", f"{name}_001")
        return sim

    @classmethod
    def available(cls) -> list[str]:
        return sorted(cls._factories.keys())

    @classmethod
    def has(cls, name: str) -> bool:
        return name in cls._factories


def _param(name: str, label: str, value: float, minimum: float, maximum: float,
           step: float = 0.1, unit: str = "") -> dict[str, Any]:
    return {"name": name, "label": label, "value": value,
            "min": minimum, "max": maximum, "step": step, "unit": unit}


def _finalize(sim: dict[str, Any]) -> dict[str, Any]:
    """Apply overrides and clamp parameter values into range."""
    overrides = sim.pop("_overrides", None) or {}
    for key, value in overrides.items():
        if key == "params" and isinstance(value, dict):
            for pname, pvalue in value.items():
                for param in sim.get("parameters", []):
                    if param["name"] == pname:
                        try:
                            param["value"] = type(param["value"])(pvalue)
                        except (TypeError, ValueError):
                            try:
                                param["value"] = float(pvalue)
                            except (TypeError, ValueError):
                                pass
        else:
            sim[key] = value
    for param in sim.get("parameters", []):
        try:
            param["value"] = min(max(param["value"], param["min"]), param["max"])
        except (TypeError, ValueError):
            pass
    return sim


def _rebuild(sim_name: str, params: dict[str, Any],
             overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Create a simulation fresh with the given parameter values."""
    fresh = SimulationRegistry.create(sim_name, None)
    if fresh is None:
        raise ValueError(f"Unknown simulation type: {sim_name}")
    # Some kinds (e.g. the turbine) have components instead of numeric params.
    existing = fresh.get("parameters") or []
    merged = {param["name"]: params.get(param["name"], param["value"])
              for param in existing}
    return SimulationRegistry.create(sim_name, {**(overrides or {}), "params": merged})


# ---------------------------------------------------------------------------
# MATHEMATICS
# ---------------------------------------------------------------------------

@SimulationRegistry.register("mobius")
def _mobius(overrides: dict[str, Any]) -> dict[str, Any]:
    """Möbius strip with twist parameter; twist=0.5 turns is the classic shape."""
    sim = {
        "type": "parametric_surface",
        "category": "mathematics",
        "name": "Möbius Strip",
        "kind": "mobius",
        "description": "A non-orientable surface with a half twist: it has exactly one side and one boundary edge.",
        "parameters": [
            _param("radius", "Radius R", 3.0, 0.5, 10.0, 0.1),
            _param("width", "Width", 1.0, 0.1, 5.0, 0.1),
            _param("twist", "Twist (turns)", 0.5, 0.0, 5.0, 0.05),
            _param("resolution", "Resolution", 120, 16, 400, 8),
        ],
        "equations": [
            "x(u,v) = (R + v·cos(t·u)) · cos(u)",
            "y(u,v) = (R + v·cos(t·u)) · sin(u)",
            "z(u,v) = v·sin(t·u)",
            "t = twist · π   (classic half twist: twist = 0.5)",
        ],
        "animation": {"enabled": True, "mode": "spin", "speed": 0.2},
        "visualization": {"surface": True, "wireframe": True, "normals": False,
                          "grid": True, "axes": True, "labels": True, "vectors": False},
        "layers": ["surface", "wireframe", "normals", "grid", "axes", "labels"],
        "_overrides": overrides,
    }
    return _finalize(sim)


@SimulationRegistry.register("torus")
def _torus(overrides: dict[str, Any]) -> dict[str, Any]:
    sim = {
        "type": "parametric_surface",
        "category": "mathematics",
        "name": "Torus",
        "kind": "torus",
        "description": "The standard embedded torus: a circle of radius r swept around an axis at distance R.",
        "parameters": [
            _param("R", "Major radius R", 2.0, 0.5, 8.0, 0.1),
            _param("r", "Minor radius r", 0.6, 0.1, 3.0, 0.1),
            _param("resolution", "Resolution", 96, 16, 300, 8),
        ],
        "equations": [
            "x(u,v) = (R + r·cos(v)) · cos(u)",
            "y(u,v) = (R + r·cos(v)) · sin(u)",
            "z(u,v) = r·sin(v)",
        ],
        "animation": {"enabled": True, "mode": "spin", "speed": 0.15},
        "visualization": {"surface": True, "wireframe": True, "normals": False,
                          "grid": True, "axes": True, "labels": True, "vectors": False},
        "layers": ["surface", "wireframe", "normals", "grid", "axes", "labels"],
        "_overrides": overrides,
    }
    return _finalize(sim)


@SimulationRegistry.register("saddle")
def _saddle(overrides: dict[str, Any]) -> dict[str, Any]:
    """z = k·(x² − y²) surface — the hyperbolic paraboloid."""
    sim = {
        "type": "parametric_surface",
        "category": "mathematics",
        "name": "Saddle Surface",
        "kind": "saddle",
        "description": "z = k·(x² − y²) — the canonical hyperbolic paraboloid with a saddle point at the origin.",
        "parameters": [
            _param("curvature", "Curvature k", 0.25, 0.05, 2.0, 0.05),
            _param("extent", "Extent", 2.0, 0.5, 6.0, 0.1),
            _param("resolution", "Resolution", 80, 16, 300, 8),
        ],
        "equations": ["z = k·(x² − y²)"],
        "animation": {"enabled": True, "mode": "spin", "speed": 0.12},
        "visualization": {"surface": True, "wireframe": True, "normals": False,
                          "grid": True, "axes": True, "labels": True, "vectors": False},
        "layers": ["surface", "wireframe", "normals", "grid", "axes", "labels"],
        "_overrides": overrides,
    }
    return _finalize(sim)


@SimulationRegistry.register("vector_field")
def _vector_field(overrides: dict[str, Any]) -> dict[str, Any]:
    """3D vector field with animated flow particles.

    Field kinds: radial (F = r̂), rotational (F = ẑ×r̂), swirl (radial+rotational).
    """
    sim = {
        "type": "vector_field",
        "category": "mathematics",
        "name": "Vector Field",
        "kind": "vector_field",
        "description": "A 3D vector field sampled on a lattice with animated flow particles tracing the field lines.",
        "parameters": [
            _param("density", "Grid density", 6, 3, 12, 1),
            _param("scale", "Vector scale", 0.5, 0.1, 2.0, 0.05),
            _param("particles", "Flow particles", 300, 50, 1500, 50),
        ],
        "field": "swirl",
        "equations": [
            "radial:     F(x,y,z) = (x, y, z)/|r|",
            "rotational: F(x,y,z) = (−y, x, 0)",
            "swirl:      F(x,y,z) = ½(x−y, x+y, 0)/|r|",
        ],
        "animation": {"enabled": True, "mode": "flow", "speed": 0.4},
        "visualization": {"surface": False, "wireframe": False, "vectors": True,
                          "grid": True, "axes": True, "labels": True},
        "layers": ["vectors", "flow", "grid", "axes", "labels"],
        "_overrides": overrides,
    }
    return _finalize(sim)


# ---------------------------------------------------------------------------
# PHYSICS
# ---------------------------------------------------------------------------

@SimulationRegistry.register("projectile")
def _projectile(overrides: dict[str, Any]) -> dict[str, Any]:
    """Closed-form projectile motion with a live numeric step simulation."""
    sim = {
        "type": "projectile",
        "category": "physics",
        "name": "Projectile Motion",
        "kind": "projectile",
        "description": "Ballistic trajectory under constant gravity with optional linear drag, integrated numerically.",
        "parameters": [
            _param("initial_speed", "Initial speed v₀", 25.0, 1.0, 100.0, 1.0, "m/s"),
            _param("angle", "Launch angle θ", 45.0, 5.0, 85.0, 1.0, "°"),
            _param("gravity", "Gravity g", 9.81, 0.5, 30.0, 0.01, "m/s²"),
            _param("drag", "Linear drag", 0.0, 0.0, 2.0, 0.01, "1/s"),
        ],
        "equations": [
            "x(t) = v₀·cos(θ)·t",
            "y(t) = v₀·sin(θ)·t − ½g·t²",
            "Range = v₀²·sin(2θ)/g   (no drag)",
            "Apex = v₀²·sin²θ/(2g)",
        ],
        "animation": {"enabled": True, "mode": "timeline", "speed": 1.0},
        "visualization": {"surface": False, "wireframe": False, "vectors": True,
                          "grid": True, "axes": True, "labels": True, "trajectory": True},
        "layers": ["trajectory", "vectors", "grid", "axes", "labels"],
        "_overrides": overrides,
    }
    return _finalize(sim)


@SimulationRegistry.register("pendulum")
def _pendulum(overrides: dict[str, Any]) -> dict[str, Any]:
    """Double pendulum integrated with RK4 on the full Lagrangian equations."""
    sim = {
        "type": "pendulum",
        "category": "physics",
        "name": "Double Pendulum",
        "kind": "pendulum",
        "description": "Two coupled rigid pendulums integrated with RK4 — the textbook chaotic system.",
        "parameters": [
            _param("l1", "Length L₁", 1.0, 0.2, 3.0, 0.05, "m"),
            _param("l2", "Length L₂", 1.0, 0.2, 3.0, 0.05, "m"),
            _param("m1", "Mass m₁", 1.0, 0.1, 10.0, 0.1, "kg"),
            _param("m2", "Mass m₂", 1.0, 0.1, 10.0, 0.1, "kg"),
            _param("gravity", "Gravity g", 9.81, 0.5, 30.0, 0.01, "m/s²"),
            _param("theta1", "θ₁ initial", 2.094, 0.1, 3.14, 0.01, "rad"),
            _param("theta2", "θ₂ initial", 2.792, 0.1, 3.14, 0.01, "rad"),
        ],
        "equations": [
            "θ̈₁ = [−g(2m₁+m₂)sinθ₁ − m₂g·sin(θ₁−2θ₂) − 2sin(θ₁−θ₂)·m₂·(θ̇₂²L₂+θ̇₁²L₁cos(θ₁−θ₂))] / [L₁(2m₁+m₂−m₂cos(2θ₁−2θ₂))]",
            "θ̈₂ = [2sin(θ₁−θ₂)·(θ̇₁²L₁(m₁+m₂) + g(m₁+m₂)cosθ₁ + θ̇₂²L₂m₂cos(θ₁−θ₂))] / [L₂(2m₁+m₂−m₂cos(2θ₁−2θ₂))]",
        ],
        "animation": {"enabled": True, "mode": "timeline", "speed": 1.0},
        "visualization": {"surface": False, "wireframe": False, "vectors": True,
                          "grid": True, "axes": False, "labels": True, "trajectory": True},
        "layers": ["trajectory", "vectors", "grid", "labels"],
        "_overrides": overrides,
    }
    return _finalize(sim)


# ---------------------------------------------------------------------------
# ENGINEERING
# ---------------------------------------------------------------------------

@SimulationRegistry.register("gear_assembly")
def _gear_assembly(overrides: dict[str, Any]) -> dict[str, Any]:
    """Procedural gear pair: two spur gears in mesh, rotating in sync."""
    sim = {
        "type": "gear_assembly",
        "category": "engineering",
        "name": "Gear Assembly",
        "kind": "gear_assembly",
        "description": "A simplified spur-gear pair in mesh. Conceptual geometry for mechanism study — not a validated engineering drawing.",
        "parameters": [
            _param("teeth1", "Teeth (driver)", 20, 6, 60, 1),
            _param("teeth2", "Teeth (driven)", 12, 6, 60, 1),
            _param("module", "Module", 0.25, 0.05, 1.0, 0.05),
            _param("speed", "Drive speed", 0.8, 0.0, 4.0, 0.05, "rad/s"),
        ],
        "equations": [
            "ω₂ = ω₁ · N₁/N₂",
            "Center distance a = m·(N₁+N₂)/2",
            "Pitch radius r = m·N/2",
        ],
        "animation": {"enabled": True, "mode": "spin", "speed": 0.8},
        "visualization": {"surface": True, "wireframe": True, "grid": True,
                          "axes": True, "labels": True},
        "layers": ["surface", "wireframe", "grid", "axes", "labels"],
        "_overrides": overrides,
    }
    return _finalize(sim)


@SimulationRegistry.register("turbine")
def _turbine(overrides: dict[str, Any]) -> dict[str, Any]:
    """Simplified axial turbine: casing, shaft, rotor discs with blades, stator disc."""
    sim = {
        "type": "turbine",
        "category": "engineering",
        "name": "Axial Turbine (Conceptual)",
        "kind": "turbine",
        "description": "A simplified axial turbine: casing, shaft, rotor discs with blades, and a stator row. Conceptual model — flow and pressure layers are illustrative, not CFD results.",
        "components": [
            {"id": "casing", "label": "Casing"},
            {"id": "shaft", "label": "Shaft"},
            {"id": "rotor", "label": "Rotor Discs"},
            {"id": "stator", "label": "Stator"},
        ],
        "equations": ["Euler turbine equation: Δh = U·Δc_θ (conceptual)"],
        "animation": {"enabled": True, "mode": "spin", "speed": 0.6},
        "visualization": {"surface": True, "wireframe": True, "grid": True,
                          "axes": True, "labels": True},
        "layers": ["surface", "wireframe", "grid", "axes", "labels", "housing",
                   "internals", "flow"],
        "conceptual_model": True,
        "_overrides": overrides,
    }
    return _finalize(sim)


@SimulationRegistry.register("orbital")
def _orbital(overrides: dict[str, Any]) -> dict[str, Any]:
    """Simplified two-body circular orbit: a Sun sphere and an orbiting Earth.

    This is a kinematic circular-orbit animation, not a gravitational n-body
    integration. The label and assumptions state that limit explicitly.
    """
    sim = {
        "type": "orbital",
        "category": "physics",
        "name": "Sun-Earth Orbit (Simplified)",
        "kind": "orbital",
        "description": (
            "A simplified two-body circular orbit: a central sphere represents the Sun "
            "and a smaller sphere representing Earth moves continuously around it at constant "
            "angular speed. This is a kinematic circular-orbit demonstration, not a "
            "physically accurate gravitational n-body simulation."
        ),
        "parameters": [
            _param("sun_radius", "Sun radius", 1.0, 0.2, 4.0, 0.1),
            _param("earth_radius", "Earth radius", 0.3, 0.05, 2.0, 0.05),
            _param("orbit_radius", "Orbital radius", 4.0, 1.0, 12.0, 0.1),
            _param("orbital_speed", "Orbital speed", 1.0, 0.05, 10.0, 0.05, "rad/s"),
        ],
        "equations": [
            "Earth position: x = R_orbit · cos(θ), z = R_orbit · sin(θ)",
            "θ(t) = θ0 + ω · t   (constant angular speed)",
            "Simplified circular orbit (kinematic); not Newtonian n-body motion.",
        ],
        "assumptions": [
            "Circular orbit with constant angular speed.",
            "Sphere sizes are illustrative, not to scale.",
        ],
        "limitations": [
            "Simplified circular-orbit animation; not a physically accurate gravitational n-body simulation.",
        ],
        "animation": {"enabled": True, "mode": "orbit", "speed": 1.0},
        "visualization": {"orbit": True, "grid": True, "axes": True, "labels": True},
        "layers": ["orbit", "grid", "axes", "labels"],
        "_overrides": overrides,
    }
    return _finalize(sim)


# ---------------------------------------------------------------------------
# Serialization helpers used by the workspace engine
# ---------------------------------------------------------------------------

def sim_to_public(sim: dict[str, Any]) -> dict[str, Any]:
    """Strip private keys for anything sent to the client."""
    return {key: copy.deepcopy(value) for key, value in sim.items() if not key.startswith("_")}


def param_value(sim: dict[str, Any], name: str) -> float:
    """Read one parameter value; raises KeyError for unknown parameters."""
    for param in (sim.get("parameters") or []):
        if param.get("name") == name:
            return param.get("value")
    raise KeyError(f"Parameter '{name}' is not defined for {sim.get('name')}")


def set_param_value(sim: dict[str, Any], name: str, value: Any) -> bool:
    """Set one parameter value (clamped). Returns False if the param is unknown."""
    for param in (sim.get("parameters") or []):
        if param.get("name") == name:
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                return False
            param["value"] = min(max(numeric, param["min"]), param["max"])
            return True
    return False


def parameters_dict(sim: dict[str, Any]) -> dict[str, float]:
    """{name: value} map of the simulation parameters."""
    return {param["name"]: param["value"] for param in (sim.get("parameters") or [])}


def rebuild_with_params(sim_name: str, params: dict[str, Any],
                        overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Create a fresh sim of the same type with new parameter values."""
    return _rebuild(sim_name, params, overrides)


def is_parametric_surface(sim: dict[str, Any]) -> bool:
    return sim.get("type") == "parametric_surface"
