"""F.R.I.D.A.Y. WORKSPACE — safe local calculation engine.

Pure-stdlib math with no ``eval`` and no network: an AST-whitelisted
expression evaluator plus statistics, unit conversion, and vector/matrix
helpers. numpy is used opportunistically for eigenvalues when installed and
falls back to analytic formulas otherwise.

Design rule from the Workspace spec: the LLM *interprets*, this engine
*calculates*. Every numeric answer surfaced in the Workspace comes from here
or from the frontend's own numeric code — never from model arithmetic.

Every public function returns a result dict and never raises: bad input
yields ``{"ok": False, "error": ...}`` so a malformed command can never take
the Workspace down.
"""

from __future__ import annotations

import ast
import math
import operator
import statistics
from typing import Any

# ---------------------------------------------------------------------------
# Whitelisted AST expression evaluator
# ---------------------------------------------------------------------------

_MAX_EXPRESSION_LENGTH = 500
_MAX_EXPRESSION_NODES = 200

_BIN_OPS: dict[type, Any] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

_UNARY_OPS: dict[type, Any] = {
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}

_CONSTANTS: dict[str, float] = {
    "pi": math.pi,
    "e": math.e,
    "tau": math.tau,
    "inf": math.inf,
}

_FUNCTIONS: dict[str, Any] = {
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "asin": math.asin,
    "acos": math.acos,
    "atan": math.atan,
    "atan2": math.atan2,
    "sinh": math.sinh,
    "cosh": math.cosh,
    "tanh": math.tanh,
    "sqrt": math.sqrt,
    "log": math.log,
    "log10": math.log10,
    "log2": math.log2,
    "exp": math.exp,
    "abs": abs,
    "floor": math.floor,
    "ceil": math.ceil,
    "round": round,
    "min": min,
    "max": max,
    "pow": pow,
    "hypot": math.hypot,
    "degrees": math.degrees,
    "radians": math.radians,
    "factorial": math.factorial,
}


class _SafeEvaluator(ast.NodeVisitor):
    """Evaluate a whitelisted arithmetic AST. Raises ValueError on anything else."""

    def eval(self, node: ast.AST) -> Any:
        if isinstance(node, ast.Expression):
            return self.eval(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise ValueError(f"Only numeric constants are allowed, got: {node.value!r}")
            return node.value
        if isinstance(node, ast.BinOp):
            op_type = type(node.op)
            if op_type is ast.BitXor:
                # Calculator convention: "^" means exponentiation, not XOR.
                op_type = ast.Pow
            if op_type not in _BIN_OPS:
                raise ValueError("Unsupported operator.")
            left = self.eval(node.left)
            right = self.eval(node.right)
            if op_type is ast.Pow:
                # Guard huge exponents that could hang the evaluator.
                if abs(right) > 1000:
                    raise ValueError("Exponent too large.")
                if left == 0 and right < 0:
                    raise ValueError("Zero cannot be raised to a negative power.")
            if isinstance(left, complex) or isinstance(right, complex):
                raise ValueError("Complex results are not supported.")
            return _BIN_OPS[op_type](left, right)
        if isinstance(node, ast.UnaryOp):
            op_type = type(node.op)
            if op_type not in _UNARY_OPS:
                raise ValueError("Unsupported unary operator.")
            return _UNARY_OPS[op_type](self.eval(node.operand))
        if isinstance(node, ast.Name):
            if node.id in _CONSTANTS:
                return _CONSTANTS[node.id]
            raise ValueError(f"Unknown symbol: {node.id}")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in _FUNCTIONS:
                raise ValueError("Unknown function.")
            if node.keywords:
                raise ValueError("Keyword arguments are not supported.")
            args = [self.eval(arg) for arg in node.args]
            return _FUNCTIONS[node.func.id](*args)
        raise ValueError("This expression contains unsupported syntax.")


def safe_calculate(expression: str) -> dict[str, Any]:
    """Evaluate a numeric expression locally. Never raises.

    Returns ``{"ok": True, "value": float, "formatted": str}`` or
    ``{"ok": False, "error": str}``.
    """
    text = (expression or "").strip().rstrip("?").strip()
    if not text:
        return {"ok": False, "error": "Empty expression."}
    if len(text) > _MAX_EXPRESSION_LENGTH:
        return {"ok": False, "error": "Expression too long."}
    # Reject attribute access outright (covers most sandbox-escape attempts).
    if "." in text and not _is_numeric_dot(text):
        return {"ok": False, "error": "Attribute access is not allowed."}
    try:
        tree = ast.parse(text, mode="eval")
    except (SyntaxError, ValueError, MemoryError, RecursionError):
        return {"ok": False, "error": "Could not parse the expression."}
    try:
        node_count = sum(1 for _ in ast.walk(tree))
        if node_count > _MAX_EXPRESSION_NODES:
            return {"ok": False, "error": "Expression too complex."}
        value = _SafeEvaluator().eval(tree)
    except ZeroDivisionError:
        return {"ok": False, "error": "Division by zero."}
    except (ValueError, OverflowError, TypeError) as error:
        return {"ok": False, "error": str(error) or "Invalid expression."}
    except RecursionError:
        return {"ok": False, "error": "Expression too deeply nested."}
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return {"ok": False, "error": "The result is not a real number."}
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return {"ok": False, "error": "The result is not a finite number."}
    return {"ok": True, "value": value, "formatted": _format_number(value)}


def _is_numeric_dot(text: str) -> bool:
    """True when every '.' in the text is a decimal point inside a number."""
    for token in text.replace("(", " ").replace(")", " ").replace(",", " ").split():
        for part in token.split("."):
            if part and not _is_number(part):
                return False
    return True


def _is_number(text: str) -> bool:
    try:
        float(text)
        return True
    except ValueError:
        return False


def _format_number(value: float) -> str:
    if isinstance(value, int) or (isinstance(value, float) and value.is_integer() and abs(value) < 1e15):
        return str(int(value))
    return f"{value:.6g}"


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------

def calculate_stats(numbers: list[float]) -> dict[str, Any]:
    """Descriptive statistics for a list of numbers. Never raises."""
    if not isinstance(numbers, list) or not numbers:
        return {"ok": False, "error": "Provide a non-empty list of numbers."}
    values: list[float] = []
    for item in numbers:
        try:
            if isinstance(item, bool) or not isinstance(item, (int, float)):
                raise TypeError
            values.append(float(item))
        except (TypeError, ValueError):
            return {"ok": False, "error": f"Not a number: {item!r}"}
    if len(values) == 1:
        stdev_value = 0.0
    else:
        try:
            stdev_value = statistics.stdev(values)
        except statistics.StatisticsError:
            stdev_value = 0.0
    return {
        "ok": True,
        "count": len(values),
        "sum": sum(values),
        "mean": statistics.fmean(values),
        "median": statistics.median(values),
        "min": min(values),
        "max": max(values),
        "variance": statistics.pvariance(values),
        "stdev": stdev_value,
    }


# ---------------------------------------------------------------------------
# Unit conversion
# ---------------------------------------------------------------------------

# Every category maps a unit -> factor to its SI base unit.
_UNIT_TABLE: dict[str, dict[str, float]] = {
    "length": {"m": 1.0, "km": 1000.0, "cm": 0.01, "mm": 0.001, "mi": 1609.344,
               "mile": 1609.344, "yd": 0.9144, "ft": 0.3048, "in": 0.0254, "nmi": 1852.0},
    "mass": {"kg": 1.0, "g": 0.001, "mg": 1e-6, "t": 1000.0, "lb": 0.45359237,
             "oz": 0.028349523125, "st": 6.35029318},
    "time": {"s": 1.0, "ms": 0.001, "min": 60.0, "h": 3600.0, "day": 86400.0},
    "speed": {"m/s": 1.0, "km/h": 1.0 / 3.6, "mph": 0.44704, "knot": 0.514444, "c": 299792458.0},
    "angle": {"rad": 1.0, "deg": math.pi / 180.0, "grad": math.pi / 200.0, "turn": 2 * math.pi},
    "energy": {"J": 1.0, "kJ": 1000.0, "cal": 4.184, "kcal": 4184.0, "Wh": 3600.0,
               "kWh": 3.6e6, "eV": 1.602176634e-19},
    "pressure": {"Pa": 1.0, "kPa": 1000.0, "bar": 1e5, "atm": 101325.0, "psi": 6894.757},
    "data": {"B": 1.0, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12,
             "KiB": 1024.0, "MiB": 1024.0**2, "GiB": 1024.0**3},
}


def _temperature_convert(value: float, source: str, target: str) -> float:
    to_celsius = {"c": lambda v: v, "f": lambda v: (v - 32) * 5 / 9,
                  "k": lambda v: v - 273.15, "celsius": lambda v: v,
                  "fahrenheit": lambda v: (v - 32) * 5 / 9, "kelvin": lambda v: v - 273.15}
    from_celsius = {"c": lambda v: v, "f": lambda v: v * 9 / 5 + 32,
                    "k": lambda v: v + 273.15, "celsius": lambda v: v,
                    "fahrenheit": lambda v: v * 9 / 5 + 32, "kelvin": lambda v: v + 273.15}
    low_source, low_target = source.lower(), target.lower()
    if low_source not in to_celsius or low_target not in from_celsius:
        raise ValueError(f"Unknown temperature unit: {source if low_source not in to_celsius else target}")
    celsius = to_celsius[low_source](value)
    return from_celsius[low_target](celsius)


def convert_units(value: float, source: str, target: str) -> dict[str, Any]:
    """Convert between compatible units. Never raises."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return {"ok": False, "error": f"Value is not numeric: {value!r}"}
    source_unit = str(source or "").strip()
    target_unit = str(target or "").strip()
    if not source_unit or not target_unit:
        return {"ok": False, "error": "Both a source and a target unit are required."}
    if source_unit.lower() in ("c", "f", "k", "celsius", "fahrenheit", "kelvin"):
        try:
            result = _temperature_convert(value, source_unit, target_unit)
        except ValueError as error:
            return {"ok": False, "error": str(error)}
        return {"ok": True, "value": result, "formatted": f"{_format_number(result)} {target_unit}"}
    for category, units in _UNIT_TABLE.items():
        if source_unit in units and target_unit in units:
            result = value * units[source_unit] / units[target_unit]
            return {"ok": True, "value": result,
                    "formatted": f"{_format_number(result)} {target_unit}", "category": category}
    return {"ok": False, "error": f"Incompatible or unknown units: {source_unit} -> {target_unit}"}


# ---------------------------------------------------------------------------
# Vectors, matrices, geometry
# ---------------------------------------------------------------------------

def _as_float_list(raw: Any, name: str, expected_length: int | None = None) -> list[float]:
    if not isinstance(raw, list):
        raise ValueError(f"{name} must be a list of numbers.")
    values: list[float] = []
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ValueError(f"{name} contains a non-numeric value: {item!r}")
        values.append(float(item))
    if expected_length is not None and len(values) != expected_length:
        raise ValueError(f"{name} must have exactly {expected_length} components.")
    return values


def vector_info(raw: Any) -> dict[str, Any]:
    """Magnitude plus normalized direction for a 2D/3D vector."""
    try:
        components = _as_float_list(raw, "vector")
    except ValueError as error:
        return {"ok": False, "error": str(error)}
    if len(components) not in (2, 3):
        return {"ok": False, "error": "Vector must be 2D or 3D."}
    magnitude = math.sqrt(sum(component * component for component in components))
    result: dict[str, Any] = {"ok": True, "magnitude": magnitude,
                              "formatted": f"|v| = {_format_number(magnitude)}"}
    if magnitude > 0:
        result["unit"] = [component / magnitude for component in components]
    return result


def dot_product(a: Any, b: Any) -> dict[str, Any]:
    try:
        left = _as_float_list(a, "vector a")
        right = _as_float_list(b, "vector b")
    except ValueError as error:
        return {"ok": False, "error": str(error)}
    if len(left) != len(right) or not left:
        return {"ok": False, "error": "Vectors must have the same non-zero dimension."}
    value = sum(x * y for x, y in zip(left, right))
    return {"ok": True, "value": value, "formatted": f"a·b = {_format_number(value)}"}


def cross_product(a: Any, b: Any) -> dict[str, Any]:
    try:
        left = _as_float_list(a, "vector a", 3)
        right = _as_float_list(b, "vector b", 3)
    except ValueError as error:
        return {"ok": False, "error": str(error)}
    value = [left[1] * right[2] - left[2] * right[1],
             left[2] * right[0] - left[0] * right[2],
             left[0] * right[1] - left[1] * right[0]]
    return {"ok": True, "value": value,
            "formatted": f"({', '.join(_format_number(component) for component in value)})"}


def angle_between(a: Any, b: Any) -> dict[str, Any]:
    """Angle between two vectors in degrees (also returned in radians)."""
    try:
        left = _as_float_list(a, "vector a")
        right = _as_float_list(b, "vector b")
    except ValueError as error:
        return {"ok": False, "error": str(error)}
    if len(left) != len(right) or not left:
        return {"ok": False, "error": "Vectors must have the same non-zero dimension."}
    dot = sum(x * y for x, y in zip(left, right))
    norm_a = math.sqrt(sum(x * x for x in left))
    norm_b = math.sqrt(sum(y * y for y in right))
    if norm_a == 0 or norm_b == 0:
        return {"ok": False, "error": "Zero-length vector has no angle."}
    cosine = max(-1.0, min(1.0, dot / (norm_a * norm_b)))
    radians = math.acos(cosine)
    return {"ok": True, "radians": radians, "degrees": math.degrees(radians),
            "formatted": f"{_format_number(math.degrees(radians))}°"}


def distance_3d(a: Any, b: Any) -> dict[str, Any]:
    """Euclidean distance between two 2D/3D points (measurement mode math)."""
    try:
        left = _as_float_list(a, "point a")
        right = _as_float_list(b, "point b")
    except ValueError as error:
        return {"ok": False, "error": str(error)}
    if len(left) != len(right) or not left:
        return {"ok": False, "error": "Points must have the same dimension."}
    value = math.sqrt(sum((x - y) ** 2 for x, y in zip(left, right)))
    return {"ok": True, "value": value, "formatted": f"{_format_number(value)} units"}


def matrix_determinant(raw: Any) -> dict[str, Any]:
    """Determinant for square matrices up to 4x4 (recursive cofactor expansion)."""
    try:
        matrix = _matrix(raw)
    except ValueError as error:
        return {"ok": False, "error": str(error)}
    size = len(matrix)
    if size > 4:
        return {"ok": False, "error": "Determinant supports matrices up to 4x4."}
    value = _det(matrix)
    return {"ok": True, "value": value, "formatted": f"det = {_format_number(value)}"}


def _matrix(raw: Any) -> list[list[float]]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("Matrix must be a non-empty list of rows.")
    matrix: list[list[float]] = []
    for row in raw:
        if not isinstance(row, list):
            raise ValueError("Each matrix row must be a list of numbers.")
        matrix.append(_as_float_list(row, "matrix row"))
    width = len(matrix[0])
    if any(len(row) != width for row in matrix) or width != len(matrix):
        raise ValueError("Matrix must be square (same number of rows and columns).")
    return matrix


def _det(matrix: list[list[float]]) -> float:
    size = len(matrix)
    if size == 1:
        return matrix[0][0]
    if size == 2:
        return matrix[0][0] * matrix[1][1] - matrix[0][1] * matrix[1][0]
    total = 0.0
    for column in range(size):
        minor = [row[:column] + row[column + 1:] for row in matrix[1:]]
        sign = -1.0 if column % 2 else 1.0
        total += sign * matrix[0][column] * _det(minor)
    return total


def matrix_eigenvalues(raw: Any) -> dict[str, Any]:
    """Eigenvalues for 2x2 (analytic) and 3x3 (numpy when available) matrices."""
    try:
        matrix = _matrix(raw)
    except ValueError as error:
        return {"ok": False, "error": str(error)}
    size = len(matrix)
    if size == 2:
        trace = matrix[0][0] + matrix[1][1]
        determinant = matrix[0][0] * matrix[1][1] - matrix[0][1] * matrix[1][0]
        discriminant = trace * trace / 4.0 - determinant
        if discriminant >= 0:
            root = math.sqrt(discriminant)
            values = [trace / 2.0 + root, trace / 2.0 - root]
        else:
            real = trace / 2.0
            imaginary = math.sqrt(-discriminant)
            values = [complex(real, imaginary), complex(real, -imaginary)]
        return {"ok": True, "eigenvalues": [_format_eigen(value) for value in values],
                "complex": discriminant < 0}
    if size == 3:
        try:
            import numpy

            values = numpy.linalg.eigvals(numpy.array(matrix, dtype=float)).tolist()
        except ImportError:
            return {"ok": False, "error": "3x3 eigenvalues need numpy; install it or use a 2x2 matrix."}
        except Exception as error:  # numpy numerical failure
            return {"ok": False, "error": f"Eigenvalue computation failed: {error}"}
        return {"ok": True, "eigenvalues": [_format_eigen(value) for value in values]}
    return {"ok": False, "error": "Eigenvalues support 2x2 and 3x3 matrices."}


def _format_eigen(value: Any) -> str:
    if isinstance(value, complex):
        if abs(value.imag) < 1e-12:
            return _format_number(value.real)
        return f"{value.real:.4g} {'+' if value.imag >= 0 else '−'} {abs(value.imag):.4g}i"
    return _format_number(value)


# ---------------------------------------------------------------------------
# Dispatch for workspace "calculate" commands
# ---------------------------------------------------------------------------

def run_calculation(payload: dict[str, Any]) -> dict[str, Any]:
    """Run one calculation request from the workspace command pipeline.

    payload: ``{"calculation": "expression"}`` or
    ``{"calculation": "stats", "numbers": [...]}`` or
    ``{"calculation": "convert", "value": 1, "from": "km", "to": "mi"}`` etc.
    """
    if not isinstance(payload, dict):
        return {"ok": False, "error": "Calculation payload must be an object."}
    kind = str(payload.get("calculation") or payload.get("kind") or "expression").strip().lower()

    if kind in ("expression", "eval", "arithmetic", "calculate"):
        return safe_calculate(str(payload.get("expression") or payload.get("value") or ""))
    if kind == "stats":
        return calculate_stats(payload.get("numbers"))
    if kind in ("convert", "convert_units", "unit"):
        return convert_units(payload.get("value"), payload.get("from") or payload.get("from_unit"),
                             payload.get("to") or payload.get("to_unit"))
    if kind == "vector":
        return vector_info(payload.get("vector"))
    if kind == "dot":
        return dot_product(payload.get("a"), payload.get("b"))
    if kind == "cross":
        return cross_product(payload.get("a"), payload.get("b"))
    if kind == "angle":
        return angle_between(payload.get("a"), payload.get("b"))
    if kind in ("distance", "measure"):
        return distance_3d(payload.get("a"), payload.get("b"))
    if kind == "determinant":
        return matrix_determinant(payload.get("matrix"))
    if kind == "eigenvalues":
        return matrix_eigenvalues(payload.get("matrix"))
    return {"ok": False, "error": f"Unknown calculation kind: {kind}"}
