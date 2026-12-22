"""F.R.I.D.A.Y. CAD — AI design planner.

The planner reuses Friday's configured AI provider (Gemini or Groq, selected
by ``AI_PROVIDER``) and asks it for a declarative JSON design.  It does not
switch providers, does not add extra calls and does not ask for Python code:
the model plans geometry, while :mod:`core.cad_geometry` executes it safely.

One user request = one planner call.  No silent retry loops.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from typing import Any, Callable

from core.cad_schema import DesignValidationError, sanitize_design


class CadPlannerError(RuntimeError):
    """User-facing planner error (never includes secrets)."""


DSL_GUIDE = """FRIDAY 3D GEOMETRY PROGRAM (declarative JSON; no Python code)

Units are millimetres.  Z is up.  Every numeric field may be a number or a
parameter reference string like "$radius".  Define every editable dimension
as a parameter and reference it from the ops so sliders and edits can change
the model.

DESIGN JSON SHAPE
{
  "name": "Torus",
  "summary": "One or two sentences about the model.",
  "parameters": [
    {"name": "outer_radius", "label": "Outer radius", "value": 30, "min": 5, "max": 200, "step": 0.5, "unit": "mm", "description": "..."}
  ],
  "parts": [
    {"id": "body", "name": "Body", "material": "PLA", "color": "#55dfcc",
     "ops": { ...one op object tree... },
     "dimensions_mm": ["$width", "$depth", "$height"],   // optional planned envelope check; use $parameter refs or plain numbers
     "role": "optional short role"}
  ],
  "instances": [
    {"id": "body_1", "part_id": "body", "position": [0, 0, 0], "rotation": [0, 0, 0]}
  ],
  "simulation": {"type": "none"},
  "assumptions": ["..."],
  "missing_measurements": [],
  "limitations": ["..."],
  "notes": "..."
}

GEOMETRY OPS (each object has "op"; booleans and transforms take child ops)
Primitives (centred at the origin of the part's local coordinates):
  {"op":"box","size":[dx,dy,dz]}  // a cube is a box with dx=dy=dz
  {"op":"cylinder","radius":r,"height":h,"segments":32}            // along Z
  {"op":"cone","radius1":r_bottom,"radius2":r_top,"height":h,"segments":32}
  {"op":"sphere","radius":r,"segments":[24,16]}
  {"op":"torus","major_radius":R,"minor_radius":r,"segments":[48,16]} // axis Z
Profiles (used by extrude/loft/sweep):
  {"type":"circle","radius":r,"segments":48,"cx":0,"cy":0}
  {"type":"rect","width":w,"height":h,"cx":0,"cy":0}
  {"type":"regular_polygon","sides":6,"radius":r,"rotation":0}
  {"type":"polygon","points":[[x,y],...]}          // simple CCW polygon, 3-512 pts
  {"type":"gear","teeth":24,"pitch_radius":30,"tooth_depth":3,"rotation":0}
  {"type":"star","points":5,"outer_radius":r,"inner_radius":r2}
Shape builders:
  {"op":"extrude","profile":{...},"height":h,"holes":[{"x":0,"y":0,"radius":r}]}
      // extrudes a 2D profile along Z, centred on Z; holes are cut through
  {"op":"revolve","profile":{"type":"rect","x0":r0,"x1":r1,"z0":z0,"z1":z1},"angle":360,"segments":48}
      // OR {"type":"circle","cx":R,"cz":0,"radius":r} OR {"type":"polygon","points":[[radius,z],...]}
      // profile is in the (radius, Z) plane; full 360 only; radii must be >= 0
  {"op":"loft","sections":[{"z":0,"profile":{...},"center":[0,0]}, {"z":20,"profile":{...}}]}
  {"op":"sweep","profile":{...},"path":[[x,y,z],...]}       // 2-256 path points
  {"op":"parametric_surface","x":"(3+cos(v))*cos(u)","y":"(3+cos(v))*sin(u)","z":"sin(v)",
   "u_range":[0,6.283],"v_range":[0,6.283],"segments":[48,16]}
      // open surface; set "surface": true on that part. Allowed in expressions:
      // u,v, numbers, + - * / % **, sin cos tan asin acos atan atan2 sqrt abs exp log
      // floor ceil min max pow sinh cosh tanh and constants pi, e, tau. No other names.
Booleans:
  {"op":"union","children":[op,...]}
  {"op":"difference","base":op,"tools":[op,...]}
  {"op":"intersect","children":[op,op,...]}
Transforms / patterns:
  {"op":"translate","child":op,"offset":[x,y,z]}
  {"op":"rotate","child":op,"angles":[rx,ry,rz]}            // degrees, XYZ
  {"op":"scale","child":op,"factor":[sx,sy,sz]}             // or one number
  {"op":"mirror","child":op,"plane":"xy"}                   // "xy" flips Z, "xz" flips Y, "yz" flips X
  {"op":"pattern","child":op,"count":n,"step":[dx,dy,dz]}   // linear copies
  {"op":"pattern_radial","child":op,"count":n,"axis":"z","angle":360,"center":[0,0,0]}

INSTANCES / ASSEMBLIES
A design with more than one unique part MUST provide "instances" and every
part must appear at least once.  Instances place part geometry with
"position" [x,y,z] and XYZ Euler "rotation" [rx,ry,rz] in degrees.  Parts are
built in local coordinates; instances combine them into the assembly.
Keep every solid part a single closed manifold solid.  The built-in CSG kernel
is reliable for holes/cutouts and unions of a few simple overlapping solids;
chaining many booleans on high-poly shapes can exceed the complexity guard or
fail the manifold check.  For complex multi-component objects (machines,
vehicles, robots, furniture), prefer separate parts plus instances for each
component instead of fusing everything into one part.  Keep the triangle budget
moderate: use segments 16-48, avoid more than ~4 nested booleans per part and
avoid thousands of pattern copies.

SIMULATIONS (optional; only when the user asks for motion/physics)
Set "simulation" and include the referenced parameter names in "parameters".
  {"type":"none"}
  {"type":"spin","axis":"z","speed":"$speed","target":"all"}  // speed rad/s; target = part/instance id or "all"
  {"type":"pendulum","pivot":[0,0,0],"axis":"y","parts":["rod","bob"],
   "length":"$length","mass":"$mass","gravity":"$gravity","angle":"$angle","damping":"$damping"}
      // Build the pendulum at rest hanging straight down (-Z) from pivot [0,0,0];
      // "parts" lists part/instance ids that swing. Gravity is in m/s^2. The length
      // parameter may be in mm (matching geometry) or m; the viewer converts mm/cm/m
      // to metres for the dynamics. Label motion as a numerical simulation.
  {"type":"orbit","axis":"z","bodies":[
       {"id":"planet1","radius":"$orbit_radius","speed":"$angular_speed","phase":0}]}
      // Bodies are moved around the origin in the XY plane; keep central body unlisted.
      // speed is rad/s; the central body should be at the origin.
  {"type":"gear_train","axis":"z","gears":[{"id":"gear1","speed":"$speed1"},{"id":"gear2","speed":"$speed2"}]}
      // Each gear rotates around its own instance origin; give opposite speeds for meshing gears.
      // Gears should be built centred at their local origin; vary "position" to mesh them.
  {"type":"spring","part":"mass","axis":"z","amplitude":"$amplitude","stiffness":"$stiffness","mass":"$mass","damping":"$damping"}
Always include "method" (short text, e.g. "RK4 integration of the pendulum equation") and
"notes" (plain-language scope, e.g. "Numerical demonstration, not an engineering validation").
Never claim a simulation was physically verified.

RULES
- Output ONLY one JSON object. No markdown fences, no commentary outside JSON.
- Interpret the user's actual request; do not restrict yourself to common shapes.
- If the request is impossible or needs capabilities outside this DSL (freeform organic
  sculpting, stress analysis, fluid CFD), say so honestly in "limitations" and build the
  closest useful approximation, or return {"clarification":"..."} when you cannot.
- Ask only for CRITICAL missing measurements. Use "assumptions" for reasonable defaults.
  If critical sizes are missing and guessing would be wrong, return
  {"clarification":"short question","missing_measurements":["what is missing"]}.
- If the user asks to change an existing design, return the COMPLETE modified design
  (same structure), preserving unchanged parts and parameters unless the change requires otherwise.
- Prefer parameters for dimensions the user may want to adjust.
- Part ids and parameter names: lowercase letters, digits, underscores; start with a letter.
"""


def _extract_json(text: str) -> Any:
    if not isinstance(text, str):
        raise CadPlannerError("The model returned no text.")
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    # Find the first balanced JSON object.
    start = cleaned.find("{")
    while start != -1:
        depth = 0
        in_string = False
        escape = False
        for index in range(start, len(cleaned)):
            char = cleaned[index]
            if in_string:
                if escape:
                    escape = False
                elif char == "\\":
                    escape = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    candidate = cleaned[start:index + 1]
                    try:
                        return json.loads(candidate)
                    except json.JSONDecodeError:
                        break
        start = cleaned.find("{", start + 1)
    raise CadPlannerError("The model's design plan was not valid JSON.")


def _friendly_provider_error(error: Exception) -> str:
    text = str(error)
    lowered = text.lower()
    if "timeout" in lowered or "timed out" in lowered:
        return "The 3D planner timed out. The workspace is unchanged. Try again or simplify the request."
    if "429" in text or "quota" in lowered or "rate limit" in lowered or "resource_exhausted" in lowered:
        return "The AI provider's quota or rate limit was reached. Wait for quota to reset and try again."
    if "401" in text or "403" in text or "authentication" in lowered or "api key" in lowered:
        return "The AI provider rejected its key or access. Check the configured provider key in .env."
    if "404" in text or "unavailable" in lowered or "not configured" in lowered:
        return "The configured AI model is unavailable or not configured. Check the provider settings in .env."
    if "connection" in lowered or "could not be reached" in lowered or "network" in lowered:
        return "The AI provider could not be reached. Check the connection and try again."
    return "The 3D planner request failed: " + text[:240]


class CadPlanner:
    """One-call AI planner backed by Friday's existing provider abstraction."""

    def __init__(self, provider_getter: Callable[[], Any] | None = None) -> None:
        self._provider_getter = provider_getter
        self._lock = asyncio.Lock()

    def _timeout(self) -> float:
        try:
            value = float(os.getenv("FRIDAY_CAD_PLANNER_TIMEOUT", "120"))
        except ValueError:
            value = 120.0
        return max(20.0, min(300.0, value))

    def _provider(self):
        getter = self._provider_getter
        if getter is None:
            from core.providers import get_provider

            getter = get_provider
        try:
            provider = getter()
        except Exception as error:
            raise CadPlannerError("No AI provider is available: " + str(error)[:200]) from error
        if provider is None:
            raise CadPlannerError("No AI provider is configured. Set AI_PROVIDER and its API key in .env.")
        configured = getattr(provider, "is_configured", lambda: True)()
        if not configured:
            raise CadPlannerError(
                "The configured AI provider has no API key. Add its key in .env or the setup page."
            )
        return provider

    def provider_info(self) -> dict[str, Any]:
        try:
            provider = self._provider()
        except CadPlannerError as error:
            return {"available": False, "message": str(error), "provider": None, "model": None}
        return {
            "available": True,
            "provider": getattr(provider, "provider_id", "unknown"),
            "model": getattr(provider, "model", ""),
        }

    async def plan(self, instruction: str, previous_design: dict[str, Any] | None = None) -> dict[str, Any]:
        instruction = (instruction or "").strip()
        if not instruction:
            raise CadPlannerError("Describe the 3D model or change you want.")
        if len(instruction) > 4000:
            instruction = instruction[:4000]
        provider = self._provider()
        user_prompt = "USER REQUEST:\n" + instruction
        if previous_design:
            compact = json.dumps(previous_design, ensure_ascii=False, separators=(",", ":"))[:24000]
            user_prompt += (
                "\n\nCURRENT DESIGN (modify this; return the complete updated design JSON):\n" + compact
            )
        async with self._lock:
            try:
                chat = provider.create_chat(
                    system_instruction=DSL_GUIDE,
                    tools=[],
                    history=[],
                )
                response = await asyncio.wait_for(
                    provider.send_message(chat, user_prompt),
                    timeout=self._timeout(),
                )
            except asyncio.TimeoutError as error:
                raise CadPlannerError(
                    "The 3D planner timed out. The workspace is unchanged. Try again or simplify the request."
                ) from error
            except CadPlannerError:
                raise
            except Exception as error:
                raise CadPlannerError(_friendly_provider_error(error)) from error
        text = getattr(response, "text", None)
        if not text:
            raise CadPlannerError("The AI provider returned an empty design plan. Try rephrasing the request.")
        parsed = _extract_json(text)
        if not isinstance(parsed, dict):
            raise CadPlannerError("The model's design plan was not a JSON object.")
        # Some models wrap the design in a single key; unwrap common forms.
        if "parts" not in parsed and isinstance(parsed.get("design"), dict):
            parsed = parsed["design"]
        if isinstance(parsed.get("clarification"), str) and parsed["clarification"].strip():
            return {"clarification": parsed["clarification"].strip()[:600],
                    "missing_measurements": parsed.get("missing_measurements") or []}
        if parsed.get("missing_measurements") and not parsed.get("parts"):
            return {"clarification": str(parsed.get("clarification") or
                                         "I need a few critical measurements before building this.")[:600],
                    "missing_measurements": parsed.get("missing_measurements")}
        try:
            design = sanitize_design(parsed)
        except DesignValidationError as error:
            raise CadPlannerError("The model plan was invalid: " + "; ".join(error.errors[:4])) from error
        if design.get("missing_measurements"):
            # Critical measurements mean the design cannot be built honestly yet.
            return {"clarification": "I need these measurements before building: "
                                     + "; ".join(design["missing_measurements"][:4]),
                    "missing_measurements": design["missing_measurements"]}
        return design
