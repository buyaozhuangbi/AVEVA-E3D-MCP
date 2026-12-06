from contextlib import ExitStack
from copy import deepcopy
from dataclasses import replace
import base64
import hashlib
import json
from unittest.mock import patch

import pytest

from aveva_e3d_mcp.bridge import BridgeClient, BridgeError
from aveva_e3d_mcp.config import Settings
from aveva_e3d_mcp.piping_nozzle_connect import (
    TOOL, VERIFY_TOOL, NativeNozzleConnector, _FaultStoppingBridge, _observe, _parameters,
    _strict_context, register_piping_nozzle_connect,
)
from aveva_e3d_mcp.protocol import McpServer, _schema_matches
from test_context_snapshot import healthy
from test_piping_batch_route_plan import point_reply
from test_piping_connectivity_snapshot import sample


MODULE = "aveva_e3d_mcp.piping_nozzle_connect."
REQUEST = {"links": [{"branch_refno": "=1/1", "branch_end": "head", "nozzle_refno": "=1/10"}],
           "position_tolerance_mm": 0.01, "direction_tolerance_degrees": 0.01}
UUID = "00000000-0000-4000-8000-000000000001"


def reference(attribute, refno=None, kind=None):
    value = {"available": True, "error": None, "reason": None, "raw_text": refno or "Nulref",
             "status": "resolved" if refno else "unset", "refno": refno}
    if attribute is not None:
        value["attribute"] = attribute
    if refno:
        value.update(type=kind, name="/TARGET")
    return value


class Model:
    def __init__(self, request=None):
        self.request = deepcopy(REQUEST if request is None else request)
        self.connected = False
        self.context = {"complete": True, "identity": {"version": "E3D21", "session_id": "session", "bridge_build": "build",
            "project": "APS", "mdb": "ALL", "current_element": "=1/90"}}
        self.settings = Settings(mode="bridge", version="E3D21", allow_commands=True)
        self.bridge = BridgeClient(self.settings)
        self.calls = []
        self.mutate_snapshot = self.mutate_point = self.mutate_access = self.mutate_databases = None
        self.execution_error = None
        self.missing_marker = False
        self.head_tube_changed = False

    def snapshot(self, method, path, payload=None, **kwargs):
        assert method == "POST" and path == "/api/v1/piping/connectivity-snapshot"
        self.calls.append("snapshot")
        reply = sample(payload)
        identity = self.context["identity"]
        native = reply["result"]
        for container in [native, *native["branches"]]:
            for side in ("before", "after"):
                container["context"][side].update({key: value for key, value in identity.items() if key != "version"})
        reply.update(session_id=identity["session_id"], bridge_build=identity["bridge_build"])
        for branch in native["branches"]:
            state = branch["data"]["endpoint_state"]
            state["specification"] = reference("PSPEC", "=2/1", "SPEC")
            for link in self.request["links"]:
                if link["branch_refno"] == branch["data"]["element"]["refno"] and self.connected:
                    end = state["endpoints"][link["branch_end"]]
                    end["connection_reference"] = reference("HREF" if link["branch_end"] == "head" else "TREF", link["nozzle_refno"], "NOZZ")
                    end["connection_type"]["value"] = "FBD"
        if self.mutate_snapshot:
            self.mutate_snapshot(reply)
        return reply

    def points(self, refno, wrt, numbers, expected_type=None):
        assert wrt == "WORLD" and numbers == [1] and expected_type == "NOZZ"
        self.calls.append("point:" + refno)
        link = next(link for link in self.request["links"] if link["nozzle_refno"] == refno)
        reply = point_reply(refno, expected_type, numbers)
        native = reply["result"]
        position = [0, 0, 0] if link["branch_end"] == "head" else [1000, 0, 0]
        point = native["points"][0]
        point.update(complete=True, errors={})
        point["position"].update(zip(("x", "y", "z"), position))
        point["direction"].update(x=1, y=0, z=0)
        point["bore"] = deepcopy(sample({"branches": [{"refno": "=1/1", "expected_type": "BRAN"}],
            "include_branch_endpoints": True})["result"]["branches"][0]["data"]["endpoint_state"]["endpoints"]["head"]["bore"])
        point["bore"]["attribute"] = "PPBO"
        point["connection_type"] = {"attribute": "PPCO", "available": True, "error": None, "value": "FBD"}
        cref = reference(None, link["branch_refno"], "BRAN") if self.connected else reference(None)
        cref["end"] = {"attribute": "CEND", "available": True, "error": None, "value": link["branch_end"].upper()} if self.connected else {
            "available": False, "reason": "not_applicable", "error": None}
        if self.connected:
            point["connection_reference"] = {
                "attribute": "PCREF", "available": True, "error": None, "reason": None,
                "raw_integers": [1, 30, 761839, 2], "reference_pair": [1, 30],
                "encoded_type": 761839, "encoded_point_number": 2, "point_number": 2,
                "encoding_status": "native_reference_pair", "resolution_complete": True,
                # A connected P1 can refer to a gasket or implicit component,
                # rather than directly to the BRAN's logical HREF/TREF target.
                "reference": {"status": "resolved", "refno": "=1/30", "type": "GASK", "name": "/GASK"},
            }
        native.update(frame={"requested": "WORLD", "refno": "=1/0", "type": "WORL"}, references={"CREF": cref}, errors={})
        identity = self.context["identity"]
        for side in ("before", "after"):
            native["context"][side].update({key: value for key, value in identity.items() if key != "version"})
        for field, key in (("ce_before", "current_element"), ("ce_after", "current_element"),
                           ("project", "project"), ("project_after", "project"), ("mdb", "mdb"), ("mdb_after", "mdb")):
            native[field] = identity[key]
        reply.update(session_id=identity["session_id"], bridge_build=identity["bridge_build"])
        if self.mutate_point:
            self.mutate_point(reply)
        return reply

    def access(self, refs):
        self.calls.append("access")
        rows = []
        for refno in refs:
            def field(value):
                return {"status": "ok", "value": value, "source_refno": refno}
            rows.append({"requested_refno": refno, "refno": refno, "resolved": True, "duplicate_of_index": None,
                "scan_complete": True, "all_values_available": False, "errors": [],
                "database": {key: field(value) for key, value in {"number": 1, "extract_number": 0, "name": "/DESIGN",
                    "type": "Design", "is_read_only": False}.items()},
                "fields": {key: field(value) for key, value in {"update_allowed": True, "read_only": False,
                    "locked": False, "database_writable": True}.items()}})
        identity = self.context["identity"]
        reply = {"ok": True, "version": "E3D21", "session_id": identity["session_id"], "result": {
            "success": True, "scan_complete": True, "all_values_available": False, "identity_unchanged": True,
            "ce_unchanged": True, "read_only": True, "requested_refnos": refs, "row_count": len(rows), "rows": rows, "read_errors": []}}
        for field, key in (("ce", "current_element"), ("project", "project"), ("mdb", "mdb")):
            for side in ("before", "after"):
                reply["result"][field + "_" + side] = identity[key]
        if self.mutate_access:
            self.mutate_access(reply)
        return reply

    def databases(self, expected):
        self.calls.append("databases")
        identity = self.context["identity"]
        rows = [{"index": 0, "available": True, "name": "/DESIGN", "number": 1, "extract_number": 0}]
        if self.mutate_databases:
            self.mutate_databases(rows)
        canonical = "".join(f"{index}|{base64.b64encode(row['name'].encode()).decode()}|{row['number']}|{row['extract_number']}\n"
                            for index, row in enumerate(rows))
        return {"ok": True, "version": "E3D21", "result": {"success": True, "available": True, "complete": True,
            "read_errors": [], "context_id": expected, "expected_context": expected, "ce_unchanged": True, "identity_unchanged": True,
            "session_id": identity["session_id"], "project": identity["project"], "mdb": identity["mdb"],
            "ce_before": identity["current_element"], "ce_after": identity["current_element"], "databases": rows,
            "total_count": len(rows), "returned_count": len(rows), "identity_snapshot_sha256": hashlib.sha256(canonical.encode()).hexdigest()}}

    def attributes(self, refno, names, expected_type=None):
        assert names == ["HSTU"] and expected_type == "BRAN"
        self.calls.append("head_tube")
        return {"ok": True, "version": "E3D21", "result": {"success": True, "refno": refno, "type": "BRAN",
            "errors": {}, "typed_read_errors": {}, "typed_values": {},
            "values": {"HSTU": "=2/3" if self.connected and self.head_tube_changed else "=2/2"}}}

    def execute(self, source, dry_run, **kwargs):
        self.calls.append("preview" if dry_run else "execute")
        if not dry_run:
            if self.execution_error:
                raise self.execution_error
            assert kwargs == {"request_id": UUID, "expected_session_id": self.context["identity"]["session_id"]}
            self.connected = True
            self.context["identity"]["current_element"] = self.request["links"][-1]["branch_refno"]
        return {"ok": True, "version": "E3D21", "result": {"success": True, "dry_run": dry_run,
            "execution_attempted": not dry_run, "execution_completed": not dry_run, "native_run_returned": not dry_run,
            "source_sha256": hashlib.sha256(source.encode()).hexdigest(), "outcome_uncertain": False,
            "messages": [] if dry_run or self.missing_marker else [{"description": "MCP_NATIVE_NOZZLE_CONNECT_COMPLETE"}]}}

    def patches(self):
        stack = ExitStack()
        stack.enter_context(patch(MODULE + "_context", side_effect=lambda _: deepcopy(self.context)))
        for name, callback in (("_request", self.snapshot), ("connection_points", self.points), ("element_access", self.access),
                               ("database_identity_snapshot", self.databases), ("read_attributes", self.attributes),
                               ("execute_pml_script", self.execute)):
            stack.enter_context(patch.object(self.bridge, name, side_effect=callback))
        return stack


def execution_args(preview, request=None):
    return {**deepcopy(REQUEST if request is None else request), "dry_run": False, "expected_revision": preview["revision"],
            "expected_session_id": preview["expected_session_id"], "request_id": UUID}


@pytest.mark.parametrize("change", [
    lambda x: x.update(extra=1), lambda x: x.update(links=[]), lambda x: x.update(links=x["links"] * 9),
    lambda x: x["links"][0].update(branch_refno="/B"), lambda x: x["links"][0].update(branch_refno="=01/1"),
    lambda x: x["links"][0].update(branch_refno="=2147483648/1"), lambda x: x["links"][0].update(branch_end="HEAD"),
    lambda x: x["links"][0].update(nozzle_refno="=1/1"), lambda x: x.update(position_tolerance_mm=True),
    lambda x: x.update(direction_tolerance_degrees=float("nan")), lambda x: x.update(dry_run=0),
    lambda x: x.update(dry_run=False), lambda x: x.update(request_id="wrong"),
    lambda x: x["links"].append({**x["links"][0], "nozzle_refno": "=1/11"}),
    lambda x: x["links"].append({**x["links"][0], "branch_end": "tail"}),
])
def test_invalid_inputs_fail_before_bridge_activity(change):
    args = deepcopy(REQUEST); change(args)
    with pytest.raises(ValueError):
        _parameters(args)


def test_preview_guards_all_explicit_links_and_only_encodes_generated_connects():
    request = deepcopy(REQUEST)
    request["links"].append({"branch_refno": "=1/1", "branch_end": "tail", "nozzle_refno": "=1/20"})
    model = Model(request)
    with model.patches():
        result = NativeNozzleConnector(model.bridge)(request)["result"]
    assert result["status"] == "prepared", result
    assert result["success"] is True and result["syntax_checked"] is False
    assert result["execution_attempted"] is False and result["route_geometry_verified"] is False
    source = result["native_source"]
    assert source.count("\nCONNECT ") == 2
    assert "CONNECT PHEAD TO P1 OF =1/10\n" in source
    assert "CONNECT PTAIL TO P1 OF =1/20\n" in source
    before_first = source[:source.index("\nCONNECT ")]
    assert "!b.tref.unset().not()" in before_first and "!b.href.unset().not()" in before_first
    assert "!n.modatt.attribute('CREF').not()" in before_first
    assert "var !projectCode PROJECT CODE" in before_first and "var !mdbName MDB" in before_first
    assert source.count("!pcrefData = !n.pcref[1]") == 4
    assert source.count("!pcrefData.size() ne 4") == 4
    assert source.count("!pcrefData[1] ne 0 or !pcrefData[2] ne 0") == 4
    # Each write repeats context and occupancy checks after the prior write.
    for block in source.split("\nCONNECT ")[:-1]:
        assert "var !projectCode PROJECT CODE" in block
        assert "var !mdbName MDB" in block
        assert block.index("!pcrefData.size() ne 4") < block.index("!pcrefData[1] ne 0")
    for forbidden in ("NEW ", "DELETE ", "COPY ", "SAVEWORK", "HPOS ", "TPOS ", "HREF =", "TREF ="):
        assert forbidden not in source
    assert model.connected is False and model.calls[-1] == "preview"
    assert result["verification_request"]["tool"] == VERIFY_TOOL
    json.dumps(result, allow_nan=False)


def test_execute_rechecks_state_submits_once_and_reads_reciprocal_refs_cend_and_side_effects():
    model = Model(); model.head_tube_changed = True
    connector = NativeNozzleConnector(model.bridge)
    with model.patches():
        preview = connector(REQUEST)["result"]
        args = execution_args(preview)
        result = connector(args)["result"]
        calls = list(model.calls)
        duplicate = connector(args)["result"]
    assert result["status"] == "connected_verified", result
    assert result["success"] is result["readback_verified"] is True
    assert result["route_geometry_verified"] is result["engineering_compatibility"] is False
    assert result["side_effect_review"]["review_required"] is True
    assert result["readback"]["links"][0]["nozzle_pcref"]["reference"]["type"] == "GASK"
    assert result["readback"]["links"][0]["nozzle_pcref_state"] == "resolved"
    assert model.calls == calls and model.calls.count("execute") == 1
    assert duplicate["duplicate_request"] is True
    assert model.calls[model.calls.index("execute") + 1:] == ["databases", "access", "snapshot", "head_tube", "point:=1/10"]


@pytest.mark.parametrize("target", ["revision", "session"])
def test_changed_review_guard_never_submits(target):
    model = Model()
    with model.patches():
        connector = NativeNozzleConnector(model.bridge)
        preview = connector(REQUEST)["result"]
        args = execution_args(preview)
        args["expected_" + target + ("_id" if target == "session" else "")] = "other" if target == "session" else "0"*64
        result = connector(args)["result"]
    assert result["status"] == "preflight_rejected" and result["execution_attempted"] is False
    assert "execute" not in model.calls


@pytest.mark.parametrize("change", [
    lambda r: r["result"]["rows"][0]["fields"]["locked"].update(value=True),
    lambda r: r["result"]["rows"][1]["database"]["extract_number"].update(value=1),
    lambda r: r["result"]["rows"][1]["database"]["name"].update(value="/OTHER"),
    lambda r: r["result"]["rows"][1]["fields"]["update_allowed"].update(status="not_available"),
])
def test_unknown_locked_or_other_actual_database_access_fails_closed(change):
    model = Model(); model.mutate_access = change
    with model.patches():
        result = NativeNozzleConnector(model.bridge)(REQUEST)["result"]
    assert result["status"] == "preflight_rejected"
    assert "preview" not in model.calls and not any(call.startswith("point:") for call in model.calls)


def test_duplicate_database_number_in_complete_mdb_scan_is_rejected():
    model = Model()
    model.mutate_databases = lambda rows: rows.append({**rows[0], "index": 1, "extract_number": 1})
    with model.patches():
        result = NativeNozzleConnector(model.bridge)(REQUEST)["result"]
    assert result["status"] == "preflight_rejected"
    assert "ambiguous" in result["errors"][0]["message"]
    assert "snapshot" not in model.calls


@pytest.mark.parametrize("change", [
    lambda r: r["result"]["points"][0]["position"].update(x=10),
    lambda r: r["result"]["points"][0]["direction"].update(x=-1),
    lambda r: r["result"]["points"][0]["bore"].update(value_mm=50),
    lambda r: r["result"]["points"][0]["bore"].update(converted_dimension=None),
    lambda r: r["result"]["points"][0]["connection_reference"].update(available=False),
    lambda r: r["result"]["points"][0]["exists"].update(reason="not_applicable"),
    lambda r: r["result"]["points"][0]["connection_type"].update(reason="not_applicable"),
    lambda r: r["result"]["references"]["CREF"].update(attribute="TREF"),
    lambda r: r["result"]["references"].update(CREF=reference(None, "=1/99", "BRAN")),
    lambda r: r["result"]["frame"].update(refno="=3/0"),
    lambda r: r["result"]["context"]["after"].update(mdb="OTHER"),
])
def test_unmatched_or_incomplete_nozzle_facts_are_not_connected(change):
    model = Model(); model.mutate_point = change
    with model.patches():
        result = NativeNozzleConnector(model.bridge)(REQUEST)["result"]
    assert result["status"] == "preflight_rejected"
    assert "preview" not in model.calls


@pytest.mark.parametrize("where", ["snapshot", "point", "access", "script"])
def test_native_fault_stops_all_further_native_reads(where):
    model = Model()
    connector = NativeNozzleConnector(model.bridge)
    with model.patches():
        preview = connector(REQUEST)["result"]
        model.calls.clear()
        marker = lambda r: r.update(diagnostics={"native_fault_latched": True})
        if where == "snapshot": model.mutate_snapshot = marker
        if where == "point": model.mutate_point = marker
        if where == "access": model.mutate_access = marker
        if where == "script": model.execution_error = BridgeError("native fault", diagnostics={"native_fault_latched": True})
        result = connector(execution_args(preview))["result"]
    assert result["native_fault_latched"] is True
    assert model.calls[-1] == {"snapshot": "snapshot", "point": "point:=1/10", "access": "access", "script": "execute"}[where]
    assert result["success"] is False


def test_compound_legacy_context_does_not_issue_health_after_project_native_fault():
    bridge = BridgeClient(Settings(mode="bridge", version="E3D21"))
    fault = {"ok": False, "version": "E3D21", "diagnostics": {"native_fault_latched": True}}
    with patch.object(bridge, "health", return_value=healthy()) as health, patch.object(bridge, "project", return_value=fault) as project:
        with pytest.raises(BridgeError):
            _strict_context(_FaultStoppingBridge(bridge))
    health.assert_called_once(); project.assert_called_once()


@pytest.mark.parametrize("failure", ["transport", "marker", "cend", "pcref_unset", "pcref_unresolved", "pcref_contradictory", "pcref_read_error", "nonselected", "member"])
def test_failed_or_uncertain_submission_never_replays_or_rolls_back(failure):
    model = Model(); connector = NativeNozzleConnector(model.bridge)
    with model.patches():
        preview = connector(REQUEST)["result"]
        if failure == "transport": model.execution_error = BridgeError("timeout", transport_error=True)
        if failure == "marker": model.missing_marker = True
        if failure == "cend":
            model.mutate_point = lambda reply: reply["result"]["references"]["CREF"]["end"].update(value="TAIL") if model.connected else None
        if failure == "pcref_unset":
            model.mutate_point = lambda reply: reply["result"]["points"][0]["connection_reference"].update(
                raw_integers=[0, 0, 0, 0], reference_pair=[0, 0], encoded_type=0,
                encoded_point_number=0, point_number=None, encoding_status="unset",
                resolution_complete=True, reference={"status": "unset", "refno": None}) if model.connected else None
        if failure == "pcref_unresolved":
            model.mutate_point = lambda reply: reply["result"]["points"][0]["connection_reference"].update(
                resolution_complete=False, reference={"status": "unresolved", "refno": None}) if model.connected else None
        if failure == "pcref_contradictory":
            model.mutate_point = lambda reply: reply["result"]["points"][0]["connection_reference"].update(
                encoded_point_number=3) if model.connected else None
        if failure == "pcref_read_error":
            def pcref_read_error(reply):
                if model.connected:
                    point = reply["result"]["points"][0]
                    point["complete"] = False
                    point["errors"]["connection_reference"] = "PCREF read failed"
                    point["connection_reference"].update(available=False, error="PCREF read failed", reason="read_failed")
            model.mutate_point = pcref_read_error
        if failure == "nonselected":
            model.mutate_snapshot = lambda reply: reply["result"]["branches"][0]["data"]["endpoint_state"]["endpoints"]["tail"]["position"].update(x=999) if model.connected else None
        if failure == "member":
            model.mutate_snapshot = lambda reply: reply["result"]["branches"][0]["data"]["members"][0].update(refno="=1/999") if model.connected else None
        result = connector(execution_args(preview))["result"]
    assert result["success"] is False and result["readback_verified"] is False
    assert result["residual_state_unknown"] is True and result["retry_safe"] is False
    assert model.calls.count("execute") == 1
    if failure == "transport": assert result["outcome_uncertain"] is True and model.calls[-1] == "execute"
    if failure in {"nonselected", "member"}:
        assert result["readback"]["links"][0]["nozzle_cref"]["status"] == "resolved"
    if failure.startswith("pcref_"):
        diagnostic = result["readback_diagnostics"]
        assert diagnostic["nozzle_reads"][0]["reply"]["result"]["points"][0]["connection_reference"]
        assert diagnostic["stage"] == ("nozzle_geometry" if failure == "pcref_read_error" else "nozzle_pcref")


@pytest.mark.parametrize("field,value", [("number", 2), ("extract_number", 1)])
def test_database_identity_drift_after_connect_cannot_report_verified_success(field, value):
    model = Model()
    connector = NativeNozzleConnector(model.bridge)

    def change_access(reply):
        if model.connected:
            for row in reply["result"]["rows"]:
                row["database"][field].update(value=value)

    def change_databases(rows):
        if model.connected:
            rows[0].update({field: value})

    model.mutate_access = change_access
    model.mutate_databases = change_databases
    with model.patches():
        preview = connector(REQUEST)["result"]
        result = connector(execution_args(preview))["result"]
    assert result["execution_attempted"] is True
    assert result["status"] == "failed_after_submission"
    assert result["success"] is result["readback_verified"] is False
    assert result["readback"]["links"][0]["database_identity"][field] == value
    assert result["errors"][0]["message"] == "Connection readback sources or geometry changed"
    assert model.calls.count("execute") == 1


def test_verify_uses_only_current_sdk_reads_without_commands_or_write_access_requirement():
    model = Model(); model.connected = True
    model.bridge.settings = replace(model.settings, allow_commands=False)
    model.mutate_access = lambda reply: [row["fields"]["locked"].update(value=True) for row in reply["result"]["rows"]]
    with model.patches():
        result = NativeNozzleConnector(model.bridge).verify({**REQUEST, "expected_session_id": "session"})["result"]
    assert result["status"] == "connections_match", result
    assert result["plan_binding_verified"] is False
    assert "preview" not in model.calls and "execute" not in model.calls


def test_old_verify_session_stops_before_any_target_reads():
    model = Model()
    with model.patches():
        result = NativeNozzleConnector(model.bridge).verify({**REQUEST, "expected_session_id": "old"})["result"]
    assert result["success"] is False
    assert model.calls == []


def test_contradictory_cend_reason_cannot_pass_independent_verification():
    model = Model(); model.connected = True
    model.mutate_point = lambda reply: reply["result"]["references"]["CREF"]["end"].update(reason="not_applicable")
    with model.patches():
        result = NativeNozzleConnector(model.bridge).verify({**REQUEST, "expected_session_id": "session"})["result"]
    assert result["success"] is False and result["readback_verified"] is False


@pytest.mark.parametrize("state", ["unset", "unresolved", "contradictory"])
def test_independent_verification_rejects_unverified_nozzle_pcref(state):
    model = Model(); model.connected = True

    def mutate(reply):
        pcref = reply["result"]["points"][0]["connection_reference"]
        if state == "unset":
            pcref.update(raw_integers=[0, 0, 0, 0], reference_pair=[0, 0], encoded_type=0,
                         encoded_point_number=0, point_number=None, encoding_status="unset",
                         resolution_complete=True, reference={"status": "unset", "refno": None})
        elif state == "unresolved":
            pcref.update(resolution_complete=False, reference={"status": "unresolved", "refno": None})
        else:
            pcref.update(encoded_point_number=3)
    model.mutate_point = mutate
    with model.patches():
        result = NativeNozzleConnector(model.bridge).verify({**REQUEST, "expected_session_id": "session"})["result"]
    assert result["status"] == "verification_failed" and result["readback_verified"] is False
    assert result["readback_diagnostics"]["stage"] == "nozzle_pcref"
    assert result["readback_diagnostics"]["nozzle_reads"][0]["reply"]["result"]["points"][0]["connection_reference"]
    assert model.calls.count("execute") == 0


def test_plan_mismatch_keeps_current_readback_for_recovery_without_executing():
    model = Model(); model.connected = True
    with model.patches():
        result = NativeNozzleConnector(model.bridge).verify({**REQUEST, "expected_session_id": "session",
            "expected_plan_revision": "0" * 64})["result"]
    assert result["status"] == "verification_failed"
    assert result["readback"]["links"][0]["nozzle_cref"]["refno"] == "=1/1"
    assert "execute" not in model.calls


@pytest.mark.parametrize("change", ["matched_connection_code", "database_number", "extract_number"])
def test_plan_revision_binds_matched_code_and_full_database_identity(change):
    model = Model()
    connector = NativeNozzleConnector(model.bridge)
    with model.patches():
        preview = connector(REQUEST)["result"]
        model.connected = True
        if change == "matched_connection_code":
            model.mutate_snapshot = lambda reply: reply["result"]["branches"][0]["data"]["endpoint_state"]["endpoints"]["head"]["connection_type"].update(value="NDT")
            model.mutate_point = lambda reply: reply["result"]["points"][0]["connection_type"].update(value="NDT")
        else:
            field = "number" if change == "database_number" else "extract_number"
            value = 2 if field == "number" else 1
            model.mutate_access = lambda reply: [row["database"][field].update(value=value)
                                                 for row in reply["result"]["rows"]]
            model.mutate_databases = lambda rows: rows[0].update({field: value})
        args = {**REQUEST, "expected_session_id": "session",
                "expected_plan_revision": preview["verification_request"]["arguments"]["expected_plan_revision"]}
        result = connector.verify(args)["result"]
    assert result["status"] == "verification_failed"
    assert result["readback_verified"] is False
    assert result["errors"][0]["message"] == "Connection plan fingerprint differs"
    if change == "matched_connection_code":
        assert result["readback"]["links"][0]["branch_connection_type"] == "NDT"
    else:
        assert result["readback"]["links"][0]["database_identity"][field] == value


@pytest.mark.parametrize("operation", ["execute", "verify"])
@pytest.mark.parametrize("failure", ["cend", "transport", "native_fault"])
def test_second_link_failure_keeps_partial_observations_without_claiming_an_executed_prefix(operation, failure):
    request = deepcopy(REQUEST)
    request["links"].append({"branch_refno": "=1/1", "branch_end": "tail", "nozzle_refno": "=1/20"})
    model = Model(request)
    connector = NativeNozzleConnector(model.bridge)

    def fail_second(reply):
        if not model.connected or reply["result"]["element"]["refno"] != "=1/20":
            return
        if failure == "transport":
            raise BridgeError("second nozzle read timed out", transport_error=True)
        if failure == "native_fault":
            reply.update(diagnostics={"native_fault_latched": True})
        else:
            reply["result"]["references"]["CREF"]["end"].update(value="HEAD")

    model.mutate_point = fail_second
    with model.patches():
        if operation == "execute":
            preview = connector(request)["result"]
            args = execution_args(preview, request)
            result = connector(args)["result"]
            calls = list(model.calls)
            duplicate = connector(args)["result"]
            assert duplicate["duplicate_request"] is True
            assert duplicate["readback_diagnostics"] == result["readback_diagnostics"]
            assert model.calls == calls
        else:
            model.connected = True
            result = connector.verify({**request, "expected_session_id": "session"})["result"]

    assert result["success"] is result["readback_verified"] is False
    assert "readback" not in result
    diagnostic = result["readback_diagnostics"]
    assert diagnostic["complete"] is diagnostic["context_consistency_verified"] is False
    assert diagnostic["execution_history_verified"] is False
    assert diagnostic["requested_state"] == "connected"
    assert diagnostic["requested_links"] == request["links"]
    assert diagnostic["links_checked"][0]["nozzle_cref"]["refno"] == "=1/1"
    assert len(diagnostic["links_checked"]) == 1
    assert diagnostic["current_link"] == request["links"][1]
    assert diagnostic["stage"] == ("nozzle_cend" if failure == "cend" else "nozzle_read")
    assert diagnostic["branches"]["=1/1"]["endpoints"]["tail"]["connection_reference"]["refno"] == "=1/20"
    assert diagnostic["branches"]["=1/1"]["head_tube"]["values"]["HSTU"] == "=2/2"
    if failure == "cend":
        raw_second = diagnostic["nozzle_reads"][1]
        assert raw_second["selection"] == request["links"][1]
        assert raw_second["reply"]["result"]["references"]["CREF"]["end"]["value"] == "HEAD"
    else:
        assert len(diagnostic["nozzle_reads"]) == 1
        if failure == "transport":
            assert result["bridge_diagnostics"] == {}
        else:
            assert result["bridge_diagnostics"]["diagnostics"]["native_fault_latched"] is True
    assert "do not prove an executed batch prefix" in diagnostic["scope"]
    assert model.calls[-1] == "point:=1/20"
    assert model.calls.count("execute") == (1 if operation == "execute" else 0)
    if operation == "execute":
        assert result["residual_state_unknown"] is True and result["retry_safe"] is False
        assert result["verification_request"]["arguments"]["links"] == request["links"]
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("failure", ["branch_snapshot", "head_tube", "final_context"])
def test_incomplete_verification_retains_native_branch_evidence_and_context_coverage(failure):
    model = Model(); model.connected = True
    if failure == "branch_snapshot":
        model.mutate_snapshot = lambda reply: reply["result"]["branches"][0]["data"]["endpoint_state"]["specification"].update(available=False)
    with model.patches():
        if failure == "head_tube":
            with patch.object(model.bridge, "read_attributes", side_effect=BridgeError("HSTU unavailable", transport_error=True)):
                result = NativeNozzleConnector(model.bridge).verify({**REQUEST, "expected_session_id": "session"})["result"]
        elif failure == "final_context":
            def changed_context(_):
                observed = deepcopy(model.context)
                if model.calls and model.calls[-1].startswith("point:"):
                    observed["identity"]["mdb"] = "OTHER"
                return observed
            with patch(MODULE + "_context", side_effect=changed_context):
                result = NativeNozzleConnector(model.bridge).verify({**REQUEST, "expected_session_id": "session"})["result"]
        else:
            result = NativeNozzleConnector(model.bridge).verify({**REQUEST, "expected_session_id": "session"})["result"]
    assert result["status"] == "verification_failed" and result["readback_verified"] is False
    assert "readback" not in result
    diagnostic = result["readback_diagnostics"]
    assert diagnostic["complete"] is diagnostic["context_consistency_verified"] is False
    assert diagnostic["branch_snapshot_reply"]["result"]["branches"][0]["data"]["element"]["refno"] == "=1/1"
    if failure == "head_tube":
        assert diagnostic["stage"] == "head_tube" and diagnostic["current_branch"] == "=1/1"
        assert diagnostic["branches"]["=1/1"]["endpoints"]["head"]["connection_reference"]["refno"] == "=1/10"
        assert "head_tube" not in diagnostic["branches"]["=1/1"]
    if failure == "final_context":
        assert diagnostic["stage"] == "context_comparison"
        assert diagnostic["context_before"]["mdb"] == "ALL" and diagnostic["context_after"]["mdb"] == "OTHER"
        assert len(diagnostic["links_checked"]) == 1
    assert "execute" not in model.calls


@pytest.mark.parametrize("failure", ["database_identity", "access"])
def test_failed_database_or_access_validation_keeps_raw_evidence_without_reading_geometry(failure):
    model = Model(); model.connected = True
    if failure == "database_identity":
        model.mutate_databases = lambda rows: rows[0].update(available=False)
    else:
        model.mutate_access = lambda reply: reply["result"]["rows"][0]["fields"]["locked"].update(status="not_available")
    with model.patches():
        result = NativeNozzleConnector(model.bridge).verify({**REQUEST, "expected_session_id": "session"})["result"]
    assert result["readback_verified"] is False
    diagnostic = result["readback_diagnostics"]
    assert diagnostic["complete"] is False and diagnostic["links_checked"] == []
    if failure == "database_identity":
        assert diagnostic["stage"] == "database_identities"
        assert diagnostic["database_identity_reply"]["result"]["databases"][0]["available"] is False
        assert model.calls == ["databases"]
    else:
        assert diagnostic["stage"] == "element_access"
        assert diagnostic["access_reply"]["result"]["rows"][0]["fields"]["locked"]["status"] == "not_available"
        assert model.calls == ["databases", "access"]


def test_registration_enforces_execution_guards_and_read_only_verification_contract():
    server = McpServer("test", "0")
    register_piping_nozzle_connect(server, BridgeClient(Settings()))
    tools = server._dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})["result"]["tools"]
    create, verify = {item["name"]: item for item in tools}[TOOL], {item["name"]: item for item in tools}[VERIFY_TOOL]
    assert create["annotations"]["readOnlyHint"] is False
    assert verify["annotations"]["readOnlyHint"] is True
    assert _schema_matches(REQUEST, create["inputSchema"])
    assert not _schema_matches({**REQUEST, "dry_run": False}, create["inputSchema"])
    assert _schema_matches({**REQUEST, "expected_session_id": "session"}, verify["inputSchema"])
