"""Bounded, read-only batch route optimisation over bound P-point evidence.

This module proposes analytic paths only. It can filter caller-supplied WORLD
AABBs, but does not inspect model geometry or connectivity and never submits a model
write.  Native observations and every engineering choice must be supplied by
the caller.
"""
from __future__ import annotations

import itertools
import math
import re
from typing import Any

from .piping_centerline import MAX_COORDINATE_MM, _segment_distance_mm, centerline_options, plan_centerline
from .piping_route_clearance import prepare_route_envelope, route_envelope_contact


MAX_BATCH_ROUTES = 8
MAX_COMBINATION_BEAM_WIDTH = 64
MAX_CANDIDATE_PREVIEWS = 5
# One endpoint-to-endpoint straight plus at most seven unique paths between
# lead points for each of four direction-sense pairs keeps search bounded.
MAX_CANDIDATES_PER_ROUTE = 32
MAX_OBSTACLES = 16
MAX_OBSTACLE_CANDIDATES_PER_ROUTE = 80
RIGHT_ANGLE_TOLERANCE_DEGREES = 1e-6
MAX_ROUTE_ID_LENGTH = 64
_BATCH_FIELDS = {
    "routes", "bend_radius_mm", "minimum_straight_mm", "position_tolerance_mm",
    "direction_tolerance_degrees",
}
_BATCH_OPTIONAL_FIELDS = {"obstacles_world_mm", "clearance_mm", "pipe_outer_radius_mm", "route_pair_clearance"}
_OBSTACLE_FIELDS = {"obstacles_world_mm", "clearance_mm", "pipe_outer_radius_mm"}
_ROUTE_REQUIRED = {"route_id", "head_endpoint_index", "tail_endpoint_index"}
_ROUTE_OVERRIDES = {"bend_radius_mm", "minimum_straight_mm", "position_tolerance_mm", "direction_tolerance_degrees"}
_ROUTE_DIRECTION_SENSES = ("head_direction_sense", "tail_direction_sense")
_ROUTE_OPTIONAL = _ROUTE_OVERRIDES | {"lead_length_mm", *_ROUTE_DIRECTION_SENSES}
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")


def _finite(value: Any, field: str, minimum: float, maximum: float, *, open_minimum: bool = False) -> float:
    if type(value) not in (int, float):
        raise ValueError(f"{field} must be a finite number")
    if not minimum <= value <= maximum or open_minimum and value == minimum:
        qualifier = "greater than" if open_minimum else "at least"
        raise ValueError(f"{field} must be {qualifier} {minimum} and at most {maximum}")
    return float(value)


def validate_batch_routes(raw: Any, endpoint_count: int) -> dict[str, Any]:
    """Validate the complete batch request before any native observation call."""
    if (not isinstance(raw, dict) or not _BATCH_FIELDS <= set(raw)
            or set(raw) - _BATCH_FIELDS - _BATCH_OPTIONAL_FIELDS):
        raise ValueError("batch route request requires " + ", ".join(sorted(_BATCH_FIELDS))
                         + "; only obstacles_world_mm, clearance_mm, pipe_outer_radius_mm and route_pair_clearance are optional")
    routes = raw["routes"]
    if not isinstance(routes, list) or not 1 <= len(routes) <= MAX_BATCH_ROUTES:
        raise ValueError(f"routes must contain 1 to {MAX_BATCH_ROUTES} head/tail pairs")
    result: dict[str, Any] = {
        "bend_radius_mm": _finite(raw["bend_radius_mm"], "bend_radius_mm", 0.000001, 1_000_000, open_minimum=True),
        "minimum_straight_mm": _finite(raw["minimum_straight_mm"], "minimum_straight_mm", 0, 1_000_000),
        "position_tolerance_mm": _finite(raw["position_tolerance_mm"], "position_tolerance_mm", 0.000001, 1000, open_minimum=True),
        "direction_tolerance_degrees": _finite(raw["direction_tolerance_degrees"], "direction_tolerance_degrees", 0, 90),
        "routes": [],
    }
    if "route_pair_clearance" in raw:
        pair_options = raw["route_pair_clearance"]
        required = {"clearance_mm", "pipe_outer_radius_mm", "arc_chord_error_mm"}
        if not isinstance(pair_options, dict) or set(pair_options) != required:
            raise ValueError("route_pair_clearance requires exactly clearance_mm, pipe_outer_radius_mm and arc_chord_error_mm")
        result["route_pair_clearance"] = {
            "clearance_mm": _finite(pair_options["clearance_mm"], "route_pair_clearance.clearance_mm", 0, 1_000_000),
            "pipe_outer_radius_mm": _finite(pair_options["pipe_outer_radius_mm"], "route_pair_clearance.pipe_outer_radius_mm", 0, 1_000_000),
            "arc_chord_error_mm": _finite(pair_options["arc_chord_error_mm"], "route_pair_clearance.arc_chord_error_mm", 0.001, 1000),
        }
    if set(raw) & _OBSTACLE_FIELDS:
        obstacles = raw.get("obstacles_world_mm", [])
        if not isinstance(obstacles, list) or len(obstacles) > MAX_OBSTACLES:
            raise ValueError(f"obstacles_world_mm must contain at most {MAX_OBSTACLES} WORLD AABBs")
        for key in ("clearance_mm", "pipe_outer_radius_mm"):
            if key in raw and not obstacles:
                raise ValueError(f"{key} requires nonempty obstacles_world_mm")
        clearance = _finite(raw.get("clearance_mm", 0), "clearance_mm", 0, 1_000_000)
        outer_radius = _finite(raw.get("pipe_outer_radius_mm", 0), "pipe_outer_radius_mm", 0, 1_000_000)
        padding = clearance + outer_radius
        normalized_obstacles = []
        for index, box in enumerate(obstacles):
            if not isinstance(box, dict) or set(box) != {"min", "max"}:
                raise ValueError(f"obstacles_world_mm[{index}] requires exactly min and max vectors")
            normalized_box = {}
            for key in ("min", "max"):
                if not isinstance(box[key], list) or len(box[key]) != 3:
                    raise ValueError(f"obstacles_world_mm[{index}].{key} must contain three WORLD millimetre coordinates")
                normalized_box[key] = [_finite(value, f"obstacles_world_mm[{index}].{key}",
                                               -MAX_COORDINATE_MM, MAX_COORDINATE_MM) for value in box[key]]
            if any(a >= b for a, b in zip(normalized_box["min"], normalized_box["max"])):
                raise ValueError(f"obstacles_world_mm[{index}] requires min < max on every axis")
            if any(value - padding < -MAX_COORDINATE_MM for value in normalized_box["min"]) or any(
                    value + padding > MAX_COORDINATE_MM for value in normalized_box["max"]):
                raise ValueError(f"obstacles_world_mm[{index}] expanded by clearance_mm + pipe_outer_radius_mm exceeds the WORLD coordinate bound")
            normalized_obstacles.append(normalized_box)
        result.update(obstacles_world_mm=normalized_obstacles, clearance_mm=clearance)
        if "pipe_outer_radius_mm" in raw:
            result["pipe_outer_radius_mm"] = outer_radius
    seen_ids: set[str] = set()
    seen_endpoints: set[int] = set()
    for index, route in enumerate(routes):
        if not isinstance(route, dict) or not _ROUTE_REQUIRED <= set(route) or set(route) - _ROUTE_REQUIRED - _ROUTE_OPTIONAL:
            raise ValueError(f"routes[{index}] requires route_id, head_endpoint_index and tail_endpoint_index, with optional geometric or endpoint direction constraints")
        route_id = route["route_id"]
        if not isinstance(route_id, str) or not _ID.fullmatch(route_id) or len(route_id) > MAX_ROUTE_ID_LENGTH:
            raise ValueError(f"routes[{index}].route_id must be a short printable identifier")
        if route_id.casefold() in seen_ids:
            raise ValueError("route_id values must be unique")
        seen_ids.add(route_id.casefold())
        head, tail = route["head_endpoint_index"], route["tail_endpoint_index"]
        for endpoint_index, label in ((head, "head"), (tail, "tail")):
            if type(endpoint_index) is not int or not 0 <= endpoint_index < endpoint_count:
                raise ValueError(f"routes[{index}].{label}_endpoint_index must select a supplied endpoint")
            if endpoint_index in seen_endpoints:
                raise ValueError("each batch P-point endpoint can be assigned to only one route")
            seen_endpoints.add(endpoint_index)
        if head == tail:
            raise ValueError(f"routes[{index}] head and tail must be distinct endpoints")
        normalized = {
            "route_id": route_id,
            "head_endpoint_index": head,
            "tail_endpoint_index": tail,
        }
        for key in _ROUTE_DIRECTION_SENSES:
            if key in route and (type(route[key]) is not int or route[key] not in (-1, 1)):
                raise ValueError(f"routes[{index}].{key} must be 1 (along native PDIR) or -1 (opposed)")
            # Omission searches both senses. Do not infer a usable side from
            # an element's type, or relax an explicitly chosen tangent.
            normalized[key + "s"] = [route[key]] if key in route else [1, -1]
        for key, minimum, maximum, open_minimum in (
            ("bend_radius_mm", 0.000001, 1_000_000, True),
            ("minimum_straight_mm", 0, 1_000_000, False),
            ("position_tolerance_mm", 0.000001, 1000, True),
            ("direction_tolerance_degrees", 0, 90, False),
        ):
            normalized[key] = _finite(route.get(key, result[key]), f"routes[{index}].{key}", minimum, maximum, open_minimum=open_minimum)
        # A 90-degree bend consumes one bend radius of tangent length. Adding
        # the requested minimum straight therefore gives a deterministic,
        # explicit lead-in rule without asking the caller for another value.
        # The centreline checker still rejects larger local takeouts when a
        # candidate turns by more than 90 degrees.
        normalized["lead_length_mm"] = _finite(
            route.get("lead_length_mm", normalized["bend_radius_mm"] + normalized["minimum_straight_mm"]),
            f"routes[{index}].lead_length_mm", 0.000001, 1_000_000, open_minimum=True,
        )
        normalized["lead_length_source"] = "caller" if "lead_length_mm" in route else "bend_radius_plus_minimum_straight_90_degree_rule"
        result["routes"].append(normalized)
    return result


def _unit(value: list[float]) -> list[float]:
    length = math.hypot(*value)
    return [axis / length for axis in value]


def _lead(position: list[float], direction: list[float], distance: float) -> list[float]:
    return [position[axis] + direction[axis] * distance for axis in range(3)]


def _candidate_waypoints(start: list[float], end: list[float]) -> list[tuple[str, list[list[float]]]]:
    """Direct and six axis-order paths between the selected tangent lead points."""
    candidates: list[tuple[str, list[list[float]]]] = [("direct", [start, end])]
    for order in itertools.permutations(range(3)):
        point = list(start)
        path = [list(start)]
        for axis in order:
            point = list(point)
            point[axis] = end[axis]
            if point != path[-1]:
                path.append(point)
        if path[-1] != end:
            path.append(list(end))
        candidates.append(("axis_" + "".join("xyz"[axis] for axis in order), path))
    # Different axis orders collapse to the same geometry when coordinates
    # coincide. Evaluate each route only once, retaining deterministic names.
    unique: dict[tuple[tuple[float, float, float], ...], tuple[str, list[list[float]]]] = {}
    for name, points in candidates:
        key = tuple(tuple(point) for point in points)
        unique.setdefault(key, (name, points))
    return list(unique.values())


def _native_identity(endpoint: dict[str, Any]) -> tuple[str, str, int] | None:
    element = endpoint.get("element")
    refno = element.get("refno") if isinstance(element, dict) else None
    kind = element.get("type") if isinstance(element, dict) else None
    point = endpoint.get("point_number")
    if isinstance(refno, str) and isinstance(kind, str) and type(point) is int:
        return refno.casefold(), kind.upper(), point
    return None


def _segment_box_contact(start: list[float], end: list[float], box: dict[str, list[float]]) -> bool:
    """Closed segment / closed AABB slab intersection, including touching."""
    scale = max(abs(value) for point in (start, end, box["min"], box["max"]) for value in point)
    epsilon = max(1e-9, 32 * math.ulp(scale))
    low, high = 0.0, 1.0
    for axis in range(3):
        minimum, maximum = box["min"][axis] - epsilon, box["max"][axis] + epsilon
        delta = end[axis] - start[axis]
        if delta == 0:
            if not minimum <= start[axis] <= maximum:
                return False
            continue
        first, second = (minimum - start[axis]) / delta, (maximum - start[axis]) / delta
        low, high = max(low, min(first, second)), min(high, max(first, second))
        if low > high:
            return False
    return True


def _polyline_obstacle_contact(vertices: list[list[float]], boxes: list[dict[str, list[float]]]) -> dict[str, int] | None:
    for segment_index, (start, end) in enumerate(zip(vertices, vertices[1:])):
        for obstacle_index, box in enumerate(boxes):
            if _segment_box_contact(start, end, box):
                return {"segment_index": segment_index, "obstacle_index": obstacle_index}
    return None


def _arc_box_contact(bend: dict[str, Any], box: dict[str, list[float]]) -> bool:
    """Analytic closed circular-arc / closed AABB test, including tangencies.

    The planner supplies the orthonormal radial basis and a sweep of at most
    90 degrees. Each coordinate is c + a*cos(t) + b*sin(t). Its roots against
    the six box planes partition the sweep into intervals on which every
    inside/outside predicate is constant. Check those roots and one interior
    point per interval, rather than sampling chords that can miss thin boxes.
    A small ULP-based box expansion makes numeric boundary cases conservative.
    """
    center, radius = bend["center_world_mm"], bend["radius_mm"]
    sweep = bend["sweep_radians"]
    cosine = [radius * value for value in bend["radial_x_world"]]
    sine = [radius * value for value in bend["radial_y_world"]]
    scale = max(radius, *(abs(value) for point in (center, box["min"], box["max"]) for value in point))
    epsilon = max(1e-9, 64 * math.ulp(scale))
    lower = [value - epsilon for value in box["min"]]
    upper = [value + epsilon for value in box["max"]]
    parameters = [0.0, sweep]
    for axis, (a, b) in enumerate(zip(cosine, sine)):
        amplitude = math.hypot(a, b)
        if amplitude == 0:
            if not lower[axis] <= center[axis] <= upper[axis]:
                return False
            continue
        phase = math.atan2(b, a)
        for bound in (lower[axis], upper[axis]):
            ratio = (bound - center[axis]) / amplitude
            if not -1 <= ratio <= 1:
                continue
            offset = math.acos(ratio)
            for base in (phase - offset, phase + offset):
                for turn in range(math.ceil(-base / math.tau), math.floor((sweep - base) / math.tau) + 1):
                    parameters.append(max(0.0, min(sweep, base + turn * math.tau)))
    parameters.sort()

    def inside(parameter: float) -> bool:
        c, s = math.cos(parameter), math.sin(parameter)
        # Computing a plane root and evaluating it may each round. The second
        # epsilon only covers that error; it is independent of caller tolerance.
        return all(lower[axis] - epsilon <= center[axis] + cosine[axis] * c + sine[axis] * s
                   <= upper[axis] + epsilon for axis in range(3))

    return any(inside(parameter) for parameter in parameters) or any(
        inside((first + second) / 2) for first, second in zip(parameters, parameters[1:]))


def _fillet_obstacle_contact(bends: list[dict[str, Any]], boxes: list[dict[str, list[float]]]) -> dict[str, int] | None:
    for bend_index, bend in enumerate(bends):
        for obstacle_index, box in enumerate(boxes):
            if _arc_box_contact(bend, box):
                return {"bend_index": bend_index, "vertex_index": bend["vertex_index"], "obstacle_index": obstacle_index}
    return None


def _obstacle_detours(start: list[float], end: list[float], boxes: list[dict[str, list[float]]],
                      margin: float) -> list[tuple[str, list[list[float]]]]:
    """Twelve bounded axis paths around six faces of the entire box envelope."""
    if not boxes:
        return []
    lower = [min(box["min"][axis] for box in boxes) for axis in range(3)]
    upper = [max(box["max"][axis] for box in boxes) for axis in range(3)]
    candidates = []
    for axis in range(3):
        remaining = [other for other in range(3) if other != axis]
        # The lateral leg can lie between two elbows, so the plane must also
        # leave tangent space beyond both lead coordinates, not just the box.
        for side, plane in (("min", min(lower[axis], start[axis], end[axis]) - margin),
                            ("max", max(upper[axis], start[axis], end[axis]) + margin)):
            for order in (remaining, remaining[::-1]):
                path = [list(start)]
                point = list(start)
                point[axis] = plane
                if point != path[-1]:
                    path.append(list(point))
                for other in order:
                    point[other] = end[other]
                    if point != path[-1]:
                        path.append(list(point))
                if end != path[-1]:
                    path.append(list(end))
                candidates.append(("obstacle_envelope_" + "xyz"[axis] + side + "_" + "".join("xyz"[other] for other in order), path))
    return candidates


def optimize_batch_routes(raw: Any, endpoint_groups: list[dict[str, Any]], *,
                          beam_width: int = MAX_COMBINATION_BEAM_WIDTH) -> dict[str, Any]:
    """Optimise a bounded batch of explicit head/tail pairs from native evidence.

    The global objective is minimum pairwise input-polyline contacts, then
    total analytic centreline length, fewest circular bends, and shortest
    total polyline. Each route searches an endpoint-to-endpoint straight and
    direct plus six axis orders between explicit straight lead-ins; candidates
    with bends other than 90 degrees are rejected. Optional caller AABBs add
    bounded envelope detours and analytic segment/90-degree arc box filtering.
    An explicit caller outer radius adds conservative pipe-envelope padding;
    the planner does not discover model obstacles or verify actual pipe sizes.
    """
    if type(beam_width) is not int or not 1 <= beam_width <= MAX_COMBINATION_BEAM_WIDTH:
        raise ValueError(f"beam_width must be an integer from 1 through {MAX_COMBINATION_BEAM_WIDTH}")
    options = validate_batch_routes(raw, len(endpoint_groups) if isinstance(endpoint_groups, list) else 0)
    clearance = options.get("clearance_mm", 0)
    outer_radius = options.get("pipe_outer_radius_mm", 0)
    padding = clearance + outer_radius
    envelope_supplied = "pipe_outer_radius_mm" in options
    expanded_obstacles = [{"min": [value - padding for value in box["min"]],
                           "max": [value + padding for value in box["max"]]}
                          for box in options.get("obstacles_world_mm", [])]
    output: dict[str, Any] = {
        "requested": True,
        "available": True,
        "status": "computed",
        "routes": [],
        "optimization": {
            "objective": ["fewest_selected_input_polyline_contacts", "minimum_total_centerline_length_mm",
                          "fewest_total_bends", "minimum_total_polyline_length_mm"],
            "search": "endpoint-to-endpoint straight plus direct and unique axis-order paths between explicit PDIR lead-ins; caller-constrained endpoint direction senses, searching both when omitted; only 90-degree bends; all feasible bounded per-route candidates combined with beam search, while only the top five single-route previews are returned",
            "obstacle_clearance_checked": False,
            "catalogue_and_specification_checked": False,
            "execution_prepared": False,
            "combination_search": {"kind": "beam", "beam_width": beam_width,
                                   "candidate_pool_limit_per_route": MAX_CANDIDATES_PER_ROUTE,
                                   "returned_single_route_previews_per_route": MAX_CANDIDATE_PREVIEWS},
        },
        "scope": "Read-only analytic route ranking only. The planner does not inspect obstacles, pipe clashes, clearance, "
                 "catalogue or specification suitability, or connection compatibility. Selected endpoint PCREF assignment "
                 "state is reference evidence only and cannot certify a safe route. "
                 "Review the selected route and independently validate it before model execution.",
    }
    if expanded_obstacles:
        output["optimization"]["combination_search"]["candidate_pool_limit_per_route"] = MAX_OBSTACLE_CANDIDATES_PER_ROUTE
        output["optimization"]["search"] += "; caller-supplied expanded WORLD AABBs filter every input segment and analytic 90-degree fillet arc and add twelve envelope detours per direction pair"
        output["supplied_obstacle_filter"] = {
            "enabled": True, "checked": False, "obstacle_count": len(expanded_obstacles), "clearance_mm": clearance,
            "pipe_outer_radius_mm": outer_radius, "obstacle_padding_mm": padding,
            "caller_pipe_envelope_checked": False,
            "obstacles_world_mm": options["obstacles_world_mm"],
            "expanded_obstacles_world_mm": expanded_obstacles,
            "checked_geometry": "closed WORLD input polyline segments and analytic 90-degree fillet arcs against padding-expanded closed AABBs; touching is rejected",
            "all_retained_candidates_passed": True,
            "filleted_arcs_checked": False, "pipe_outside_diameter_checked": False, "model_obstacles_read": False,
            "scope": "Only supplied boxes are considered. Padding is clearance_mm plus explicit caller pipe_outer_radius_mm, defaulting to 0; the outer radius is never inferred from nominal bore or verified against catalogue data. Box expansion is a conservative envelope, not exact net clearance. Original polyline corners remain checked even where replaced by fillets.",
        }
        output["scope"] = ("Read-only analytic ranking with caller-supplied WORLD AABB input-polyline and analytic 90-degree fillet filtering. "
                           "An explicit caller outer radius conservatively pads boxes; actual pipe outside diameter, full model, catalogue, specification and connection compatibility are not validated. "
                           "Selected PCREF state remains reference evidence only; independently review before model execution.")
    identities: dict[tuple[str, str, int], str] = {}
    for route in options["routes"]:
        head_index, tail_index = route["head_endpoint_index"], route["tail_endpoint_index"]
        base = {
            "route_id": route["route_id"],
            "head_endpoint_index": head_index,
            "tail_endpoint_index": tail_index,
            "lead_length_mm": route["lead_length_mm"],
            "lead_length_source": route["lead_length_source"],
            "geometry_constraints": {key: route[key] for key in _ROUTE_OVERRIDES},
            "direction_constraints": {key + "s": list(route[key + "s"]) for key in _ROUTE_DIRECTION_SENSES},
            "status": "no_geometrically_fitting_candidate",
            "candidate_count": 0,
            "selected": None,
            "rejected_diagnostics": {},
        }
        if expanded_obstacles:
            base["obstacle_check"] = {
                "status": "not_evaluated", "obstacles_world_mm": options["obstacles_world_mm"],
                "expanded_obstacles_world_mm": expanded_obstacles, "clearance_mm": clearance,
                "pipe_outer_radius_mm": outer_radius, "obstacle_padding_mm": padding,
                "checked_geometry": "input_polyline_segments_and_analytic_90_degree_arcs", "geometrically_fitting_candidate_count": 0,
                "fillet_checked_candidate_count": 0,
                "blocked_geometrically_fitting_candidate_count": 0,
            }
        # Reuse the exact native evidence gate used by the single-route
        # centreline planner, while keeping its options isolated per candidate.
        probe_options = centerline_options({
            "start_endpoint_index": head_index,
            "end_endpoint_index": tail_index,
            "waypoints_world_mm": [],
            "bend_radius_mm": route["bend_radius_mm"],
            "minimum_straight_mm": route["minimum_straight_mm"],
            "position_tolerance_mm": route["position_tolerance_mm"],
            "direction_tolerance_degrees": route["direction_tolerance_degrees"],
            "start_direction_sense": route["head_direction_senses"][0],
            "end_direction_sense": route["tail_direction_senses"][0],
        }, len(endpoint_groups))
        probe = plan_centerline(probe_options, endpoint_groups)
        start_endpoint = probe["endpoints"]["start"]
        end_endpoint = probe["endpoints"]["end"]
        base["endpoint_evidence"] = {"head": start_endpoint, "tail": end_endpoint}
        if start_endpoint.get("position_world_mm") is None or end_endpoint.get("position_world_mm") is None:
            base["status"] = "endpoint_position_unavailable"
            output["routes"].append(base)
            continue
        for endpoint, role in ((start_endpoint, "head"), (end_endpoint, "tail")):
            identity = _native_identity(endpoint)
            if identity is None:
                continue
            prior = identities.get(identity)
            if prior is not None and prior != route["route_id"]:
                base["status"] = "endpoint_reused_across_batch"
                base["endpoint_reuse"] = {"role": role, "native_identity": list(identity), "other_route_id": prior}
                output["routes"].append(base)
                break
            identities[identity] = route["route_id"]
        if base.get("status") == "endpoint_reused_across_batch":
            continue
        if start_endpoint.get("pdir_world") is None or end_endpoint.get("pdir_world") is None:
            base["status"] = "endpoint_direction_unavailable"
            output["routes"].append(base)
            continue
        start_position = start_endpoint["position_world_mm"]
        end_position = end_endpoint["position_world_mm"]
        lead_length = route["lead_length_mm"]
        if _native_identity(start_endpoint) == _native_identity(end_endpoint):
            base["status"] = "head_and_tail_resolve_to_same_p_point"
            output["routes"].append(base)
            continue
        candidates: list[dict[str, Any]] = []
        for start_sense in route["head_direction_senses"]:
            start_direction = [start_sense * value for value in _unit(start_endpoint["pdir_world"])]
            start_lead = _lead(start_position, start_direction, lead_length)
            for end_sense in route["tail_direction_senses"]:
                # The final route tangent points from the tail lead into the
                # endpoint and therefore follows the same sense tested by
                # plan_centerline at the end.
                end_direction = [end_sense * value for value in _unit(end_endpoint["pdir_world"])]
                end_lead = _lead(end_position, end_direction, -lead_length)
                # Straight connections need no bend tangent allowance. A
                # lead-only search would reject valid short spools when the
                # two generated lead points meet or pass one another.
                candidate_paths = [("endpoint_direct", []), *_candidate_waypoints(start_lead, end_lead)]
                if expanded_obstacles:
                    margin = (2 * route["bend_radius_mm"] + route["minimum_straight_mm"]
                              + max(route["position_tolerance_mm"], 1e-6,
                                    64 * math.ulp(MAX_COORDINATE_MM)))
                    candidate_paths.extend(_obstacle_detours(start_lead, end_lead, expanded_obstacles, margin))
                for candidate_name, tangent_path in candidate_paths:
                    base["candidate_count"] += 1
                    if candidate_name == "endpoint_direct":
                        waypoints = []
                    elif any(abs(value) > MAX_COORDINATE_MM for point in tangent_path for value in point):
                        base["rejected_diagnostics"]["candidate_coordinate_out_of_range"] = (
                            base["rejected_diagnostics"].get("candidate_coordinate_out_of_range", 0) + 1)
                        continue
                    else:
                        waypoints = [list(start_lead), *[list(point) for point in tangent_path[1:-1]], list(end_lead)]
                    candidate_options = centerline_options({
                        "start_endpoint_index": head_index,
                        "end_endpoint_index": tail_index,
                        "waypoints_world_mm": waypoints,
                        "bend_radius_mm": route["bend_radius_mm"],
                        "minimum_straight_mm": route["minimum_straight_mm"],
                        "position_tolerance_mm": route["position_tolerance_mm"],
                        "direction_tolerance_degrees": route["direction_tolerance_degrees"],
                        "start_direction_sense": start_sense,
                        "end_direction_sense": end_sense,
                    }, len(endpoint_groups))
                    planned = plan_centerline(candidate_options, endpoint_groups)
                    bend_angles = [item.get("turn_degrees") for item in planned.get("bend_candidates", [])]
                    non_right_angles = [angle for angle in bend_angles
                                        if type(angle) not in (int, float) or
                                        abs(angle - 90.0) > RIGHT_ANGLE_TOLERANCE_DEGREES]
                    if non_right_angles:
                        base["rejected_diagnostics"]["non_90_degree_bend"] = (
                            base["rejected_diagnostics"].get("non_90_degree_bend", 0) + 1)
                        details = base.setdefault("rejected_candidate_details", [])
                        if len(details) < MAX_CANDIDATE_PREVIEWS:
                            details.append({"candidate_id": candidate_name + f"_s{start_sense}_e{end_sense}",
                                            "code": "non_90_degree_bend",
                                            "turn_degrees": bend_angles})
                        continue
                    if planned.get("geometric_fit") is True and planned.get("centerline_length_mm") is not None:
                        if expanded_obstacles:
                            base["obstacle_check"]["geometrically_fitting_candidate_count"] += 1
                            contact = _polyline_obstacle_contact(planned["vertices_world_mm"], expanded_obstacles)
                            if contact is not None:
                                base["obstacle_check"]["blocked_geometrically_fitting_candidate_count"] += 1
                                base["rejected_diagnostics"]["supplied_obstacle_polyline_contact"] = (
                                    base["rejected_diagnostics"].get("supplied_obstacle_polyline_contact", 0) + 1)
                                details = base.setdefault("rejected_candidate_details", [])
                                if len(details) < MAX_CANDIDATE_PREVIEWS:
                                    details.append({"candidate_id": candidate_name + f"_s{start_sense}_e{end_sense}",
                                                    "code": "supplied_obstacle_polyline_contact", **contact})
                                continue
                            base["obstacle_check"]["fillet_checked_candidate_count"] += 1
                            contact = _fillet_obstacle_contact(planned["bend_candidates"], expanded_obstacles)
                            if contact is not None:
                                base["obstacle_check"]["blocked_geometrically_fitting_candidate_count"] += 1
                                base["rejected_diagnostics"]["supplied_obstacle_fillet_contact"] = (
                                    base["rejected_diagnostics"].get("supplied_obstacle_fillet_contact", 0) + 1)
                                details = base.setdefault("rejected_candidate_details", [])
                                if len(details) < MAX_CANDIDATE_PREVIEWS:
                                    details.append({"candidate_id": candidate_name + f"_s{start_sense}_e{end_sense}",
                                                    "code": "supplied_obstacle_fillet_contact", **contact})
                                continue
                        bends = sum(item.get("kind") == "circular_bend" for item in planned.get("elements", []))
                        score = (planned["centerline_length_mm"], bends, planned["polyline_length_mm"])
                        candidates.append({
                            "candidate_id": candidate_name + f"_s{start_sense}_e{end_sense}",
                            "score": {"centerline_length_mm": score[0], "bend_count": bends,
                                      "polyline_length_mm": score[2]},
                            "_score": score,
                            "centerline": planned,
                        })
                        if expanded_obstacles:
                            candidates[-1]["obstacle_check"] = {
                                "status": "input_polyline_and_filleted_arcs_clear", "obstacle_count": len(expanded_obstacles),
                                "clearance_mm": clearance, "pipe_outer_radius_mm": outer_radius,
                                "obstacle_padding_mm": padding, "caller_pipe_envelope_checked": envelope_supplied,
                                "checked_geometry": "input_polyline_segments_and_analytic_90_degree_arcs",
                                "filleted_arcs_checked": True, "pipe_outside_diameter_checked": False,
                            }
                    else:
                        for diagnostic in planned.get("diagnostics", []):
                            code = diagnostic.get("code", "unspecified")
                            base["rejected_diagnostics"][code] = base["rejected_diagnostics"].get(code, 0) + 1
                        if planned.get("status") not in {"geometrically_blocked", "endpoint_direction_unavailable"}:
                            code = planned.get("status", "candidate_not_fit")
                            base["rejected_diagnostics"][code] = base["rejected_diagnostics"].get(code, 0) + 1
        if candidates:
            candidates.sort(key=lambda row: (row["_score"], row["candidate_id"]))
            candidate_pool = []
            for rank, candidate in enumerate(candidates, start=1):
                public_candidate = {key: value for key, value in candidate.items() if key != "_score"}
                public_candidate["single_route_rank"] = rank
                candidate_pool.append(public_candidate)
            base["candidate_previews"] = candidate_pool[:MAX_CANDIDATE_PREVIEWS]
            # The bounded full pool is internal to this call. A globally
            # selected candidate may rank below the public single-route top 5.
            base["_candidate_pool"] = candidate_pool
            base.update(status="computed")
        if expanded_obstacles:
            check = base["obstacle_check"]
            check["status"] = ("input_polyline_and_filleted_arcs_clear" if candidates else "obstacle_blocked"
                               if check["blocked_geometrically_fitting_candidate_count"] else "no_geometrically_fitting_candidate")
            if check["status"] == "obstacle_blocked":
                base["status"] = "obstacle_blocked"
        output["routes"].append(base)
    pair_options = options.get("route_pair_clearance")
    selected, global_score, explored = _choose_global_candidates(output["routes"], beam_width,
                                                                route_pair_clearance=pair_options)
    for route in output["routes"]:
        chosen = selected.get(route["route_id"])
        if chosen is not None:
            route["selected"] = chosen
            route["globally_selected"] = True
        route.pop("_candidate_pool", None)
    output["optimization"]["combination_search"].update(
        routes_combined=len(selected), expanded_states=explored,
        selected_score=global_score,
    )
    if expanded_obstacles:
        report = output["supplied_obstacle_filter"]
        report["candidate_count"] = sum(row["candidate_count"] for row in output["routes"])
        for key in ("geometrically_fitting_candidate_count", "blocked_geometrically_fitting_candidate_count", "fillet_checked_candidate_count"):
            report[key] = sum(row["obstacle_check"][key] for row in output["routes"])
        report["checked"] = report["geometrically_fitting_candidate_count"] > 0
        report["filleted_arcs_checked"] = report["fillet_checked_candidate_count"] > 0
        report["caller_pipe_envelope_checked"] = report["checked"] and envelope_supplied
    output["batch_interactions"] = _batch_polyline_alerts(output["routes"])
    if pair_options is not None:
        output["route_pair_clearance"] = _batch_envelope_alerts(output["routes"], pair_options)
        output["optimization"]["objective"].insert(0, "fewest_potential_route_envelope_contacts")
        output["optimization"]["search"] += "; optional caller route-pair envelopes are ranked first using bounded-error fillet chords and conservative distance lower bounds"
        output["scope"] += (" Route-pair checking ranks conservative potential contacts of selected analytic routes with "
                            "explicit caller radii and clearance; it does not certify native pipe geometry or bind a model write.")
    if any(route["status"] != "computed" for route in output["routes"]):
        output["status"] = "partially_computed" if any(route["status"] == "computed" for route in output["routes"]) else "no_route_computed"
    return output


def _polyline_pair_alerts(first_id: str, first: list[list[float]],
                          second_id: str, second: list[list[float]]) -> list[dict[str, Any]]:
    alerts = []
    for i, (a, b) in enumerate(zip(first, first[1:])):
        for j, (c, d) in enumerate(zip(second, second[1:])):
            scale = max(abs(value) for point in (a, b, c, d) for value in point)
            tolerance = max(1e-9, 32 * math.ulp(scale))
            separation = _segment_distance_mm(a, b, c, d)
            if separation <= tolerance:
                alerts.append({
                    "code": "selected_route_polyline_proximity",
                    "route_ids": [first_id, second_id],
                    "segment_indices": [i, j],
                    "separation_mm": separation,
                    "rounding_tolerance_mm": tolerance,
                })
    return alerts


def _candidate_vertices(candidate: dict[str, Any]) -> list[list[float]]:
    return candidate["centerline"]["vertices_world_mm"]


def _candidate_score(candidate: dict[str, Any]) -> tuple[float, int, float]:
    score = candidate["score"]
    return (score["centerline_length_mm"], score["bend_count"], score["polyline_length_mm"])


def _choose_global_candidates(routes: list[dict[str, Any]], beam_width: int, *,
                              route_pair_clearance: dict[str, Any] | None = None) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None, int]:
    """Choose among each route's bounded feasible candidate pool with a deterministic beam."""
    candidate_routes = [(row["route_id"], row.get("_candidate_pool", row.get("candidate_previews", [])))
                        for row in routes if row.get("_candidate_pool", row.get("candidate_previews"))]
    if not candidate_routes:
        return {}, None, 0
    # Candidate geometry is immutable for this search. The same route/candidate
    # pair appears in many beam states; measure it once with local numeric keys
    # so duplicate or caller-chosen display identifiers cannot alias the cache.
    vertices_by_route = [[_candidate_vertices(candidate) for candidate in candidates]
                         for _, candidates in candidate_routes]
    scores_by_route = [[_candidate_score(candidate) for candidate in candidates]
                       for _, candidates in candidate_routes]
    envelopes_by_route = ([[prepare_route_envelope(candidate["centerline"],
        pipe_outer_radius_mm=route_pair_clearance["pipe_outer_radius_mm"],
        arc_chord_error_mm=route_pair_clearance["arc_chord_error_mm"]) for candidate in candidates]
        for _, candidates in candidate_routes] if route_pair_clearance is not None else None)
    pair_contacts: dict[tuple[int, int, int, int], int] = {}
    envelope_contacts: dict[tuple[int, int, int, int], int] = {}
    states: list[dict[str, Any]] = [{
        "selected": [], "candidate_indices": [], "contact_count": 0, "centerline_length_mm": 0.0,
        "bend_count": 0, "polyline_length_mm": 0.0, "envelope_contact_count": 0,
    }]
    expanded = 0
    for route_index, (route_id, candidates) in enumerate(candidate_routes):
        next_states = []
        for state in states:
            for candidate_index, candidate in enumerate(candidates):
                expanded += 1
                added_contacts = 0
                added_envelope_contacts = 0
                for prior_route_index, (prior_id, _) in enumerate(state["selected"]):
                    prior_candidate_index = state["candidate_indices"][prior_route_index]
                    pair_key = (prior_route_index, prior_candidate_index, route_index, candidate_index)
                    count = pair_contacts.get(pair_key)
                    if count is None:
                        count = len(_polyline_pair_alerts(
                            prior_id, vertices_by_route[prior_route_index][prior_candidate_index],
                            route_id, vertices_by_route[route_index][candidate_index]))
                        pair_contacts[pair_key] = count
                    added_contacts += count
                    if envelopes_by_route is not None:
                        potential = envelope_contacts.get(pair_key)
                        if potential is None:
                            potential = int(route_envelope_contact(
                                envelopes_by_route[prior_route_index][prior_candidate_index],
                                envelopes_by_route[route_index][candidate_index],
                                clearance_mm=route_pair_clearance["clearance_mm"]) is not None)
                            envelope_contacts[pair_key] = potential
                        added_envelope_contacts += potential
                score = scores_by_route[route_index][candidate_index]
                next_states.append({
                    "selected": [*state["selected"], (route_id, candidate)],
                    "candidate_indices": [*state["candidate_indices"], candidate_index],
                    "contact_count": state["contact_count"] + added_contacts,
                    "envelope_contact_count": state["envelope_contact_count"] + added_envelope_contacts,
                    "centerline_length_mm": state["centerline_length_mm"] + score[0],
                    "bend_count": state["bend_count"] + score[1],
                    "polyline_length_mm": state["polyline_length_mm"] + score[2],
                })
        next_states.sort(key=lambda state: (
            state["envelope_contact_count"], state["contact_count"], state["centerline_length_mm"], state["bend_count"],
            state["polyline_length_mm"], tuple(item[1]["candidate_id"] for item in state["selected"]),
        ))
        states = next_states[:beam_width]
    best = states[0]
    selected = {route_id: candidate for route_id, candidate in best["selected"]}
    score = {
        "selected_polyline_contact_count": best["contact_count"],
        "total_centerline_length_mm": best["centerline_length_mm"],
        "total_bend_count": best["bend_count"],
        "total_polyline_length_mm": best["polyline_length_mm"],
        "candidate_ids": [candidate["candidate_id"] for _, candidate in best["selected"]],
    }
    if route_pair_clearance is not None:
        score["selected_potential_route_envelope_contact_count"] = best["envelope_contact_count"]
    return selected, score, expanded


def _batch_envelope_alerts(routes: list[dict[str, Any]], options: dict[str, Any]) -> dict[str, Any]:
    """Explain the selected route-pair checks separately from polyline alerts."""
    selected = [(row["route_id"], prepare_route_envelope(row["selected"]["centerline"],
        pipe_outer_radius_mm=options["pipe_outer_radius_mm"],
        arc_chord_error_mm=options["arc_chord_error_mm"])) for row in routes if row.get("selected")]
    alerts = []
    for (first_id, first), (second_id, second) in itertools.combinations(selected, 2):
        contact = route_envelope_contact(first, second, clearance_mm=options["clearance_mm"])
        if contact is not None:
            alerts.append({"code": "potential_route_envelope_contact", "route_ids": [first_id, second_id], **contact})
    all_routes_selected = len(selected) == len(routes)
    pair_count = len(selected) * (len(selected) - 1) // 2
    return {
        "enabled": True, "options": dict(options), "checked": pair_count > 0,
        "complete": all_routes_selected, "all_requested_routes_selected": all_routes_selected,
        "selected_route_count": len(selected), "pair_count": pair_count,
        "potential_contact_pair_count": len(alerts), "alerts": alerts,
        "clearance_satisfied_for_supplied_envelopes": (not alerts if pair_count > 0 and all_routes_selected else None),
        "status": ("potential_contacts_found" if alerts else "partial_route_selection" if not all_routes_selected
                   else "no_route_pairs" if not pair_count else "clear_for_supplied_envelopes"),
        "route_envelopes": [{"route_id": route_id, **envelope.summary} for route_id, envelope in selected],
        "actual_pipe_size_verified": False, "model_write_constraints_bound": False,
        "scope": "Selected analytic straight segments and circular fillets only, with uniform explicit caller pipe outer radius and clearance. "
                 "Bounded arc chords retain their actual error bounds, including when capped. Alerts are conservative possible contacts, "
                 "not exact clashes. Any separation result applies only to these supplied analytic envelopes at the retained error bounds. The bounded beam may miss better "
                 "combinations. Unselected candidates, native pipe/catalogue dimensions, model obstacles and future writes are not certified.",
    }


def _batch_polyline_alerts(routes: list[dict[str, Any]]) -> dict[str, Any]:
    """Report contacts between selected input polylines, not filleted arc clashes."""
    alerts = []
    selected = [(row["route_id"], row["selected"]["centerline"]["vertices_world_mm"])
                for row in routes if row.get("selected")]
    for (first_id, first), (second_id, second) in itertools.combinations(selected, 2):
        alerts.extend(_polyline_pair_alerts(first_id, first, second_id, second))
    return {
        "available": True,
        "checked": "selected WORLD input polyline segments only",
        "alerts": alerts,
        "contact_count": len(alerts),
        "limitations": "Does not evaluate filleted circular arcs, pipe outside diameter, clearance, supports, or model obstacles; an alert is a review prompt, not an engineering clash verdict.",
    }


def batch_route_schema() -> dict[str, Any]:
    """MCP-friendly schema fragment for a caller-provided batch request."""
    return {
        "type": "object",
        "description": "Read-only batch analytic pipe-route optimisation. Supply explicit endpoint indices and shared geometric constraints; optional per-route constraints override those values. Optional head/tail direction senses restrict start-to-end travel tangents relative to native PDIR; omission searches both senses without inferring an equipment connection side. An endpoint-to-endpoint straight is checked without artificial lead points, so short straight connections need only satisfy minimum straight and endpoint tangent constraints. Other candidates use lead length, defaulting to bend radius plus minimum straight under a 90-degree tangent rule. Only candidates with 90-degree bends are retained; all feasible candidates from the bounded route search (at most 32 per route, or 80 with supplied obstacles) are combined using a beam of at most 64 states, first minimizing input-polyline contacts by default. Optional route_pair_clearance ranks conservative potential contacting route pairs before that objective, using actual straight/fillet elements, explicit uniform caller radius and gap, and bounded arc chord errors. It reports remaining alerts independently; computation does not guarantee requested clearance. Optional WORLD AABBs add bounded envelope detours and reject input segments or analytic 90-degree fillet arcs touching padding-expanded boxes. Padding is clearance_mm plus explicit pipe_outer_radius_mm, default 0; no outside radius is inferred from nominal bore. Expansion conservatively checks a caller envelope, not exact net clearance. Actual pipe outside diameter and unprovided model geometry are not verified. The top five single-route candidates are returned as previews; global selection can be outside those previews and includes its single_route_rank. This is not full-model clash or engineering validation.",
        "properties": {
            "route_pair_clearance": {"type": "object", "additionalProperties": False,
                "description": "Optional independent route-to-route constraint for all selected analytic routes. The beam first minimizes conservative potential contacting route pairs; a computed result may still contain alerts. Explicit uniform radius is not inferred from bore or bound to native creation. Chord subdivision is bounded, with actual larger error retained when capped.",
                "properties": {
                    "clearance_mm": {"type": "number", "minimum": 0, "maximum": 1_000_000},
                    "pipe_outer_radius_mm": {"type": "number", "minimum": 0, "maximum": 1_000_000},
                    "arc_chord_error_mm": {"type": "number", "minimum": 0.001, "maximum": 1000}},
                "required": ["clearance_mm", "pipe_outer_radius_mm", "arc_chord_error_mm"]},
            "routes": {"type": "array", "minItems": 1, "maxItems": MAX_BATCH_ROUTES, "items": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "route_id": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$"},
                    "head_endpoint_index": {"type": "integer", "minimum": 0, "maximum": 15},
                    "tail_endpoint_index": {"type": "integer", "minimum": 0, "maximum": 15},
                    "head_direction_sense": {"type": "integer", "enum": [-1, 1],
                        "description": "Optional start-to-end departure tangent at the head: 1 along native head PDIR, -1 opposed. Omission searches both; no opposite-sense fallback when supplied."},
                    "tail_direction_sense": {"type": "integer", "enum": [-1, 1],
                        "description": "Optional start-to-end arrival tangent at the tail: 1 along native tail PDIR, -1 opposed. Omission searches both; this describes travel into the tail, not its outward nozzle direction. No opposite-sense fallback when supplied."},
                    "lead_length_mm": {"type": "number", "exclusiveMinimum": 0, "maximum": 1_000_000},
                    "bend_radius_mm": {"type": "number", "exclusiveMinimum": 0, "maximum": 1_000_000},
                    "minimum_straight_mm": {"type": "number", "minimum": 0, "maximum": 1_000_000},
                    "position_tolerance_mm": {"type": "number", "exclusiveMinimum": 0, "maximum": 1000},
                    "direction_tolerance_degrees": {"type": "number", "minimum": 0, "maximum": 90},
                },
                "required": ["route_id", "head_endpoint_index", "tail_endpoint_index"],
            }},
            "bend_radius_mm": {"type": "number", "exclusiveMinimum": 0, "maximum": 1_000_000},
            "minimum_straight_mm": {"type": "number", "minimum": 0, "maximum": 1_000_000},
            "position_tolerance_mm": {"type": "number", "exclusiveMinimum": 0, "maximum": 1000},
            "direction_tolerance_degrees": {"type": "number", "minimum": 0, "maximum": 90},
            "obstacles_world_mm": {"type": "array", "maxItems": MAX_OBSTACLES,
                "description": "Optional caller-supplied closed WORLD axis-aligned boxes in mm; every min coordinate must be strictly below max. No model obstacles are discovered automatically.",
                "items": {"type": "object", "properties": {
                    key: {"type": "array", "minItems": 3, "maxItems": 3,
                          "items": {"type": "number", "minimum": -MAX_COORDINATE_MM, "maximum": MAX_COORDINATE_MM}}
                    for key in ("min", "max")}, "required": ["min", "max"], "additionalProperties": False}},
            "clearance_mm": {"type": "number", "minimum": 0, "maximum": 1_000_000,
                "description": "Optional margin added to pipe_outer_radius_mm on all faces of every supplied box, default 0. Requires nonempty obstacles_world_mm; expanded boxes must stay within ±1e9 mm. Box expansion is conservative and does not verify actual pipe outside diameter or exact net clearance."},
            "pipe_outer_radius_mm": {"type": "number", "minimum": 0, "maximum": 1_000_000,
                "description": "Optional explicit caller pipe-envelope outer radius, default 0; add insulation or other envelope allowances here if required. Never inferred from nominal bore or verified against catalogue data. Requires nonempty obstacles_world_mm; clearance_mm plus this radius pads every box face, with expanded boxes within ±1e9 mm."},
        },
        "required": sorted(_BATCH_FIELDS),
        "allOf": [{"if": {"required": [key]}, "then": {
            "required": ["obstacles_world_mm"], "properties": {"obstacles_world_mm": {"minItems": 1}}}}
                  for key in ("clearance_mm", "pipe_outer_radius_mm")],
        "additionalProperties": False,
    }


# Keep the initial names as stable aliases while callers migrate to the names
# that make the validation/planning split clearer.
batch_route_options = validate_batch_routes
plan_batch_routes = optimize_batch_routes
