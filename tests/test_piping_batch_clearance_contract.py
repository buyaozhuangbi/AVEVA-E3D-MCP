"""Native entry-point contracts for optional batch spatial constraints."""
from copy import deepcopy
from unittest.mock import patch

import pytest

from aveva_e3d_mcp.bridge import BridgeClient
from aveva_e3d_mcp.piping_batch_route import optimize_batch_routes
from aveva_e3d_mcp.piping_batch_route_plan import (
    TOOL, piping_batch_route_plan, register_piping_batch_route_plan,
)
from aveva_e3d_mcp.piping_native_route import _parameters
from aveva_e3d_mcp.protocol import McpServer, _schema_matches
from test_piping_batch_route_plan import ARGS, SETTINGS, context, point_reply, run


PAIR = {"clearance_mm": 25, "pipe_outer_radius_mm": 50, "arc_chord_error_mm": 0.1}
OBSTACLE = {"min": [400, -100, -100], "max": [600, 1100, 100]}


@pytest.fixture(autouse=True)
def forbid_live_bridge_requests():
    with patch.object(BridgeClient, "_request", side_effect=AssertionError("Native calls must be mocked")) as request:
        yield
    request.assert_not_called()


def schema():
    server = McpServer("batch-spatial-contract", "0")
    register_piping_batch_route_plan(server, BridgeClient(SETTINGS))
    return server._tools[TOOL][0]["inputSchema"]


@pytest.mark.parametrize("value", [None, True, [], 1,
    {}, {"clearance_mm": 25},
    {"clearance_mm": 25, "pipe_outer_radius_mm": 50},
    {**PAIR, "extra": 0},
    {**PAIR, "clearance_mm": True}, {**PAIR, "clearance_mm": -0.1},
    {**PAIR, "clearance_mm": 1_000_001}, {**PAIR, "pipe_outer_radius_mm": False},
    {**PAIR, "pipe_outer_radius_mm": -1}, {**PAIR, "pipe_outer_radius_mm": 1_000_001},
    {**PAIR, "arc_chord_error_mm": True}, {**PAIR, "arc_chord_error_mm": 0},
    {**PAIR, "arc_chord_error_mm": 0.0009}, {**PAIR, "arc_chord_error_mm": 1000.1},
])
def test_strict_pair_clearance_object_rejects_malformed_input_before_native_reads(value):
    args = {**deepcopy(ARGS), "route_pair_clearance": value}
    assert _schema_matches(args, schema()) is False
    with patch("aveva_e3d_mcp.piping_batch_route_plan.context_snapshot") as context, \
         patch.object(BridgeClient, "connection_points") as points:
        with pytest.raises(ValueError):
            piping_batch_route_plan(BridgeClient(SETTINGS), args)
    context.assert_not_called()
    points.assert_not_called()


@pytest.mark.parametrize("field", list(PAIR))
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_pair_clearance_is_rejected_before_native_reads(field, value):
    args = {**deepcopy(ARGS), "route_pair_clearance": {**PAIR, field: value}}
    with patch("aveva_e3d_mcp.piping_batch_route_plan.context_snapshot") as context:
        with pytest.raises(ValueError):
            piping_batch_route_plan(BridgeClient(SETTINGS), args)
    context.assert_not_called()


@pytest.mark.parametrize("value", [
    {"clearance_mm": 0, "pipe_outer_radius_mm": 0, "arc_chord_error_mm": 0.001},
    {"clearance_mm": 1_000_000, "pipe_outer_radius_mm": 1_000_000, "arc_chord_error_mm": 1000},
])
def test_pair_clearance_schema_accepts_explicit_boundary_values_without_obstacles(value):
    assert _schema_matches({**deepcopy(ARGS), "route_pair_clearance": value}, schema())


def two_routes():
    args = deepcopy(ARGS)
    args["endpoints"] = [
        {"refno": refno, "expected_type": "NOZZ", "point_number": 1}
        for refno in ("=1/10", "=1/20", "=1/30", "=1/40")]
    args["routes"] = [
        {"route_id": "line-A", "head_endpoint_index": 0, "tail_endpoint_index": 1,
         "head_direction_sense": 1, "tail_direction_sense": -1},
        {"route_id": "line-B", "head_endpoint_index": 2, "tail_endpoint_index": 3,
         "head_direction_sense": 1, "tail_direction_sense": -1}]
    args["route_pair_clearance"] = deepcopy(PAIR)
    return args


def parallel_nozzles(refno, kind, numbers):
    reply = point_reply(refno, kind, numbers)
    head = refno in {"=1/10", "=1/30"}
    position = [0 if head else 1000, 0, 0 if refno in {"=1/10", "=1/20"} else 500]
    point = reply["result"]["points"][0]
    point["position"].update(dict(zip(("x", "y", "z"), position)))
    point["direction"].update(x=1 if head else -1, y=0, z=0)
    return reply


def native_create_arguments(draft):
    return {"parent_refno": "=1/900", "pipe_name": "/PAIR-CONTRACT",
            "template_branch_refno": "=1/901", "template_elbow_refno": "=1/902",
            "endpoints": deepcopy(draft["endpoints"]), "centerline": deepcopy(draft["centerline"])}


def test_bound_native_points_reach_actual_pair_optimizer_and_preserve_only_advisory_handoff_constraints():
    args = two_routes()
    before = deepcopy(args)
    with patch("aveva_e3d_mcp.piping_batch_route_plan.optimize_batch_routes", wraps=optimize_batch_routes) as optimize:
        result, calls = run(args, reply_factory=parallel_nozzles)
    assert args == before
    assert result["success"] is result["complete"] is result["optimization_complete"] is True
    assert len(calls) == 4 and optimize.call_count == 1
    passed_request, bound_groups = optimize.call_args.args
    assert passed_request["route_pair_clearance"] == PAIR
    assert len(bound_groups) == 4 and all(row["binding"]["matches_enclosing_context"] for row in bound_groups)
    assert all(row["response"]["result"]["element"]["type"] == "NOZZ" for row in bound_groups)
    optimization = result["optimization"]
    report = optimization["route_pair_clearance"]
    assert report["options"] == PAIR
    assert report["pair_count"] == 1 and report["checked"] is True
    assert report["clearance_satisfied_for_supplied_envelopes"] is True
    assert report["actual_pipe_size_verified"] is False and report["model_write_constraints_bound"] is False
    for route in optimization["routes"]:
        draft = route["native_route_create_geometry"]
        summary = draft["planning_constraints_summary"]
        assert summary["route_pair_clearance"] == report
        assert summary["model_write_constraints_bound"] is False
        assert summary["native_spatial_revalidation_supported"] is False
        assert "supplied_obstacle_filter" not in summary
        assert draft["model_write_authorized"] is False
        handoff = draft["nozzle_connect_handoff"]
        assert handoff["status"] == "requires_created_branch_and_fresh_connect_preview"
        assert handoff["connection_verified"] is False
        assert handoff["modeling_team"]["model_write_authorized"] is False
        create_args = native_create_arguments(draft)
        request, dry_run = _parameters(create_args)
        assert dry_run and request["endpoints"] == draft["endpoints"]
        assert not ({"route_pair_clearance", "planning_constraints_summary"} & set(create_args))
        assert not ({"route_pair_clearance", "planning_constraints_summary"} & set(create_args["centerline"]))


def test_supplied_obstacle_and_pipe_envelope_checks_remain_visible_at_geometry_handoff():
    args = {**deepcopy(ARGS), "obstacles_world_mm": [deepcopy(OBSTACLE)],
            "clearance_mm": 25, "pipe_outer_radius_mm": 65}
    result, _ = run(args)
    optimization = result["optimization"]
    route = optimization["routes"][0]
    draft = route["native_route_create_geometry"]
    summary = draft["planning_constraints_summary"]
    assert summary["supplied_obstacle_filter"] == optimization["supplied_obstacle_filter"]
    assert summary["selected_obstacle_check"] == route["selected"]["obstacle_check"]
    assert summary["supplied_obstacle_filter"]["obstacles_world_mm"] == [OBSTACLE]
    assert summary["supplied_obstacle_filter"]["obstacle_padding_mm"] == 90
    assert summary["model_write_constraints_bound"] is False
    assert summary["native_spatial_revalidation_supported"] is False
    assert "route_pair_clearance" not in summary
    request, dry_run = _parameters(native_create_arguments(draft))
    assert dry_run and request["centerline"]["waypoints_world_mm"] == draft["centerline"]["waypoints_world_mm"]


def test_omitted_spatial_constraints_do_not_add_summary_or_pair_report():
    result, _ = run()
    assert "route_pair_clearance" not in result["optimization"]
    assert "planning_constraints_summary" not in result["optimization"]["routes"][0]["native_route_create_geometry"]


def test_changed_native_context_cannot_claim_pair_clearance_or_offer_native_geometry():
    result, _ = run(two_routes(), contexts=[context(), context("changed")], reply_factory=parallel_nozzles)
    assert result["success"] is result["complete"] is result["optimization_complete"] is False
    report = result["optimization"]["route_pair_clearance"]
    assert report["checked"] is False and report["complete"] is False
    assert report["clearance_satisfied_for_supplied_envelopes"] is None
    assert report["pair_count"] == 0
    assert all(row["native_route_create_geometry"] is None for row in result["optimization"]["routes"])


def test_one_selected_route_has_no_pair_clearance_verdict():
    result, _ = run({**deepcopy(ARGS), "route_pair_clearance": deepcopy(PAIR)})
    report = result["optimization"]["route_pair_clearance"]
    assert result["complete"] is result["optimization_complete"] is True
    assert report["complete"] is True
    assert report["checked"] is False and report["pair_count"] == 0
    assert report["status"] == "no_route_pairs"
    assert report["clearance_satisfied_for_supplied_envelopes"] is None
    assert result["route_pair_clearance_satisfied"] is None


def test_pair_alerts_require_review_even_when_native_reads_and_candidate_ranking_complete():
    args = two_routes()

    def close_parallel(refno, kind, numbers):
        reply = parallel_nozzles(refno, kind, numbers)
        if refno in {"=1/30", "=1/40"}:
            reply["result"]["points"][0]["position"]["z"] = 75
        return reply

    result, calls = run(args, reply_factory=close_parallel)
    assert len(calls) == 4
    assert result["success"] is result["complete"] is result["optimization_complete"] is True
    assert result["status"] == "route_candidates_need_clearance_review"
    assert result["route_pair_clearance_satisfied"] is False
    report = result["optimization"]["route_pair_clearance"]
    assert report["status"] == "potential_contacts_found"
    assert report["potential_contact_pair_count"] == 1
    assert report["clearance_satisfied_for_supplied_envelopes"] is False
    assert result["optimization"]["batch_interactions"]["contact_count"] == 0
    assert all(route["native_route_create_geometry"]["model_write_authorized"] is False
               for route in result["optimization"]["routes"])
