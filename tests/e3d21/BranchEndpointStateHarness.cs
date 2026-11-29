using System;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using Aveva.Core.Database;
using Aveva.Core.Geometry;
using E3d21AiBridge;
using Newtonsoft.Json;

internal static class BranchEndpointStateHarness
{
    private static int checks;
    private static Dictionary<string, object> Row(object value) { return (Dictionary<string, object>)value; }
    private static Dictionary<string, object> End(Dictionary<string, object> report, string end) { return Row(Row(report["endpoints"])[end]); }
    private static void Check(bool value, string label) { checks++; if (!value) throw new Exception(label); }
    private static void Near(double expected, object value, string label) { Check(Math.Abs(expected - (double)value) < 1e-9, label); }
    private static Dictionary<string, object> Read() { return new E3d21Context().Read(State.Branch); }
    private static void Emit(string name, Dictionary<string, object> report)
    {
        Console.WriteLine("Branch endpoint receipt: " + JsonConvert.SerializeObject(new Dictionary<string, object> {
            ["name"] = name, ["endpoint_state"] = report
        }));
    }

    private static void TestTypedWorldEvidence()
    {
        State.Reset();
        var report = Read();
        Check(Equals(report["read_complete"], true) && Equals(report["read_only"], true), "complete read-only receipt");
        var frame = Row(report["frame"]);
        Check(Equals(frame["requested"], "WORLD") && Equals(frame["type"], "WORL") &&
              Equals(frame["refno"], "=7/0") && Equals(frame["resolution_method"], "target_owner_chain"), "containing WORLD identity");
        Check(State.OwnerReads >= 3 && State.QualifiedReads == 4, "owner traversal and qualified WORLD reads");
        var head = End(report, "head");
        var tail = End(report, "tail");
        var position = Row(head["position"]);
        Check(Equals(position["attribute"], "HPOS") && Equals(position["unit"], "mm"), "head position native unit");
        Near(980, position["x"], "rotated + translated head X");
        Near(2010, position["y"], "rotated + translated head Y");
        Near(3030, position["z"], "rotated + translated head Z");
        Near(0, Row(head["direction"])["x"], "head world direction x");
        Near(1, Row(head["direction"])["y"], "head world direction y");
        Near(-1, Row(tail["direction"])["y"], "tail native direction preserved");
        Near(101.6, Row(head["bore"])["value_mm"], "inch native bore converted explicitly to mm");
        var conversion = Row(Row(head["bore"])["conversion_validation"]);
        Check(Equals(conversion["dimension_matches"], true) &&
              Equals(conversion["unit_name_short_name_and_factor_match"], true), "verified bore conversion");
        Check(Equals(Row(Row(head["bore"])["dimension"])["standard_dimension"], "BORE") &&
              Equals(Row(Row(head["bore"])["converted_dimension"])["standard_dimension"], "BORE"), "both bore dimensions retained");
        Check(Equals(Row(head["connection_type"])["value"], "") && Equals(Row(head["connection_type"])["available"], true), "empty HCON readable");
        Check(Equals(Row(head["connection_reference"])["status"], "unset") &&
              Equals(Row(head["connection_reference"])["attribute"], "HREF"), "typed unset HREF");
        Check(Equals(Row(report["specification"])["attribute"], "PSPEC") &&
              Equals(Row(report["specification"])["refno"], "=9/1"), "typed PSPEC");
        Check(!State.Calls.Any(call => call == "formatted.HPOS" || call == "formatted.TPOS" ||
                                      call == "formatted.HDIR" || call == "formatted.TDIR"), "no spatial formatted parsing");
        Check(State.Mutations == 0, "no model writes");
        Emit("complete", report);
    }

    private static void TestPartialReads()
    {
        foreach (string name in new[] { "HPOS", "HDIR", "HBOR", "HCON", "HREF", "TPOS", "TDIR", "TBOR", "TCON", "TREF", "PSPE" })
        {
            State.Reset(); State.FailAttribute = name;
            var report = Read();
            Check(Equals(report["read_complete"], false), name + " partial");
            Check(((Dictionary<string, string>)report["errors"]).Count > 0, name + " error retained");
            string other = name.StartsWith("T", StringComparison.Ordinal) ? "head" : "tail";
            Check(Equals(End(report, other)["read_complete"], true), name + " unrelated endpoint remains readable");
            if (name == "PSPE") Check(Equals(End(report, "head")["read_complete"], true), "spec error preserves head");
            Check(State.Calls.Contains("element.PSPE") || name == "PSPE", "reads continue through specification");
            if (name == "HPOS") Emit("partial_position", report);
        }
        State.Reset(); State.BadDirection = true;
        var bad = Read();
        Check(Equals(Row(End(bad, "head")["direction"])["available"], false) &&
              Equals(End(bad, "tail")["read_complete"], true), "nonunit native direction unavailable");
        State.Reset(); State.BadPosition = true;
        bad = Read();
        Check(Equals(Row(End(bad, "head")["position"])["available"], false), "nonfinite native position unavailable");
        State.Reset(); State.FailRawBore = true;
        bad = Read();
        Check(Equals(Row(End(bad, "head")["bore"])["available"], true) && Equals(bad["read_complete"], false), "formatted bore error retains typed evidence");
    }

    private static void TestBoreAndReferences()
    {
        foreach (string mode in new[] { "dimension", "unset_dimension", "units", "null_conversion", "converted_dimension", "converted_units", "nonfinite" })
        {
            State.Reset(); State.BoreMode = mode;
            var report = Read();
            Check(Equals(Row(End(report, "head")["bore"])["available"], false) &&
                  Equals(Row(End(report, "head")["bore"])["unit"], null), mode + " cannot claim mm bore");
            Check(Equals(End(report, "tail")["read_complete"], true), mode + " tail preserved");
        }
        foreach (double value in new[] { 0.0, -4.0 })
        {
            State.Reset(); State.NativeBore = value;
            var report = Read(); var bore = Row(End(report, "head")["bore"]);
            Check(Equals(bore["available"], true) && Equals(bore["positive"], false) &&
                  Equals(bore["reason"], "non_positive") && Equals(report["read_complete"], true), "nonpositive remains readable evidence");
            if (value == 0) Emit("zero_bore", report);
        }
        State.Reset(); State.References["HREF"] = new DbElement("NOZZ", 7, 81) { Valid = false };
        var unresolved = Read();
        Check(Equals(Row(End(unresolved, "head")["connection_reference"])["status"], "unresolved") &&
              Equals(Row(End(unresolved, "head")["connection_reference"])["refno"], "=7/81") &&
              Equals(unresolved["read_complete"], true), "unresolved ref is native evidence");
        Emit("unresolved_reference", unresolved);
        State.Reset(); State.References["TREF"] = new DbElement("NOZZ", 7, 82);
        var resolved = Read();
        Check(Equals(Row(End(resolved, "tail")["connection_reference"])["status"], "resolved") &&
              Equals(Row(End(resolved, "tail")["connection_reference"])["type"], "NOZZ"), "resolved typed target identity");
        State.Reset(); State.UnsetText = "=0/0";
        Check(Equals(Read()["read_complete"], true), "explicit numeric unset accepted");
        State.Reset(); State.UnsetText = "unknown";
        Check(Equals(Row(End(Read(), "head")["connection_reference"])["available"], false), "ambiguous null ref not inferred unset");
        State.Reset(); State.References["PSPE"] = null;
        Check(Equals(Read()["read_complete"], true), "unset specification readable without compatibility verdict");
    }

    private static void TestWorldFailures()
    {
        foreach (string mode in new[] { "missing", "cycle", "database", "catalogue", "bad_identity", "limit", "world_type" })
        {
            State.Reset();
            if (mode == "missing") State.Site.Parent = null;
            if (mode == "cycle") State.Site.Parent = State.Site;
            if (mode == "database") State.World.Pair = new[] { 8, 0 };
            if (mode == "catalogue") State.World.DatabaseType = DbType.Catalogue;
            if (mode == "bad_identity") State.World.Pair = new[] { 0, 0 };
            if (mode == "world_type") State.World.Kind = "SITE";
            if (mode == "limit")
            {
                var parent = State.Site;
                for (int i = 0; i < 1024; i++) { parent.Parent = new DbElement("ZONE", 7, 1000 + i); parent = parent.Parent; }
                parent.Parent = State.World;
            }
            var report = Read();
            Check(Equals(report["frame"], null) && Equals(report["read_complete"], false), mode + " WORLD unresolved");
            Check(Equals(Row(End(report, "head")["position"])["available"], false) &&
                  Equals(Row(End(report, "tail")["direction"])["available"], false), mode + " no guessed spatial frame");
            Check(Equals(Row(End(report, "head")["bore"])["available"], true) &&
                  Equals(Row(report["specification"])["available"], true), mode + " unrelated evidence retained");
            Check(State.QualifiedReads == 0, mode + " no spatial call without frame");
            if (mode == "missing") Emit("missing_world", report);
        }
    }

    private static void TestNativeFaults()
    {
        State.Reset(); Read(); int count = State.NativeCalls;
        foreach (bool accompaniedByException in new[] { false, true })
            for (int at = 1; at <= count; at++)
            {
                State.Reset(); State.FaultAt = at; State.ThrowOnFault = accompaniedByException;
                bool stopped = false;
                try { Read(); } catch (NativeDatabaseFaultException) { stopped = true; }
                Check(stopped && State.NativeCalls == at, "native fault stops at SDK call " + at);
            }
        Console.WriteLine("Branch endpoint native fault matrix: " + count * 2);
    }

    private static int Main()
    {
        try
        {
            TestTypedWorldEvidence(); TestPartialReads(); TestBoreAndReferences(); TestWorldFailures(); TestNativeFaults();
            Console.WriteLine("Branch endpoint production checks passed: " + checks); return 0;
        }
        catch (Exception error) { Console.Error.WriteLine(error); return 1; }
    }
}

namespace E3d21AiBridge
{
    public sealed partial class E3d21Context
    {
        [ThreadStatic] private static NativeDatabaseFaultState currentNativeFaultState;
        [ThreadStatic] private static long permittedNativeFaultGeneration;
        internal static void ResetFault() { currentNativeFaultState = new NativeDatabaseFaultState(); permittedNativeFaultGeneration = 0; }
        internal static void Fault() { currentNativeFaultState.Observe("Unhandled Database error 538 from branch_endpoint_test", "test"); }
        internal Dictionary<string, object> Read(DbElement branch) { return ReadBranchEndpointStateOnUi(branch); }
        // PRODUCTION_HELPERS
    }
    internal static class ModelEditInput
    {
        internal static bool IsReferencePair(int[] pair) { return pair != null && pair.Length == 2 && pair[0] > 0 && pair[1] >= 0; }
    }
}

internal static class State
{
    internal static DbElement Branch, Pipe, Site, World;
    internal static readonly Dictionary<string, DbElement> References = new Dictionary<string, DbElement>();
    internal static readonly List<string> Calls = new List<string>();
    internal static int NativeCalls, FaultAt, QualifiedReads, OwnerReads, Mutations;
    internal static bool ThrowOnFault, BadDirection, BadPosition, FailRawBore;
    internal static string FailAttribute, BoreMode, CurrentBoreMode, UnsetText;
    internal static double NativeBore;
    internal static DbDoubleDimension BoreDimension;
    internal static void Call(string name)
    {
        NativeCalls++; Calls.Add(name);
        if (FaultAt == NativeCalls)
        {
            E3d21Context.Fault();
            if (ThrowOnFault) throw new InvalidOperationException("SDK failure accompanying native fault");
        }
    }
    internal static void Reset()
    {
        E3d21Context.ResetFault(); NativeCalls = FaultAt = QualifiedReads = OwnerReads = Mutations = 0;
        ThrowOnFault = BadDirection = BadPosition = FailRawBore = false;
        FailAttribute = BoreMode = CurrentBoreMode = null; UnsetText = "Nulref"; NativeBore = 4.0; Calls.Clear(); References.Clear();
        BoreDimension = new DbDoubleDimension(DbDimension.BORE, true);
        World = new DbElement("WORL", 7, 0); Site = new DbElement("SITE", 7, 2) { Parent = World };
        Pipe = new DbElement("PIPE", 7, 3) { Parent = Site }; Branch = new DbElement("BRAN", 7, 4) { Parent = Pipe };
        References["HREF"] = References["TREF"] = null; References["PSPE"] = new DbElement("SPEC", 9, 1);
    }
}

namespace Aveva.Core.Database
{
    internal enum DbType { Design, Catalogue }
    internal enum DbDimension { BORE, DISTANCE }
    internal sealed class DbAttribute { internal string Name; internal string ShortName { get { State.Call("attribute.ShortName"); return Name; } } }
    internal static class DbAttributeInstance
    {
        private static DbAttribute A(string name) { return new DbAttribute { Name = name }; }
        internal static readonly DbAttribute HPOS = A("HPOS"), TPOS = A("TPOS"), HDIR = A("HDIR"), TDIR = A("TDIR"),
            HBOR = A("HBOR"), TBOR = A("TBOR"), HCON = A("HCON"), TCON = A("TCON"), HREF = A("HREF"), TREF = A("TREF"),
            PSPE = A("PSPE"), NAME = A("NAME");
    }
    internal sealed class DbElementType
    {
        internal string Value;
        internal string ShortName { get { State.Call("type.ShortName"); return Value; } }
    }
    internal sealed class DbQualifier { internal DbElement wrtQualifier; }
    internal sealed class DbElement
    {
        internal string Kind; internal int[] Pair; internal DbElement Parent; internal bool Valid = true;
        internal DbType DatabaseType = DbType.Design;
        internal DbElement(string kind, int db, int element) { Kind = kind; Pair = new[] { db, element }; }
        internal bool IsValid { get { State.Call("element.IsValid"); return Valid; } }
        internal bool IsNull { get { State.Call("element.IsNull"); return false; } }
        internal bool IsDeleted { get { State.Call("element.IsDeleted"); return false; } }
        internal DbType DbType { get { State.Call("element.DbType"); return DatabaseType; } }
        internal int[] Ref { get { State.Call("element.Ref"); return Pair; } }
        internal DbElement Owner { get { State.Call("element.Owner"); State.OwnerReads++; return Parent; } }
        internal DbElementType GetElementType() { State.Call("element.GetElementType"); return new DbElementType { Value = Kind }; }
        private void Before(string operation, DbAttribute attr)
        {
            State.Call(operation + "." + attr.Name);
            if (State.FailAttribute == attr.Name) throw new InvalidOperationException(attr.Name + " read failed");
        }
        internal Position GetPosition(DbAttribute attribute, DbQualifier qualifier)
        {
            Before("position", attribute); State.QualifiedReads++;
            if (!ReferenceEquals(qualifier.wrtQualifier, State.World)) throw new Exception("Unqualified WORLD position");
            return new Position(State.BadPosition && attribute == DbAttributeInstance.HPOS ? Double.NaN : 980, 2010, 3030);
        }
        internal Direction GetDirection(DbAttribute attribute, DbQualifier qualifier)
        {
            Before("direction", attribute); State.QualifiedReads++;
            if (!ReferenceEquals(qualifier.wrtQualifier, State.World)) throw new Exception("Unqualified WORLD direction");
            return new Direction(0, attribute == DbAttributeInstance.TDIR ? -1 : (State.BadDirection ? 2 : 1), 0);
        }
        internal DbDouble GetDbDouble(DbAttribute attribute)
        {
            Before("number", attribute);
            bool head = attribute == DbAttributeInstance.HBOR;
            string mode = head ? State.BoreMode : null;
            State.CurrentBoreMode = mode;
            DbDoubleDimension dimension = mode == "dimension" ? new DbDoubleDimension(DbDimension.DISTANCE, true)
                : mode == "unset_dimension" ? new DbDoubleDimension(DbDimension.BORE, false) : State.BoreDimension;
            return new DbDouble(dimension, new DbDoubleUnits(dimension, "in", "in", 25.4), head ? State.NativeBore : 4, mode);
        }
        internal string GetString(DbAttribute attribute) { Before("string", attribute); return attribute == DbAttributeInstance.HCON ? "" : "OPEN"; }
        internal string GetAsString(DbAttribute attribute)
        {
            Before("formatted", attribute);
            if ((attribute == DbAttributeInstance.HBOR || attribute == DbAttributeInstance.TBOR) && State.FailRawBore)
                throw new InvalidOperationException("Bore formatter failed");
            if (attribute == DbAttributeInstance.NAME) return "/" + Kind;
            if (attribute == DbAttributeInstance.HBOR || attribute == DbAttributeInstance.TBOR) return "4 inch";
            return State.References[attribute.Name] == null ? State.UnsetText : "assigned reference";
        }
        internal DbElement GetElement(DbAttribute attribute) { Before("element", attribute); return State.References[attribute.Name]; }
    }
    internal sealed class DbDoubleDimension
    {
        private readonly DbDimension kind; private readonly bool set;
        internal DbDoubleDimension(DbDimension kind, bool set) { this.kind = kind; this.set = set; }
        internal bool Set { get { State.Call("dimension.Set"); return set; } }
        internal DbDimension StandardDimension { get { State.Call("dimension.Standard"); return kind; } }
        internal string Name { get { State.Call("dimension.Name"); return kind.ToString(); } }
        internal DbDoubleUnits DatabaseUnits { get { State.Call("dimension.DatabaseUnits"); return new DbDoubleUnits(this, "mm", "mm", 1); } }
    }
    internal sealed class DbDoubleUnits
    {
        private readonly DbDoubleDimension dimension; private readonly string name, shortName; private readonly double factor;
        internal DbDoubleUnits(DbDoubleDimension dimension, string name, string shortName, double factor)
        { this.dimension = dimension; this.name = name; this.shortName = shortName; this.factor = factor; }
        internal bool Set { get { State.Call("units.Set"); return true; } }
        internal DbDoubleDimension Dimension { get { State.Call("units.Dimension"); return dimension; } }
        internal string Name { get { State.Call("units.Name"); return name; } }
        internal string ShortName { get { State.Call("units.ShortName"); return shortName; } }
        internal string Description { get { State.Call("units.Description"); return name; } }
        internal double Factor { get { State.Call("units.Factor"); return factor; } }
        internal static DbDoubleUnits GetUnits(string name, DbDoubleDimension dimension)
        {
            State.Call("units.GetUnits");
            return State.CurrentBoreMode == "units" ? null : new DbDoubleUnits(dimension, name, name, 1);
        }
    }
    internal sealed class DbDouble
    {
        private readonly DbDoubleDimension dimension; private readonly DbDoubleUnits units; private readonly double value; private readonly string mode;
        internal DbDouble(DbDoubleDimension dimension, DbDoubleUnits units, double value, string mode)
        { this.dimension = dimension; this.units = units; this.value = value; this.mode = mode; }
        internal DbDoubleDimension Dimension { get { State.Call("number.Dimension"); return dimension; } }
        internal DbDoubleUnits Units { get { State.Call("number.Units"); return units; } }
        internal double Value { get { State.Call("number.Value"); return value; } }
        internal double DatabaseValue { get { State.Call("number.DatabaseValue"); return value * 25.4; } }
        internal DbDouble ConvertUnits(DbDoubleUnits requested)
        {
            State.Call("number.ConvertUnits");
            if (mode == "null_conversion") return null;
            var convertedDimension = mode == "converted_dimension" ? new DbDoubleDimension(DbDimension.DISTANCE, true) : dimension;
            var convertedUnits = mode == "converted_units" ? new DbDoubleUnits(dimension, "in", "in", 25.4) : requested;
            return new DbDouble(convertedDimension, convertedUnits, mode == "nonfinite" ? Double.NaN : value * 25.4, null);
        }
    }
}

namespace Aveva.Core.Geometry
{
    internal sealed class Position
    {
        private readonly double x, y, z;
        internal Position(double x, double y, double z) { this.x = x; this.y = y; this.z = z; }
        internal double X { get { State.Call("position.X"); return x; } }
        internal double Y { get { State.Call("position.Y"); return y; } }
        internal double Z { get { State.Call("position.Z"); return z; } }
    }
    internal sealed class Direction
    {
        private readonly double x, y, z;
        internal Direction(double x, double y, double z) { this.x = x; this.y = y; this.z = z; }
        internal double East { get { State.Call("direction.East"); return x; } }
        internal double North { get { State.Call("direction.North"); return y; } }
        internal double Up { get { State.Call("direction.Up"); return z; } }
    }
}
