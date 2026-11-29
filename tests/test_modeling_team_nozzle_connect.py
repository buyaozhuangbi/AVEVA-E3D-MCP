"""Connection workflows exercise the real connector over bounded SDK fixtures."""
from copy import deepcopy
from unittest.mock import patch
from uuid import UUID, uuid5

import pytest

from aveva_e3d_mcp.bridge import BridgeError
from aveva_e3d_mcp.modeling_team import ModelingTeamCoordinator, _normalize, _workflow_context, register_modeling_team
from aveva_e3d_mcp.piping_nozzle_connect import TOOL, VERIFY_TOOL, register_piping_nozzle_connect
from aveva_e3d_mcp.protocol import _schema_matches
from test_context_snapshot import FakeBridge, healthy
from test_modeling_team import WORKFLOW_ID, bundle, create_task, fake_server, response, route_task
from test_piping_nozzle_connect import Model, REQUEST


def connect_task(*, dependencies=False):
    arguments = deepcopy(REQUEST)
    if dependencies:
        arguments["links"][0] = {"branch_task_id": "route", "branch_end": "head", "nozzle_task_id": "nozzle"}
    return {"task_id": "connect", "agent_id": "connection-agent", "sequence": 30,
            "operation": "piping_nozzle_connect", "arguments": arguments}


def setup(model, *, handler=None, route=None, create=None):
    server = fake_server(route=route, create=create)
    register_piping_nozzle_connect(server, model.bridge)
    if handler is not None:
        definition, original = server._tools[TOOL]
        server._tools[TOOL] = (definition, lambda args: handler(original, args))
    instance = ModelingTeamCoordinator(server, model.bridge, model.settings)
    return instance, server


def execution(plan, request):
    return {**request, "expected_session_id": plan["expected_session_id"],
            "expected_bridge_build": plan["expected_bridge_build"],
            "expected_workflow_revision": plan["workflow_revision"]}


def model_patches(model):
    stack = model.patches()
    stack.enter_context(patch("aveva_e3d_mcp.modeling_team._workflow_context",
                              side_effect=lambda _: deepcopy(model.context["identity"])))
    stack.enter_context(patch("test_piping_nozzle_connect.UUID", str(uuid5(UUID(WORKFLOW_ID), "connect"))))
    return stack


def test_real_connection_workflow_repreviews_serializes_and_retains_dedicated_recovery_without_replay():
    request = deepcopy(REQUEST)
    request["links"].append({"branch_refno": "=1/1", "branch_end": "tail", "nozzle_refno": "=1/20"})
    model = Model(request)
    model.head_tube_changed = True
    instance, server = setup(model)
    task = connect_task()
    task["arguments"] = request
    workflow = bundle(task)
    with model_patches(model):
        plan = instance.plan(workflow)["result"]
        result = instance.execute(execution(plan, workflow))["result"]
        calls = list(model.calls)
        duplicate = instance.execute(execution(plan, workflow))
        status = instance.status({"workflow_id": WORKFLOW_ID})["result"]
        recovery = status["task_receipts"][0]["verification_request"]
        verify = server._tools[recovery["tool"]][1](recovery["arguments"])["result"]
    assert plan["success"] and plan["ordered_tasks"][0]["status"] == "ready"
    assert result["status"] == "completed" and result["completed_count"] == 1
    receipt = result["task_receipts"][0]
    assert receipt["status"] == "connected_verified" and receipt["output_refno"] is None
    assert receipt["native_receipt"]["result"]["route_geometry_verified"] is False
    assert receipt["native_receipt"]["result"]["side_effect_review"]["review_required"] is True
    assert receipt["request_id"] == str(uuid5(UUID(WORKFLOW_ID), "connect"))
    assert calls.count("preview") == 2 and calls.count("execute") == 1
    assert duplicate["duplicate_workflow"] is True
    assert recovery["tool"] == VERIFY_TOOL and "dry_run" not in recovery["arguments"]
    assert verify["status"] == "connections_match" and verify["plan_binding_verified"] is True
    assert model.calls.count("execute") == 1
    assert status["next_action"] == "done"


def test_lost_workflow_reply_keeps_uuid_and_verification_request_for_read_only_recovery():
    model = Model()
    def lost_reply(original, args):
        result = original(args)
        if not args["dry_run"]:
            raise BridgeError("receipt lost after execution", transport_error=True, outcome_uncertain=True)
        return result
    instance, server = setup(model, handler=lost_reply)
    workflow = bundle(connect_task(), create_task("later", 40))
    with model_patches(model):
        plan = instance.plan(workflow)["result"]
        result = instance.execute(execution(plan, workflow))["result"]
        receipt = result["task_receipts"][0]
        calls = list(model.calls)
        instance.execute(execution(plan, workflow))
        assert calls == model.calls
        verify = receipt["verification_request"]
        recovered = server._tools[VERIFY_TOOL][1](verify["arguments"])["result"]
    assert result["status"] == "stopped_uncertain" and result["completed_count"] == 0
    assert [item["status"] for item in result["task_receipts"]] == ["outcome_uncertain", "not_started"]
    assert receipt["retry_safe"] is False and receipt["native_receipt"] is None
    status = receipt["pml_script_status_request"]
    assert status == {"tool": "e3d_pml_script_status", "arguments": {
        "request_id": str(uuid5(UUID(WORKFLOW_ID), "connect")), "expected_session_id": "session"}}
    assert recovered["success"] is True and recovered["plan_binding_verified"] is True
    assert model.calls.count("execute") == 1


def test_sealed_cross_agent_route_and_nozzle_outputs_bind_by_type_only_after_verified_writes():
    model = Model()
    def route(args):
        result = response({"refno": "=1/101", "ce_after": "=1/101"}, operation="route", dry_run=args["dry_run"])
        if not args["dry_run"]:
            model.context["identity"]["current_element"] = "=1/101"
            result["result"]["created"].append({"refno": "=1/1", "type": "BRAN"})
        return result
    def nozzle(args):
        result = response({"refno": "=1/10", "ce_after": "=1/101"}, dry_run=args["dry_run"])
        if not args["dry_run"]:
            result["result"]["element"]["type"] = "NOZZ"
        return result
    instance, _ = setup(model, route=route, create=nozzle)
    rows = [route_task(sequence=10), create_task("nozzle", 20), connect_task(dependencies=True)]
    for index, row in enumerate(rows):
        instance.submit({"workflow_id": WORKFLOW_ID, "agent_id": row["agent_id"],
            "submission_id": f"00000000-0000-4000-8000-{index + 1:012d}", "tasks": [row]})
    with model_patches(model):
        plan = instance.plan({"workflow_id": WORKFLOW_ID, "seal": {
            "agent_ids": [row["agent_id"] for row in rows]}})["result"]
        assert plan["ordered_tasks"][-1]["status"] == "deferred_dependency_preview"
        assert "preview" not in model.calls
        result = instance.execute({"workflow_id": WORKFLOW_ID,
            "expected_proposal_revision": plan["proposal_revision"],
            "expected_session_id": "session", "expected_bridge_build": "build",
            "expected_workflow_revision": plan["workflow_revision"]})["result"]
    assert result["status"] == "completed", result
    assert [row["status"] for row in result["task_receipts"]] == ["created_verified", "created_verified", "connected_verified"]
    links = result["task_receipts"][-1]["verification_request"]["arguments"]["links"]
    assert links == REQUEST["links"]  # Uses =1/1 BRAN, never the =1/101 PIPE output.
    assert model.calls.count("preview") == 1 and model.calls.count("execute") == 1


@pytest.mark.parametrize("outputs", [[], [{"type": "PIPE", "refno": "=1/101"}],
    [{"type": "BRAN", "refno": "=1/1"}, {"type": "BRAN", "refno": "=1/2"}]])
def test_missing_or_ambiguous_branch_output_stops_before_connection_preview(outputs):
    model = Model()
    def route(args):
        result = response({"refno": "=1/101", "ce_after": model.context["identity"]["current_element"]},
                          operation="route", dry_run=args["dry_run"])
        if not args["dry_run"]:
            result["result"]["created"] = [{"type": "PIPE", "refno": "=1/101"}, *outputs]
        return result
    instance, _ = setup(model, route=route)
    task = connect_task()
    task["arguments"]["links"][0].pop("branch_refno")
    task["arguments"]["links"][0]["branch_task_id"] = "route"
    workflow = bundle(route_task(), task)
    with model_patches(model):
        plan = instance.plan(workflow)["result"]
        result = instance.execute(execution(plan, workflow))["result"]
    assert result["status"] == "partial_failure"
    assert result["completed_count"] == 1 and result["failed_count"] == 1
    assert "no unique verified BRAN" in result["task_receipts"][1]["error"]
    assert model.calls == []


@pytest.mark.parametrize("change", [
    lambda task: task["arguments"]["links"][0].update(branch_task_id="route"),
    lambda task: task["arguments"]["links"][0].update(branch_refno="/B"),
    lambda task: task["arguments"]["links"][0].update(nozzle_refno="=01/10"),
    lambda task: task["arguments"]["links"][0].update(nozzle_task_id="?"),
    lambda task: task["arguments"]["links"][0].update(branch_end="HEAD"),
    lambda task: task.update(target_task_id="route"),
])
def test_invalid_connection_task_binding_is_rejected_without_native_reads(change):
    task = connect_task()
    change(task)
    with pytest.raises(ValueError):
        _normalize(bundle(route_task(), task))


def test_connection_task_link_dependencies_participate_in_cycle_unknown_and_self_checks():
    task = connect_task(dependencies=True)
    with pytest.raises(ValueError, match="unknown"):
        _normalize(bundle(task))
    route = route_task()
    route["depends_on"] = ["connect"]
    with pytest.raises(ValueError, match="cycle"):
        _normalize(bundle(route, create_task("nozzle", 20), task))
    task["arguments"]["links"][0]["branch_task_id"] = "connect"
    with pytest.raises(ValueError, match="itself"):
        _normalize(bundle(create_task("nozzle", 20), task))


@pytest.mark.parametrize("stage", ["plan", "execute_preview", "execute_write"])
def test_native_fault_stops_workflow_without_followup_context_or_later_task_reads(stage):
    model = Model()
    fault = {"ok": False, "version": "E3D21", "result": {"native_fault_latched": True}}
    fail = [False]
    def guarded(original, args):
        if fail[0] and (stage != "execute_write" or not args["dry_run"]):
            return deepcopy(fault)
        return original(args)
    instance, _ = setup(model, handler=guarded)
    workflow = bundle(connect_task(), create_task("later", 40))
    with model_patches(model):
        if stage == "plan":
            fail[0] = True
            with patch("aveva_e3d_mcp.modeling_team._workflow_context", return_value=deepcopy(model.context["identity"])) as context:
                result = instance.plan(workflow)["result"]
            assert context.call_count == 1
            assert result["success"] is False and result["native_fault_stopped"] is True
        else:
            plan = instance.plan(workflow)["result"]
            fail[0] = True
            with patch("aveva_e3d_mcp.modeling_team._workflow_context", return_value=deepcopy(model.context["identity"])) as context:
                result = instance.execute(execution(plan, workflow))["result"]
            assert context.call_count == 2
            assert result["native_fault_stopped"] is True
            assert result["status"] == ("preflight_rejected" if stage == "execute_preview" else "stopped_uncertain")
            assert result["final_context"] is None
            assert result["task_receipts"][1]["status"] == "not_started"


def test_compound_workflow_context_stops_after_project_native_fault_without_second_health():
    before = healthy()
    bridge = FakeBridge(before=before, project_value=BridgeError("native", diagnostics={"native_fault_latched": True}))
    bridge.settings = Model().settings
    with pytest.raises(BridgeError, match="native"):
        _workflow_context(bridge)
    assert bridge.events == ["health", "project"]


def test_plan_fault_after_earlier_preview_keeps_context_unverified_without_claiming_drift():
    model = Model()
    fault = {"ok": False, "version": "E3D21", "result": {"native_fault_latched": True}}
    instance, _ = setup(model, handler=lambda original, args: deepcopy(fault))
    workflow = bundle(create_task("earlier", 10), connect_task())
    with model_patches(model), patch("aveva_e3d_mcp.modeling_team._workflow_context",
            return_value=deepcopy(model.context["identity"])) as context:
        result = instance.plan(workflow)["result"]
    assert context.call_count == 1
    assert result["native_fault_stopped"] is True and result["success"] is False
    assert [row["status"] for row in result["ordered_tasks"]] == ["context_unverified", "blocked"]
    assert model.calls == []


def test_initial_execution_context_native_fault_keeps_diagnostics_without_native_dispatch():
    model = Model()
    instance, _ = setup(model)
    workflow = bundle(connect_task())
    with model_patches(model):
        plan = instance.plan(workflow)["result"]
        calls = list(model.calls)
        diagnostics = {"state": {"native_database_fault": {"has_fault": True, "operation": "project"}}}
        with patch("aveva_e3d_mcp.modeling_team._workflow_context",
                   side_effect=BridgeError("project fault", diagnostics=diagnostics)) as context:
            result = instance.execute(execution(plan, workflow))["result"]
        assert context.call_count == 1
    assert result["status"] == "preflight_rejected" and result["execution_attempted"] is False
    assert result["native_fault_stopped"] is True and result["diagnostics"] == diagnostics
    assert result["task_receipts"] == [] and calls == model.calls


def test_published_workflow_schema_accepts_the_connection_operation_and_task_link_bindings():
    model = Model()
    _, server = setup(model)
    register_modeling_team(server, model.bridge, model.settings)
    schema = server._tools["e3d_modeling_team_plan"][0]["inputSchema"]
    assert _schema_matches(bundle(connect_task()), schema)
    assert _schema_matches(bundle(route_task(), create_task("nozzle", 20), connect_task(dependencies=True)), schema)
