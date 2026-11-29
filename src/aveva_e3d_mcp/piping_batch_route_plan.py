"""Read-only, native-evidence-backed batch pipe-route optimisation."""
from __future__ import annotations

from copy import deepcopy
import re
from typing import Any

from .bridge import BridgeClient, BridgeError, element_access_refnos
from .context_snapshot import context_snapshot
from .native_read_guard import FaultStoppingBridge
from .piping_batch_route import MAX_CANDIDATES_PER_ROUTE, MAX_OBSTACLE_CANDIDATES_PER_ROUTE, optimize_batch_routes, batch_route_schema, validate_batch_routes
from .piping_connectivity_snapshot import _native_fault, _stop_native_fault
from .piping_route_plan import _context_agreement, _endpoints, _identity, _response_ok, _source_binding
from .protocol import McpServer


TOOL = "e3d_piping_batch_route_plan"
MAX_ENDPOINTS = 16


def _native_create_endpoint(group: dict[str, Any], evidence: Any,
                            endpoint_index: int) -> dict[str, Any] | None:
    """Resolve a draft identity only from the bound, selected native point."""
    binding = group.get("binding")
    reply = group.get("response")
    native = reply.get("result") if isinstance(reply, dict) else None
    source = native.get("element") if isinstance(native, dict) else None
    element = evidence.get("element") if isinstance(evidence, dict) else None
    if (not isinstance(binding, dict) or binding.get("matches_enclosing_context") is not True
            or not isinstance(reply, dict) or reply.get("ok") is not True or reply.get("version") != "E3D21"
            or not isinstance(native, dict) or native.get("success") is not True
            or not isinstance(source, dict) or not isinstance(element, dict)
            or type(evidence.get("endpoint_index")) is not int or evidence["endpoint_index"] != endpoint_index
            or type(evidence.get("point_number")) is not int or evidence["point_number"] != group.get("point_number")
            or element.get("refno") != source.get("refno")
            or not isinstance(element.get("type"), str)
            or not isinstance(source.get("type"), str)
            or element["type"].casefold() != source["type"].casefold()
            or element["type"].casefold() != group["expected_type"].casefold()):
        return None
    refno = element.get("refno")
    if not isinstance(refno, str) or re.fullmatch(r"=[1-9][0-9]{0,9}/(?:0|[1-9][0-9]{0,9})", refno) is None:
        return None
    try:
        element_access_refnos([refno])
    except ValueError:
        return None
    return {"refno": refno, "expected_type": group["expected_type"], "point_number": evidence["point_number"]}


def _create_geometry_draft(route: dict[str, Any], endpoints: list[dict[str, Any]]) -> dict[str, Any] | None:
    selected = route.get("selected")
    line = selected.get("centerline") if isinstance(selected, dict) else None
    options = line.get("options") if isinstance(line, dict) else None
    vertices = line.get("vertices_world_mm") if isinstance(line, dict) else None
    head, tail = route.get("head_endpoint_index"), route.get("tail_endpoint_index")
    if (not isinstance(options, dict) or not isinstance(vertices, list) or len(vertices) < 2 or
            type(head) is not int or type(tail) is not int or not 0 <= head < len(endpoints)
            or not 0 <= tail < len(endpoints)):
        return None
    create_options = {key: options[key] for key in (
        "bend_radius_mm", "minimum_straight_mm", "position_tolerance_mm", "direction_tolerance_degrees",
        "start_direction_sense", "end_direction_sense")}
    create_options.update(start_endpoint_index=0, end_endpoint_index=1,
                          waypoints_world_mm=deepcopy(vertices[1:-1]))
    bend_angles = [bend.get("turn_degrees") for bend in line.get("bend_candidates", [])]
    native_tolerance = 0.01 <= create_options["position_tolerance_mm"] <= 1
    native_angles = all(type(angle) in (int, float) and abs(angle - 90) <= 1e-6 for angle in bend_angles)
    endpoint_evidence = line.get("endpoints") if isinstance(line.get("endpoints"), dict) else {}
    create_endpoints = []
    connection_targets = []
    for endpoint_index, role in ((head, "head"), (tail, "tail")):
        point_evidence = endpoint_evidence.get("start" if role == "head" else "end")
        create_endpoint = _native_create_endpoint(endpoints[endpoint_index], point_evidence, endpoint_index)
        if create_endpoint is None:
            return None
        create_endpoints.append(create_endpoint)
        pcref_state = (point_evidence.get("connection_reference_state")
                       if isinstance(point_evidence, dict) else "unknown")
        connection_targets.append({
            **create_endpoint,
            "requested_refno": endpoints[endpoint_index]["refno"],
            "branch_end": role,
            "pcref_state": pcref_state if pcref_state in {"unset", "resolved", "assigned_unresolved"} else "unknown",
        })
    pcref_states = [row["pcref_state"] for row in connection_targets]
    if all(state == "unset" for state in pcref_states):
        link_status = "all_selected_pcref_unset"
    elif any(state in {"resolved", "assigned_unresolved"} for state in pcref_states):
        link_status = "at_least_one_selected_pcref_assigned"
    else:
        link_status = "unknown"
    nozzle_targets = all(endpoint["expected_type"] == "NOZZ" and endpoint["point_number"] == 1
                         for endpoint in create_endpoints)
    nozzle_senses = (create_options["start_direction_sense"] == 1
                     and create_options["end_direction_sense"] == -1)
    handoff_possible = native_tolerance and native_angles and nozzle_targets and nozzle_senses
    nozzle_handoff = {
        "tool": "e3d_piping_nozzle_connect",
        "status": ("requires_created_branch_and_fresh_connect_preview" if handoff_possible
                   else "selected_geometry_not_supported_by_nozzle_connector"),
        "connection_verified": False,
        "required_after_creation": ["explicit created BRAN numeric refno in every link", "fresh connect preview and revision"],
        "scope": "The connector uses native NOZZ P1 and requires BRAN HDIR/TDIR along its PDIR. This draft does not authorize writes.",
    }
    if handoff_possible:
        nozzle_handoff["link_templates"] = [{"branch_end": role, "nozzle_refno": endpoint["refno"]}
            for role, endpoint in zip(("head", "tail"), create_endpoints)]
        nozzle_handoff["position_tolerance_mm"] = create_options["position_tolerance_mm"]
        nozzle_handoff["direction_tolerance_degrees"] = min(create_options["direction_tolerance_degrees"], 1)
        nozzle_handoff["modeling_team"] = {
            "operation": "piping_nozzle_connect",
            "branch_binding_field": "arguments.links[].branch_task_id",
            "requires": "Assign the preceding piping_route task_id to every link; the workflow resolves its unique verified BRAN output before a fresh connection preview.",
            "model_write_authorized": False,
        }
    return {
        "status": "geometry_only_requires_fresh_native_preflight" if native_tolerance and native_angles else "not_native_create_compatible",
        "model_write_authorized": False,
        "endpoints": create_endpoints,
        "nozzle_connect_handoff": nozzle_handoff,
        "link_preflight": {
            "status": link_status,
            "targets": connection_targets,
            "pcref_only": True,
            "connection_compatibility_verified": False,
            "connect_operation_performed": False,
            "limitations": "PCREF state is reference evidence only. Unset PCREF does not prove a usable or engineering-compatible connection; the native route creator still leaves BRAN HREF/TREF unset.",
        },
        "centerline": create_options,
        "native_route_create_compatible_geometry": native_tolerance and native_angles,
        "requires": ["parent_refno", "pipe_name", "template_branch_refno", "template_elbow_refno",
                     "fresh native route preview and revision"],
        "limitations": "Geometry draft only. Native create must re-read endpoints and verify source specification, bore, template radius, catalogue and full route readback.",
    }


def _error(errors: list[dict[str, Any]], stage: str, exc: Any) -> None:
    row = {"stage": stage, "code": "read_error", "type": type(exc).__name__, "message": str(exc)[:1024]}
    if isinstance(exc, BridgeError):
        row.update({key: getattr(exc, key) for key in ("http_status", "transport_error", "response_invalid")
                    if hasattr(exc, key)})
        if exc.diagnostics is not None:
            row["bridge_diagnostics"] = deepcopy(exc.diagnostics)
    errors.append(row)


def _context(bridge: FaultStoppingBridge) -> dict[str, Any]:
    snapshot = context_snapshot(bridge, bridge.settings)
    # context_snapshot reports exceptions as data. Preserve the latch even if
    # that helper caught the fault and attempted its final health sample.
    if bridge.fault is not None:
        raise bridge.fault
    _stop_native_fault(snapshot)
    return _identity(snapshot)


def _fault_result(result: dict[str, Any], exc: Any) -> bool:
    if isinstance(exc, BridgeError) and _native_fault(exc.diagnostics):
        result.update(status="native_fault_stopped", native_fault_stopped=True,
                      bridge_diagnostics=deepcopy(exc.diagnostics))
        return True
    return False


def piping_batch_route_plan(bridge: BridgeClient, args: dict[str, Any]) -> dict[str, Any]:
    required = {"endpoints", "routes", "bend_radius_mm", "minimum_straight_mm",
                "position_tolerance_mm", "direction_tolerance_degrees"}
    allowed = required | {"obstacles_world_mm", "clearance_mm", "pipe_outer_radius_mm", "route_pair_clearance"}
    if not isinstance(args, dict) or not required <= set(args) or set(args) - allowed:
        raise ValueError("Batch route planning requires endpoints, routes and explicit geometric constraints")
    endpoints = _endpoints(args.get("endpoints"))
    if not 2 <= len(endpoints) <= MAX_ENDPOINTS:
        raise ValueError(f"endpoints must contain 2 to {MAX_ENDPOINTS} unique typed P-points")
    batch_request = {key: deepcopy(value) for key, value in args.items() if key != "endpoints"}
    validate_batch_routes(batch_request, len(endpoints))

    version = bridge._selected_version(None)
    result: dict[str, Any] = {
        "operation": "piping_batch_route_plan", "success": False, "available": False,
        "complete": False, "read_only": True, "atomic_snapshot": False,
        "consistency": "grouped_sequential_native_reads", "status": "unavailable",
        "native_observations_complete": False, "optimization_complete": False,
        "context": {"before": None, "after": None, "boundary_agreement": None, "status": "unknown"},
        "endpoint_reads": [], "endpoints": [], "optimization": None, "read_errors": [],
        "scope": "Read-only route candidate ranking from explicit native WORLD P-point observations. Selected endpoints include "
                 "PCREF assignment evidence only; it does not establish connection compatibility. success/complete "
                 "describe the bound native reads; optimization_complete separately says whether every requested pair has a ranked route. "
                 "Optional caller-supplied WORLD AABBs are checked against input polylines and analytic 90-degree fillets, "
                 "padded by explicit clearance and optional caller pipe outer radius. "
                 "Optional route-pair envelopes rank potential contacts with bounded arc chord errors and explicit caller sizes. "
                 "No model write, endpoint connection, automatic obstacle discovery, actual pipe-size validation "
                 "or engineering suitability verdict is performed.",
    }
    envelope = {"ok": True, "version": version, "result": result}
    if version != "E3D21" or bridge.settings.mode != "bridge":
        result["read_errors"].append({"stage": "availability", "code": "native_unavailable",
                                     "message": "Batch route planning requires E3D21 bridge mode"})
        return envelope

    bridge = FaultStoppingBridge(bridge)
    try:
        before = _context(bridge)
    except Exception as exc:
        _error(result["read_errors"], "context_before", exc)
        _fault_result(result, exc)
        return envelope
    result["context"]["before"] = before
    if before.get("complete") is not True:
        result["read_errors"].append({"stage": "context_before", "code": "context_unknown",
                                      "message": "A fresh ready session/project/MDB/current-element boundary is unavailable"})
        return envelope

    # Batch points on each native component into one WORLD read. Every
    # requested typed point still gets its own context/identity binding.
    groups: dict[tuple[str, str], list[int]] = {}
    for index, endpoint in enumerate(endpoints):
        groups.setdefault((endpoint["refno"].casefold(), endpoint["expected_type"]), []).append(index)
    replies: dict[tuple[str, str], Any] = {}
    group_requests: dict[tuple[str, str], dict[str, Any]] = {}
    for key, indices in groups.items():
        endpoint = endpoints[indices[0]]
        group_requests[key] = {"refno": endpoint["refno"], "expected_type": endpoint["expected_type"],
                               "point_numbers": [endpoints[index]["point_number"] for index in indices],
                               "endpoint_indexes": indices}
        try:
            replies[key] = bridge.connection_points(endpoint["refno"], "WORLD",
                group_requests[key]["point_numbers"], expected_type=endpoint["expected_type"])
            _stop_native_fault(replies[key])
        except Exception as exc:
            replies[key] = None
            _error(result["read_errors"], "connection_points", exc)
            if _fault_result(result, exc):
                result["endpoint_reads"] = [
                    {**group_requests[read_key], "response": replies.get(read_key)}
                    for read_key in group_requests]
                return envelope

    try:
        after = _context(bridge)
    except Exception as exc:
        after = {"complete": False, "identity": {}}
        _error(result["read_errors"], "context_after", exc)
        if _fault_result(result, exc):
            result["endpoint_reads"] = [
                {**request, "response": replies.get(key)} for key, request in group_requests.items()]
            return envelope
    result["context"]["after"] = after
    agreement = _context_agreement(before, after)
    result["context"]["boundary_agreement"] = agreement
    result["context"]["status"] = "consistent" if agreement is True else "changed" if agreement is False else "unknown"

    endpoint_groups: list[dict[str, Any]] = []
    for key, request in group_requests.items():
        reply = replies.get(key)
        result["endpoint_reads"].append({**request, "response": reply})
    for index, endpoint in enumerate(endpoints):
        key = (endpoint["refno"].casefold(), endpoint["expected_type"])
        reply = replies.get(key)
        binding = _source_binding(reply, before, after, source_kind="connection_points",
            requested_refno=endpoint["refno"], requested_type=endpoint["expected_type"],
            requested_point=endpoint["point_number"])
        result["endpoints"].append({**endpoint, "response": reply, "binding": binding})
        endpoint_groups.append({**endpoint, "response": reply, "binding": binding})

    result["optimization"] = optimize_batch_routes(batch_request, endpoint_groups)
    for route in result["optimization"].get("routes", []):
        route["native_route_create_geometry"] = _create_geometry_draft(route, endpoint_groups)
        draft = route["native_route_create_geometry"]
        optimization = result["optimization"]
        if draft is not None and any(key in optimization for key in ("supplied_obstacle_filter", "route_pair_clearance")):
            summary = {
                "model_write_constraints_bound": False,
                "native_spatial_revalidation_supported": False,
                "scope": "Planning evidence for the selected batch only. These constraints are not native create/connect arguments and are not rechecked by those writers; refresh the native endpoints and spatial planning before execution.",
            }
            for key in ("supplied_obstacle_filter", "route_pair_clearance"):
                if key in optimization:
                    summary[key] = deepcopy(optimization[key])
            selected_check = (route.get("selected") or {}).get("obstacle_check")
            if selected_check is not None:
                summary["selected_obstacle_check"] = deepcopy(selected_check)
            draft["planning_constraints_summary"] = summary
    result["optimization_complete"] = result["optimization"].get("status") == "computed"
    native_reads_complete = agreement is True
    for key, request in group_requests.items():
        reply = replies.get(key)
        if not (_response_ok(reply) and reply["result"].get("complete") is True):
            native_reads_complete = False
        if any(result["endpoints"][index]["binding"].get("matches_enclosing_context") is not True
               for index in request["endpoint_indexes"]):
            native_reads_complete = False
    result["available"] = True
    result["complete"] = native_reads_complete
    result["native_observations_complete"] = native_reads_complete
    result["success"] = native_reads_complete
    result["status"] = ("route_candidates_ready" if result["optimization_complete"] else
                         result["optimization"].get("status", "optimization_unavailable")) if native_reads_complete else "partial_or_unknown"
    pair_report = result["optimization"].get("route_pair_clearance")
    if pair_report is not None:
        result["route_pair_clearance_satisfied"] = pair_report["clearance_satisfied_for_supplied_envelopes"]
        if native_reads_complete and result["optimization_complete"] and result["route_pair_clearance_satisfied"] is False:
            result["status"] = "route_candidates_need_clearance_review"
    if agreement is not True:
        result["read_errors"].append({"stage": "context_after", "code": "context_unknown" if agreement is None else "context_changed",
                                      "message": "Session, build, project, MDB or current element changed or could not be verified across endpoint reads"})
    return envelope


def register_piping_batch_route_plan(server: McpServer, bridge: BridgeClient) -> None:
    option_schema = batch_route_schema()
    properties = {
        "endpoints": {"type": "array", "minItems": 2, "maxItems": MAX_ENDPOINTS,
            "description": "Shared native head/tail endpoint pool. Routes refer to these rows by zero-based index.",
            "items": {"type": "object", "properties": {
                "refno": {"type": "string", "minLength": 2, "maxLength": 256},
                "expected_type": {"type": "string", "minLength": 1, "maxLength": 64},
                "point_number": {"type": "integer", "minimum": 1, "maximum": 10000},
            }, "required": ["refno", "expected_type", "point_number"], "additionalProperties": False}},
        **option_schema["properties"],
    }
    schema = {"type": "object", "properties": properties,
              "required": ["endpoints", *option_schema["required"]], "additionalProperties": False,
              "allOf": deepcopy(option_schema.get("allOf", []))}
    server.add_tool(TOOL,
        "Plan multiple pipe head/tail links from one shared endpoint list. Reads each selected native element's "
        "WORLD P-points in grouped E3D21 observations, then computes and ranks direct/axis-order centreline candidates "
        "for every explicitly paired head and tail. The objective and selected geometry are returned per route for "
        f"immediate review. The default search evaluates at most {MAX_CANDIDATES_PER_ROUTE} candidates per route; optional "
        f"caller-supplied obstacles_world_mm raises the limit to {MAX_OBSTACLE_CANDIDATES_PER_ROUTE}, adds bounded "
        "outer-envelope detours and rejects input polyline segments or analytic 90-degree fillet arcs touching "
        "the WORLD boxes expanded by clearance_mm plus optional pipe_outer_radius_mm. The caller outer radius is explicit; "
        "it is not inferred from nominal bore or verified against the catalogue. The beam search combines "
        "all feasible candidates from the bounded search, "
        "while returning only the top five single-route previews; the global selection reports its local rank. It uses a bounded "
        "64-state search that minimizes input-polyline contacts across the batch by default. Optional "
        "route_pair_clearance enables bounded-error fillet/straight envelope checks with explicit uniform pipe radius and gap, "
        "ranking potential contacting route pairs before the usual objective. Ranked geometry may still have clearance alerts. "
        "Optional head_direction_sense and "
        "tail_direction_sense fix each route's departure and arrival tangent relative to native PDIR; omitted senses search both "
        "directions. A computed candidate uses only 90-degree "
        "turns supported by the current fixed ELBO creator. The geometry draft also reports each selected P-point's PCREF "
        "assignment state when available and resolves draft endpoints to their bound native numeric references, without "
        "treating this as proof of connection compatibility. No PIPE/BRAN is created "
        "and no endpoint is connected. The calculation does not discover model obstacles or validate actual pipe diameter, "
        "catalogue suitability, or engineering rules; ranked geometry is not a safe-route certification. "
        "Sequential native reads are not an atomic database snapshot.",
        schema, lambda args: piping_batch_route_plan(bridge, args), read_only=True)
