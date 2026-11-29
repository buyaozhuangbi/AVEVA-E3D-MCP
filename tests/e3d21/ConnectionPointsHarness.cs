using System;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using System.Web.Script.Serialization;
using Aveva.Core.Database;

namespace E3d21AiBridge
{
    public sealed partial class E3d21Context
    {
        [ThreadStatic] private static NativeDatabaseFaultState currentNativeFaultState;
        [ThreadStatic] private static long permittedNativeFaultGeneration;
        internal static void ResetBoreFault() { currentNativeFaultState = new NativeDatabaseFaultState(); permittedNativeFaultGeneration = 0; }
        internal static void ObserveBoreFault() { currentNativeFaultState.Observe("Unhandled Database error 538 from PPBO_test", "test"); }
        // PRODUCTION_METHODS

        private static Dictionary<string, object> ReadBore()
        {
            return ConnectionReadBore(new DbElement(), BoreState.Qualifier);
        }

        public static void RunBoreProductionChecks(Action<bool, string> check)
        {
            BoreState.Reset();
            var bore = ReadBore();
            check(Equals(bore["available"], true) && bore["error"] == null, "actual PPBO producer succeeds");
            check(Equals(bore["attribute"], "PPBO") && Equals(bore["unit"], "mm") && Math.Abs((double)bore["value_mm"] - 101.6) < 1e-9,
                "qualified native inch PPBO converts to millimetres");
            var original = (Dictionary<string, object>)bore["dimension"];
            var converted = (Dictionary<string, object>)bore["converted_dimension"];
            check(Equals(original["standard_dimension"], "BORE") && Equals(converted["standard_dimension"], "BORE"),
                "actual PPBO receipt retains original and converted BORE dimensions");
            check(Equals(original["name"], "NativeBORE1") && Equals(converted["name"], "NativeBORE2"),
                "converted dimension metadata is independently read from the SDK");
            var validation = (Dictionary<string, object>)bore["conversion_validation"];
            check(Equals(validation["dimension_matches"], true) && Equals(validation["unit_name_short_name_and_factor_match"], true),
                "actual PPBO receipt carries dimension and explicit-unit validation");
            check(BoreState.QualifiedCalls == 2, "raw and typed native PPBO reads keep exact caller qualifier");
            Console.WriteLine("Connection bore receipt: " + new JavaScriptSerializer().Serialize(
                new Dictionary<string, object> { ["case"] = "complete", ["bore"] = bore }));
            int reads = BoreState.NativeCalls;
            foreach (string mode in new[] { "dimension", "unset_dimension", "converted_dimension", "converted_unset", "converted_units", "null_conversion", "nonfinite" })
            {
                BoreState.Reset(); BoreState.Mode = mode;
                var partial = ReadBore();
                check(Equals(partial["available"], false) && partial["error"] is string && partial["unit"] == null,
                    mode + " cannot claim a verified mm bore");
                if (mode == "converted_dimension")
                    check(Equals(((Dictionary<string, object>)partial["converted_dimension"])["standard_dimension"], "DIST"),
                        "mismatched converted dimension is retained as actual native evidence");
                if (mode == "converted_dimension" || mode == "converted_units")
                    Console.WriteLine("Connection bore receipt: " + new JavaScriptSerializer().Serialize(
                        new Dictionary<string, object> { ["case"] = mode, ["bore"] = partial }));
            }
            foreach (bool throwAlongsideFault in new[] { false, true })
                for (int at = 1; at <= reads; at++)
                {
                    BoreState.Reset(); BoreState.FaultAt = at; BoreState.ThrowOnFault = throwAlongsideFault;
                    bool stopped = false;
                    try { ReadBore(); } catch (NativeDatabaseFaultException) { stopped = true; }
                    check(stopped && BoreState.NativeCalls == at, "actual PPBO native fault stops at read " + at);
                }
            Console.WriteLine("Connection point bore native fault matrix: " + reads * 2);
        }

        public static void RunConnectionPointChecks(Action<bool, string> check)
        {
            check(ConnectionDecodePcrefPointNumber(-7) == 7L, "negative nozzle point uses absolute value");
            check(ConnectionDecodePcrefPointNumber(7) == 7L, "positive point is preserved");
            check(ConnectionDecodePcrefPointNumber(Int32.MinValue) == 2147483648L, "minimum integer does not overflow");
            check(ConnectionPcrefUsesImplicitTube(710633), "710633 identifies implicit tube");
            check(!ConnectionPcrefUsesImplicitTube(710632), "other type uses direct reference");
            check(ConnectionPcrefEncodingStatus(3, -7, false) == "nozzle_point_decoded", "negative encoding status");
            check(ConnectionPcrefEncodingStatus(710633, -7, false) == "unresolved_implicit_tube", "unresolved implicit tube status");
            check(ConnectionPcrefEncodingStatus(710633, -7, true) == "resolved_implicit_tube", "resolved implicit tube status");
            check(ConnectionPcrefResolutionComplete(3, true, false), "resolved direct negative point is complete");
            check(!ConnectionPcrefResolutionComplete(710633, true, false), "resolved anchor alone is not the final tube");
            check(ConnectionPcrefResolutionComplete(710633, true, true), "verified implicit TUBI is complete");
            check(!ConnectionPcrefResolutionComplete(3, false, false), "unresolved direct reference is incomplete");
            check(ConnectionImplicitTubeExpression(new[] { 2000000001, 1811 }) == "ILEAVE TUBE OF =2000000001/1811",
                "implicit tube expression uses the exact numeric anchor");
            bool invalidPairRejected = false;
            try { ConnectionImplicitTubeExpression(new[] { 0, 1811 }); } catch (ArgumentException) { invalidPairRejected = true; }
            check(invalidPairRejected, "invalid implicit tube reference pairs are rejected");

            var boreUnitsBoreContext = new Dictionary<string, object>
            {
                ["name"] = "mm", ["short_name"] = "mm", ["factor"] = 1.0, ["standard_dimension"] = "BORE"
            };
            var boreUnitsDistanceContext = new Dictionary<string, object>
            {
                ["name"] = "mm", ["short_name"] = "mm", ["factor"] = 1.0, ["standard_dimension"] = "DIST"
            };
            check(ConnectionUnitMetadataMatches(boreUnitsDistanceContext, boreUnitsBoreContext),
                "canonical mm unit survives BORE/DIST wrapper context difference");
            var inches = new Dictionary<string, object>
            {
                ["name"] = "in", ["short_name"] = "in", ["factor"] = 25.4, ["standard_dimension"] = "BORE"
            };
            check(!ConnectionUnitMetadataMatches(inches, boreUnitsBoreContext), "other BORE units are rejected");
            check(!ConnectionUnitFactorsMatch(1.0, 25.4), "different unit factors are rejected");
            check(ConnectionBoreIsPositive(80.0), "positive bore is positive");
            check(!ConnectionBoreIsPositive(0.0), "zero bore remains a readable non-positive value");
            check(!ConnectionBoreIsPositive(-1.0), "negative bore remains a readable non-positive value");

            check(ConnectionPointListedInPpls(null, 2) == null, "unknown PPLS membership stays null");
            check(ConnectionPointListedInPpls(new int[0], 2) == false, "known empty PPLS excludes the point");
            check(ConnectionPointListedInPpls(new[] { 2, 4 }, 2) == true, "listed point is true");
            check(ConnectionPointListedInPpls(new[] { 2, 4 }, 3) == false, "unlisted point is false");

            check(ConnectionCoverageComplete(new[] { 2 }, false, true, false),
                "explicit point coverage survives a separate PPLS failure");
            check(!ConnectionCoverageComplete(new int[0], false, true, false),
                "automatic enumeration requires a complete PPLS read");
            check(ConnectionCoverageComplete(new int[0], true, true, false), "complete enumeration coverage");
            check(!ConnectionCoverageComplete(new[] { 2 }, false, false, false), "point read failure blocks completion");
            check(!ConnectionCoverageComplete(new[] { 2 }, false, true, true), "other read errors block completion");

            check(ConnectionPairDirectionRelationship(-1.0) == "opposed", "negative dot gets descriptive opposed label");
            check(ConnectionPairDirectionRelationship(1.0) == "aligned", "positive dot gets descriptive aligned label");
            check(ConnectionPairDirectionRelationship(0.0) == "oblique", "intermediate dot gets descriptive oblique label");
            check(ConnectionPairDirectionRelationship(Double.NaN) == "unknown", "non-finite direction stays unknown");

            var firstPoint = new Dictionary<string, object>
            {
                ["position"] = new Dictionary<string, object>
                { ["available"] = true, ["x"] = 0.0, ["y"] = 0.0, ["z"] = 0.0 },
                ["direction"] = new Dictionary<string, object>
                { ["available"] = true, ["x"] = 1.0, ["y"] = 0.0, ["z"] = 0.0 }
            };
            var secondPoint = new Dictionary<string, object>
            {
                ["position"] = new Dictionary<string, object>
                { ["available"] = true, ["x"] = 3.0, ["y"] = 4.0, ["z"] = 12.0 },
                ["direction"] = new Dictionary<string, object>
                { ["available"] = true, ["x"] = 0.0, ["y"] = 1.0, ["z"] = 0.0 }
            };
            var firstRead = new Dictionary<string, object> { ["point"] = firstPoint };
            var secondRead = new Dictionary<string, object> { ["point"] = secondPoint };
            var within = ConnectionComparePairPositions(firstRead, secondRead, 13.0);
            check(Equals(within["status"], "within_tolerance") && Equals(within["distance_mm"], 13.0),
                "position distance is compared with caller tolerance inclusively");
            var outside = ConnectionComparePairPositions(firstRead, secondRead, 12.999);
            check(Equals(outside["status"], "outside_tolerance") && Equals(outside["within_tolerance"], false),
                "position outside caller tolerance is distinguished");
            var samePoint = ConnectionComparePairPositions(firstRead, firstRead, 0.0);
            check(Equals(samePoint["status"], "within_tolerance") && Equals(samePoint["distance_mm"], 0.0),
                "identical positions pass zero tolerance");
            var direction = ConnectionComparePairDirections(firstRead, secondRead);
            check(Equals(direction["dot"], 0.0) && Math.Abs((double)direction["angle_degrees"] - 90.0) < 1e-12,
                "raw direction dot and angle are reported");
            ((Dictionary<string, object>)secondPoint["position"])["available"] = false;
            var unknownPosition = ConnectionComparePairPositions(firstRead, secondRead, 5.0);
            check(Equals(unknownPosition["status"], "unknown") && unknownPosition["distance_mm"] == null,
                "missing position remains unknown instead of mismatch");
            ((Dictionary<string, object>)secondPoint["position"])["available"] = true;
            ((Dictionary<string, object>)secondPoint["direction"])["available"] = false;
            var unknownDirection = ConnectionComparePairDirections(firstRead, secondRead);
            check(Equals(unknownDirection["status"], "unknown") && unknownDirection["dot"] == null,
                "missing direction remains unknown");

            var pcref = new Dictionary<string, object>
            {
                ["available"] = true, ["resolution_complete"] = true, ["encoded_type"] = 3,
                ["point_number"] = 2L,
                ["reference"] = new Dictionary<string, object>
                { ["status"] = "resolved", ["refno"] = "=1/3", ["type"] = "NOZZ" }
            };
            var sourcePoint = new Dictionary<string, object> { ["connection_reference"] = pcref };
            var sourceEndpoint = new Dictionary<string, object> { ["status"] = "exists", ["point"] = sourcePoint };
            var targetIdentity = new Dictionary<string, object> { ["status"] = "exists", ["refno"] = "=1/3", ["type"] = "NOZZ" };
            check(ConnectionPairReferenceStatus(sourceEndpoint, targetIdentity, 2) == "matches_target",
                "PCREF exact ref/type/point and existing endpoint matches");
            check(ConnectionPairReferenceStatus(sourceEndpoint,
                new Dictionary<string, object> { ["status"] = "unknown", ["refno"] = "=1/3", ["type"] = "NOZZ" }, 2) == "unknown",
                "unverified selected endpoint cannot match");
            check(ConnectionPairReferenceStatus(sourceEndpoint,
                new Dictionary<string, object> { ["status"] = "exists", ["refno"] = "=1/4", ["type"] = "NOZZ" }, 2) == "different_element",
                "different resolved refno is distinguished");
            check(ConnectionPairReferenceStatus(sourceEndpoint,
                new Dictionary<string, object> { ["status"] = "exists", ["refno"] = "=1/3", ["type"] = "PIPE" }, 2) == "unknown",
                "same refno but different element type does not alias-match");
            check(ConnectionPairReferenceStatus(sourceEndpoint, targetIdentity, 3) == "different_point",
                "different decoded target point is distinguished");
            pcref["encoded_type"] = 710633;
            check(ConnectionPairReferenceStatus(sourceEndpoint,
                new Dictionary<string, object> { ["status"] = "exists", ["refno"] = "=1/3", ["type"] = "PIPE" }, 2) == "alias_ambiguous",
                "implicit tube type mismatch remains alias ambiguous");
            pcref["reference"] = new Dictionary<string, object> { ["status"] = "unset" };
            check(ConnectionPairReferenceStatus(sourceEndpoint, targetIdentity, 2) == "not_referenced",
                "explicitly unset PCREF is not inferred as a match");

            var firstIdentity = new Dictionary<string, object> { ["status"] = "exists", ["refno"] = "=1/2", ["type"] = "NOZZ" };
            var secondIdentity = new Dictionary<string, object> { ["status"] = "exists", ["refno"] = "=1/3", ["type"] = "NOZZ" };
            pcref["available"] = true;
            pcref["resolution_complete"] = true;
            pcref["encoded_type"] = 3;
            pcref["point_number"] = 2L;
            pcref["reference"] = new Dictionary<string, object>
            { ["status"] = "resolved", ["refno"] = "=1/3", ["type"] = "NOZZ" };
            var reversePcref = new Dictionary<string, object>
            {
                ["available"] = true, ["resolution_complete"] = true, ["encoded_type"] = 3, ["point_number"] = 1L,
                ["reference"] = new Dictionary<string, object> { ["status"] = "resolved", ["refno"] = "=1/2", ["type"] = "NOZZ" }
            };
            var secondEndpoint = new Dictionary<string, object>
            {
                ["status"] = "exists", ["point"] = new Dictionary<string, object>
                { ["connection_reference"] = reversePcref }
            };
            var reciprocal = ConnectionComparePairReferences(sourceEndpoint, firstIdentity, 1,
                secondEndpoint, secondIdentity, 2);
            check(Equals(reciprocal["status"], "reciprocal_match"), "reciprocal exact PCREF identities are reported");
            reversePcref["reference"] = new Dictionary<string, object> { ["status"] = "unset" };
            var oneWay = ConnectionComparePairReferences(sourceEndpoint, firstIdentity, 1,
                secondEndpoint, secondIdentity, 2);
            check(Equals(oneWay["status"], "one_way_match"), "one-way PCREF is not called reciprocal");
        }
    }

    internal static class Program
    {
        private static int checks;

        private static void Check(bool value, string label)
        {
            checks++;
            if (!value) throw new Exception("Check failed: " + label);
        }

        private static int Main()
        {
            E3d21Context.RunConnectionPointChecks(Check);
            E3d21Context.RunBoreProductionChecks(Check);
            Console.WriteLine("Connection point production checks passed: " + checks);
            return 0;
        }
    }
}

internal static class BoreState
{
    internal static int NativeCalls, FaultAt, QualifiedCalls, DimensionNames;
    internal static bool ThrowOnFault;
    internal static string Mode;
    internal static DbQualifier Qualifier;
    internal static void Reset()
    {
        E3d21AiBridge.E3d21Context.ResetBoreFault(); NativeCalls = FaultAt = QualifiedCalls = DimensionNames = 0;
        ThrowOnFault = false; Mode = null; Qualifier = new DbQualifier();
    }
    internal static void Call(string label)
    {
        NativeCalls++;
        if (NativeCalls == FaultAt)
        {
            E3d21AiBridge.E3d21Context.ObserveBoreFault();
            if (ThrowOnFault) throw new InvalidOperationException("SDK failure alongside native PPBO fault");
        }
    }
    internal static void Qualified(DbQualifier qualifier)
    {
        QualifiedCalls++;
        if (!ReferenceEquals(qualifier, Qualifier)) throw new InvalidOperationException("PPBO qualifier changed");
    }
}

namespace Aveva.Core.Database
{
    internal enum DbDimension { BORE, DIST }
    internal sealed class DbAttribute { }
    internal static class DbAttributeInstance { internal static readonly DbAttribute PPBO = new DbAttribute(); }
    internal sealed class DbQualifier { }
    internal sealed class DbElement
    {
        internal string GetAsString(DbAttribute attribute, DbQualifier qualifier)
        { BoreState.Call("raw.PPBO"); BoreState.Qualified(qualifier); return "4 inch"; }
        internal DbDouble GetDbDouble(DbAttribute attribute, DbQualifier qualifier)
        {
            BoreState.Call("typed.PPBO"); BoreState.Qualified(qualifier);
            var dimension = new DbDoubleDimension(BoreState.Mode == "dimension" ? DbDimension.DIST : DbDimension.BORE,
                                                  BoreState.Mode != "unset_dimension");
            return new DbDouble(dimension, new DbDoubleUnits(dimension, "in", 25.4), 4.0);
        }
    }
    internal sealed class DbDoubleDimension
    {
        private readonly DbDimension standard; private readonly bool set;
        internal DbDoubleDimension(DbDimension standard, bool set) { this.standard = standard; this.set = set; }
        internal bool Set { get { BoreState.Call("dimension.Set"); return set; } }
        internal DbDimension StandardDimension { get { BoreState.Call("dimension.StandardDimension"); return standard; } }
        internal string Name { get { BoreState.Call("dimension.Name"); return "NativeBORE" + (++BoreState.DimensionNames); } }
        internal DbDoubleUnits DatabaseUnits { get { BoreState.Call("dimension.DatabaseUnits"); return new DbDoubleUnits(this, "mm", 1); } }
    }
    internal sealed class DbDoubleUnits
    {
        private readonly DbDoubleDimension dimension; private readonly string name; private readonly double factor;
        internal DbDoubleUnits(DbDoubleDimension dimension, string name, double factor)
        { this.dimension = dimension; this.name = name; this.factor = factor; }
        internal bool Set { get { BoreState.Call("units.Set"); return true; } }
        internal DbDoubleDimension Dimension { get { BoreState.Call("units.Dimension"); return dimension; } }
        internal string Name { get { BoreState.Call("units.Name"); return name; } }
        internal string ShortName { get { BoreState.Call("units.ShortName"); return name; } }
        internal string Description { get { BoreState.Call("units.Description"); return name; } }
        internal double Factor { get { BoreState.Call("units.Factor"); return factor; } }
        internal static DbDoubleUnits GetUnits(string name, DbDoubleDimension dimension)
        { BoreState.Call("units.GetUnits"); return new DbDoubleUnits(dimension, name, 1); }
    }
    internal sealed class DbDouble
    {
        private readonly DbDoubleDimension dimension; private readonly DbDoubleUnits units; private readonly double value;
        internal DbDouble(DbDoubleDimension dimension, DbDoubleUnits units, double value)
        { this.dimension = dimension; this.units = units; this.value = value; }
        internal DbDoubleDimension Dimension { get { BoreState.Call("number.Dimension"); return dimension; } }
        internal DbDoubleUnits Units { get { BoreState.Call("number.Units"); return units; } }
        internal double Value { get { BoreState.Call("number.Value"); return value; } }
        internal double DatabaseValue { get { BoreState.Call("number.DatabaseValue"); return value * 25.4; } }
        internal DbDouble ConvertUnits(DbDoubleUnits requested)
        {
            BoreState.Call("number.ConvertUnits");
            if (BoreState.Mode == "null_conversion") return null;
            var convertedDimension = BoreState.Mode == "converted_dimension" ? new DbDoubleDimension(DbDimension.DIST, true)
                : BoreState.Mode == "converted_unset" ? new DbDoubleDimension(DbDimension.BORE, false) : dimension;
            var convertedUnits = BoreState.Mode == "converted_units" ? new DbDoubleUnits(dimension, "in", 25.4) : requested;
            return new DbDouble(convertedDimension, convertedUnits, BoreState.Mode == "nonfinite" ? Double.NaN : value * 25.4);
        }
    }
}
