"""Run actual native BRAN endpoint reads against managed SDK substitutes."""
from pathlib import Path
import json
import os
import shutil
import subprocess
import tempfile

import pytest

from test_native_fault_barriers import method


ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "bridge/e3d21"
SDK = Path(os.environ.get("E3D21_ROOT", r"C:\Program Files (x86)\AVEVA\Everything3D2.10"))


def _helpers():
    selections = {
        "E3d21ConnectionPoints.cs": (
            "ConnectionReadField", "ConnectionReadReference", "ConnectionIdentity", "ConnectionUnavailable",
            "ConnectionUnits", "ConnectionUnitMetadataMatches", "ConnectionUnitFactorsMatch", "ConnectionBoreIsPositive",
        ),
        "E3d21Context.cs": ("NativeRead", "ThrowIfNativeFaulted", "FiniteVector", "IsUsable"),
        "E3d21ModelEditing.cs": ("ModelReference", "ModelFinite"),
    }
    return "\n\n".join(method((BRIDGE / name).read_text(encoding="utf-8-sig"), selected)
                        for name, names in selections.items() for selected in names)


@pytest.fixture(scope="module")
def native_run():
    if not shutil.which("dotnet") or not (SDK / "Newtonsoft.Json.dll").is_file():
        pytest.skip("Native contract harness requires dotnet and Newtonsoft.Json.dll")
    harness = (ROOT / "tests/e3d21/BranchEndpointStateHarness.cs").read_text(encoding="utf-8")
    harness = harness.replace("// PRODUCTION_HELPERS", _helpers())
    with tempfile.TemporaryDirectory(prefix="branch-endpoint-state-") as temporary:
        output = Path(temporary)
        (output / "Harness.cs").write_text(harness, encoding="utf-8")
        for source in ("E3d21BranchEndpointState.cs", "NativeDatabaseFaultState.cs"):
            shutil.copyfile(BRIDGE / source, output / source)
        shutil.copyfile(SDK / "Newtonsoft.Json.dll", output / "Newtonsoft.Json.dll")
        (output / "Offline.csproj").write_text(
            '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net48</TargetFramework>'
            '<OutputType>Exe</OutputType><LangVersion>latest</LangVersion></PropertyGroup><ItemGroup>'
            '<Reference Include="Newtonsoft.Json"><HintPath>Newtonsoft.Json.dll</HintPath><Private>true</Private>'
            '</Reference></ItemGroup></Project>', encoding="utf-8")
        options = dict(cwd=output, capture_output=True, text=True, encoding="utf-8", errors="replace")
        built = subprocess.run(["dotnet", "build", "Offline.csproj", "-c", "Release", "--nologo"], timeout=90, **options)
        assert built.returncode == 0, built.stdout + built.stderr
        ran = subprocess.run([str(output / "bin/Release/net48/Offline.exe")], timeout=40, **options)
        assert ran.returncode == 0, ran.stdout + ran.stderr
        prefix = "Branch endpoint receipt: "
        receipts = [json.loads(line[len(prefix):]) for line in ran.stdout.splitlines() if line.startswith(prefix)]
        assert receipts, ran.stdout
        return ran.stdout, receipts


def test_production_branch_endpoints_world_units_partial_reads_and_faults(native_run):
    output, _ = native_run
    assert "Branch endpoint production checks passed:" in output
    assert "Branch endpoint native fault matrix:" in output
    for line in output.splitlines():
        if not line.startswith("Branch endpoint receipt:"):
            print(line)


def test_actual_native_branch_receipts_pass_python_endpoint_report_contract(native_run):
    from test_piping_connectivity_snapshot import sample
    from aveva_e3d_mcp.piping_connectivity_snapshot import connectivity_snapshot_parameters, connectivity_snapshot_report

    _, receipts = native_run
    args = {"branches": [{"refno": "=7/4", "expected_type": "BRAN"}], "include_branch_endpoints": True}
    request = connectivity_snapshot_parameters(args)
    for receipt in receipts:
        native = sample(args)
        branch = native["result"]["branches"][0]
        state = receipt["endpoint_state"]
        branch["data"]["endpoint_state"] = state
        if state["read_complete"] is False:
            branch.update(read_complete=False, complete=False)
            branch["data"]["read_complete"] = False
            native["result"].update(success=False, complete=False)
        report = connectivity_snapshot_report(native, request)
        summary = report["items"]["branches"][0]["endpoint_state"]
        assert summary["complete"] is state["read_complete"], (receipt["name"], summary)
        if receipt["name"] == "complete":
            assert summary["endpoints"]["head"]["position_world_mm"] == [980.0, 2010.0, 3030.0]
            assert summary["endpoints"]["head"]["bore_mm"] == pytest.approx(101.6)
        if receipt["name"] == "zero_bore":
            assert summary["endpoints"]["head"]["bore_mm"] == 0
        if receipt["name"] == "unresolved_reference":
            assert summary["endpoints"]["head"]["connection_reference"]["status"] == "unresolved"
