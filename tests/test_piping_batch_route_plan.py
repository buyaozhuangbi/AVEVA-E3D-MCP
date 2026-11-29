from __future__ import annotations

from copy import deepcopy
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aveva_e3d_mcp.bridge import BridgeClient, BridgeError
from aveva_e3d_mcp.config import Settings
from aveva_e3d_mcp.piping_batch_route_plan import TOOL, piping_batch_route_plan, register_piping_batch_route_plan
from aveva_e3d_mcp.piping_native_route import _parameters
from aveva_e3d_mcp.protocol import McpServer, _schema_matches


SETTINGS = Settings(mode="bridge", version="E3D21", allow_commands=False)
ENDPOINTS = [
    {"refno": "=1/10", "expected_type": "NOZZ", "point_number": 1},
    {"refno": "=1/20", "expected_type": "NOZZ", "point_number": 2},
]
ARGS = {
    "endpoints": ENDPOINTS,
    "routes": [{"route_id": "line-A", "head_endpoint_index": 0, "tail_endpoint_index": 1}],
    "bend_radius_mm": 100,
    "minimum_straight_mm": 50,
    "position_tolerance_mm": 0.01,
    "direction_tolerance_degrees": 1,
}


@pytest.fixture(autouse=True)
def forbid_live_bridge_requests():
    with patch.object(BridgeClient, "_request", side_effect=AssertionError("Native reads must be mocked")) as request:
        yield
    request.assert_not_called()


def context(session="session"):
    identity = {"version": "E3D21", "session_id": session, "bridge_build": "build"}
    return {"ok": True, "version": "E3D21", "result": {
        "context_complete": True, "read_only": True,
        "readiness": {"before": "ready", "after": "ready"},
        "session_coherence": {"status": "consistent", "after": identity},
        "context": {"project": "APS", "mdb": "ALL", "current_element": "=1/44"},
    }}


def point_reply(refno, kind, numbers):
    points = []
    for number in numbers:
        if refno == "=1/10" and number == 1:
            position, direction = (0, 0, 0), (1, 0, 0)
        elif refno == "=1/10" and number == 2:
            position, direction = (1000, 0, 0), (0, 1, 0)
        else:
            position, direction = (1000, 1000, 0), (0, -1, 0)
        points.append({
            "number": number,
            "exists": {"attribute": "PPEXST", "available": True, "value": True},
            "position": {"attribute": "PPOS", "available": True, "unit": "mm",
                          "x": position[0], "y": position[1], "z": position[2]},
            "direction": {"attribute": "PDIR", "available": True,
                          "x": direction[0], "y": direction[1], "z": direction[2]},
            "bore": {"attribute": "PPBO", "available": True, "unit": "mm", "value_mm": 100},
            "connection_reference": {"attribute": "PCREF", "available": True,
                "raw_integers": [0, 0, 0, 0], "encoded_type": 0,
                "encoded_point_number": 0, "point_number": None,
                "reference_pair": [0, 0], "encoding_status": "unset", "resolution_complete": True,
                "reference": {"status": "unset", "refno": None}},
        })
    sample = {"project": "APS", "mdb": "ALL", "current_element": "=1/44",
              "current_element_type": "EQUI"}
    return {"ok": True, "version": "E3D21", "session_id": "session", "bridge_build": "build",
        "result": {"success": True, "complete": True, "frame": {"requested": "WORLD", "type": "WORL"},
            "element": {"refno": refno, "type": kind}, "points": points,
            "context": {"before": sample, "after": dict(sample), "same_project_instance": True,
                        "same_mdb_instance": True, "identity_unchanged": True,
                        "ce_unchanged": True, "boundary_agreement": True},
            "project": "APS", "project_after": "APS", "mdb": "ALL", "mdb_after": "ALL",
            "ce_before": "=1/44", "ce_after": "=1/44", "identity_unchanged": True, "ce_unchanged": True}}


def run(args=ARGS, *, contexts=None, bad_ref=False, reply_factory=point_reply):
    bridge = BridgeClient(SETTINGS)
    snapshots = list(contexts or [context(), context()])
    calls = []

    def read_points(refno, wrt, numbers, *, expected_type):
        calls.append((refno, wrt, list(numbers), expected_type))
        reply = reply_factory(refno, expected_type, numbers)
        if bad_ref and refno == "=1/20":
            reply["result"]["element"]["refno"] = "=1/999"
        return reply

    with patch("aveva_e3d_mcp.piping_batch_route_plan.context_snapshot", side_effect=snapshots), \
         patch.object(BridgeClient, "connection_points", side_effect=read_points):
        result = piping_batch_route_plan(bridge, args)
    return result["result"], calls


def test_batches_endpoint_reads_and_computes_a_ranked_route_without_model_writes():
    result, calls = run()
    assert result["success"] is True and result["complete"] is True
    assert result["status"] == "route_candidates_ready"
    assert result["optimization_complete"] is True
    assert len(calls) == 2
    assert result["optimization"]["routes"][0]["status"] == "computed"
    selected = result["optimization"]["routes"][0]["selected"]
    assert selected["score"]["bend_count"] >= 0
    draft = result["optimization"]["routes"][0]["native_route_create_geometry"]
    assert draft["native_route_create_compatible_geometry"] is True
    assert [row["point_number"] for row in draft["endpoints"]] == [1, 2]
    assert draft["centerline"]["start_endpoint_index"] == 0
    assert draft["centerline"]["end_endpoint_index"] == 1
    assert draft["link_preflight"]["status"] == "all_selected_pcref_unset"
    assert [row["pcref_state"] for row in draft["link_preflight"]["targets"]] == ["unset", "unset"]
    assert draft["link_preflight"]["connection_compatibility_verified"] is False
    assert draft["link_preflight"]["connect_operation_performed"] is False
    assert result["optimization"]["optimization"]["execution_prepared"] is False
    assert result["optimization"]["batch_interactions"]["alerts"] == []


def test_multiple_points_on_one_native_element_are_read_in_one_group():
    args = {**ARGS,
        "endpoints": [
            {"refno": "=1/10", "expected_type": "NOZZ", "point_number": 1},
            {"refno": "=1/10", "expected_type": "NOZZ", "point_number": 2},
        ],
        "routes": [{"route_id": "same-equipment", "head_endpoint_index": 0, "tail_endpoint_index": 1}],
    }
    result, calls = run(args)
    assert len(calls) == 1
    assert calls[0][2] == [1, 2]
    assert result["endpoints"][0]["binding"]["checks"]["requested_point"] is True
    assert result["endpoints"][1]["binding"]["checks"]["requested_point"] is True
    assert result["optimization"]["routes"][0]["endpoint_evidence"]["tail"]["position_world_mm"] == [1000.0, 0.0, 0.0]
    assert result["optimization"]["routes"][0]["status"] in {
        "computed", "no_geometrically_fitting_candidate", "endpoint_position_unavailable",
        "endpoint_direction_unavailable", "head_and_tail_resolve_to_same_p_point",
    }


def test_selected_endpoint_pcref_assignment_is_exposed_without_claiming_link_compatibility():
    def read_points(refno, kind, numbers):
        reply = point_reply(refno, kind, numbers)
        if refno == "=1/20":
            reply["result"]["points"][0]["connection_reference"].update(
                raw_integers=[1, 25, 0, 1], encoded_type=0, encoded_point_number=1, point_number=1,
                reference_pair=[1, 25], encoding_status="native_reference_pair",
                resolution_complete=False, reference={"status": "unresolved", "refno": "=1/25"})
        return reply

    result, _ = run(reply_factory=read_points)

    review = result["optimization"]["routes"][0]["native_route_create_geometry"]["link_preflight"]
    assert review["status"] == "at_least_one_selected_pcref_assigned"
    assert [row["pcref_state"] for row in review["targets"]] == ["unset", "assigned_unresolved"]
    assert review["connection_compatibility_verified"] is False
    assert review["connect_operation_performed"] is False


def test_named_endpoints_are_resolved_into_canonical_native_create_arguments():
    args = deepcopy(ARGS)
    args["endpoints"][0]["refno"] = "/N1"
    args["endpoints"][1]["refno"] = "/N2"

    def read_points(refno, kind, numbers):
        reply = point_reply("=1/10" if refno == "/N1" else "=1/20", kind, numbers)
        reply["result"]["element"]["name"] = refno
        return reply

    result, calls = run(args, reply_factory=read_points)
    draft = result["optimization"]["routes"][0]["native_route_create_geometry"]

    assert result["success"] is True and result["optimization_complete"] is True
    assert [call[0] for call in calls] == ["/N1", "/N2"]
    assert draft["endpoints"] == ENDPOINTS
    assert [row["refno"] for row in draft["link_preflight"]["targets"]] == ["=1/10", "=1/20"]
    assert [row["requested_refno"] for row in draft["link_preflight"]["targets"]] == ["/N1", "/N2"]
    request, dry_run = _parameters({
        "parent_refno": "=1/900", "pipe_name": "/P1", "template_branch_refno": "=1/901",
        "template_elbow_refno": "=1/902", "endpoints": draft["endpoints"], "centerline": draft["centerline"],
    })
    assert request["endpoints"] == ENDPOINTS
    assert dry_run is True
    assert [row["refno"] for row in args["endpoints"]] == ["/N1", "/N2"]


@pytest.mark.parametrize("native_refno", ["/N1", "=01/10", "=1/00", "=2147483648/10"])
def test_named_endpoint_requires_canonical_int32_native_identity_for_create_draft(native_refno):
    args = deepcopy(ARGS)
    args["endpoints"][0]["refno"] = "/N1"

    def read_points(refno, kind, numbers):
        reply = point_reply("=1/10" if refno == "/N1" else refno, kind, numbers)
        if refno == "/N1":
            reply["result"]["element"].update(refno=native_refno, name=refno)
        return reply

    result, _ = run(args, reply_factory=read_points)
    assert result["optimization_complete"] is True
    assert result["optimization"]["routes"][0]["native_route_create_geometry"] is None


def test_selected_endpoint_direction_constraints_survive_native_create_handoff_and_schema():
    args = deepcopy(ARGS)
    args["routes"][0].update(head_direction_sense=1, tail_direction_sense=-1)
    result, _ = run(args)
    draft = result["optimization"]["routes"][0]["native_route_create_geometry"]
    assert result["optimization_complete"] is True
    assert draft["centerline"]["start_direction_sense"] == 1
    assert draft["centerline"]["end_direction_sense"] == -1
    server = McpServer("batch-route-test", "0")
    register_piping_batch_route_plan(server, BridgeClient(SETTINGS))
    tool = server._dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})["result"]["tools"][0]
    assert _schema_matches(args, tool["inputSchema"]) is True
    for field, invalid in (("head_direction_sense", True), ("tail_direction_sense", 0)):
        malformed = deepcopy(args)
        malformed["routes"][0][field] = invalid
        assert _schema_matches(malformed, tool["inputSchema"]) is False


@pytest.mark.parametrize("mutate", [
    lambda point, native: point["connection_reference"].pop("raw_integers"),
    lambda point, native: point["connection_reference"].update(raw_integers=[1, 25, 0, 0]),
    lambda point, native: point["connection_reference"].update(encoded_type=710633),
    lambda point, native: point["connection_reference"].update(error="read failed"),
    lambda point, native: point["connection_reference"].update(reference={"status": "resolved", "refno": "=1/25"}),
    lambda point, native: point["connection_reference"].update(point_number=1),
    lambda point, native: point.update(errors={"connection_reference": "read failed"}),
    lambda point, native: native.update(errors={"P2.connection_reference": "read failed"}),
])
def test_errored_or_contradictory_pcref_is_unknown_in_geometry_draft(mutate):
    def read_points(refno, kind, numbers):
        reply = point_reply(refno, kind, numbers)
        if refno == "=1/20":
            mutate(reply["result"]["points"][0], reply["result"])
            reply["result"]["complete"] = False
        return reply

    result, _ = run(reply_factory=read_points)
    assert result["optimization_complete"] is True
    assert result["native_observations_complete"] is False
    review = result["optimization"]["routes"][0]["native_route_create_geometry"]["link_preflight"]
    assert review["status"] == "unknown"
    assert [row["pcref_state"] for row in review["targets"]] == ["unset", "unknown"]
    assert review["connection_compatibility_verified"] is False


def test_context_drift_keeps_optimization_unbound_and_incomplete():
    result, _ = run(contexts=[context(), context("changed")])
    assert result["complete"] is False
    assert result["context"]["boundary_agreement"] is False
    assert all(endpoint["binding"]["matches_enclosing_context"] is False for endpoint in result["endpoints"])
    assert result["optimization"]["routes"][0]["status"] == "endpoint_position_unavailable"


def test_wrong_native_reference_blocks_endpoint_evidence():
    result, _ = run(bad_ref=True)
    endpoint = result["endpoints"][1]
    assert endpoint["binding"]["matches_enclosing_context"] is False
    assert result["complete"] is False


@pytest.mark.parametrize("change", [
    {"routes": [{"route_id": "bad", "head_endpoint_index": 0, "tail_endpoint_index": 2}]},
    {"routes": [{"route_id": "dup", "head_endpoint_index": 0, "tail_endpoint_index": 1},
                {"route_id": "dup2", "head_endpoint_index": 0, "tail_endpoint_index": 1}]},
    {"bend_radius_mm": True},
])
def test_invalid_batch_fails_before_native_reads(change):
    args = {**ARGS, **change}
    with patch("aveva_e3d_mcp.piping_batch_route_plan.context_snapshot") as read:
        with pytest.raises(ValueError):
            piping_batch_route_plan(BridgeClient(SETTINGS), args)
    read.assert_not_called()


def test_registered_schema_accepts_batch_route_input():
    server = McpServer("batch-route-test", "0")
    register_piping_batch_route_plan(server, BridgeClient(SETTINGS))
    tool = server._dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})["result"]["tools"][0]
    assert tool["name"] == TOOL
    assert tool["annotations"]["readOnlyHint"] is True
    assert _schema_matches(ARGS, tool["inputSchema"]) is True
    assert tool["inputSchema"]["additionalProperties"] is False


def test_explicit_obstacle_constraints_reach_optimizer_and_keep_native_reads_grouped():
    args = {**deepcopy(ARGS), "obstacles_world_mm": [
        {"min": [400, -100, -100], "max": [600, 1100, 100]}], "clearance_mm": 25}
    result, calls = run(args)
    assert result["complete"] is True and result["optimization_complete"] is True
    assert len(calls) == 2
    vertices = result["optimization"]["routes"][0]["selected"]["centerline"]["vertices_world_mm"]
    # Any route crossing the slab's x span must pass outside its expanded y/z extent.
    assert any(abs(point[2]) > 125 or point[1] < -125 or point[1] > 1125 for point in vertices)
    assert result["read_only"] is True
    assert result["optimization"]["routes"][0]["native_route_create_geometry"]["model_write_authorized"] is False


def test_explicit_pipe_outer_radius_reaches_optimizer_and_is_not_inferred_from_bore():
    args = {**deepcopy(ARGS), "obstacles_world_mm": [
        {"min": [400, -100, -100], "max": [600, 1100, 100]}],
        "clearance_mm": 25, "pipe_outer_radius_mm": 65}
    result, calls = run(args)
    report = result["optimization"]["supplied_obstacle_filter"]
    assert result["complete"] is True and result["optimization_complete"] is True
    assert len(calls) == 2
    assert report["pipe_outer_radius_mm"] == 65
    assert report["obstacle_padding_mm"] == 90
    assert report["expanded_obstacles_world_mm"] == [
        {"min": [310, -190, -190], "max": [690, 1190, 190]}]
    assert report["filleted_arcs_checked"] is True
    assert report["caller_pipe_envelope_checked"] is True
    assert report["pipe_outside_diameter_checked"] is False
    assert report["model_obstacles_read"] is False
    assert result["optimization"]["routes"][0]["selected"]["obstacle_check"]["status"] == "input_polyline_and_filleted_arcs_clear"


@pytest.mark.parametrize("optional", [
    {"obstacles_world_mm": None},
    {"obstacles_world_mm": [{"min": [0, 0, 0], "max": [0, 1, 1]}]},
    {"obstacles_world_mm": [{"min": [False, 0, 0], "max": [1, 1, 1]}]},
    {"obstacles_world_mm": [{"min": [0, 0, 0], "max": [1, 1, float("inf")]}]},
    {"clearance_mm": 10},
    {"obstacles_world_mm": [], "clearance_mm": 10},
    {"obstacles_world_mm": [{"min": [0, 0, 0], "max": [1, 1, 1]}], "clearance_mm": True},
    {"pipe_outer_radius_mm": 10},
    {"obstacles_world_mm": [], "pipe_outer_radius_mm": 0},
    {"obstacles_world_mm": [{"min": [0, 0, 0], "max": [1, 1, 1]}], "pipe_outer_radius_mm": True},
    {"obstacles_world_mm": [{"min": [0, 0, 0], "max": [1, 1, 1]}], "pipe_outer_radius_mm": float("nan")},
])
def test_invalid_obstacle_request_fails_before_reading_native_endpoints(optional):
    with patch("aveva_e3d_mcp.piping_batch_route_plan.context_snapshot") as read:
        with pytest.raises(ValueError):
            piping_batch_route_plan(BridgeClient(SETTINGS), {**deepcopy(ARGS), **optional})
    read.assert_not_called()


def test_registered_schema_accepts_optional_obstacle_boxes_without_requiring_them():
    server = McpServer("batch-obstacles-test", "0")
    register_piping_batch_route_plan(server, BridgeClient(SETTINGS))
    schema = server._dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})["result"]["tools"][0]["inputSchema"]
    assert _schema_matches(ARGS, schema)
    assert _schema_matches({**ARGS, "obstacles_world_mm": [
        {"min": [100, 100, 100], "max": [200, 200, 200]}], "clearance_mm": 25}, schema)
    assert not _schema_matches({**ARGS, "obstacles_world_mm": [
        {"min": [100, 100, 100], "max": [200, 200, 200], "pml": "bad"}]}, schema)
    assert not _schema_matches({**ARGS, "clearance_mm": 25}, schema)
    assert not _schema_matches({**ARGS, "obstacles_world_mm": [], "clearance_mm": 25}, schema)
    assert _schema_matches({**ARGS, "obstacles_world_mm": [
        {"min": [100, 100, 100], "max": [200, 200, 200]}], "pipe_outer_radius_mm": 65}, schema)
    assert not _schema_matches({**ARGS, "pipe_outer_radius_mm": 65}, schema)
    assert not _schema_matches({**ARGS, "obstacles_world_mm": [], "pipe_outer_radius_mm": 65}, schema)


@pytest.mark.parametrize("as_exception", [False, True])
def test_native_fault_stops_remaining_endpoints_context_reads_and_optimization(as_exception):
    fault = {"ok": False, "version": "E3D21", "result": {
        "success": False, "native_database_fault": {"has_fault": True}}}
    with patch("aveva_e3d_mcp.piping_batch_route_plan.context_snapshot", return_value=context()) as contexts, \
         patch.object(BridgeClient, "connection_points",
             side_effect=BridgeError("fault", diagnostics=fault) if as_exception else None,
             return_value=fault) as points:
        result = piping_batch_route_plan(BridgeClient(SETTINGS), deepcopy(ARGS))["result"]
    assert result["status"] == "native_fault_stopped"
    assert result["complete"] is False and result["optimization"] is None
    assert result["native_fault_stopped"] is True
    contexts.assert_called_once()
    points.assert_called_once()


@pytest.mark.parametrize("stage", ["health_before", "project", "health_after", "final_project"])
@pytest.mark.parametrize("as_exception", [False, True])
def test_compound_context_fault_latches_before_later_bridge_reads(stage, as_exception):
    from test_context_snapshot import healthy, project

    healthy_value = healthy()
    healthy_value.update(session_id="session", bridge_build="build")
    project_value = project()
    project_value["project"]["current_element"] = "=1/44"
    fault = {"ok": False, "version": "E3D21", "result": {
        "native_database_fault": {"has_fault": True}}}
    target = {"health_before": 0, "project": 1, "health_after": 2, "final_project": 4}[stage]
    events = []

    def read(method, value):
        events.append(method)
        if len(events) - 1 == target:
            if as_exception:
                raise BridgeError("native fault", diagnostics=fault)
            return deepcopy(fault)
        return deepcopy(value)

    with patch.object(BridgeClient, "health", side_effect=lambda: read("health", healthy_value)), \
         patch.object(BridgeClient, "project", side_effect=lambda: read("project", project_value)), \
         patch.object(BridgeClient, "connection_points", side_effect=lambda ref, wrt, nums, **kw: point_reply(ref, kw["expected_type"], nums)) as points:
        result = piping_batch_route_plan(BridgeClient(SETTINGS), deepcopy(ARGS))["result"]
    assert len(events) == target + 1
    assert result["status"] == "native_fault_stopped"
    assert result["complete"] is False and result["optimization"] is None
    assert result["bridge_diagnostics"] == fault
    if stage == "final_project":
        assert points.call_count == 2
        assert len(result["endpoint_reads"]) == 2
        assert all(row["response"]["ok"] for row in result["endpoint_reads"])
    else:
        points.assert_not_called()


def test_nozzle_connection_handoff_requires_native_p1_and_matching_head_tail_senses():
    args = deepcopy(ARGS)
    args["endpoints"][1]["point_number"] = 1
    args["routes"][0].update(head_direction_sense=1, tail_direction_sense=-1)
    result, _ = run(args)
    draft = result["optimization"]["routes"][0]["native_route_create_geometry"]
    handoff = draft["nozzle_connect_handoff"]
    assert handoff["status"] == "requires_created_branch_and_fresh_connect_preview"
    assert handoff["connection_verified"] is False
    assert handoff["link_templates"] == [
        {"branch_end": "head", "nozzle_refno": "=1/10"},
        {"branch_end": "tail", "nozzle_refno": "=1/20"}]
    assert all("branch_refno" not in row for row in handoff["link_templates"])
    assert handoff["modeling_team"]["operation"] == "piping_nozzle_connect"
    assert handoff["modeling_team"]["branch_binding_field"] == "arguments.links[].branch_task_id"
    assert handoff["modeling_team"]["model_write_authorized"] is False
    unsupported, _ = run()
    handoff = unsupported["optimization"]["routes"][0]["native_route_create_geometry"]["nozzle_connect_handoff"]
    assert handoff["status"] == "selected_geometry_not_supported_by_nozzle_connector"
    assert "link_templates" not in handoff
