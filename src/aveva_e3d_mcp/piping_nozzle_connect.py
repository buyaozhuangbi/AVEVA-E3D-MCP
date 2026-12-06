"""Guarded BRAN head/tail to NOZZ P1 connections through the PML journal."""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
import base64
import hashlib
import math
import re
from threading import Lock
from typing import Any

from .bridge import BridgeClient, BridgeError, pml_script_request_id
from .native_read_guard import FaultStoppingBridge as _FaultStoppingBridge
from .piping_centerline import _connection_reference_state
from .piping_connectivity_snapshot import (
    _branch_bore, _branch_reference, _branch_vector, _stop_native_fault, piping_connectivity_snapshot,
)
from .piping_native_route import _attributes, _context, _direction, _hash, _num, _numeric, _position, _require, _script_completed
from .piping_route_plan import _source_binding


TOOL = "e3d_piping_nozzle_connect"
VERIFY_TOOL = "e3d_piping_nozzle_connection_verify"
MAX_LINKS = 8
BORE_TOLERANCE_MM = 1e-6
_REQUIRED = {"links", "position_tolerance_mm", "direction_tolerance_degrees"}
_EXECUTION = {"dry_run", "expected_revision", "expected_session_id", "request_id"}
_VERIFY = {"expected_session_id", "expected_plan_revision"}
_MARKER = "MCP_NATIVE_NOZZLE_CONNECT_COMPLETE"


def _parameters(args: Any, *, verification: bool = False) -> tuple[dict[str, Any], bool]:
    allowed = _REQUIRED | (_VERIFY if verification else _EXECUTION)
    _require(isinstance(args, dict) and _REQUIRED <= set(args) <= allowed, "Explicit links and tolerances required")
    links = args["links"]
    _require(isinstance(links, list) and 1 <= len(links) <= MAX_LINKS, "links must contain 1 to 8 explicit selections")
    request: dict[str, Any] = {"links": []}
    ends, nozzles = set(), set()
    for link in links:
        _require(isinstance(link, dict) and set(link) == {"branch_refno", "branch_end", "nozzle_refno"},
                 "Each link requires exactly branch_refno, branch_end and nozzle_refno")
        branch, nozzle = _numeric(link["branch_refno"]), _numeric(link["nozzle_refno"])
        end = link["branch_end"]
        _require(isinstance(end, str) and end in {"head", "tail"}, "branch_end must be head or tail")
        _require(branch != nozzle and (branch, end) not in ends and nozzle not in nozzles,
                 "Each BRAN end and NOZZ may be selected only once")
        ends.add((branch, end)); nozzles.add(nozzle)
        request["links"].append({"branch_refno": branch, "branch_end": end, "nozzle_refno": nozzle})
    _require(not ({branch for branch, _ in ends} & nozzles), "An element cannot be both BRAN and NOZZ")
    for field, minimum, maximum in (("position_tolerance_mm", 0.01, 1), ("direction_tolerance_degrees", 0, 1)):
        value = args[field]
        _require(type(value) in (int, float) and minimum <= value <= maximum,
                 f"{field} must be a finite number from {minimum} through {maximum}")
        request[field] = float(value)
    dry_run = True if verification else args.get("dry_run", True)
    _require(type(dry_run) is bool, "dry_run must be a boolean")
    for field in ("expected_session_id", "expected_revision", "expected_plan_revision", "request_id"):
        if field in args:
            _require(isinstance(args[field], str) and args[field].strip() == args[field] and 0 < len(args[field]) <= 256,
                     field + " must be explicit text")
    for field in ("expected_revision", "expected_plan_revision"):
        if field in args:
            _require(re.fullmatch(r"[0-9a-f]{64}", args[field]) is not None, field + " must be a SHA-256 digest")
    if "request_id" in args:
        _require(pml_script_request_id(args["request_id"]) == args["request_id"], "Canonical request UUID required")
    if verification:
        _require("expected_session_id" in args, "Verification requires expected_session_id")
    elif not dry_run:
        _require({"expected_revision", "expected_session_id", "request_id"} <= set(args),
                 "Execution requires reviewed revision, session and caller-owned request UUID")
    return request, dry_run


def _strict_context(bridge: _FaultStoppingBridge) -> dict[str, Any]:
    try:
        value = _context(bridge)
    except Exception:
        if bridge.fault is not None:
            raise bridge.fault
        raise
    _stop_native_fault(value)
    return value


def _envelope(reply: Any, before: dict[str, Any], *, build: bool = True) -> dict[str, Any]:
    _stop_native_fault(reply)
    identity = before["identity"]
    _require(isinstance(reply, dict) and reply.get("ok") is True and reply.get("version") == "E3D21"
             and reply.get("session_id") == identity["session_id"]
             and (not build or reply.get("bridge_build") == identity["bridge_build"])
             and isinstance(reply.get("result"), dict), "Native E3D21 envelope or session/build changed")
    return reply["result"]


def _access(bridge: _FaultStoppingBridge, refs: list[str], before: dict[str, Any], *, writable: bool,
            evidence: dict[str, Any] | None = None) -> dict[str, Any]:
    reply = bridge.element_access(refs)
    if evidence is not None:
        evidence["access_reply"] = deepcopy(reply)
    result = _envelope(reply, before, build=False)
    identity = before["identity"]
    _require(result.get("success") is True and result.get("scan_complete") is True
             and result.get("identity_unchanged") is True
             and result.get("ce_unchanged") is True and result.get("read_only") is True
             and result.get("requested_refnos") == refs and result.get("read_errors") == [], "Element access read incomplete")
    for field, expected in (("ce", identity["current_element"]), ("project", identity["project"]), ("mdb", identity["mdb"])):
        _require(all(result.get(field + "_" + side) == expected for side in ("before", "after")), "Access context changed")
    rows = result.get("rows")
    _require(isinstance(rows, list) and len(rows) == len(refs) and type(result.get("row_count")) is int
             and result["row_count"] == len(refs), "Access row coverage incomplete")
    observed = {}
    for refno, row in zip(refs, rows):
        _require(isinstance(row, dict) and row.get("requested_refno") == refno and row.get("refno") == refno
                 and row.get("resolved") is True and row.get("duplicate_of_index") is None
                 and row.get("scan_complete") is True
                 and row.get("errors") == [], "Access row identity or coverage unverified")
        def field(group: str, key: str) -> Any:
            value = row.get(group, {}).get(key)
            _require(isinstance(value, dict) and value.get("status") == "ok" and value.get("source_refno") == refno,
                     "Access field unavailable: " + key)
            return value.get("value")
        database = {key: field("database", key) for key in ("number", "extract_number", "name", "type")}
        _require(type(database["number"]) is int and database["number"] > 0
                 and type(database["extract_number"]) is int and database["extract_number"] >= 0
                 and isinstance(database["name"], str) and bool(database["name"].strip())
                 and database["type"] == "Design", "Actual Design database identity unverified")
        flags = {key: field("fields", key) for key in ("update_allowed", "read_only", "locked", "database_writable")}
        flags["database_read_only"] = field("database", "is_read_only")
        _require(all(type(value) is bool for value in flags.values()), "Access flags unknown")
        if writable:
            _require(flags == {"update_allowed": True, "read_only": False, "locked": False,
                               "database_writable": True, "database_read_only": False}, "Target is locked or not writable")
        observed[refno] = {"database": database, "access": flags}
    return observed


def _angle(a: list[float], b: list[float]) -> float:
    cross = [a[1]*b[2]-a[2]*b[1], a[2]*b[0]-a[0]*b[2], a[0]*b[1]-a[1]*b[0]]
    return math.degrees(math.atan2(math.hypot(*cross), math.fsum(x*y for x, y in zip(a, b))))


def _database_identities(bridge: _FaultStoppingBridge, before: dict[str, Any], *,
                         evidence: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    context = before["identity"]
    expected = hashlib.sha256((context["session_id"] + "\n" + context["project"] + "\n" + context["mdb"]).encode()).hexdigest()
    reply = bridge.database_identity_snapshot(expected)
    if evidence is not None:
        evidence["database_identity_reply"] = deepcopy(reply)
    _require(isinstance(reply, dict) and reply.get("ok") is True and reply.get("version") == "E3D21", "Database identity envelope unavailable")
    data = reply.get("result", {})
    _require(data.get("success") is True and data.get("available") is True and data.get("complete") is True
             and data.get("read_errors") == [] and data.get("context_id") == expected
             and data.get("expected_context") == expected and data.get("ce_unchanged") is True
             and data.get("identity_unchanged") is True and data.get("session_id") == context["session_id"]
             and data.get("project") == context["project"] and data.get("mdb") == context["mdb"]
             and data.get("ce_before") == data.get("ce_after") == context["current_element"], "Database identity context or coverage unverified")
    rows = data.get("databases")
    _require(isinstance(rows, list) and len(rows) <= 10000
             and type(data.get("total_count")) is int and data["total_count"] == len(rows)
             and type(data.get("returned_count")) is int and data["returned_count"] == len(rows), "Database identities incomplete")
    canonical = []
    for index, row in enumerate(rows):
        _require(isinstance(row, dict) and type(row.get("index")) is int and row["index"] == index
                 and row.get("available") is True and isinstance(row.get("name"), str) and bool(row["name"].strip())
                 and type(row.get("number")) is int and 0 < row["number"] <= 2147483647
                 and type(row.get("extract_number")) is int and 0 <= row["extract_number"] <= 2147483647,
                 "Malformed database identity")
        name = base64.b64encode(row["name"].encode()).decode()
        canonical.append(f"{index}|{name}|{row['number']}|{row['extract_number']}\n")
    _require(data.get("identity_snapshot_sha256") == hashlib.sha256("".join(canonical).encode()).hexdigest(),
             "Database identity fingerprint inconsistent")
    return rows


def _observe(bridge: _FaultStoppingBridge, request: dict[str, Any], *, connected: bool,
             expected_session_id: str | None = None, evidence: dict[str, Any] | None = None) -> dict[str, Any]:
    # Diagnostics stay outside the returned state, and therefore outside the
    # reviewed revision. Raw replies are retained before field validation and
    # never promoted to a coherent connection proof after a failed read.
    retain_replies = evidence is not None
    evidence = {} if evidence is None else evidence
    evidence.update(format=1, complete=False, read_only=True, context_consistency_verified=False,
                    execution_history_verified=False, requested_state="connected" if connected else "open",
                    requested_links=deepcopy(request["links"]), stage="initial_context", branches={},
                    links_checked=[], nozzle_reads=[],
                    scope="Partial current SDK observations only. Earlier link checks do not prove an executed batch prefix, "
                          "a consistent final state, or that unread links are disconnected. No CONNECT is replayed.")
    before = _strict_context(bridge)
    evidence.update(context_before=deepcopy(before["identity"]), stage="session_guard")
    _require(expected_session_id is None or before["identity"]["session_id"] == expected_session_id,
             "Connection observation session changed; no target was read")
    branches = list(dict.fromkeys(link["branch_refno"] for link in request["links"]))
    refs = list(dict.fromkeys(ref for link in request["links"] for ref in (link["branch_refno"], link["nozzle_refno"])))
    evidence["stage"] = "database_identities"
    databases = _database_identities(bridge, before, evidence=evidence if retain_replies else None)
    evidence["stage"] = "element_access"
    access = _access(bridge, refs, before, writable=not connected, evidence=evidence if retain_replies else None)
    evidence["stage"] = "database_binding"
    for row in access.values():
        database = row["database"]
        matches = [item for item in databases if item["number"] == database["number"]]
        _require(len(matches) == 1 and all(matches[0][key] == database[key] for key in ("name", "number", "extract_number")),
                 "Target database number is ambiguous or differs from the complete MDB identity scan")
    evidence["stage"] = "branch_snapshot"
    snapshot = piping_connectivity_snapshot(bridge, {"branches": [{"refno": ref, "expected_type": "BRAN"} for ref in branches],
        "include_branch_endpoints": True, "member_limit": 64})
    if retain_replies:
        evidence["branch_snapshot_reply"] = deepcopy(snapshot)
    native = _envelope(snapshot, before)
    _require(native.get("success") is True and native.get("report", {}).get("complete") is True,
             "Complete typed BRAN endpoint state required")
    for side in ("before", "after"):
        sample = native.get("context", {}).get(side, {})
        _require(all(sample.get(key) == before["identity"][key] for key in ("session_id", "bridge_build", "project", "mdb", "current_element")),
                 "Branch snapshot context changed")
    branch_states = {}
    evidence["branches"] = branch_states
    for refno, item in zip(branches, native["report"]["items"]["branches"]):
        evidence.update(stage="branch_state", current_branch=refno)
        state = item["endpoint_state"]
        _require(item.get("complete") is True and state.get("complete") is True
                 and state.get("specification", {}).get("status") == "resolved"
                 and state["specification"].get("type") == "SPEC", "Resolved BRAN PSPEC required")
        raw = native["branches"][branches.index(refno)]["data"]
        branch_states[refno] = {"frame": state["frame"], "endpoints": state["endpoints"], "specification": state["specification"],
                              "attributes": raw["attributes"], "members": raw["members"]}
        evidence["stage"] = "head_tube"
        branch_states[refno]["head_tube"] = _attributes(bridge, refno, "BRAN", ["HSTU"])
    evidence.pop("current_branch", None)
    links = []
    evidence["links_checked"] = links
    for link in request["links"]:
        evidence.update(stage="target_database", current_link=deepcopy(link))
        branch, end, nozzle = link["branch_refno"], link["branch_end"], link["nozzle_refno"]
        _require(access[branch]["database"] == access[nozzle]["database"], "Both targets must be in the same actual Design database/extract")
        database_name = access[branch]["database"]["name"]
        _require(re.fullmatch(r"[A-Za-z0-9_/-]{1,128}", database_name) is not None,
                 "Database name cannot be represented in a restricted generated PML guard")
        state = branch_states[branch]
        evidence["stage"] = "nozzle_read"
        point_reply = bridge.connection_points(nozzle, "WORLD", [1], expected_type="NOZZ")
        if retain_replies:
            evidence["nozzle_reads"].append({"selection": deepcopy(link), "reply": deepcopy(point_reply)})
        evidence["stage"] = "nozzle_binding"
        point_result = _envelope(point_reply, before)
        _require(point_result.get("success") is True and point_result.get("complete") is True and point_result.get("errors") == {}
                 and _source_binding(point_reply, before, before, source_kind="connection_points", requested_refno=nozzle,
                    requested_type="NOZZ", requested_point=1)["matches_enclosing_context"] is True,
                 "Native NOZZ P1 binding or coverage unverified")
        evidence["stage"] = "nozzle_frame"
        _require(point_result.get("frame", {}).get("requested") == "WORLD"
                 and point_result["frame"].get("type") == "WORL"
                 and point_result["frame"].get("refno") == state["frame"]["refno"], "BRAN and NOZZ WORLD frames differ")
        points = point_result.get("points")
        _require(isinstance(points, list) and len(points) == 1 and type(points[0].get("number")) is int and points[0]["number"] == 1,
                 "Exact native NOZZ P1 required")
        evidence["stage"] = "nozzle_geometry"
        point = points[0]
        exists = point.get("exists", {})
        _require(point.get("complete") is True and point.get("errors") == {} and exists.get("attribute") == "PPEXST"
                 and exists.get("available") is True and exists.get("value") is True and exists.get("error") is None
                 and exists.get("reason") is None,
                 "NOZZ P1 existence unverified")
        position = _branch_vector(point.get("position"), "PPOS", position=True)
        direction = _branch_vector(point.get("direction"), "PDIR", position=False)
        bore = _branch_bore(point.get("bore"), "PPBO")
        code = point.get("connection_type", {})
        _require(position is not None and direction is not None and bore is not None and bore > 0
                 and code.get("attribute") == "PPCO" and code.get("available") is True and code.get("error") is None
                 and code.get("reason") is None
                 and isinstance(code.get("value"), str) and bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,15}", code["value"])),
                 "NOZZ P1 position/direction/bore/connection code unavailable")
        evidence["stage"] = "nozzle_reference"
        reference = point_result.get("references", {}).get("CREF", {})
        _require(isinstance(reference, dict) and reference.get("attribute", "CREF") == "CREF", "Contradictory NOZZ CREF attribute")
        cref = _branch_reference({**reference, "attribute": "CREF"}, "CREF")
        _require(cref is not None, "NOZZ CREF evidence unavailable")
        pcref = point.get("connection_reference")
        pcref_state = _connection_reference_state(pcref)
        target = state["endpoints"][end]
        evidence["stage"] = "endpoint_geometry"
        _require(target.get("complete") is True and target.get("bore_positive") is True
                 and math.dist(position, target["position_world_mm"]) <= request["position_tolerance_mm"]
                 and _angle(direction, target["direction_world"]) <= request["direction_tolerance_degrees"]
                 and abs(bore - target["bore_mm"]) <= BORE_TOLERANCE_MM, "BRAN end and NOZZ P1 geometry or bore differ")
        if connected:
            evidence["stage"] = "reciprocal_references"
            _require(target["connection_reference"].get("status") == "resolved"
                     and target["connection_reference"].get("refno") == nozzle
                     and target["connection_reference"].get("type") == "NOZZ"
                     and cref.get("status") == "resolved" and cref.get("refno") == branch and cref.get("type") == "BRAN",
                     "Reciprocal HREF/TREF and NOZZ CREF do not match")
            cend = reference.get("end", {})
            evidence["stage"] = "nozzle_cend"
            _require(cend.get("attribute") == "CEND" and cend.get("available") is True and cend.get("error") is None
                     and cend.get("reason") is None
                     and cend.get("value") == end.upper(), "NOZZ CEND does not identify the selected BRAN end")
            # PCREF is an independent point-level link and may resolve to an
            # intervening gasket or implicit tube, so validate assignment and
            # native resolution without assuming it directly targets BRAN.
            evidence["stage"] = "nozzle_pcref"
            _require(pcref_state == "resolved", "NOZZ P1 PCREF is not assigned and fully resolved after connection")
            evidence["stage"] = "connection_code"
            _require(target["connection_type"] == code["value"], "BRAN connection code readback differs from NOZZ")
        else:
            evidence["stage"] = "open_references"
            _require(target["connection_reference"].get("status") == "unset" and cref.get("status") == "unset"
                     and _connection_reference_state(point.get("connection_reference")) == "unset",
                     "Both selected branch reference and NOZZ CREF/PCREF must be explicitly unset")
        links.append({**link, "position_world_mm": position, "direction_world": direction, "bore_mm": bore,
                      "connection_type": code["value"], "nozzle_cref": cref,
                      "nozzle_pcref": deepcopy(pcref), "nozzle_pcref_state": pcref_state,
                      "database_name": database_name,
                      "database_identity": deepcopy(access[branch]["database"]),
                      "branch_connection_type": target["connection_type"],
                      "specification": state["specification"]})
    evidence.pop("current_link", None)
    evidence["stage"] = "final_context"
    after = _strict_context(bridge)
    evidence.update(context_after=deepcopy(after["identity"]), stage="context_comparison")
    _require(before["identity"] == after["identity"], "Context changed during connection observation")
    evidence.update(complete=True, context_consistency_verified=True, stage="complete")
    return {"context": before["identity"], "links": links, "branches": branch_states, "access": access, "database_identities": databases}


def _plan_revision(request: dict[str, Any], state: dict[str, Any]) -> str:
    # Independent of changing reference assignment/access/CE after CONNECT.
    # The BRAN connection code can be initialized from NOZZ.PPCO by CONNECT;
    # _observe requires the resulting BRAN/NOZZ codes to match, so hash that
    # stable matched value once rather than the pre-CONNECT BRAN value.
    return _hash({"format": 2, "request": request,
        "context": {key: state["context"][key] for key in ("version", "session_id", "bridge_build", "project", "mdb")},
        "links": [{key: row[key] for key in ("branch_refno", "branch_end", "nozzle_refno", "position_world_mm",
                   "direction_world", "bore_mm", "connection_type", "specification", "database_name",
                   "database_identity")} for row in state["links"]]})


def _guard_error(condition: str, message: str) -> list[str]:
    return ["if (" + condition + ") then", "return error 1 '" + message + "'", "endif"]


def _link_guards(request: dict[str, Any], row: dict[str, Any]) -> list[str]:
    branch, nozzle = row["branch_refno"], row["nozzle_refno"]
    prefix = "h" if row["branch_end"] == "head" else "t"
    lines = [f"!s = '{branch}'", "!b = !s.dbref()", f"!s = '{nozzle}'", "!n = !s.dbref()"]
    for variable, kind in (("!b", "BRAN"), ("!n", "NOZZ")):
        lines += _guard_error(variable + ".type ne '" + kind + "'", "Connection target type changed")
        lines += _guard_error(variable + ".dbWrite.not() or " + variable + ".lock", "Connection target is locked or read-only")
        lines += _guard_error(f"{variable}.dbName ne '{row['database_name']}' or {variable}.dbType ne 'DESI'", "Connection database changed")
    for variable, attributes in (("!b", [prefix + suffix for suffix in ("ref", "pos", "dir", "bor", "con")] +
                                          (["hstu"] if prefix == "h" else [])), ("!n", ["cref"])):
        for attribute in attributes:
            lines += _guard_error(f"{variable}.modatt.attribute('{attribute.upper()}').not()", "Connection attribute is not modifiable")
    lines += _guard_error(f"!b.{prefix}ref.unset().not() or !n.cref.unset().not()", "Connection target is already assigned")
    # Installed PMLLIB/spooler/functions/splpcref.pmlfnc reads four
    # reals: DBREF database, DBREF element, tube flag and point number.
    # Guard the size before indexing; SDK preflight also requires explicit
    # unset PCREF, and this repeat closes the preview-to-command occupancy gap.
    lines += ["!pcrefData = !n.pcref[1]"]
    lines += _guard_error("!pcrefData.size() ne 4", "Nozzle connection reference encoding changed")
    lines += _guard_error("!pcrefData[1] ne 0 or !pcrefData[2] ne 0", "Nozzle point is already assigned")
    lines += [f"var !spec REFNO OF PSPEC OF {branch}"]
    lines += _guard_error(f"!spec ne '{row['specification']['refno']}'", "Branch specification changed")
    for variable, position, direction, bore in (("!b", prefix + "pos", prefix + "dir", prefix + "bor"),
                                                  ("!n", "ppos[1]", "pdir[1]", "ppbo[1]")):
        lines += [f"!actualpos = {variable}.{position}", "!actualpos = !actualpos.wrt( /* )",
                  f"!expectedpos = object POSITION('{_position(row['position_world_mm'])}')",
                  "!distance = !actualpos.distance(!expectedpos)"]
        lines += _guard_error(f"!distance gt {_num(request['position_tolerance_mm'])}", "Connection position changed")
        lines += [f"!actualdir = {variable}.{direction}", "!actualdir = !actualdir.wrt( /* )",
                  f"!expecteddir = object DIRECTION('{_direction(row['direction_world'])}')",
                  "!angle = !actualdir.angle(!expecteddir)"]
        lines += _guard_error(f"!angle gt {_num(request['direction_tolerance_degrees'])}degree", "Connection direction changed")
        lines += [f"!boredifference = {variable}.{bore} - {_num(row['bore_mm'])}mm"]
        lines += _guard_error(f"!boredifference.abs() gt {_num(BORE_TOLERANCE_MM)}mm", "Connection bore changed")
    lines += _guard_error(f"!n.ppco[1] ne '{row['connection_type']}'", "Nozzle connection code changed")
    _require(isinstance(row["branch_connection_type"], str)
             and re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,15}", row["branch_connection_type"]) is not None,
             "Branch connection code cannot be represented in a restricted PML guard")
    lines += _guard_error(f"!b.{prefix}con ne '{row['branch_connection_type']}'", "Branch connection code changed")
    return lines


def _macro(request: dict[str, Any], state: dict[str, Any]) -> str:
    context = state["context"]
    for field in ("project", "mdb"):
        _require(isinstance(context[field], str) and re.fullmatch(r"[A-Za-z0-9_/-]{1,128}", context[field]) is not None,
                 "Context name cannot be represented in a restricted generated PML guard")
    context_guard = ["var !projectCode PROJECT CODE", "var !mdbName MDB"] + _guard_error(
        f"!projectCode ne '{context['project']}' or !mdbName ne '{context['mdb']}'", "Project or MDB changed")
    lines = ["-- Generated bounded BRAN to NOZZ P1 connections.", *context_guard]
    # Guard every link before the first write, then guard each again at its own
    # command. This is sequential and deliberately makes no transaction claim.
    for row in state["links"]:
        lines += context_guard
        lines += _link_guards(request, row)
    for row in state["links"]:
        lines += context_guard
        lines += _link_guards(request, row)
        lines += [row["branch_refno"], "CONNECT " + ("PHEAD" if row["branch_end"] == "head" else "PTAIL") +
                  " TO P1 OF " + row["nozzle_refno"]]
    lines += ["$p " + _MARKER]
    return "\n".join(lines) + "\n"


def _compare_readback(request: dict[str, Any], prior: dict[str, Any], observed: dict[str, Any]) -> dict[str, Any]:
    _require(_plan_revision(request, observed) == _plan_revision(request, prior), "Connection readback sources or geometry changed")
    selected = {(link["branch_refno"], link["branch_end"]) for link in request["links"]}
    changes = []
    for refno, before in prior["branches"].items():
        after = observed["branches"][refno]
        _require(before["specification"] == after["specification"] and before["frame"] == after["frame"],
                 "Branch specification or WORLD frame changed")
        for role in ("head", "tail"):
            if (refno, role) not in selected:
                _require(before["endpoints"][role] == after["endpoints"][role], "Nonselected branch endpoint changed")
        def members(state: dict[str, Any]) -> list[dict[str, Any]]:
            return [{key: row.get(key) for key in ("refno", "type", "name", "sibling_index")}
                    for row in state["members"]]
        _require(members(before) == members(after), "Branch member identity or sequence changed")
        changes.append({"branch_refno": refno, "head_tube_before": before["head_tube"], "head_tube_after": after["head_tube"],
                        "head_tube_selection_changed": before["head_tube"] != after["head_tube"]})
    return {"branches": changes, "review_required": any(row["head_tube_selection_changed"] for row in changes),
            "component_geometry_verified": False, "route_geometry_verified": False,
            "scope": "Selected endpoint references, geometry and codes plus unchanged nonselected endpoints, PSPEC and member identities. HSTU changes are reported; component geometry and implicit tube catalogue/lengths are not certified."}


class NativeNozzleConnector:
    def __init__(self, bridge: BridgeClient):
        self.bridge = bridge
        self._lock = Lock()
        self._requests: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def _prepare(self, request: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        state = _observe(_FaultStoppingBridge(self.bridge), request, connected=False)
        source = _macro(request, state)
        return state, {"revision": _hash({"request": request, "state": state, "source": source}),
                       "plan_revision": _plan_revision(request, state), "expected_session_id": state["context"]["session_id"],
                       "source_sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(), "native_source": source}

    def __call__(self, args: dict[str, Any]) -> dict[str, Any]:
        request, dry_run = _parameters(args)
        _require(dry_run or self.bridge.settings.allow_commands, "Connection execution requires E3D_MCP_ALLOW_COMMANDS=true")
        result: dict[str, Any] = {"operation": "piping_nozzle_connect", "success": False, "available": False,
            "dry_run": dry_run, "status": "unavailable", "execution_attempted": False,
            "readback_verified": False, "outcome_uncertain": False, "retry_safe": False, "errors": [],
            "route_geometry_verified": False, "engineering_compatibility": False,
            "atomic_batch": False, "head_tube_selection_may_change": any(row["branch_end"] == "head" for row in request["links"]),
            "scope": "One generated batch of explicit BRAN-to-NOZZ P1 CONNECT commands. No repositioning, SAVEWORK, rollback or replay. CONNECT head may select HSTU/first implicit TUBI. Failed prefixes can remain; revision guards are not a database lock."}
        envelope = {"ok": True, "version": self.bridge._selected_version(None), "result": result}
        if self.bridge.settings.mode != "bridge" or envelope["version"] != "E3D21":
            return envelope
        request_id = args.get("request_id")
        if not dry_run:
            fingerprint = _hash(args)
            with self._lock:
                if request_id in self._requests:
                    retained = self._requests[request_id]
                    _require(retained["fingerprint"] == fingerprint, "request_id already used with different connection arguments")
                    return {**envelope, "result": {**deepcopy(retained["result"]), "duplicate_request": True,
                                                  "request_in_progress": not retained["completed"]}}
                while len(self._requests) >= 64:
                    completed = next((key for key, value in self._requests.items() if value["completed"]), None)
                    _require(completed is not None, "Connection admission table is full")
                    del self._requests[completed]
                self._requests[request_id] = {"fingerprint": fingerprint, "completed": False, "result": {**result, "status": "request_in_progress"}}
        safe = _FaultStoppingBridge(self.bridge)
        readback_evidence: dict[str, Any] = {}
        try:
            state, prepared = self._prepare(request)
            result.update(available=True, **prepared, preflight=state)
            result["verification_request"] = {"tool": VERIFY_TOOL, "arguments": {**deepcopy(request),
                "expected_session_id": prepared["expected_session_id"], "expected_plan_revision": prepared["plan_revision"]}}
            if dry_run:
                preview = safe.execute_pml_script(prepared["native_source"], True)
                result["encoding_preview"] = preview
                native = preview.get("result", {})
                _require(preview.get("ok") is True and preview.get("version") == "E3D21" and native.get("success") is True
                         and native.get("dry_run") is True and native.get("execution_attempted") is False
                         and native.get("source_sha256") == prepared["source_sha256"], "Native encoding preview unverified")
                result.update(success=True, status="prepared", syntax_checked=False)
            else:
                _require(args["expected_revision"] == prepared["revision"] and args["expected_session_id"] == prepared["expected_session_id"],
                         "Connection revision/session changed; nothing submitted")
                result.update(execution_attempted=True, status="submitted", pml_script_request={"request_id": request_id,
                    "expected_session_id": args["expected_session_id"], "status_tool": "e3d_pml_script_status"})
                executed = safe.execute_pml_script(prepared["native_source"], False, request_id=request_id,
                                                   expected_session_id=args["expected_session_id"])
                result["native_execution"] = executed
                _script_completed(executed, result, prepared["source_sha256"], _MARKER)
                readback = _observe(safe, request, connected=True, expected_session_id=prepared["expected_session_id"],
                                    evidence=readback_evidence)
                result["readback"] = readback
                changes = _compare_readback(request, state, readback)
                result.update(success=True, status="connected_verified", readback_verified=True, readback=readback, side_effect_review=changes)
        except Exception as error:
            result["errors"].append({"type": type(error).__name__, "message": str(error)[:2048]})
            if readback_evidence and not readback_evidence["complete"]:
                result["readback_diagnostics"] = deepcopy(readback_evidence)
            if isinstance(error, BridgeError):
                result["bridge_diagnostics"] = error.diagnostics
                result["outcome_uncertain"] = result["execution_attempted"] and bool(error.outcome_uncertain or error.transport_error or error.response_invalid)
                try:
                    _stop_native_fault(error.diagnostics)
                except BridgeError:
                    result.update(native_fault_latched=True, outcome_uncertain=result["execution_attempted"])
            result.update(status="outcome_uncertain" if result["outcome_uncertain"] else
                          "failed_after_submission" if result["execution_attempted"] else "preflight_rejected",
                          residual_state_unknown=result["execution_attempted"])
        finally:
            if not dry_run:
                with self._lock:
                    self._requests[request_id].update(completed=True, result=deepcopy(result))
        return envelope

    def verify(self, args: dict[str, Any]) -> dict[str, Any]:
        request, _ = _parameters(args, verification=True)
        result: dict[str, Any] = {"operation": "piping_nozzle_connection_verify", "read_only": True, "success": False,
            "available": False, "status": "unavailable", "readback_verified": False, "errors": [],
            "scope": "Current reciprocal references, CEND, resolved NOZZ P1 PCREF without target correspondence inference, geometry, bores, connection codes and optional original plan comparison only; no execution authorship, historical state or engineering suitability proof."}
        envelope = {"ok": True, "version": self.bridge._selected_version(None), "result": result}
        if self.bridge.settings.mode != "bridge" or envelope["version"] != "E3D21":
            return envelope
        readback_evidence: dict[str, Any] = {}
        try:
            state = _observe(_FaultStoppingBridge(self.bridge), request, connected=True,
                             expected_session_id=args["expected_session_id"], evidence=readback_evidence)
            result["readback"] = state
            revision = _plan_revision(request, state)
            _require(args["expected_session_id"] == state["context"]["session_id"], "Verification session changed")
            _require("expected_plan_revision" not in args or args["expected_plan_revision"] == revision, "Connection plan fingerprint differs")
            result.update(success=True, available=True, status="connections_match", readback_verified=True,
                          plan_revision=revision, plan_binding_verified="expected_plan_revision" in args, readback=state)
        except Exception as error:
            result.update(status="verification_failed", errors=[{"type": type(error).__name__, "message": str(error)[:2048]}])
            if readback_evidence and not readback_evidence["complete"]:
                result["readback_diagnostics"] = deepcopy(readback_evidence)
            if isinstance(error, BridgeError):
                result["bridge_diagnostics"] = error.diagnostics
        return envelope


def register_piping_nozzle_connect(server: Any, bridge: BridgeClient) -> None:
    connector = NativeNozzleConnector(bridge)
    reference = {"type": "string", "pattern": r"^=[1-9][0-9]{0,9}/(?:0|[1-9][0-9]{0,9})$"}
    properties = {
        "links": {"type": "array", "minItems": 1, "maxItems": MAX_LINKS, "items": {
            "type": "object", "properties": {"branch_refno": deepcopy(reference), "nozzle_refno": deepcopy(reference),
                "branch_end": {"type": "string", "enum": ["head", "tail"]}},
            "required": ["branch_refno", "branch_end", "nozzle_refno"], "additionalProperties": False}},
        "position_tolerance_mm": {"type": "number", "minimum": 0.01, "maximum": 1},
        "direction_tolerance_degrees": {"type": "number", "minimum": 0, "maximum": 1},
        "dry_run": {"type": "boolean", "default": True},
        "expected_revision": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "expected_session_id": {"type": "string", "minLength": 1, "maxLength": 256},
        "request_id": {"type": "string", "format": "uuid"},
    }
    server.add_tool(TOOL,
        "Preview or connect up to eight explicit BRAN head/tail ends to NOZZ P1. Both targets must have matching "
        "native WORLD position/direction and nominal bore, resolved BRAN PSPEC, unset selected references and "
        "verified access in the same actual Design database/extract. Does not move components into place. "
        "Dry-run defaults true and returns generated PML plus an exact revision. Execution requires command permission, "
        "reviewed revision/session and a caller-owned UUID; it rechecks all links before the first CONNECT and each link "
        "again before its command, submits once through the native PML journal and independently reads reciprocal "
        "HREF/TREF, CREF/CEND, assigned and resolved NOZZ P1 PCREF (without assuming its peer is the BRAN), geometry, bores and connection codes. CONNECT head may select HSTU/first implicit tube. "
        "Batch is sequential and can leave a completed prefix on failure. No SAVEWORK, rollback or replay. "
        "On uncertainty query e3d_pml_script_status and independently run e3d_piping_nozzle_connection_verify. "
        "This does not certify full route geometry, tube catalogue/lengths or engineering compatibility. Requires updated E3D21 Addin.",
        {"type": "object", "properties": properties, "required": sorted(_REQUIRED), "additionalProperties": False,
         "allOf": [{"if": {"properties": {"dry_run": {"const": False}}, "required": ["dry_run"]},
                    "then": {"required": ["expected_revision", "expected_session_id", "request_id"]}}]}, connector,
        destructive=False)
    verify_properties = {key: deepcopy(value) for key, value in properties.items() if key in _REQUIRED | {"expected_session_id"}}
    verify_properties["expected_plan_revision"] = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
    server.add_tool(VERIFY_TOOL,
        "Read-only current comparison of explicit BRAN-to-NOZZ P1 links using SDK observations only. Checks reciprocal "
        "HREF/TREF and CREF/CEND, assigned and resolved NOZZ P1 PCREF (without assuming its peer is the BRAN), matching WORLD position/direction, bore, connection code and resolved PSPEC in the "
        "same actual Design database/extract. Requires expected_session_id before target reads; optional original "
        "expected_plan_revision binds current geometry, matched BRAN/NOZZ connection code and full database identity to that plan. Works without command permission and "
        "never resubmits CONNECT. A match does not prove execution authorship, historical state, full route geometry "
        "or engineering compatibility. Requires updated E3D21 Addin.",
        {"type": "object", "properties": verify_properties,
         "required": sorted(_REQUIRED | {"expected_session_id"}), "additionalProperties": False}, connector.verify, read_only=True)
