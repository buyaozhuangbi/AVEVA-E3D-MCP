"""Bounded conservative route-pair screening over analytic centreline elements.

Circular arcs are enclosed by chord capsules with an explicit sagitta bound.
This is a potential-contact screen, not an exact pipe clash or engineering
clearance verdict. It performs no native reads and infers no pipe dimensions.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, localcontext
import math
from typing import Any

from .piping_centerline import MAX_COORDINATE_MM, MAX_WAYPOINTS


MAX_ARC_CHORDS = 64
DEFAULT_ARC_CHORD_ERROR_MM = 0.1
MAX_ROUTE_ELEMENTS = 2 * MAX_WAYPOINTS + 3
_MAX_RADIUS_MM = 1_000_000
_LEAF_SIZE = 4
_Point = tuple[float, float, float]
_Bounds = tuple[_Point, _Point]


def _number(value: Any, field: str, minimum: float, maximum: float) -> float:
    if type(value) not in (int, float) or not minimum <= value <= maximum:
        raise ValueError(f"{field} must be a finite number from {minimum} through {maximum}")
    return float(value)


def _point(value: Any, field: str, *, bound: float = MAX_COORDINATE_MM) -> _Point:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ValueError(f"{field} requires three finite coordinates")
    return tuple(_number(axis, field, -bound, bound) for axis in value)


def _padding(*points: _Point, radius: float = 0) -> float:
    scale = max(radius, *(abs(axis) for point in points for axis in point))
    return max(1e-9, 64 * math.ulp(scale))


def _bounds(start: _Point, end: _Point, padding: float) -> _Bounds:
    # Directed rounding also protects a padding smaller than a WORLD ULP.
    return (tuple(math.nextafter(min(a, b) - padding, -math.inf) for a, b in zip(start, end)),
            tuple(math.nextafter(max(a, b) + padding, math.inf) for a, b in zip(start, end)))


def _gap_squared(first: _Bounds, second: _Bounds) -> float:
    return sum(max(0.0, first[0][axis] - second[1][axis], second[0][axis] - first[1][axis]) ** 2
               for axis in range(3))


@dataclass(frozen=True, slots=True)
class _Primitive:
    start: _Point
    end: _Point
    bounds: _Bounds
    element_index: int
    kind: str
    chord_index: int
    chord_count: int
    chord_error_mm: float
    numeric_padding_mm: float


@dataclass(frozen=True, slots=True)
class _Node:
    bounds: _Bounds
    count: int
    primitives: tuple[_Primitive, ...] = ()
    children: tuple[_Node, _Node] | tuple[()] = ()


def _tree(primitives: list[_Primitive]) -> _Node:
    lower = tuple(min(row.bounds[0][axis] for row in primitives) for axis in range(3))
    upper = tuple(max(row.bounds[1][axis] for row in primitives) for axis in range(3))
    if len(primitives) <= _LEAF_SIZE:
        return _Node((lower, upper), len(primitives), tuple(primitives))
    axis = max(range(3), key=lambda value: upper[value] - lower[value])
    ordered = sorted(primitives, key=lambda row: row.start[axis] + row.end[axis])
    middle = len(ordered) // 2
    return _Node((lower, upper), len(primitives), children=(_tree(ordered[:middle]), _tree(ordered[middle:])))


@dataclass(frozen=True, slots=True)
class RouteEnvelope:
    """Prepared immutable geometry; reuse it across cached candidate pairs."""
    _root: _Node
    pipe_outer_radius_mm: float
    requested_arc_chord_error_mm: float
    primitive_count: int
    straight_count: int
    arc_count: int
    capped_arc_count: int
    max_actual_chord_error_mm: float
    max_numeric_padding_mm: float

    @property
    def summary(self) -> dict[str, Any]:
        return {
            "representation": "straight segments and sagitta-bounded circular-arc chord capsules",
            "pipe_outer_radius_mm": self.pipe_outer_radius_mm,
            "requested_arc_chord_error_mm": self.requested_arc_chord_error_mm,
            "max_actual_chord_error_mm": self.max_actual_chord_error_mm,
            "max_numeric_padding_mm": self.max_numeric_padding_mm,
            "arc_chord_limit": MAX_ARC_CHORDS,
            "capped_arc_count": self.capped_arc_count,
            "primitive_count": self.primitive_count,
            "straight_count": self.straight_count,
            "arc_count": self.arc_count,
            "bounds_world_mm": {"min": list(self._root.bounds[0]), "max": list(self._root.bounds[1])},
            "scope": "Caller-supplied uniform outer radius only. Arc subdivision may hit its cap; the actual larger error bound is retained conservatively. No model, catalogue, insulation or actual outside diameter is read or verified.",
        }


def prepare_route_envelope(centerline: dict[str, Any], *, pipe_outer_radius_mm: float = 0,
                           arc_chord_error_mm: float = DEFAULT_ARC_CHORD_ERROR_MM) -> RouteEnvelope:
    """Prepare the computed ``plan_centerline`` elements once per candidate.

    For angular step h, the circular sagitta is 2R*sin(h/4)^2. The cap bounds
    memory and traversal work; it never substitutes the requested tolerance
    for the actual larger sagitta. A tiny non-orthonormal basis correction and
    the discrepancy of the supplied arc endpoints are included in the bound.
    Invalid/incomplete geometry raises; it is never replaced with a polyline.
    """
    outer_radius = _number(pipe_outer_radius_mm, "pipe_outer_radius_mm", 0, _MAX_RADIUS_MM)
    requested_error = _number(arc_chord_error_mm, "arc_chord_error_mm", 0.001, 1000)
    elements = centerline.get("elements") if isinstance(centerline, dict) else None
    if (not isinstance(centerline, dict) or centerline.get("geometric_fit") is not True
            or not isinstance(elements, list) or not 1 <= len(elements) <= MAX_ROUTE_ELEMENTS):
        raise ValueError("route envelope requires a geometrically fitting centreline with bounded nonempty elements")
    primitives: list[_Primitive] = []
    straights = arcs = capped = 0
    max_error = max_numeric = 0.0

    def add(start: _Point, end: _Point, index: int, kind: str, chord_index: int,
            chord_count: int, error: float, numeric: float) -> None:
        primitives.append(_Primitive(start, end, _bounds(start, end, outer_radius + error + numeric),
                                     index, kind, chord_index, chord_count, error, numeric))

    for index, element in enumerate(elements):
        if not isinstance(element, dict):
            raise ValueError(f"elements[{index}] must be an analytic centreline element")
        kind = element.get("kind")
        start = _point(element.get("start_world_mm"), f"elements[{index}].start_world_mm")
        end = _point(element.get("end_world_mm"), f"elements[{index}].end_world_mm")
        if kind == "straight":
            numeric = _padding(start, end)
            max_numeric = max(max_numeric, numeric)
            add(start, end, index, kind, 0, 1, 0.0, numeric)
            straights += 1
            continue
        if kind != "circular_bend":
            raise ValueError(f"elements[{index}] has unsupported analytic kind")
        arcs += 1
        center = _point(element.get("center_world_mm"), f"elements[{index}].center_world_mm",
                        bound=MAX_COORDINATE_MM + _MAX_RADIUS_MM)
        radius = _number(element.get("radius_mm"), f"elements[{index}].radius_mm", 0.000001, _MAX_RADIUS_MM)
        sweep = _number(element.get("sweep_radians"), f"elements[{index}].sweep_radians", 1e-12, math.pi / 2 + 1e-6)
        radial_x = _point(element.get("radial_x_world"), f"elements[{index}].radial_x_world", bound=1.000001)
        radial_y = _point(element.get("radial_y_world"), f"elements[{index}].radial_y_world", bound=1.000001)
        xx, yy = sum(axis * axis for axis in radial_x), sum(axis * axis for axis in radial_y)
        xy = sum(a * b for a, b in zip(radial_x, radial_y))
        if abs(xx - 1) > 1e-6 or abs(yy - 1) > 1e-6 or abs(xy) > 1e-6:
            raise ValueError(f"elements[{index}] radial basis must be orthonormal")
        # Largest singular value bounds the linear map of a unit-circle chord
        # capsule, including representational deviations from orthonormality.
        basis_scale = math.sqrt((xx + yy + math.hypot(xx - yy, 2 * xy)) / 2)

        def point(angle: float) -> _Point:
            cosine, sine = math.cos(angle), math.sin(angle)
            return tuple(center[axis] + radius * (radial_x[axis] * cosine + radial_y[axis] * sine)
                         for axis in range(3))

        numeric = _padding(start, end, center, radius=radius)
        endpoint_error = max(math.dist(start, point(0)), math.dist(end, point(sweep)))
        if endpoint_error > 8 * numeric:
            raise ValueError(f"elements[{index}] arc endpoints disagree with its parametric geometry")
        # asin(sqrt(.)) is stable when the radius is large and the requested
        # sagitta is small; acos(1 - error/R) would lose significant digits.
        max_step = 4 * math.asin(math.sqrt(min(1.0, requested_error / (2 * radius * basis_scale))))
        wanted = max(1, math.ceil(sweep / max_step))
        count = min(MAX_ARC_CHORDS, wanted)
        capped += wanted > MAX_ARC_CHORDS
        error = 2 * radius * basis_scale * math.sin(sweep / count / 4) ** 2 + endpoint_error
        error = math.nextafter(error, math.inf)
        max_error, max_numeric = max(max_error, error), max(max_numeric, numeric)
        previous = start
        for chord_index in range(count):
            following = end if chord_index == count - 1 else point(sweep * (chord_index + 1) / count)
            add(previous, following, index, kind, chord_index, count, error, numeric)
            previous = following
    return RouteEnvelope(_tree(primitives), outer_radius, requested_error, len(primitives), straights,
                         arcs, capped, max_error, max_numeric)


def _distance(first: _Primitive, second: _Primitive) -> float:
    """Finite-segment distance with stable high-precision narrowphase.

    AABB/BVH bounds eliminate most pairs before this function. An ordinary
    floating-point closest-lines solve can catastrophically overestimate
    separation for near-parallel segments, even after unit normalization.
    Every surviving pair therefore uses exact float-to-Decimal inputs and
    100-digit local arithmetic, not an empirical angle/condition threshold.
    The four boundary projections and an interior stationary point cover the
    complete finite-segment minimum, including degenerate point elements.
    """
    with localcontext() as context:
        context.prec = 100
        p0 = tuple(Decimal.from_float(value) for value in first.start)
        p1 = tuple(Decimal.from_float(value) for value in first.end)
        q0 = tuple(Decimal.from_float(value) for value in second.start)
        q1 = tuple(Decimal.from_float(value) for value in second.end)
        u = tuple(b - a for a, b in zip(p0, p1))
        v = tuple(b - a for a, b in zip(q0, q1))
        w = tuple(a - b for a, b in zip(p0, q0))

        def dot(a, b):
            return sum(x * y for x, y in zip(a, b))

        def cross(a, b):
            return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2],
                    a[0] * b[1] - a[1] * b[0])

        def clamp(value):
            return max(Decimal(0), min(Decimal(1), value))

        def norm_squared(vector):
            return dot(vector, vector)

        a, c = norm_squared(u), norm_squared(v)
        if not a and not c:
            best = norm_squared(w)
        elif not a:
            t = clamp(dot(v, w) / c)
            best = norm_squared(tuple(w[axis] - t * v[axis] for axis in range(3)))
        elif not c:
            s = clamp(-dot(u, w) / a)
            best = norm_squared(tuple(w[axis] + s * u[axis] for axis in range(3)))
        else:
            candidates = []
            for s in (Decimal(0), Decimal(1)):
                offset = tuple(w[axis] + s * u[axis] for axis in range(3))
                t = clamp(dot(v, offset) / c)
                candidates.append(norm_squared(tuple(offset[axis] - t * v[axis] for axis in range(3))))
            for t in (Decimal(0), Decimal(1)):
                offset = tuple(w[axis] - t * v[axis] for axis in range(3))
                s = clamp(-dot(u, offset) / a)
                candidates.append(norm_squared(tuple(offset[axis] + s * u[axis] for axis in range(3))))
            normal = cross(u, v)
            denominator = norm_squared(normal)
            if denominator:
                s = -dot(cross(w, v), normal) / denominator
                t = -dot(cross(w, u), normal) / denominator
                if 0 <= s <= 1 and 0 <= t <= 1:
                    candidates.append(norm_squared(tuple(w[axis] + s * u[axis] - t * v[axis]
                                                         for axis in range(3))))
            best = min(candidates)
        # Round the converted result outwards for a conservative lower bound.
        return max(0.0, math.nextafter(float(best.sqrt()), -math.inf))


def _witness(row: _Primitive) -> dict[str, Any]:
    return {"element_index": row.element_index, "kind": row.kind,
            "chord_index": row.chord_index, "chord_count": row.chord_count,
            "chord_error_mm": row.chord_error_mm, "numeric_padding_mm": row.numeric_padding_mm}


def route_envelope_contact(first: RouteEnvelope, second: RouteEnvelope, *,
                           clearance_mm: float = 0) -> dict[str, Any] | None:
    """Return the first potential-contact witness, or no bounded contact.

    ``lower_bound_mm`` applies to this witness's swept outer envelopes after
    subtracting both caller radii. It is not the true route minimum distance.
    Returning a witness does not prove a collision: overlapping error capsules
    and square-box broadphase bounds intentionally allow conservative positives.
    Reuse prepared envelopes and cache this result per distinct candidate pair.
    """
    if not isinstance(first, RouteEnvelope) or not isinstance(second, RouteEnvelope):
        raise ValueError("route_envelope_contact requires two prepared RouteEnvelope values")
    clearance = _number(clearance_mm, "clearance_mm", 0, _MAX_RADIUS_MM)
    squared = clearance * clearance
    pending = [(first._root, second._root)]
    while pending:
        left, right = pending.pop()
        if _gap_squared(left.bounds, right.bounds) > squared:
            continue
        if left.primitives and right.primitives:
            for a in left.primitives:
                for b in right.primitives:
                    if _gap_squared(a.bounds, b.bounds) > squared:
                        continue
                    separation = _distance(a, b)
                    numeric = a.numeric_padding_mm + b.numeric_padding_mm
                    centerline_lower = max(0.0, separation - a.chord_error_mm - b.chord_error_mm - numeric)
                    lower = max(0.0, centerline_lower - first.pipe_outer_radius_mm - second.pipe_outer_radius_mm)
                    if lower <= clearance:
                        return {"status": "potential_contact", "lower_bound_mm": lower,
                                "centerline_separation_lower_bound_mm": centerline_lower,
                                "chord_separation_mm": separation, "clearance_mm": clearance,
                                "pipe_outer_radius_sum_mm": first.pipe_outer_radius_mm + second.pipe_outer_radius_mm,
                                "numeric_padding_sum_mm": numeric, "segments": [_witness(a), _witness(b)],
                                "scope": "A conservative chord-envelope witness only; this lower bound is not measured net clearance or a proven pipe clash."}
            continue
        # Split the larger subtree. Visiting the nearer child first usually
        # finds a potential contact early without a quadratic chord-pair loop.
        if left.children and (not right.children or left.count >= right.count):
            children = [(child, right) for child in left.children]
        else:
            children = [(left, child) for child in right.children]
        children.sort(key=lambda pair: _gap_squared(pair[0].bounds, pair[1].bounds), reverse=True)
        pending.extend(children)
    return None
