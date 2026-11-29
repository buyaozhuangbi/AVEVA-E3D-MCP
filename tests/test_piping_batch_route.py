from copy import deepcopy
import itertools
import json
from unittest.mock import patch

import pytest

from aveva_e3d_mcp.piping_batch_route import (
    MAX_OBSTACLE_CANDIDATES_PER_ROUTE,
    batch_route_schema,
    optimize_batch_routes,
    validate_batch_routes,
    _batch_polyline_alerts,
    _choose_global_candidates,
    _polyline_pair_alerts,
    _segment_box_contact,
)
from aveva_e3d_mcp.protocol import _schema_matches


BASE = {
    "bend_radius_mm": 100,
    "minimum_straight_mm": 0,
    "position_tolerance_mm": 0.01,
    "direction_tolerance_degrees": 0.1,
    "routes": [{"route_id": "R-101", "head_endpoint_index": 0, "tail_endpoint_index": 1}],
}


def endpoint(position, direction, refno, number=1):
    return {
        "point_number": number,
        "binding": {"matches_enclosing_context": True},
        "response": {
            "ok": True,
            "version": "E3D21",
            "result": {
                "success": True,
                "element": {"refno": refno, "type": "NOZZ"},
                "frame": {"requested": "WORLD", "type": "WORL"},
                "errors": {},
                "points": [{
                    "number": number,
                    "errors": {},
                    "exists": {"attribute": "PPEXST", "available": True, "value": True, "error": None},
                    "position": {"attribute": "PPOS", "available": True, "unit": "mm", "error": None,
                                 **dict(zip(("x", "y", "z"), position))},
                    "direction": {"attribute": "PDIR", "available": True, "error": None,
                                  **dict(zip(("x", "y", "z"), direction))},
                }],
            },
        },
    }


def good_endpoints():
    return [endpoint([0, 0, 0], [1, 0, 0], "=1/10"),
            endpoint([1000, 1000, 0], [0, -1, 0], "=1/11")]


def test_batch_validation_derives_lead_length_and_accepts_route_overrides():
    raw = deepcopy(BASE)
    raw["minimum_straight_mm"] = 40
    raw["routes"][0]["bend_radius_mm"] = 150
    raw["routes"][0]["direction_tolerance_degrees"] = 1

    result = validate_batch_routes(raw, 2)

    assert result["routes"][0]["lead_length_mm"] == 190
    assert result["routes"][0]["lead_length_source"] == "bend_radius_plus_minimum_straight_90_degree_rule"
    assert result["routes"][0]["bend_radius_mm"] == 150
    assert result["routes"][0]["minimum_straight_mm"] == 40
    assert result["routes"][0]["direction_tolerance_degrees"] == 1
    assert result["routes"][0]["head_direction_senses"] == [1, -1]
    assert result["routes"][0]["tail_direction_senses"] == [1, -1]


def test_explicit_lead_length_is_echoed_and_source_is_identified():
    raw = deepcopy(BASE)
    raw["routes"][0]["lead_length_mm"] = 225
    result = validate_batch_routes(raw, 2)["routes"][0]
    assert result["lead_length_mm"] == 225
    assert result["lead_length_source"] == "caller"


@pytest.mark.parametrize("field", ["head_direction_sense", "tail_direction_sense"])
@pytest.mark.parametrize("value", [0, 2, -2, True, False, 1.0, -1.0, None, "1", [], {}])
def test_batch_direction_constraints_require_explicit_integer_signs(field, value):
    raw = deepcopy(BASE)
    raw["routes"][0][field] = value
    with pytest.raises(ValueError, match=field):
        validate_batch_routes(raw, 2)


def test_explicit_endpoint_senses_exclude_opposite_tangents_from_actual_route_geometry():
    raw = deepcopy(BASE)
    raw["routes"][0].update(head_direction_sense=-1, tail_direction_sense=1)
    before = deepcopy(raw)
    unconstrained = optimize_batch_routes(BASE, good_endpoints())["routes"][0]
    result = optimize_batch_routes(raw, good_endpoints())
    route = result["routes"][0]

    # The unconstrained shortest path has the opposite departure and arrival.
    assert unconstrained["selected"]["centerline"]["options"]["start_direction_sense"] == 1
    assert unconstrained["selected"]["centerline"]["options"]["end_direction_sense"] == -1
    assert route["status"] == "computed"
    assert route["direction_constraints"] == {
        "head_direction_senses": [-1], "tail_direction_senses": [1]}
    assert route["candidate_count"] < unconstrained["candidate_count"]
    for candidate in [route["selected"], *route["candidate_previews"]]:
        centerline = candidate["centerline"]
        assert centerline["geometric_fit"] is True
        assert centerline["options"]["start_direction_sense"] == -1
        assert centerline["options"]["end_direction_sense"] == 1
        assert centerline["endpoint_alignment"]["start"]["within_tolerance"] is True
        assert centerline["endpoint_alignment"]["end"]["within_tolerance"] is True
        vertices = centerline["vertices_world_mm"]
        # Native head PDIR is +X; native tail PDIR is -Y. The chosen
        # start-to-end route must depart in -X and arrive in -Y.
        assert vertices[1][0] < vertices[0][0]
        assert vertices[-1][1] < vertices[-2][1]
    assert raw == before


@pytest.mark.parametrize("field,sense,option", [
    ("head_direction_sense", -1, "start_direction_sense"),
    ("tail_direction_sense", 1, "end_direction_sense"),
])
def test_each_endpoint_direction_can_be_constrained_independently(field, sense, option):
    raw = deepcopy(BASE)
    raw["routes"][0][field] = sense
    route = optimize_batch_routes(raw, good_endpoints())["routes"][0]

    assert route["status"] == "computed"
    assert route["direction_constraints"][field + "s"] == [sense]
    other = "tail_direction_senses" if field == "head_direction_sense" else "head_direction_senses"
    assert route["direction_constraints"][other] == [1, -1]
    assert all(candidate["centerline"]["options"][option] == sense
               for candidate in [route["selected"], *route["candidate_previews"]])


@pytest.mark.parametrize("field", ["head_direction_sense", "tail_direction_sense"])
def test_no_allowed_fitting_direction_does_not_fall_back_to_opposite_sense(field):
    groups = [endpoint([0, 0, 0], [1, 0, 0], "=1/10"),
              endpoint([1000, 0, 0], [1, 0, 0], "=1/11")]
    assert optimize_batch_routes(BASE, groups)["routes"][0]["selected"] is not None
    raw = deepcopy(BASE)
    raw["routes"][0][field] = -1
    result = optimize_batch_routes(raw, groups)
    route = result["routes"][0]

    assert result["status"] == "no_route_computed"
    assert route["status"] == "no_geometrically_fitting_candidate"
    assert route["selected"] is None
    assert route["direction_constraints"][field + "s"] == [-1]
    assert route["rejected_diagnostics"]["route_reversal"] > 0


@pytest.mark.parametrize("distance", [100, 199, 200, 201])
def test_short_straight_connection_does_not_require_two_artificial_leads(distance):
    groups = [endpoint([0, 0, 0], [1, 0, 0], "=1/10"),
              endpoint([distance, 0, 0], [1, 0, 0], "=1/11")]
    route = optimize_batch_routes(BASE, groups)["routes"][0]

    assert route["status"] == "computed"
    assert route["selected"]["score"]["centerline_length_mm"] == distance
    assert route["selected"]["score"]["bend_count"] == 0
    assert route["selected"]["centerline"]["options"]["start_direction_sense"] == 1
    assert route["selected"]["centerline"]["options"]["end_direction_sense"] == 1
    if distance <= 200:
        assert route["selected"]["candidate_id"] == "endpoint_direct_s1_e1"
        assert route["selected"]["centerline"]["options"]["waypoints_world_mm"] == []


def test_straight_candidate_survives_lead_coordinate_overflow_and_explicit_large_lead():
    raw = deepcopy(BASE)
    raw["routes"][0].update(lead_length_mm=1000, head_direction_sense=1, tail_direction_sense=1)
    groups = [endpoint([999_999_900, 0, 0], [1, 0, 0], "=1/10"),
              endpoint([1_000_000_000, 0, 0], [1, 0, 0], "=1/11")]
    route = optimize_batch_routes(raw, groups)["routes"][0]

    assert route["status"] == "computed"
    assert route["selected"]["candidate_id"] == "endpoint_direct_s1_e1"
    assert route["selected"]["score"]["centerline_length_mm"] == 100
    assert route["rejected_diagnostics"]["candidate_coordinate_out_of_range"] > 0


def test_short_straight_still_requires_minimum_straight_and_correct_endpoint_tangents():
    groups = [endpoint([0, 0, 0], [1, 0, 0], "=1/10"),
              endpoint([100, 0, 0], [1, 0, 0], "=1/11")]
    raw = deepcopy(BASE)
    raw["minimum_straight_mm"] = 125
    route = optimize_batch_routes(raw, groups)["routes"][0]
    assert route["status"] == "no_geometrically_fitting_candidate"
    assert route["selected"] is None
    assert route["rejected_diagnostics"]["minimum_straight_not_met"] > 0

    raw = deepcopy(BASE)
    raw["routes"][0]["tail_direction_sense"] = -1
    route = optimize_batch_routes(raw, groups)["routes"][0]
    assert route["status"] == "no_geometrically_fitting_candidate"
    assert route["selected"] is None
    assert route["rejected_diagnostics"]["endpoint_direction_mismatch"] > 0


@pytest.mark.parametrize("mutate", [
    lambda raw: raw.update(extra=True),
    lambda raw: raw["routes"][0].update(extra=True),
    lambda raw: raw["routes"][0].update(head_endpoint_index=True),
    lambda raw: raw["routes"][0].update(tail_endpoint_index=0),
    lambda raw: raw["routes"][0].update(route_id="bad id"),
    lambda raw: raw["routes"].append(dict(raw["routes"][0])),
    lambda raw: raw["routes"][0].update(bend_radius_mm=float("nan")),
    lambda raw: raw["routes"][0].update(lead_length_mm=10**400),
    lambda raw: raw["routes"][0].update(minimum_straight_mm=True),
])
def test_batch_validation_rejects_ambiguous_or_invalid_inputs(mutate):
    raw = deepcopy(BASE)
    mutate(raw)
    with pytest.raises(ValueError):
        validate_batch_routes(raw, 4)


def test_batch_optimizer_ranks_candidates_and_returns_reproducible_selected_path():
    before = deepcopy(BASE)
    result = optimize_batch_routes(BASE, good_endpoints())
    repeated = optimize_batch_routes(BASE, good_endpoints())

    route = result["routes"][0]
    assert result["status"] == "computed"
    assert route["status"] == "computed"
    assert route["candidate_count"] > 0
    assert route["selected"] is not None
    assert route["candidate_previews"]
    scores = [candidate["score"]["centerline_length_mm"] for candidate in route["candidate_previews"]]
    assert scores == sorted(scores)
    assert route["selected"]["candidate_id"] == route["candidate_previews"][0]["candidate_id"]
    assert route["selected"]["centerline"]["geometric_fit"] is True
    assert result["optimization"]["execution_prepared"] is False
    assert result["optimization"]["obstacle_clearance_checked"] is False
    assert result == repeated
    assert BASE == before
    json.dumps(result, allow_nan=False)


def test_route_specific_radius_and_straight_are_used_for_lead_and_candidate_geometry():
    raw = deepcopy(BASE)
    raw["routes"][0].update(bend_radius_mm=120, minimum_straight_mm=35)
    result = optimize_batch_routes(raw, good_endpoints())["routes"][0]

    assert result["geometry_constraints"]["bend_radius_mm"] == 120
    assert result["geometry_constraints"]["minimum_straight_mm"] == 35
    assert result["lead_length_mm"] == 155
    assert result["selected"] is not None


def test_missing_native_direction_fails_closed_for_that_route():
    groups = good_endpoints()
    groups[0]["response"]["result"]["points"][0]["direction"]["available"] = False
    result = optimize_batch_routes(BASE, groups)
    assert result["status"] == "no_route_computed"
    assert result["routes"][0]["status"] == "endpoint_direction_unavailable"
    assert result["routes"][0]["selected"] is None


def test_candidates_with_non_right_angle_bends_are_rejected_and_counted():
    raw = deepcopy(BASE)
    raw["direction_tolerance_degrees"] = 90
    groups = [endpoint([0, 0, 0], [2 ** -0.5, 2 ** -0.5, 0], "=1/10"),
              endpoint([1000, 500, 0], [2 ** -0.5, 2 ** -0.5, 0], "=1/11")]

    route = optimize_batch_routes(raw, groups)["routes"][0]

    assert route["rejected_diagnostics"]["non_90_degree_bend"] > 0
    for candidate in route.get("candidate_previews", []):
        assert all(abs(bend["turn_degrees"] - 90) <= 1e-6
                   for bend in candidate["centerline"]["bend_candidates"])


def test_global_beam_prefers_fewer_polyline_contacts_before_route_length():
    def candidate(candidate_id, points, length):
        return {
            "candidate_id": candidate_id,
            "score": {"centerline_length_mm": length, "bend_count": 1,
                      "polyline_length_mm": length + 10},
            "centerline": {"vertices_world_mm": points},
        }

    routes = [
        {"route_id": "R1", "candidate_previews": [
            candidate("short-crossing", [[0, 0, 0], [100, 100, 0]], 140),
            candidate("long-clear", [[0, 0, 0], [0, -100, 0], [200, -100, 0],
                                      [200, 100, 0], [100, 100, 0]], 500),
        ]},
        {"route_id": "R2", "candidate_previews": [
            candidate("fixed-crossing", [[0, 100, 0], [100, 0, 0]], 140),
        ]},
    ]

    selected, score, expanded = _choose_global_candidates(routes, 64)

    assert selected["R1"]["candidate_id"] == "long-clear"
    assert selected["R2"]["candidate_id"] == "fixed-crossing"
    assert score["selected_polyline_contact_count"] == 0
    assert score["total_centerline_length_mm"] == 640
    assert expanded == 4


def contact_cache_routes():
    def candidate(points, length):
        return {"candidate_id": "same-display-id", "score": {
            "centerline_length_mm": length, "bend_count": 0, "polyline_length_mm": length},
            "centerline": {"vertices_world_mm": points}}

    return [
        {"route_id": "R1", "candidate_previews": [
            candidate([[0, y, 0], [10, y, 0]], 10 + y) for y in (0, 2, 4)]},
        {"route_id": "R2", "candidate_previews": [
            candidate([[5, y - 1, 0], [5, y + 1, 0]], 10 + y) for y in (0, 2, 4)]},
        {"route_id": "R3", "candidate_previews": [
            candidate([[0, 0, 0], [10, 4, 0]], 11),
            candidate([[0, 0, 5], [10, 4, 5]], 15),
            candidate([[0, -2, 0], [10, -2, 0]], 15)]},
    ]


@pytest.mark.parametrize("route_count", [2, 3])
def test_cached_beam_matches_exhaustive_contact_length_and_tie_objective(route_count):
    routes = contact_cache_routes()[:route_count]
    combinations = list(itertools.product(*(route["candidate_previews"] for route in routes)))

    def reference_objective(candidates):
        contacts = sum(len(_polyline_pair_alerts(
            routes[first]["route_id"], candidates[first]["centerline"]["vertices_world_mm"],
            routes[second]["route_id"], candidates[second]["centerline"]["vertices_world_mm"]))
            for first, second in itertools.combinations(range(route_count), 2))
        return (contacts, sum(item["score"]["centerline_length_mm"] for item in candidates),
                sum(item["score"]["bend_count"] for item in candidates),
                sum(item["score"]["polyline_length_mm"] for item in candidates),
                tuple(item["candidate_id"] for item in candidates))

    expected = min(combinations, key=reference_objective)
    expected_score = reference_objective(expected)
    assert any(reference_objective(candidates)[0] > 0 for candidates in combinations)
    selected, score, expanded = _choose_global_candidates(routes, 64)

    # Deliberately duplicated display IDs must never alias different geometry.
    assert all(selected[route["route_id"]] is candidate for route, candidate in zip(routes, expected))
    assert score == {
        "selected_polyline_contact_count": expected_score[0],
        "total_centerline_length_mm": expected_score[1],
        "total_bend_count": expected_score[2],
        "total_polyline_length_mm": expected_score[3],
        "candidate_ids": list(expected_score[4]),
    }
    assert expanded == sum(3 ** count for count in range(1, route_count + 1))


def test_beam_contact_cache_evaluates_each_distinct_candidate_pair_once():
    routes = contact_cache_routes()
    with patch("aveva_e3d_mcp.piping_batch_route._polyline_pair_alerts",
               wraps=_polyline_pair_alerts) as contacts:
        _choose_global_candidates(routes, 64)

    # With no pruning all 3x3 pairs for each of three route pairs are needed.
    # The uncached search evaluates 9 + 2*27 = 63 pairs across beam states.
    assert contacts.call_count == 3 * 3 * 3
    keys = [(call.args[0], id(call.args[1]), call.args[2], id(call.args[3]))
            for call in contacts.call_args_list]
    assert len(keys) == len(set(keys))


def test_batch_beam_can_select_sixth_local_candidate_when_top_five_all_contact():
    raw = deepcopy(BASE)
    raw["routes"] = [
        {"route_id": "R1", "head_endpoint_index": 0, "tail_endpoint_index": 1},
        {"route_id": "R2", "head_endpoint_index": 2, "tail_endpoint_index": 3},
    ]
    endpoints = [
        endpoint([0, 0, 0], [1, 0, 0], "=1/10"),
        endpoint([1400, 900, 700], [0, -1, 0], "=1/11"),
        endpoint([50, 150, 60], [1, 0, 0], "=1/12"),
        endpoint([1300, -550, 840], [0, -1, 0], "=1/13"),
    ]
    endpoint_rows = [
        {"position_world_mm": [0, 0, 0], "pdir_world": [1, 0, 0],
         "element": {"refno": "=1/10", "type": "NOZZ"}, "point_number": 1},
        {"position_world_mm": [1400, 900, 700], "pdir_world": [0, -1, 0],
         "element": {"refno": "=1/11", "type": "NOZZ"}, "point_number": 1},
        {"position_world_mm": [50, 150, 60], "pdir_world": [1, 0, 0],
         "element": {"refno": "=1/12", "type": "NOZZ"}, "point_number": 1},
        {"position_world_mm": [1300, -550, 840], "pdir_world": [0, -1, 0],
         "element": {"refno": "=1/13", "type": "NOZZ"}, "point_number": 1},
    ]
    generated = {0: 0, 2: 0}

    def fake_plan_centerline(options, _endpoint_groups):
        head_index = options["start_endpoint_index"]
        tail_index = options["end_endpoint_index"]
        if not options["waypoints_world_mm"]:
            return {"endpoints": {"start": endpoint_rows[head_index], "end": endpoint_rows[tail_index]}}

        generated[head_index] += 1
        candidate_number = generated[head_index]
        if head_index == 0:
            # Candidates 1–5 and 7+ intersect R2; only local rank 6 clears it.
            vertices = ([[ -1, -1, 0], [1, 1, 0]] if candidate_number != 6
                        else [[-1, 10, 0], [1, 10, 0]])
        else:
            vertices = [[0, -2, 0], [0, 2, 0]]
        return {
            "geometric_fit": True,
            "centerline_length_mm": float(candidate_number),
            "polyline_length_mm": float(candidate_number + 10),
            "elements": [],
            "bend_candidates": [],
            "vertices_world_mm": vertices,
        }

    with patch("aveva_e3d_mcp.piping_batch_route.plan_centerline", side_effect=fake_plan_centerline):
        result = optimize_batch_routes(raw, endpoints)

    route = result["routes"][0]
    assert len(route["candidate_previews"]) == 5
    assert [candidate["single_route_rank"] for candidate in route["candidate_previews"]] == [1, 2, 3, 4, 5]
    assert route["selected"]["single_route_rank"] == 6
    assert route["selected"]["candidate_id"] not in {
        candidate["candidate_id"] for candidate in route["candidate_previews"]}
    assert result["optimization"]["combination_search"]["candidate_pool_limit_per_route"] == 32
    assert result["optimization"]["combination_search"]["selected_score"]["selected_polyline_contact_count"] == 0
    assert all("_candidate_pool" not in row for row in result["routes"])


@pytest.mark.parametrize("beam_width", [0, 65, True, 1.5])
def test_beam_width_must_be_a_bounded_integer(beam_width):
    with pytest.raises(ValueError):
        optimize_batch_routes(BASE, good_endpoints(), beam_width=beam_width)


def test_same_native_p_point_cannot_be_reused_for_a_different_route():
    raw = deepcopy(BASE)
    raw["routes"] = [
        {"route_id": "R1", "head_endpoint_index": 0, "tail_endpoint_index": 1},
        {"route_id": "R2", "head_endpoint_index": 2, "tail_endpoint_index": 3},
    ]
    groups = good_endpoints() + [deepcopy(good_endpoints()[0]), deepcopy(good_endpoints()[1])]
    result = optimize_batch_routes(raw, groups)
    assert result["routes"][0]["status"] == "computed"
    assert result["routes"][1]["status"] == "endpoint_reused_across_batch"
    assert result["status"] == "partially_computed"


def test_batch_polyline_crossing_is_reported_as_an_alert_not_an_engineering_verdict():
    def selected(route_id, points):
        return {"route_id": route_id, "selected": {"centerline": {"vertices_world_mm": points}}}

    result = _batch_polyline_alerts([
        selected("R1", [[0, 0, 0], [100, 100, 0]]),
        selected("R2", [[0, 100, 0], [100, 0, 0]]),
    ])
    assert result["available"] is True
    assert result["alerts"][0]["code"] == "selected_route_polyline_proximity"
    assert result["alerts"][0]["route_ids"] == ["R1", "R2"]
    assert "not an engineering clash verdict" in result["limitations"]


def test_schema_keeps_batch_constraints_explicit_and_lead_optional():
    schema = batch_route_schema()
    assert set(schema["required"]) == {"routes", "bend_radius_mm", "minimum_straight_mm",
                                      "position_tolerance_mm", "direction_tolerance_degrees"}
    assert "lead_length_mm" not in schema["properties"]["routes"]["items"]["required"]
    assert schema["properties"]["routes"]["maxItems"] == 8
    route_schema = schema["properties"]["routes"]["items"]
    for field in ("head_direction_sense", "tail_direction_sense"):
        assert field not in route_schema["required"]
        assert route_schema["properties"][field]["type"] == "integer"
        assert route_schema["properties"][field]["enum"] == [-1, 1]
    assert "departure tangent" in route_schema["properties"]["head_direction_sense"]["description"]
    assert "arrival tangent" in route_schema["properties"]["tail_direction_sense"]["description"]


OBSTACLE = {"min": [400, -50, -50], "max": [600, 50, 50]}


def obstacle_request():
    raw = deepcopy(BASE)
    raw.update(obstacles_world_mm=[deepcopy(OBSTACLE)], clearance_mm=20)
    raw["routes"][0].update(head_direction_sense=1, tail_direction_sense=1)
    return raw


def straight_endpoints():
    return [endpoint([0, 0, 0], [1, 0, 0], "=1/10"), endpoint([1000, 0, 0], [1, 0, 0], "=1/11")]


def test_optional_empty_obstacle_list_preserves_legacy_results_and_required_fields():
    assert optimize_batch_routes(BASE, good_endpoints()) == optimize_batch_routes({**BASE, "obstacles_world_mm": []}, good_endpoints())
    normalized = validate_batch_routes(BASE, 2)
    assert "obstacles_world_mm" not in normalized and "clearance_mm" not in normalized
    schema = batch_route_schema()
    assert "obstacles_world_mm" not in schema["required"] and "clearance_mm" not in schema["required"]
    assert _schema_matches(obstacle_request(), schema)
    assert not _schema_matches({**BASE, "clearance_mm": 0}, schema)
    assert not _schema_matches({**BASE, "obstacles_world_mm": [], "clearance_mm": 0}, schema)
    raw = obstacle_request()
    del raw["clearance_mm"]
    assert validate_batch_routes(raw, 2)["clearance_mm"] == 0


@pytest.mark.parametrize("change", [
    {"obstacles_world_mm": None}, {"obstacles_world_mm": {}},
    {"obstacles_world_mm": [OBSTACLE] * 17},
    {"obstacles_world_mm": [{"min": [0, 0, 0]}]},
    {"obstacles_world_mm": [{**OBSTACLE, "extra": True}]},
    {"obstacles_world_mm": [{"min": [0, 0], "max": [1, 1, 1]}]},
    {"obstacles_world_mm": [{"min": [0, 0, False], "max": [1, 1, 1]}]},
    {"obstacles_world_mm": [{"min": [0, 0, 0], "max": [1, 1, float("nan")]}]},
    {"obstacles_world_mm": [{"min": [0, 0, 0], "max": [1, 1, float("inf")]}]},
    {"obstacles_world_mm": [{"min": [0, 0, 0], "max": [1, 1, 10 ** 400]}]},
    {"obstacles_world_mm": [{"min": [0, 0, 0], "max": [1, 1, 0]}]},
    {"obstacles_world_mm": [{"min": [2, 0, 0], "max": [1, 1, 1]}]},
    {"clearance_mm": -1}, {"clearance_mm": True}, {"clearance_mm": 1000001},
    {"clearance_mm": float("nan")}, {"clearance_mm": 10 ** 400},
    {"obstacles_world_mm": [{"min": [1e9 - 1, 0, 0], "max": [1e9, 1, 1]}], "clearance_mm": 1},
])
def test_obstacle_inputs_are_strictly_bounded_and_rejected_before_geometry_work(change):
    raw = obstacle_request()
    raw.update(change)
    with patch("aveva_e3d_mcp.piping_batch_route.plan_centerline") as calculate:
        with pytest.raises(ValueError):
            optimize_batch_routes(raw, straight_endpoints())
    calculate.assert_not_called()


def test_obstacle_detour_replaces_intersecting_straight_and_all_retained_paths_clear_expanded_boxes():
    raw = obstacle_request()
    original = deepcopy(raw)
    result = optimize_batch_routes(raw, straight_endpoints())
    route = result["routes"][0]
    assert route["status"] == "computed"
    assert route["selected"]["candidate_id"].startswith("obstacle_envelope_")
    assert route["selected"]["obstacle_check"]["status"] == "input_polyline_clear"
    assert route["selected"]["centerline"]["geometric_fit"] is True
    assert route["selected"]["centerline"]["options"]["start_direction_sense"] == 1
    assert route["selected"]["centerline"]["options"]["end_direction_sense"] == 1
    assert route["obstacle_check"]["blocked_geometrically_fitting_candidate_count"] > 0
    assert route["rejected_diagnostics"]["supplied_obstacle_polyline_contact"] > 0
    assert result["supplied_obstacle_filter"]["obstacles_world_mm"] == raw["obstacles_world_mm"]
    assert result["supplied_obstacle_filter"]["expanded_obstacles_world_mm"] == [{"min": [380, -70, -70], "max": [620, 70, 70]}]
    assert route["obstacle_check"]["clearance_mm"] == 20
    assert route["obstacle_check"]["checked_geometry"] == "input_polyline_segments_only"
    assert result["supplied_obstacle_filter"]["candidate_count"] == route["candidate_count"]
    assert result["supplied_obstacle_filter"]["checked"] is True
    boxes = result["supplied_obstacle_filter"]["expanded_obstacles_world_mm"]
    for candidate in [*route["candidate_previews"], route["selected"]]:
        vertices = candidate["centerline"]["vertices_world_mm"]
        assert all(not _segment_box_contact(a, b, box) for a, b in zip(vertices, vertices[1:]) for box in boxes)
        assert all(abs(bend["turn_degrees"] - 90) <= 1e-6 for bend in candidate["centerline"]["bend_candidates"])
        assert candidate["obstacle_check"]["filleted_arcs_checked"] is False
        assert candidate["obstacle_check"]["pipe_outside_diameter_checked"] is False
    assert raw == original
    assert result == optimize_batch_routes(raw, straight_endpoints())
    json.dumps(result, allow_nan=False)


def test_obstacle_including_an_endpoint_reports_blocked_instead_of_using_an_unsafe_fallback():
    raw = obstacle_request()
    raw["obstacles_world_mm"] = [{"min": [-10, -10, -10], "max": [10, 10, 10]}]
    route = optimize_batch_routes(raw, straight_endpoints())["routes"][0]
    assert route["status"] == "obstacle_blocked"
    assert route["obstacle_check"]["status"] == "obstacle_blocked"
    assert route["selected"] is None
    assert route["obstacle_check"]["blocked_geometrically_fitting_candidate_count"] > 0


def test_clearance_padding_blocks_a_previous_straight_and_detours_avoid_every_supplied_box():
    raw = obstacle_request()
    raw["obstacles_world_mm"] = [{"min": [400, 50, -50], "max": [600, 100, 50]},
                                 {"min": [400, -500, -100], "max": [600, -100, 100]}]
    raw["clearance_mm"] = 0
    unpadded = optimize_batch_routes(raw, straight_endpoints())["routes"][0]
    assert unpadded["selected"]["score"]["bend_count"] == 0
    assert unpadded["selected"]["score"]["centerline_length_mm"] == 1000
    raw["clearance_mm"] = 50
    result = optimize_batch_routes(raw, straight_endpoints())
    route = result["routes"][0]
    assert route["selected"]["candidate_id"].startswith("obstacle_envelope_")
    assert route["selected"]["score"]["centerline_length_mm"] > unpadded["selected"]["score"]["centerline_length_mm"]
    vertices = route["selected"]["centerline"]["vertices_world_mm"]
    assert all(not _segment_box_contact(a, b, box) for a, b in zip(vertices, vertices[1:])
               for box in result["supplied_obstacle_filter"]["expanded_obstacles_world_mm"])


def test_direction_or_geometry_failures_are_distinct_from_obstacle_blocked():
    raw = obstacle_request()
    groups = [endpoint([0, 0, 0], [2 ** -0.5, 2 ** -0.5, 0], "=1/10"),
              endpoint([1000, 0, 0], [2 ** -0.5, 2 ** -0.5, 0], "=1/11")]
    route = optimize_batch_routes(raw, groups)["routes"][0]
    assert route["status"] == "no_geometrically_fitting_candidate"
    assert route["obstacle_check"]["status"] == "no_geometrically_fitting_candidate"
    assert route["obstacle_check"]["blocked_geometrically_fitting_candidate_count"] == 0


@pytest.mark.parametrize("start,end,expected", [
    ([-1, 0.5, 0.5], [2, 0.5, 0.5], True),
    ([-1, 0, 0], [0, 0, 0], True),
    ([-1, 0, 0], [2, 0, 0], True),
    ([-1, -1, 0], [2, -1, 0], False),
    ([-1, 0.5, 0], [0.5, 2, 0], False),
    ([0.5, 0.5, 0.5], [0.5, 0.5, 0.5], True),
])
def test_segment_box_filter_checks_actual_segments_and_includes_boundary_contacts(start, end, expected):
    assert _segment_box_contact(start, end, {"min": [0, 0, 0], "max": [1, 1, 1]}) is expected


def test_segment_box_filter_handles_thin_boxes_and_roundoff_near_world_coordinate_limit():
    origin = 1e9 - 1000
    box = {"min": [origin, -1e-7, -1e-7], "max": [origin + 1e-7, 1e-7, 1e-7]}
    assert _segment_box_contact([origin - 10, 0, 0], [origin + 10, 0, 0], box)
    # A small representational gap is treated as contact; a larger gap clears.
    assert _segment_box_contact([origin - 10, 1e-6, 0], [origin + 10, 1e-6, 0], box)
    assert not _segment_box_contact([origin - 10, 1e-4, 0], [origin + 10, 1e-4, 0], box)


def test_obstacle_search_stays_bounded_even_with_maximum_boxes_and_both_direction_senses():
    raw = obstacle_request()
    raw["routes"][0].pop("head_direction_sense")
    raw["routes"][0].pop("tail_direction_sense")
    raw["obstacles_world_mm"] = [{"min": [400, -50, -50], "max": [600, 50, 50]} for _ in range(16)]
    result = optimize_batch_routes(raw, straight_endpoints())
    assert result["routes"][0]["candidate_count"] <= MAX_OBSTACLE_CANDIDATES_PER_ROUTE
    assert result["optimization"]["combination_search"]["candidate_pool_limit_per_route"] == MAX_OBSTACLE_CANDIDATES_PER_ROUTE
    assert len(result["routes"][0]["candidate_previews"]) <= 5
