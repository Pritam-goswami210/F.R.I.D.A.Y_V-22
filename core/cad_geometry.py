"""F.R.I.D.A.Y. CAD — cross-platform geometry kernel.

Evaluates a small, declarative geometry program (plain JSON) into triangle
meshes.  No model-authored Python is ever executed: every operation in the
program is an explicit, validated node handled here.  The same kernel runs
inside the isolated worker process (``core/cad_worker.py``) and is used by
tests.

Design goals
------------
* General purpose: primitives, profile extrusion, revolution, loft, sweep,
  booleans (union / difference / intersection), transforms, patterns,
  parametric surfaces (safe math expressions) and imported meshes.
* Deterministic and bounded: op count, depth, numeric ranges, mesh sizes and
  expression complexity are all capped.
* Safe expression evaluator: parametric surface formulas are parsed with
  :mod:`ast` and evaluated with a whitelist of arithmetic operators and math
  functions.  ``eval`` / ``exec`` are never used.
"""

from __future__ import annotations

import ast
import math
from collections import Counter

# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------

MAX_OP_NODES = 600
MAX_OP_DEPTH = 20
MAX_PARTS = 16
MAX_INSTANCES = 40
MAX_FACES_PER_MODEL = 60000
MAX_VERTICES_PER_MODEL = 120000
MAX_FACES_PER_PART = 50000
MAX_COORD = 5000.0
MAX_EXPR_LENGTH = 300
EPSILON = 1e-5


class GeometryError(ValueError):
    """User-facing geometry error (safe to show in the interface)."""


# ---------------------------------------------------------------------------
# Small vector helpers
# ---------------------------------------------------------------------------


def _add(a, b):
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _mul(a, s):
    return (a[0] * s, a[1] * s, a[2] * s)


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a, b):
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _norm(a):
    length = math.sqrt(_dot(a, a))
    if length <= 1e-12:
        return (0.0, 0.0, 0.0)
    return (a[0] / length, a[1] / length, a[2] / length)


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _number(value, default=None):
    if value is None and default is not None:
        return float(default)
    if _finite(value):
        return float(value)
    raise GeometryError(f"Expected a finite number, received {value!r}.")


# ---------------------------------------------------------------------------
# Mesh utilities
# ---------------------------------------------------------------------------


def _new_mesh(vertices, faces, closed=True):
    return {"vertices": [tuple(float(c) for c in v) for v in vertices],
            "faces": [tuple(int(i) for i in f) for f in faces],
            "closed": bool(closed)}


def _signed_volume(vertices, faces):
    total = 0.0
    for tri in faces:
        a = vertices[tri[0]]
        b = vertices[tri[1]]
        c = vertices[tri[2]]
        total += _dot(a, _cross(b, c))
    return total / 6.0


def _triangle_area(a, b, c):
    return 0.5 * math.sqrt(_dot(_cross(_sub(b, a), _sub(c, a)), _cross(_sub(b, a), _sub(c, a))))


def _weld(mesh, tolerance=1e-4, check_closed=None):
    """Merge coincident vertices, drop degenerate triangles."""
    scale = 1.0 / tolerance
    remap = {}
    vertices = []
    faces = []
    old = mesh["vertices"]
    for v in old:
        key = (round(v[0] * scale), round(v[1] * scale), round(v[2] * scale))
        index = remap.get(key)
        if index is None:
            index = len(vertices)
            remap[key] = index
            vertices.append((float(v[0]), float(v[1]), float(v[2])))
        # Keep a representative coordinate list for face conversion.
    key_to_new = {}
    for index, v in enumerate(old):
        key = (round(v[0] * scale), round(v[1] * scale), round(v[2] * scale))
        key_to_new[index] = remap[key]
    seen = set()
    for face in mesh["faces"]:
        mapped = [key_to_new[i] for i in face]
        if len(mapped) < 3:
            continue
        if len(face) > 3:
            # Fan-triangulate polygons produced by CSG.
            tri_list = [(mapped[0], mapped[i], mapped[i + 1]) for i in range(1, len(mapped) - 1)]
        else:
            tri_list = [(mapped[0], mapped[1], mapped[2])]
        for tri in tri_list:
            if len(set(tri)) != 3:
                continue
            a, b, c = vertices[tri[0]], vertices[tri[1]], vertices[tri[2]]
            if _triangle_area(a, b, c) <= 1e-12:
                continue
            key = tuple(sorted(tri))
            if key in seen:
                continue
            seen.add(key)
            faces.append(tri)
    return {"vertices": vertices, "faces": faces, "closed": mesh.get("closed", True)}


def _point_on_segment(point, a, b, tolerance=1e-3):
    ab = _sub(b, a)
    length_sq = _dot(ab, ab)
    if length_sq <= 1e-18:
        return False
    t = _dot(_sub(point, a), ab) / length_sq
    if t <= 1e-6 or t >= 1.0 - 1e-6:
        return False
    closest = _add(a, _mul(ab, t))
    diff = _sub(point, closest)
    return _dot(diff, diff) <= tolerance * tolerance


def _edge_counts(vertices, faces):
    counts = Counter()
    for tri in faces:
        for a, b in ((tri[0], tri[1]), (tri[1], tri[2]), (tri[2], tri[0])):
            counts[(a, b) if a < b else (b, a)] += 1
    return counts


def _repair_t_junctions(mesh, max_passes=6, tolerance=1e-3):
    """Split triangles at vertices lying on their boundary edges.

    BSP boolean output can contain T-junctions (one face split where its
    neighbour is not).  Inserting the collinear vertex into the unsplit
    triangle closes the mesh so it passes manifold checks.
    """
    vertices = list(mesh["vertices"])
    faces = list(mesh["faces"])
    if len(vertices) > 6000 or len(faces) > 18000:
        return mesh
    for _pass in range(max_passes):
        counts = _edge_counts(vertices, faces)
        boundary = {edge for edge, count in counts.items() if count == 1}
        if not boundary:
            break
        changed = False
        new_faces = []
        for tri in faces:
            split = False
            edges = [(tri[0], tri[1], tri[2]), (tri[1], tri[2], tri[0]), (tri[2], tri[0], tri[1])]
            for a, b, c in edges:
                key = (a, b) if a < b else (b, a)
                if key not in boundary:
                    continue
                pa, pb = vertices[a], vertices[b]
                min_x, max_x = min(pa[0], pb[0]) - tolerance, max(pa[0], pb[0]) + tolerance
                min_y, max_y = min(pa[1], pb[1]) - tolerance, max(pa[1], pb[1]) + tolerance
                min_z, max_z = min(pa[2], pb[2]) - tolerance, max(pa[2], pb[2]) + tolerance
                inserts = []
                for index, point in enumerate(vertices):
                    if index in (a, b, c):
                        continue
                    if not (min_x <= point[0] <= max_x and min_y <= point[1] <= max_y and min_z <= point[2] <= max_z):
                        continue
                    if _point_on_segment(point, pa, pb, tolerance):
                        t = _dot(_sub(point, pa), _sub(pb, pa)) / max(1e-18, _dot(_sub(pb, pa), _sub(pb, pa)))
                        inserts.append((t, index))
                if not inserts:
                    continue
                inserts.sort()
                chain = [a] + [index for _t, index in inserts] + [b]
                for i in range(len(chain) - 1):
                    new_faces.append((chain[i], chain[i + 1], c))
                split = True
                changed = True
                break
            if not split:
                new_faces.append(tri)
        faces = new_faces
        if not changed:
            break
    welded = _weld({"vertices": vertices, "faces": faces, "closed": True})
    return welded


def _finalize(mesh, closed=True):
    mesh = _weld(mesh, check_closed=closed)
    if closed:
        counts = _edge_counts(mesh["vertices"], mesh["faces"])
        if any(count > 2 for count in counts.values()):
            # Non-manifold edges cannot be fixed by splitting T-junctions.
            pass
        elif any(count == 1 for count in counts.values()):
            mesh = _repair_t_junctions(mesh)
        volume = _signed_volume(mesh["vertices"], mesh["faces"])
        if volume < 0:
            mesh["faces"] = [(a, c, b) for (a, b, c) in mesh["faces"]]
        mesh["closed"] = True
    else:
        mesh["closed"] = False
    return mesh


def _concat(meshes, closed=True):
    vertices = []
    faces = []
    for mesh in meshes:
        offset = len(vertices)
        vertices.extend(mesh["vertices"])
        faces.extend((a + offset, b + offset, c + offset) for (a, b, c) in mesh["faces"])
    return {"vertices": vertices, "faces": faces, "closed": closed}


def _reverse_faces(mesh):
    return {"vertices": list(mesh["vertices"]),
            "faces": [(a, c, b) for (a, b, c) in mesh["faces"]],
            "closed": mesh.get("closed", True)}


def analyze_mesh(mesh, closed_required=True, tolerance=1e-4):
    """Return (metrics, errors, warnings) for one part mesh."""
    errors = []
    warnings = []
    if not isinstance(mesh, dict) or not isinstance(mesh.get("vertices"), list) or not isinstance(mesh.get("faces"), list):
        return {}, ["Mesh data is missing or malformed."], warnings
    vertices = mesh["vertices"]
    faces = mesh["faces"]
    if not vertices or not faces:
        return {}, ["Geometry is empty: no vertices or triangles were produced."], warnings
    if len(vertices) > MAX_VERTICES_PER_MODEL:
        errors.append(f"Mesh exceeds the vertex limit ({len(vertices)} > {MAX_VERTICES_PER_MODEL}).")
    if len(faces) > MAX_FACES_PER_PART:
        errors.append(f"Mesh exceeds the triangle limit ({len(faces)} > {MAX_FACES_PER_PART}).")
    for v in vertices:
        if len(v) != 3 or not all(_finite(c) for c in v):
            errors.append("Mesh contains a non-finite coordinate.")
            return {}, errors, warnings
    for tri in faces:
        if len(tri) != 3 or any(not isinstance(i, int) or i < 0 or i >= len(vertices) for i in tri):
            errors.append("Mesh contains an invalid triangle index.")
            return {}, errors, warnings
    if any(abs(c) > MAX_COORD for v in vertices for c in v):
        errors.append(f"Geometry exceeds the supported coordinate range (±{MAX_COORD:g} mm).")

    closed = bool(mesh.get("closed", True))
    # Independent edge-incidence check.  Quantize slightly so welded seams
    # are treated as one vertex.
    scale = 1.0 / max(tolerance, 1e-6)
    keys = {}
    quantized = []
    for v in vertices:
        key = (round(v[0] * scale), round(v[1] * scale), round(v[2] * scale))
        quantized.append(key)
        keys.setdefault(key, len(keys))
    edges = Counter()
    directed = Counter()
    for tri in faces:
        q = [quantized[i] for i in tri]
        for a, b in ((q[0], q[1]), (q[1], q[2]), (q[2], q[0])):
            edge = (a, b) if a <= b else (b, a)
            edges[edge] += 1
            directed[(a, b)] += 1
    manifold = bool(edges) and all(count == 2 for count in edges.values())
    consistent = all(directed.get((a, b), 0) == directed.get((b, a), 0) for (a, b) in edges)
    volume = abs(_signed_volume(vertices, faces))
    min_v = [min(v[i] for v in vertices) for i in range(3)]
    max_v = [max(v[i] for v in vertices) for i in range(3)]
    dimensions = [max_v[i] - min_v[i] for i in range(3)]
    metrics = {
        "vertices": len(vertices),
        "triangles": len(faces),
        "dimensions_mm": [round(d, 4) for d in dimensions],
        "bounds_min": [round(c, 4) for c in min_v],
        "bounds_max": [round(c, 4) for c in max_v],
        "volume_mm3": round(volume, 3),
        "closed_mesh": bool(closed and manifold and consistent),
        "consistent_winding": bool(consistent),
        "solid": bool(closed and manifold and consistent and volume > 0),
    }
    if closed_required:
        if not closed:
            errors.append("This operation produced an open surface where a solid was required.")
        elif not manifold:
            errors.append("Mesh is not closed and manifold (some edges are not shared by exactly two faces).")
        elif not consistent:
            errors.append("Mesh face winding is not consistent.")
        if volume <= 0:
            errors.append("Mesh has zero volume.")
    else:
        if not closed:
            warnings.append("Open surface: volume and closed-solid checks do not apply.")
    return metrics, errors, warnings


# ---------------------------------------------------------------------------
# 2D profiles
# ---------------------------------------------------------------------------


def _polygon_area(points):
    area = 0.0
    n = len(points)
    for i in range(n):
        x1, y1 = points[i]
        x2, y2 = points[(i + 1) % n]
        area += x1 * y2 - x2 * y1
    return area / 2.0


def _ensure_ccw(points):
    if _polygon_area(points) < 0:
        return list(reversed(points))
    return list(points)


def _profile_polygon(profile):
    if not isinstance(profile, dict):
        raise GeometryError("A profile must be an object with a 'type' field.")
    kind = str(profile.get("type") or "").strip().lower()
    if kind == "circle":
        radius = _number(profile.get("radius"))
        segments = int(_number(profile.get("segments", 48)))
        segments = max(8, min(256, segments))
        if radius <= 0:
            raise GeometryError("Circle radius must be positive.")
        cx = _number(profile.get("cx", 0.0))
        cy = _number(profile.get("cy", 0.0))
        return [(cx + radius * math.cos(2 * math.pi * i / segments),
                 cy + radius * math.sin(2 * math.pi * i / segments)) for i in range(segments)]
    if kind == "rect":
        width = _number(profile.get("width"))
        height = _number(profile.get("height"))
        if width <= 0 or height <= 0:
            raise GeometryError("Rectangle width and height must be positive.")
        cx = _number(profile.get("cx", 0.0))
        cy = _number(profile.get("cy", 0.0))
        hw, hh = width / 2.0, height / 2.0
        return [(cx - hw, cy - hh), (cx + hw, cy - hh), (cx + hw, cy + hh), (cx - hw, cy + hh)]
    if kind in ("regular_polygon", "polygon_regular"):
        sides = int(_number(profile.get("sides")))
        radius = _number(profile.get("radius"))
        rotation = math.radians(_number(profile.get("rotation", 0.0)))
        sides = max(3, min(128, sides))
        if radius <= 0:
            raise GeometryError("Regular polygon radius must be positive.")
        return [(radius * math.cos(rotation + 2 * math.pi * i / sides),
                 radius * math.sin(rotation + 2 * math.pi * i / sides)) for i in range(sides)]
    if kind == "polygon" or kind == "points":
        points = profile.get("points")
        if not isinstance(points, list) or len(points) < 3 or len(points) > 512:
            raise GeometryError("Polygon profile needs 3 to 512 [x, y] points.")
        clean = []
        for point in points:
            if not isinstance(point, (list, tuple)) or len(point) != 2:
                raise GeometryError("Polygon points must be [x, y] pairs.")
            clean.append((_number(point[0]), _number(point[1])))
        if abs(_polygon_area(clean)) < 1e-9:
            raise GeometryError("Polygon profile has zero area.")
        return _ensure_ccw(clean)
    if kind == "gear":
        teeth = int(_number(profile.get("teeth")))
        pitch = _number(profile.get("pitch_radius"))
        depth = _number(profile.get("tooth_depth", max(0.5, pitch * 0.12)))
        rotation = _number(profile.get("rotation", 0.0))
        teeth = max(4, min(200, teeth))
        if pitch <= 0 or depth <= 0 or depth >= pitch * 0.8:
            raise GeometryError("Gear needs a positive pitch radius and a tooth depth smaller than the radius.")
        tip = pitch + depth / 2.0
        root = pitch - depth / 2.0
        step = 2 * math.pi / teeth
        base = math.radians(rotation)
        points = []
        for i in range(teeth):
            a = base + i * step
            for radius, frac in ((root, 0.0), (root, 0.28), (tip, 0.40), (tip, 0.60), (root, 0.72)):
                angle = a + frac * step
                points.append((radius * math.cos(angle), radius * math.sin(angle)))
        return _ensure_ccw(points)
    if kind == "star":
        points_count = int(_number(profile.get("points", 5)))
        outer = _number(profile.get("outer_radius"))
        inner = _number(profile.get("inner_radius"))
        rotation = math.radians(_number(profile.get("rotation", 0.0)))
        points_count = max(3, min(64, points_count))
        if outer <= 0 or inner <= 0 or inner >= outer:
            raise GeometryError("Star needs outer_radius > inner_radius > 0.")
        points = []
        for i in range(points_count * 2):
            radius = outer if i % 2 == 0 else inner
            angle = rotation + math.pi * i / points_count
            points.append((radius * math.cos(angle), radius * math.sin(angle)))
        return _ensure_ccw(points)
    raise GeometryError(f"Unsupported profile type: {kind or '(empty)'}.")


def _point_in_triangle(p, a, b, c):
    def sign(p1, p2, p3):
        return (p1[0] - p3[0]) * (p2[1] - p3[1]) - (p2[0] - p3[0]) * (p1[1] - p3[1])
    d1, d2, d3 = sign(p, a, b), sign(p, b, c), sign(p, c, a)
    has_neg = d1 < 0 or d2 < 0 or d3 < 0
    has_pos = d1 > 0 or d2 > 0 or d3 > 0
    return not (has_neg and has_pos)


def _triangulate_polygon(points):
    """Ear-clipping triangulation of a simple CCW polygon -> index triples."""
    points = _ensure_ccw(points)
    n = len(points)
    if n < 3:
        raise GeometryError("A polygon needs at least three points.")
    indices = list(range(n))
    triangles = []
    guard = 0
    while len(indices) > 3 and guard < n * n + 100:
        guard += 1
        ear_found = False
        for i in range(len(indices)):
            ia = indices[i - 1]
            ib = indices[i]
            ic = indices[(i + 1) % len(indices)]
            a, b, c = points[ia], points[ib], points[ic]
            cross = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
            if cross <= 1e-12:
                continue
            contains = False
            for j in indices:
                if j in (ia, ib, ic):
                    continue
                if _point_in_triangle(points[j], a, b, c):
                    contains = True
                    break
            if contains:
                continue
            triangles.append((ia, ib, ic))
            indices.pop(i)
            ear_found = True
            break
        if not ear_found:
            raise GeometryError("Polygon profile is self-intersecting or degenerate; could not triangulate it.")
    if len(indices) == 3:
        triangles.append((indices[0], indices[1], indices[2]))
    return triangles


def _resample_polygon(points, count):
    """Resample a closed polygon to ``count`` evenly spaced points."""
    points = list(points)
    if len(points) == count:
        return points
    lengths = []
    total = 0.0
    n = len(points)
    for i in range(n):
        a, b = points[i], points[(i + 1) % n]
        seg = math.hypot(b[0] - a[0], b[1] - a[1])
        lengths.append(seg)
        total += seg
    if total <= 1e-12:
        raise GeometryError("Profile has zero perimeter.")
    out = []
    step = total / count
    target = 0.0
    idx = 0
    accumulated = 0.0
    for k in range(count):
        target = k * step
        while idx < n - 1 and accumulated + lengths[idx] < target:
            accumulated += lengths[idx]
            idx += 1
        seg = lengths[idx] or 1e-12
        t = (target - accumulated) / seg
        a, b = points[idx], points[(idx + 1) % n]
        out.append((a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t))
    return out


# ---------------------------------------------------------------------------
# Primitives
# ---------------------------------------------------------------------------


def make_box(size):
    if not isinstance(size, (list, tuple)) or len(size) != 3:
        raise GeometryError("box size must be [dx, dy, dz].")
    dx, dy, dz = (_number(c) for c in size)
    if dx <= 0 or dy <= 0 or dz <= 0:
        raise GeometryError("box dimensions must be positive.")
    hx, hy, hz = dx / 2.0, dy / 2.0, dz / 2.0
    vertices = [
        (-hx, -hy, -hz), (hx, -hy, -hz), (hx, hy, -hz), (-hx, hy, -hz),
        (-hx, -hy, hz), (hx, -hy, hz), (hx, hy, hz), (-hx, hy, hz),
    ]
    faces = [
        (0, 2, 1), (0, 3, 2),
        (4, 5, 6), (4, 6, 7),
        (0, 1, 5), (0, 5, 4),
        (3, 7, 6), (3, 6, 2),
        (0, 4, 7), (0, 7, 3),
        (1, 2, 6), (1, 6, 5),
    ]
    return _finalize(_new_mesh(vertices, faces))


def make_uv_sphere(radius, segments=(24, 16)):
    if radius <= 0:
        raise GeometryError("Sphere radius must be positive.")
    if isinstance(segments, (list, tuple)):
        lon, lat = int(segments[0]), int(segments[1])
    else:
        lon = lat = int(segments)
    lon = max(8, min(96, lon))
    lat = max(4, min(64, lat))
    vertices = []
    for j in range(lat + 1):
        phi = math.pi * j / lat
        z = radius * math.cos(phi)
        r = radius * math.sin(phi)
        for i in range(lon):
            theta = 2 * math.pi * i / lon
            vertices.append((r * math.cos(theta), r * math.sin(theta), z))
    faces = []
    for j in range(lat):
        for i in range(lon):
            a = j * lon + i
            b = j * lon + (i + 1) % lon
            c = (j + 1) * lon + i
            d = (j + 1) * lon + (i + 1) % lon
            faces.append((a, b, d))
            faces.append((a, d, c))
    return _finalize(_new_mesh(vertices, faces))


def make_torus(major_radius, minor_radius, segments=(48, 16)):
    if major_radius <= 0 or minor_radius <= 0 or minor_radius >= major_radius:
        raise GeometryError("Torus needs major_radius > minor_radius > 0.")
    if isinstance(segments, (list, tuple)):
        u_seg, v_seg = int(segments[0]), int(segments[1])
    else:
        u_seg = v_seg = int(segments)
    u_seg = max(12, min(160, u_seg))
    v_seg = max(6, min(64, v_seg))
    vertices = []
    for i in range(u_seg):
        u = 2 * math.pi * i / u_seg
        for j in range(v_seg):
            v = 2 * math.pi * j / v_seg
            r = major_radius + minor_radius * math.cos(v)
            vertices.append((r * math.cos(u), r * math.sin(u), minor_radius * math.sin(v)))
    faces = []
    for i in range(u_seg):
        for j in range(v_seg):
            a = i * v_seg + j
            b = ((i + 1) % u_seg) * v_seg + j
            c = i * v_seg + (j + 1) % v_seg
            d = ((i + 1) % u_seg) * v_seg + (j + 1) % v_seg
            faces.append((a, b, d))
            faces.append((a, d, c))
    return _finalize(_new_mesh(vertices, faces))


# ---------------------------------------------------------------------------
# Extrude / revolve / loft / sweep
# ---------------------------------------------------------------------------


def extrude_profile(profile, height, holes=None):
    height = _number(height)
    if height <= 0:
        raise GeometryError("Extrude height must be positive.")
    poly = _profile_polygon(profile)
    triangles = _triangulate_polygon(poly)
    n = len(poly)
    z0, z1 = -height / 2.0, height / 2.0
    vertices = [(p[0], p[1], z0) for p in poly] + [(p[0], p[1], z1) for p in poly]
    faces = []
    for (ia, ib, ic) in triangles:
        faces.append((ia, ic, ib))                 # bottom (normal -Z)
        faces.append((ia + n, ib + n, ic + n))     # top (normal +Z)
    for i in range(n):
        j = (i + 1) % n
        b_i, b_j, t_i, t_j = i, j, i + n, j + n
        faces.append((b_i, b_j, t_j))
        faces.append((b_i, t_j, t_i))
    mesh = _finalize(_new_mesh(vertices, faces))
    if holes:
        if not isinstance(holes, list):
            raise GeometryError("extrude holes must be a list.")
        for hole in holes:
            if not isinstance(hole, dict):
                raise GeometryError("Each hole must be an object with x, y and radius.")
            hx = _number(hole.get("x", 0.0))
            hy = _number(hole.get("y", 0.0))
            hr = _number(hole.get("radius"))
            if hr <= 0:
                raise GeometryError("Hole radius must be positive.")
            tool = _transform_mesh(
                extrude_profile({"type": "circle", "radius": hr, "segments": int(hole.get("segments", 24))},
                                height + 0.2 * max(1.0, height * 0.01)),
                offset=(hx, hy, 0.0),
            )
            mesh = _csg_subtract(mesh, tool)
    return mesh


def _revolve_profile_points(profile):
    if not isinstance(profile, dict):
        raise GeometryError("Revolve profile must be an object.")
    kind = str(profile.get("type") or "").strip().lower()
    if kind == "rect":
        r0 = _number(profile.get("x0", profile.get("r0", 0.0)))
        r1 = _number(profile.get("x1", profile.get("r1")))
        z0 = _number(profile.get("z0"))
        z1 = _number(profile.get("z1"))
        if r1 <= r0 or z1 == z0:
            raise GeometryError("Revolve rect profile needs x1 > x0 and z1 != z0.")
        if r0 < 0:
            raise GeometryError("Revolve profile radii must not be negative.")
        points = [(r0, z0), (r1, z0), (r1, z1), (r0, z1)]
    elif kind == "circle":
        cx = _number(profile.get("cx", profile.get("radius", 1.0)))
        cz = _number(profile.get("cz", 0.0))
        radius = _number(profile.get("radius"))
        if radius <= 0:
            raise GeometryError("Revolve circle profile needs a positive radius.")
        if cx - radius < -1e-9:
            raise GeometryError("Revolve circle profile crosses the rotation axis.")
        segments = max(12, min(96, int(_number(profile.get("segments", 32)))))
        points = [(cx + radius * math.cos(2 * math.pi * i / segments),
                   cz + radius * math.sin(2 * math.pi * i / segments)) for i in range(segments)]
    elif kind == "polygon" or kind == "points":
        raw = profile.get("points")
        if not isinstance(raw, list) or len(raw) < 3 or len(raw) > 256:
            raise GeometryError("Revolve polygon profile needs 3 to 256 [radius, z] points.")
        points = [(_number(p[0]), _number(p[1])) for p in raw if isinstance(p, (list, tuple)) and len(p) == 2]
        if len(points) != len(raw):
            raise GeometryError("Revolve polygon points must be [radius, z] pairs.")
        if any(p[0] < -1e-9 for p in points):
            raise GeometryError("Revolve profile radii must not be negative.")
    else:
        raise GeometryError(f"Unsupported revolve profile type: {kind or '(empty)'}.")
    if _polygon_area(points) < 0:
        points = list(reversed(points))
    if abs(_polygon_area(points)) < 1e-9:
        raise GeometryError("Revolve profile has zero area.")
    return points


def revolve_profile(profile, angle=360.0, segments=48):
    angle = _number(angle)
    if angle <= 0 or angle > 360.0 + 1e-6:
        raise GeometryError("Revolve angle must be in (0, 360].")
    if angle < 359.999:
        raise GeometryError("Partial revolution is not supported yet; use angle 360.")
    poly = _revolve_profile_points(profile)
    steps = max(12, min(160, int(_number(segments))))
    n = len(poly)
    vertices = []
    ring_index = []  # ring_index[s][k] -> vertex index
    for s in range(steps):
        a = 2 * math.pi * s / steps
        ca, sa = math.cos(a), math.sin(a)
        ring = []
        for (r, z) in poly:
            if abs(r) <= 1e-9:
                ring.append(None)  # filled per profile point with shared axis vertex
            else:
                ring.append(len(vertices))
                vertices.append((r * ca, r * sa, z))
        ring_index.append(ring)
    # One shared vertex per profile point that lies on the axis.
    axis_vertices = {}
    for k, (r, z) in enumerate(poly):
        if abs(r) <= 1e-9:
            axis_vertices[k] = len(vertices)
            vertices.append((0.0, 0.0, z))
    for s in range(steps):
        for k in range(n):
            if ring_index[s][k] is None:
                ring_index[s][k] = axis_vertices[k]
    faces = []
    for s in range(steps):
        s2 = (s + 1) % steps
        for k in range(n):
            k2 = (k + 1) % n
            a, b = ring_index[s][k], ring_index[s][k2]
            c, d = ring_index[s2][k], ring_index[s2][k2]
            # Skip degenerate faces at the axis; _weld drops the rest.
            for tri in ((a, b, d), (a, d, c)):
                if len(set(tri)) == 3:
                    faces.append(tri)
    return _finalize(_new_mesh(vertices, faces))


def _align_ring(ring):
    """Rotate a closed ring to start at its rightmost point and be CCW.

    Aligning every section keeps loft side quads untwisted, which keeps the
    result much closer to convex and avoids BSP boolean blow-up.
    """
    area = 0.0
    for i in range(len(ring)):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % len(ring)]
        area += x1 * y2 - x2 * y1
    if area < 0:
        ring = list(reversed(ring))
    best = 0
    best_key = None
    for i, (x, y) in enumerate(ring):
        key = (-x, abs(y))
        if best_key is None or key < best_key:
            best_key = key
            best = i
    return ring[best:] + ring[:best]


def loft_profiles(sections):
    if not isinstance(sections, list) or len(sections) < 2:
        raise GeometryError("loft needs at least two sections.")
    if len(sections) > 64:
        raise GeometryError("loft supports at most 64 sections.")
    parsed = []
    base_polys = []
    for section in sections:
        if not isinstance(section, dict):
            raise GeometryError("Each loft section must be an object with z and profile.")
        z = _number(section.get("z"))
        profile = section.get("profile")
        center = section.get("center", [0.0, 0.0])
        if not isinstance(center, (list, tuple)) or len(center) != 2:
            raise GeometryError("loft section center must be [x, y].")
        poly = [(p[0] + _number(center[0]), p[1] + _number(center[1])) for p in _profile_polygon(profile)]
        base_polys.append(poly)
        parsed.append((z, poly))
    count = max(16, min(128, max(len(p) for p in base_polys)))
    rings = [_align_ring(_resample_polygon(poly, count)) for poly in base_polys]
    vertices = []
    for (z, poly), ring in zip(parsed, rings):
        vertices.extend((x, y, z) for (x, y) in ring)
    faces = []
    for s in range(len(rings) - 1):
        for i in range(count):
            j = (i + 1) % count
            a = s * count + i
            b = s * count + j
            c = (s + 1) * count + i
            d = (s + 1) * count + j
            faces.append((a, b, d))
            faces.append((a, d, c))
    # End caps (bottom and top).
    bottom_tris = _triangulate_polygon(rings[0])
    top_tris = _triangulate_polygon(rings[-1])
    top_offset = (len(rings) - 1) * count
    for (ia, ib, ic) in bottom_tris:
        faces.append((ia, ic, ib))
    for (ia, ib, ic) in top_tris:
        faces.append((ia + top_offset, ib + top_offset, ic + top_offset))
    return _finalize(_new_mesh(vertices, faces))


def sweep_profile(profile, path):
    if not isinstance(path, list) or len(path) < 2 or len(path) > 256:
        raise GeometryError("sweep path needs 2 to 256 [x, y, z] points.")
    points = []
    for p in path:
        if not isinstance(p, (list, tuple)) or len(p) != 3:
            raise GeometryError("sweep path points must be [x, y, z].")
        points.append((_number(p[0]), _number(p[1]), _number(p[2])))
    base = _profile_polygon(profile)
    count = max(16, min(96, len(base)))
    ring2d = _resample_polygon(base, count)
    # Remove consecutive duplicate path points.
    cleaned = [points[0]]
    for p in points[1:]:
        if math.dist(p, cleaned[-1]) > 1e-9:
            cleaned.append(p)
    if len(cleaned) < 2:
        raise GeometryError("sweep path is degenerate.")
    vertices = []
    for i, p in enumerate(cleaned):
        if i == 0:
            tangent = _sub(cleaned[1], cleaned[0])
        elif i == len(cleaned) - 1:
            tangent = _sub(cleaned[-1], cleaned[-2])
        else:
            tangent = _sub(cleaned[i + 1], cleaned[i - 1])
        tangent = _norm(tangent)
        if _dot(tangent, tangent) <= 0:
            raise GeometryError("sweep path has a zero-length tangent.")
        up = (0.0, 0.0, 1.0) if abs(tangent[2]) < 0.9 else (0.0, 1.0, 0.0)
        side = _norm(_cross(up, tangent))
        up2 = _norm(_cross(tangent, side))
        for (x, y) in ring2d:
            vertices.append(_add(p, _add(_mul(side, x), _mul(up2, y))))
    faces = []
    for s in range(len(cleaned) - 1):
        for i in range(count):
            j = (i + 1) % count
            a = s * count + i
            b = s * count + j
            c = (s + 1) * count + i
            d = (s + 1) * count + j
            faces.append((a, b, d))
            faces.append((a, d, c))
    start_tris = _triangulate_polygon(ring2d)
    end_tris = _triangulate_polygon(ring2d)
    end_offset = (len(cleaned) - 1) * count
    for (ia, ib, ic) in start_tris:
        faces.append((ia, ic, ib))
    for (ia, ib, ic) in end_tris:
        faces.append((ia + end_offset, ib + end_offset, ic + end_offset))
    return _finalize(_new_mesh(vertices, faces))


# ---------------------------------------------------------------------------
# Safe parametric surface expressions
# ---------------------------------------------------------------------------

_EXPR_FUNCS = {
    "sin": math.sin, "cos": math.cos, "tan": math.tan,
    "asin": math.asin, "acos": math.acos, "atan": math.atan, "atan2": math.atan2,
    "sqrt": math.sqrt, "abs": abs, "exp": math.exp, "log": math.log,
    "floor": math.floor, "ceil": math.ceil, "min": min, "max": max,
    "pow": pow, "sinh": math.sinh, "cosh": math.cosh, "tanh": math.tanh,
}
_EXPR_CONSTS = {"pi": math.pi, "e": math.e, "tau": 2 * math.pi}
_EXPR_VARS = {"u", "v", "w"}
_ALLOWED_BINOPS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.Mod)


def _check_expression(expr):
    if not isinstance(expr, str) or not expr.strip():
        raise GeometryError("Parametric surface expressions must be non-empty strings.")
    if len(expr) > MAX_EXPR_LENGTH:
        raise GeometryError(f"Parametric surface expression exceeds {MAX_EXPR_LENGTH} characters.")
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as error:
        raise GeometryError(f"Invalid parametric expression: {error.msg}.") from error
    nodes = 0
    for node in ast.walk(tree):
        nodes += 1
        if nodes > 200:
            raise GeometryError("Parametric expression is too complex.")
        if isinstance(node, ast.Expression):
            continue
        if isinstance(node, ast.Constant):
            if not isinstance(node.value, (int, float)) or isinstance(node.value, bool):
                raise GeometryError("Parametric expressions may only use numbers.")
            continue
        if isinstance(node, ast.Name):
            if node.id not in _EXPR_VARS and node.id not in _EXPR_FUNCS and node.id not in _EXPR_CONSTS:
                raise GeometryError(f"Parametric expression uses an unknown name: {node.id}.")
            continue
        if isinstance(node, ast.BinOp):
            if not isinstance(node.op, _ALLOWED_BINOPS):
                raise GeometryError("Parametric expression uses an unsupported operator.")
            continue
        if isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, (ast.UAdd, ast.USub)):
                raise GeometryError("Parametric expression uses an unsupported unary operator.")
            continue
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in _EXPR_FUNCS:
                raise GeometryError("Parametric expression calls an unsupported function.")
            if node.keywords:
                raise GeometryError("Parametric expression function calls cannot use keywords.")
            continue
        if isinstance(node, (ast.Load, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.Mod, ast.UAdd, ast.USub)):
            continue
        raise GeometryError(f"Parametric expression uses an unsupported construct: {type(node).__name__}.")
    return tree


def _eval_expr(node, env):
    if isinstance(node, ast.Expression):
        return _eval_expr(node.body, env)
    if isinstance(node, ast.Constant):
        return float(node.value)
    if isinstance(node, ast.Name):
        if node.id in env:
            return env[node.id]
        if node.id in _EXPR_CONSTS:
            return _EXPR_CONSTS[node.id]
        if node.id in _EXPR_FUNCS:
            return _EXPR_FUNCS[node.id]
        raise GeometryError(f"Unknown parametric name: {node.id}.")
    if isinstance(node, ast.BinOp):
        left = _eval_expr(node.left, env)
        right = _eval_expr(node.right, env)
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        if isinstance(node.op, ast.Div):
            return left / right
        if isinstance(node.op, ast.Pow):
            return left ** right
        if isinstance(node.op, ast.Mod):
            return left % right
    if isinstance(node, ast.UnaryOp):
        value = _eval_expr(node.operand, env)
        return value if isinstance(node.op, ast.UAdd) else -value
    if isinstance(node, ast.Call):
        args = [_eval_expr(arg, env) for arg in node.args]
        return _EXPR_FUNCS[node.func.id](*args)
    raise GeometryError("Unsupported parametric expression node.")


def make_parametric_surface(spec):
    expressions = [_check_expression(spec.get(axis)) for axis in ("x", "y", "z")]
    u_range = spec.get("u_range", spec.get("u", [0.0, 2 * math.pi]))
    v_range = spec.get("v_range", spec.get("v", [0.0, 1.0]))
    if not isinstance(u_range, (list, tuple)) or len(u_range) != 2:
        raise GeometryError("parametric_surface u_range must be [min, max].")
    if not isinstance(v_range, (list, tuple)) or len(v_range) != 2:
        raise GeometryError("parametric_surface v_range must be [min, max].")
    u0, u1 = _number(u_range[0]), _number(u_range[1])
    v0, v1 = _number(v_range[0]), _number(v_range[1])
    segments = spec.get("segments", [48, 24])
    if isinstance(segments, (list, tuple)):
        useg, vseg = int(_number(segments[0])), int(_number(segments[1]))
    else:
        useg = vseg = int(_number(segments))
    useg = max(4, min(160, useg))
    vseg = max(3, min(120, vseg))
    vertices = []
    for i in range(useg + 1):
        u = u0 + (u1 - u0) * i / useg
        for j in range(vseg + 1):
            v = v0 + (v1 - v0) * j / vseg
            env = {"u": u, "v": v, "w": v}
            try:
                x = _eval_expr(expressions[0], env)
                y = _eval_expr(expressions[1], env)
                z = _eval_expr(expressions[2], env)
            except (ValueError, ZeroDivisionError, OverflowError, TypeError) as error:
                raise GeometryError(f"Parametric surface evaluation failed: {error}.") from error
            if not all(_finite(c) for c in (x, y, z)):
                raise GeometryError("Parametric surface produced a non-finite coordinate.")
            vertices.append((x, y, z))
    faces = []
    for i in range(useg):
        for j in range(vseg):
            a = i * (vseg + 1) + j
            b = (i + 1) * (vseg + 1) + j
            c = i * (vseg + 1) + j + 1
            d = (i + 1) * (vseg + 1) + j + 1
            faces.append((a, b, d))
            faces.append((a, d, c))
    return _finalize(_new_mesh(vertices, faces, closed=False), closed=False)


# ---------------------------------------------------------------------------
# Transforms and patterns
# ---------------------------------------------------------------------------


def _rotation_matrix(angles):
    rx, ry, rz = (math.radians(_number(a)) for a in angles)
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)
    # Intrinsic XYZ: R = Rz * Ry * Rx.
    return (
        (cz * cy, cz * sy * sx - sz * cx, cz * sy * cx + sz * sx),
        (sz * cy, sz * sy * sx + cz * cx, sz * sy * cx - cz * sx),
        (-sy, cy * sx, cy * cx),
    )


def _mat_vec(m, v):
    return (
        m[0][0] * v[0] + m[0][1] * v[1] + m[0][2] * v[2],
        m[1][0] * v[0] + m[1][1] * v[1] + m[1][2] * v[2],
        m[2][0] * v[0] + m[2][1] * v[1] + m[2][2] * v[2],
    )


def _transform_mesh(mesh, offset=(0, 0, 0), rotation=(0, 0, 0), scale=(1, 1, 1), mirror=None):
    matrix = _rotation_matrix(rotation)
    sx, sy, sz = (_number(c) for c in scale)
    if sx == 0 or sy == 0 or sz == 0:
        raise GeometryError("Scale factors must not be zero.")
    sx, sy, sz = abs(sx), abs(sy), abs(sz)
    vertices = []
    for v in mesh["vertices"]:
        x, y, z = v[0] * sx, v[1] * sy, v[2] * sz
        if mirror == "xy":
            z = -z
        elif mirror == "xz":
            y = -y
        elif mirror == "yz":
            x = -x
        elif mirror not in (None, ""):
            raise GeometryError("mirror plane must be 'xy', 'xz' or 'yz'.")
        r = _mat_vec(matrix, (x, y, z))
        vertices.append((r[0] + _number(offset[0]), r[1] + _number(offset[1]), r[2] + _number(offset[2])))
    faces = list(mesh["faces"])
    if mirror:
        faces = [(a, c, b) for (a, b, c) in faces]
    closed = mesh.get("closed", True)
    result = {"vertices": vertices, "faces": faces, "closed": closed}
    if closed:
        volume = _signed_volume(vertices, faces)
        if volume < 0:
            result["faces"] = [(a, c, b) for (a, b, c) in faces]
    return result


# ---------------------------------------------------------------------------
# BSP CSG booleans (union / difference / intersection)
# ---------------------------------------------------------------------------


class _Plane:
    __slots__ = ("normal", "w")

    def __init__(self, normal, w):
        self.normal = normal
        self.w = w

    @classmethod
    def from_points(cls, a, b, c):
        normal = _norm(_cross(_sub(b, a), _sub(c, a)))
        if _dot(normal, normal) <= 0:
            return None
        return cls(normal, _dot(normal, a))

    def flip(self):
        self.normal = _mul(self.normal, -1.0)
        self.w = -self.w

    def split_polygon(self, polygon, coplanar_front, coplanar_back, front, back):
        polygon_type = 0
        types = []
        for v in polygon.vertices:
            t = _dot(self.normal, v) - self.w
            typ = 2 if t < -EPSILON else (1 if t > EPSILON else 0)
            types.append(typ)
            polygon_type |= typ
        if polygon_type == 0:
            if _dot(self.normal, polygon.plane.normal) > 0:
                coplanar_front.append(polygon)
            else:
                coplanar_back.append(polygon)
        elif polygon_type == 1:
            front.append(polygon)
        elif polygon_type == 2:
            back.append(polygon)
        else:
            f, b = [], []
            vertices = polygon.vertices
            n = len(vertices)
            for i in range(n):
                j = (i + 1) % n
                ti, tj = types[i], types[j]
                vi, vj = vertices[i], vertices[j]
                if ti != 2:
                    f.append(vi)
                if ti != 1:
                    b.append(vi)
                if (ti | tj) == 3:
                    denom = _dot(self.normal, _sub(vj, vi))
                    if abs(denom) > 1e-12:
                        t = (self.w - _dot(self.normal, vi)) / denom
                        v = _add(vi, _mul(_sub(vj, vi), t))
                        f.append(v)
                        b.append(v)
            if len(f) >= 3:
                poly_f = _Polygon(f)
                if poly_f.valid:
                    front.append(poly_f)
            if len(b) >= 3:
                poly_b = _Polygon(b)
                if poly_b.valid:
                    back.append(poly_b)


class _Polygon:
    __slots__ = ("vertices", "plane", "valid")

    def __init__(self, vertices):
        self.vertices = vertices
        self.valid = False
        plane = None
        for i in range(1, len(vertices) - 1):
            plane = _Plane.from_points(vertices[0], vertices[i], vertices[i + 1])
            if plane is not None:
                break
        if plane is None:
            self.plane = _Plane((0.0, 0.0, 1.0), 0.0)
        else:
            self.plane = plane
            self.valid = True

    def flip(self):
        self.vertices = list(reversed(self.vertices))
        self.plane.flip()


class _Node:
    __slots__ = ("plane", "front", "back", "polygons")

    def __init__(self, polygons=None):
        self.plane = None
        self.front = None
        self.back = None
        self.polygons = []
        if polygons:
            self.build(polygons)

    def invert(self):
        for polygon in self.polygons:
            polygon.flip()
        if self.plane:
            self.plane.flip()
        if self.front:
            self.front.invert()
        if self.back:
            self.back.invert()
        self.front, self.back = self.back, self.front

    def clip_polygons(self, polygons):
        if not self.plane:
            return list(polygons)
        front, back = [], []
        for polygon in polygons:
            self.plane.split_polygon(polygon, front, back, front, back)
        if self.front:
            front = self.front.clip_polygons(front)
        if self.back:
            back = self.back.clip_polygons(back)
        else:
            back = []
        return front + back

    def clip_to(self, other):
        self.polygons = other.clip_polygons(self.polygons)
        if self.front:
            self.front.clip_to(other)
        if self.back:
            self.back.clip_to(other)

    def all_polygons(self):
        polygons = list(self.polygons)
        if self.front:
            polygons.extend(self.front.all_polygons())
        if self.back:
            polygons.extend(self.back.all_polygons())
        return polygons

    def build(self, polygons):
        if not polygons:
            return
        if not self.plane:
            # Copy the plane: each polygon owns its plane object, and
            # invert() flips polygon planes independently of the node plane.
            source_plane = polygons[0].plane
            self.plane = _Plane(source_plane.normal, source_plane.w)
        front, back = [], []
        for polygon in polygons:
            self.plane.split_polygon(polygon, self.polygons, self.polygons, front, back)
        if front:
            if not self.front:
                self.front = _Node()
            self.front.build(front)
        if back:
            if not self.back:
                self.back = _Node()
            self.back.build(back)


def _mesh_to_polygons(mesh):
    polygons = []
    vertices = mesh["vertices"]
    for tri in mesh["faces"]:
        try:
            polygon = _Polygon([vertices[tri[0]], vertices[tri[1]], vertices[tri[2]]])
        except (IndexError, TypeError):
            continue
        if polygon.valid:
            polygons.append(polygon)
    return polygons


def _polygons_to_mesh(polygons):
    vertices = []
    faces = []
    for polygon in polygons:
        pts = polygon.vertices
        if len(pts) < 3:
            continue
        base = len(vertices)
        vertices.extend(pts)
        for i in range(1, len(pts) - 1):
            faces.append((base, base + i, base + i + 1))
    mesh = _finalize(_new_mesh(vertices, faces))
    return mesh


def _csg_op(a, b, operation):
    if len(a["faces"]) > 20000 or len(b["faces"]) > 20000:
        raise GeometryError("Boolean operation input is too complex (limit is 20,000 triangles per operand).")
    poly_a = _mesh_to_polygons(a)
    poly_b = _mesh_to_polygons(b)
    node_a = _Node(poly_a)
    node_b = _Node(poly_b)
    if len(node_a.all_polygons()) + len(node_b.all_polygons()) > 60000:
        raise GeometryError(
            "Boolean geometry became too complex for the built-in CSG kernel; "
            "simplify the shapes, reduce segment counts, or build the parts separately."
        )
    if operation == "union":
        node_a.clip_to(node_b)
        node_b.clip_to(node_a)
        node_b.invert()
        node_b.clip_to(node_a)
        node_b.invert()
        node_a.build(node_b.all_polygons())
    elif operation == "subtract":
        node_a.invert()
        node_a.clip_to(node_b)
        node_b.clip_to(node_a)
        node_b.invert()
        node_b.clip_to(node_a)
        node_b.invert()
        node_a.build(node_b.all_polygons())
        node_a.invert()
    elif operation == "intersect":
        node_a.invert()
        node_b.clip_to(node_a)
        node_b.invert()
        node_a.clip_to(node_b)
        node_b.clip_to(node_a)
        node_a.build(node_b.all_polygons())
        node_a.invert()
    else:
        raise GeometryError(f"Unknown boolean operation: {operation}.")
    result = _polygons_to_mesh(node_a.all_polygons())
    if not result["faces"]:
        raise GeometryError(f"The {operation} operation produced an empty solid.")
    return result


def _csg_union(a, b):
    return _csg_op(a, b, "union")


def _csg_subtract(a, b):
    return _csg_op(a, b, "subtract")


def _csg_intersect(a, b):
    return _csg_op(a, b, "intersect")


# ---------------------------------------------------------------------------
# Expression / parameter resolution and op evaluation
# ---------------------------------------------------------------------------


def resolve_params(value, params, depth=0):
    """Resolve ``"$name"`` parameter references recursively."""
    if depth > 24:
        raise GeometryError("Parameter reference nesting is too deep.")
    if isinstance(value, str) and value.startswith("$") and len(value) > 1:
        name = value[1:]
        if name not in params:
            raise GeometryError(f"Unknown parameter reference: ${name}.")
        resolved = params[name]
        return resolve_params(resolved, params, depth + 1)
    if isinstance(value, list):
        return [resolve_params(item, params, depth + 1) for item in value]
    if isinstance(value, dict):
        return {key: resolve_params(item, params, depth + 1) for key, item in value.items()}
    return value


def _check_ops_tree(ops):
    count = 0
    stack = [(ops, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > MAX_OP_DEPTH:
            raise GeometryError(f"Geometry operations exceed the nesting limit ({MAX_OP_DEPTH}).")
        count += 1
        if count > MAX_OP_NODES:
            raise GeometryError(f"Geometry operations exceed the node limit ({MAX_OP_NODES}).")
        if not isinstance(node, dict):
            raise GeometryError("Each geometry operation must be an object with an 'op' field.")
        op = str(node.get("op") or "").strip().lower()
        if not op:
            raise GeometryError("A geometry operation is missing its 'op' name.")
        children = []
        if op in ("union", "intersect"):
            children = node.get("children") or []
            if not isinstance(children, list) or not children:
                raise GeometryError(f"'{op}' needs a non-empty 'children' list.")
            if len(children) > 32:
                raise GeometryError(f"'{op}' supports at most 32 children.")
            stack.extend((child, depth + 1) for child in children)
        elif op == "difference":
            children = [node.get("base")] + list(node.get("tools") or [])
            if node.get("base") is None or not isinstance(node.get("tools"), list) or not node.get("tools"):
                raise GeometryError("difference needs 'base' and a non-empty 'tools' list.")
            stack.extend((child, depth + 1) for child in children)
        elif op in ("translate", "rotate", "scale", "mirror"):
            if node.get("child") is None:
                raise GeometryError(f"'{op}' needs a 'child' operation.")
            stack.append((node.get("child"), depth + 1))
        elif op in ("pattern", "pattern_radial"):
            if node.get("child") is None:
                raise GeometryError(f"'{op}' needs a 'child' operation.")
            count_value = int(_number(node.get("count")))
            if not 2 <= count_value <= 96:
                raise GeometryError(f"'{op}' count must be between 2 and 96.")
            stack.append((node.get("child"), depth + 1))
        elif op == "loft":
            sections = node.get("sections")
            if not isinstance(sections, list) or len(sections) < 2:
                raise GeometryError("loft needs at least two sections.")
        elif op == "extrude":
            if not isinstance(node.get("profile"), dict):
                raise GeometryError("extrude needs a profile object.")
        elif op == "parametric_surface":
            for axis in ("x", "y", "z"):
                _check_expression(node.get(axis))
        elif op in ("box", "cylinder", "cone", "sphere", "torus", "prism", "extrude", "revolve",
                    "loft", "sweep", "union", "difference", "intersect", "translate", "rotate",
                    "scale", "mirror", "pattern", "pattern_radial", "parametric_surface", "mesh"):
            pass
        elif op == "import_mesh":
            if not isinstance(node.get("file"), str) or not node["file"].strip():
                raise GeometryError("import_mesh needs a 'file' name.")
        else:
            raise GeometryError(f"Unsupported geometry operation: {op}.")


def _eval_op(op, params):
    if not isinstance(op, dict):
        raise GeometryError("Geometry operations must be objects.")
    node = resolve_params(op, params)
    name = str(node.get("op") or "").strip().lower()
    if name == "box":
        return make_box(node.get("size"))
    if name == "cylinder":
        radius = _number(node.get("radius"))
        height = _number(node.get("height"))
        if radius <= 0 or height <= 0:
            raise GeometryError("cylinder radius and height must be positive.")
        segments = max(8, min(160, int(_number(node.get("segments", 32)))))
        return extrude_profile({"type": "circle", "radius": radius, "segments": segments}, height)
    if name == "cone":
        r1 = _number(node.get("radius1", node.get("radius_bottom", 0.0)))
        r2 = _number(node.get("radius2", node.get("radius_top", 0.0)))
        height = _number(node.get("height"))
        if height <= 0 or r1 < 0 or r2 < 0 or (r1 <= 0 and r2 <= 0):
            raise GeometryError("cone needs positive height and at least one positive radius.")
        segments = max(8, min(160, int(_number(node.get("segments", 32)))))
        if r2 <= 0:
            # Pointed cone: loft to a tiny top radius, then weld.
            top_radius = max(1e-3, r1 * 1e-3)
            if r1 <= 0:
                raise GeometryError("cone needs a positive base radius.")
            return loft_profiles([
                {"z": -height / 2.0, "profile": {"type": "circle", "radius": r1, "segments": segments}},
                {"z": height / 2.0, "profile": {"type": "circle", "radius": top_radius, "segments": segments}},
            ])
        if r1 <= 0:
            return loft_profiles([
                {"z": -height / 2.0, "profile": {"type": "circle", "radius": max(1e-3, r2 * 1e-3), "segments": segments}},
                {"z": height / 2.0, "profile": {"type": "circle", "radius": r2, "segments": segments}},
            ])
        return loft_profiles([
            {"z": -height / 2.0, "profile": {"type": "circle", "radius": r1, "segments": segments}},
            {"z": height / 2.0, "profile": {"type": "circle", "radius": r2, "segments": segments}},
        ])
    if name == "sphere":
        radius = _number(node.get("radius"))
        return make_uv_sphere(radius, node.get("segments", (24, 16)))
    if name == "torus":
        return make_torus(_number(node.get("major_radius")), _number(node.get("minor_radius")),
                          node.get("segments", (48, 16)))
    if name == "prism":
        points = node.get("points")
        height = _number(node.get("height"))
        return extrude_profile({"type": "polygon", "points": points}, height)
    if name == "extrude":
        return extrude_profile(node.get("profile"), node.get("height"), node.get("holes"))
    if name == "revolve":
        return revolve_profile(node.get("profile"), node.get("angle", 360.0), node.get("segments", 48))
    if name == "loft":
        return loft_profiles(node.get("sections"))
    if name == "sweep":
        return sweep_profile(node.get("profile"), node.get("path"))
    if name == "parametric_surface":
        return make_parametric_surface(node)
    if name == "import_mesh":
        raise GeometryError("import_mesh must be resolved before geometry evaluation.")
    if name == "mesh":
        raw_vertices = node.get("vertices")
        raw_faces = node.get("faces")
        if not isinstance(raw_vertices, list) or not isinstance(raw_faces, list):
            raise GeometryError("mesh operation needs 'vertices' and 'faces' lists.")
        if len(raw_vertices) > 60000 or len(raw_faces) > 80000:
            raise GeometryError("Imported mesh exceeds the supported size.")
        vertices = []
        for v in raw_vertices:
            if not isinstance(v, (list, tuple)) or len(v) != 3:
                raise GeometryError("Mesh vertices must be [x, y, z].")
            vertices.append((_number(v[0]), _number(v[1]), _number(v[2])))
        faces = []
        for f in raw_faces:
            if not isinstance(f, (list, tuple)) or len(f) < 3:
                raise GeometryError("Mesh faces need at least 3 indices.")
            indices = []
            for index in f:
                if not isinstance(index, int) or index < 0 or index >= len(vertices):
                    raise GeometryError("Mesh face references an invalid vertex index.")
                indices.append(index)
            for i in range(1, len(indices) - 1):
                faces.append((indices[0], indices[i], indices[i + 1]))
        if not faces:
            raise GeometryError("Mesh operation produced no triangles.")
        return _finalize(_new_mesh(vertices, faces))
    if name == "translate":
        child = _eval_op(node.get("child"), params)
        offset = node.get("offset", [0, 0, 0])
        if not isinstance(offset, (list, tuple)) or len(offset) != 3:
            raise GeometryError("translate offset must be [x, y, z].")
        return _transform_mesh(child, offset=offset)
    if name == "rotate":
        child = _eval_op(node.get("child"), params)
        angles = node.get("angles", node.get("rotation", [0, 0, 0]))
        if isinstance(angles, dict):
            angles = [angles.get("x", 0), angles.get("y", 0), angles.get("z", 0)]
        if not isinstance(angles, (list, tuple)) or len(angles) != 3:
            raise GeometryError("rotate angles must be [rx, ry, rz] in degrees.")
        return _transform_mesh(child, rotation=angles)
    if name == "scale":
        child = _eval_op(node.get("child"), params)
        factor = node.get("factor", node.get("scale", 1.0))
        if _finite(factor):
            scale = [float(factor)] * 3
        elif isinstance(factor, (list, tuple)) and len(factor) == 3:
            scale = [_number(c) for c in factor]
        else:
            raise GeometryError("scale factor must be a number or [sx, sy, sz].")
        return _transform_mesh(child, scale=scale)
    if name == "mirror":
        child = _eval_op(node.get("child"), params)
        return _transform_mesh(child, mirror=node.get("plane", "xy"))
    if name == "union":
        children = node.get("children") or []
        if not isinstance(children, list) or not children:
            raise GeometryError("union needs a non-empty children list.")
        result = _eval_op(children[0], params)
        for child in children[1:]:
            result = _csg_union(result, _eval_op(child, params))
        return result
    if name == "difference":
        base = _eval_op(node.get("base"), params)
        tools = node.get("tools")
        if not isinstance(tools, list) or not tools:
            raise GeometryError("difference needs a non-empty tools list.")
        for tool in tools:
            base = _csg_subtract(base, _eval_op(tool, params))
        return base
    if name == "intersect":
        children = node.get("children") or []
        if not isinstance(children, list) or len(children) < 2:
            raise GeometryError("intersect needs at least two children.")
        result = _eval_op(children[0], params)
        for child in children[1:]:
            result = _csg_intersect(result, _eval_op(child, params))
        return result
    if name == "pattern":
        child = _eval_op(node.get("child"), params)
        count_value = int(_number(node.get("count")))
        step = node.get("step", [0, 0, 0])
        if not isinstance(step, (list, tuple)) or len(step) != 3:
            raise GeometryError("pattern step must be [dx, dy, dz].")
        copies = []
        for i in range(count_value):
            copies.append(_transform_mesh(child, offset=[step[0] * i, step[1] * i, step[2] * i]))
        return _finalize(_new_mesh(*_concat_mesh_parts(copies)))
    if name == "pattern_radial":
        child = _eval_op(node.get("child"), params)
        count_value = int(_number(node.get("count")))
        total = _number(node.get("angle", 360.0))
        axis = str(node.get("axis") or "z").strip().lower()
        if axis not in ("x", "y", "z"):
            raise GeometryError("pattern_radial axis must be x, y or z.")
        center = node.get("center", [0, 0, 0])
        if not isinstance(center, (list, tuple)) or len(center) != 3:
            raise GeometryError("pattern_radial center must be [x, y, z].")
        copies = []
        cx, cy, cz = (_number(c) for c in center)
        for i in range(count_value):
            angle = total * i / count_value if abs(total - 360.0) < 1e-6 else total * i / max(1, count_value - 1)
            angles = [0.0, 0.0, 0.0]
            angles[{"x": 0, "y": 1, "z": 2}[axis]] = angle
            source = child
            if abs(cx) > 1e-9 or abs(cy) > 1e-9 or abs(cz) > 1e-9:
                # Rotate about the given center: bring to origin, rotate, move back.
                source = _transform_mesh(child, offset=[-cx, -cy, -cz])
            rotated = _transform_mesh(source, rotation=angles)
            if abs(cx) > 1e-9 or abs(cy) > 1e-9 or abs(cz) > 1e-9:
                rotated = _transform_mesh(rotated, offset=[cx, cy, cz])
            copies.append(rotated)
        return _finalize(_new_mesh(*_concat_mesh_parts(copies)))
    raise GeometryError(f"Unsupported geometry operation: {name or '(empty)'}.")


def _concat_mesh_parts(meshes):
    vertices = []
    faces = []
    for mesh in meshes:
        offset = len(vertices)
        vertices.extend(mesh["vertices"])
        faces.extend((a + offset, b + offset, c + offset) for (a, b, c) in mesh["faces"])
    return vertices, faces


def validate_ops(ops):
    """Raise GeometryError when an op tree is malformed or exceeds limits."""
    _check_ops_tree(ops)
    return True


def evaluate_ops(ops, params, closed_required=True):
    """Evaluate one part's op tree -> (mesh, metrics, errors, warnings)."""
    _check_ops_tree(ops)
    mesh = _eval_op(ops, params)
    metrics, errors, warnings = analyze_mesh(mesh, closed_required=closed_required)
    return mesh, metrics, errors, warnings
