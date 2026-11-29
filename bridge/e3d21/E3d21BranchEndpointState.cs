using System;
using System.Collections.Generic;
using System.Linq;
using Aveva.Core.Database;
using Aveva.Core.Geometry;

namespace E3d21AiBridge;

public sealed partial class E3d21Context
{
    // Called only from the connectivity snapshot's existing native UI dispatch.
    // These are BRAN attributes, not inferred P-point aliases for PH/PT.
    private Dictionary<string, object> ReadBranchEndpointStateOnUi(DbElement branch)
    {
        ThrowIfNativeFaulted();
        if (!IsUsable(branch) || NativeRead(() => branch.DbType) != DbType.Design)
            throw new InvalidOperationException("A usable Design BRAN is required for endpoint state.");
        DbElementType branchType = NativeRead(() => branch.GetElementType());
        if (NativeRead(() => branchType.ShortName) != "BRAN")
            throw new InvalidOperationException("A usable Design BRAN is required for endpoint state.");
        var errors = new Dictionary<string, string>();
        var result = new Dictionary<string, object> {
            ["read_only"] = true, ["read_complete"] = false,
            ["frame"] = null, ["endpoints"] = null, ["specification"] = null,
            ["errors"] = errors
        };
        DbElement world = null;
        try
        {
            world = BranchEndpointWorld(branch);
            result["frame"] = new Dictionary<string, object> {
                ["requested"] = "WORLD", ["refno"] = ModelReference(NativeRead(() => world.Ref)),
                ["type"] = "WORL", ["resolution_method"] = "target_owner_chain"
            };
        }
        catch (Exception error) { ThrowIfNativeFaulted(); world = null; errors["frame"] = error.Message; }
        var endpoints = new Dictionary<string, object> {
            ["head"] = BranchEndpointReadEnd(branch, world, "head", DbAttributeInstance.HPOS,
                DbAttributeInstance.HDIR, DbAttributeInstance.HBOR, DbAttributeInstance.HCON, DbAttributeInstance.HREF),
            ["tail"] = BranchEndpointReadEnd(branch, world, "tail", DbAttributeInstance.TPOS,
                DbAttributeInstance.TDIR, DbAttributeInstance.TBOR, DbAttributeInstance.TCON, DbAttributeInstance.TREF)
        };
        result["endpoints"] = endpoints;
        foreach (var end in endpoints)
            foreach (var error in (Dictionary<string, string>)((Dictionary<string, object>)end.Value)["errors"])
                errors[end.Key + "." + error.Key] = error.Value;
        Dictionary<string, object> specification = ConnectionReadReference(branch, DbAttributeInstance.PSPE);
        specification["attribute"] = "PSPEC";
        result["specification"] = specification;
        if (specification["error"] != null) errors["specification"] = (string)specification["error"];
        result["read_complete"] = errors.Count == 0;
        return result;
    }

    private static DbElement BranchEndpointWorld(DbElement branch)
    {
        ThrowIfNativeFaulted();
        var seen = new HashSet<string>(StringComparer.Ordinal);
        DbElement current = branch;
        string database = null;
        for (int depth = 0; depth < 1024; ++depth)
        {
            ThrowIfNativeFaulted();
            if (!IsUsable(current) || NativeRead(() => current.DbType) != DbType.Design)
                throw new InvalidOperationException("Containing Design WORLD could not be verified.");
            int[] pair = NativeRead(() => current.Ref);
            if (pair == null || pair.Length != 2 || pair[0] <= 0 || pair[1] < 0)
                throw new InvalidOperationException("Containing WORLD owner identity is invalid.");
            string reference = ModelReference(pair);
            string db = pair[0].ToString(System.Globalization.CultureInfo.InvariantCulture);
            if (database == null) database = db;
            if (database != db || !seen.Add(reference))
                throw new InvalidOperationException("Containing WORLD owner chain changed database or repeated an identity.");
            DbElementType type = NativeRead(() => current.GetElementType());
            string kind = NativeRead(() => type.ShortName);
            if (kind == "WORL") return current;
            current = NativeRead(() => current.Owner);
        }
        throw new InvalidOperationException("Containing WORLD owner chain exceeds the 1024-element limit.");
    }

    private static Dictionary<string, object> BranchEndpointReadEnd(DbElement branch, DbElement world,
        string end, DbAttribute positionAttribute, DbAttribute directionAttribute, DbAttribute boreAttribute,
        DbAttribute connectionAttribute, DbAttribute referenceAttribute)
    {
        ThrowIfNativeFaulted();
        string prefix = end == "head" ? "H" : "T";
        var errors = new Dictionary<string, string>();
        var result = new Dictionary<string, object> {
            ["branch_end"] = end, ["read_complete"] = false, ["errors"] = errors
        };
        foreach (string field in new[] { "position", "direction" })
        {
            string name = prefix + (field == "position" ? "POS" : "DIR");
            Dictionary<string, object> value;
            if (world == null)
            {
                value = ConnectionUnavailable("world_frame_unverified", "Containing WORLD frame is unverified.");
                value["attribute"] = name;
            }
            else
            {
                var qualifier = new DbQualifier { wrtQualifier = world };
                value = ConnectionReadField(name, delegate
                {
                    double[] vector;
                    if (field == "position")
                    {
                        Position position = NativeRead(() => branch.GetPosition(positionAttribute, qualifier));
                        vector = FiniteVector(NativeRead(() => position.X), NativeRead(() => position.Y), NativeRead(() => position.Z));
                    }
                    else
                    {
                        Direction direction = NativeRead(() => branch.GetDirection(directionAttribute, qualifier));
                        vector = FiniteVector(NativeRead(() => direction.East), NativeRead(() => direction.North), NativeRead(() => direction.Up));
                        if (Math.Abs(Math.Sqrt(vector.Sum(axis => axis * axis)) - 1.0) > 0.000001)
                            throw new InvalidOperationException(name + " is not a finite unit direction.");
                    }
                    var observed = new Dictionary<string, object> { ["x"] = vector[0], ["y"] = vector[1], ["z"] = vector[2] };
                    if (field == "position") observed["unit"] = "mm";
                    return observed;
                });
            }
            result[field] = value;
        }
        result["bore"] = BranchEndpointReadBore(branch, boreAttribute, prefix + "BOR");
        result["connection_type"] = ConnectionReadField(prefix + "CON", () => new Dictionary<string, object> {
            ["value"] = NativeRead(() => branch.GetString(connectionAttribute))
        });
        Dictionary<string, object> reference = ConnectionReadReference(branch, referenceAttribute);
        reference["attribute"] = prefix + "REF";
        result["connection_reference"] = reference;
        foreach (string field in new[] { "position", "direction", "bore", "connection_type", "connection_reference" })
        {
            var value = (Dictionary<string, object>)result[field];
            if (value["error"] != null) errors[field] = (string)value["error"];
            if (value.ContainsKey("raw_text_error")) errors[field + ".raw_text"] = (string)value["raw_text_error"];
        }
        result["read_complete"] = errors.Count == 0;
        return result;
    }

    private static Dictionary<string, object> BranchEndpointReadBore(DbElement branch, DbAttribute attribute, string name)
    {
        ThrowIfNativeFaulted();
        var result = ConnectionUnavailable("read_failed", null);
        result["attribute"] = name;
        foreach (string field in new[] { "raw_text", "native_value", "native_units", "database_value", "database_units", "dimension", "converted_dimension", "converted_units", "conversion_validation", "value_mm", "unit", "positive" })
            result[field] = null;
        try { result["raw_text"] = NativeRead(() => branch.GetAsString(attribute)); }
        catch (Exception error) { ThrowIfNativeFaulted(); result["raw_text_error"] = error.Message; }
        try
        {
            DbDouble native = NativeRead(() => branch.GetDbDouble(attribute));
            if (ReferenceEquals(native, null)) throw new InvalidOperationException(name + " returned no dimensioned bore.");
            DbDoubleDimension dimension = NativeRead(() => native.Dimension);
            if (ReferenceEquals(dimension, null) || !NativeRead(() => dimension.Set))
                throw new InvalidOperationException(name + " returned an unset dimension.");
            DbDimension standard = NativeRead(() => dimension.StandardDimension);
            result["dimension"] = new Dictionary<string, object> { ["name"] = NativeRead(() => dimension.Name), ["standard_dimension"] = standard.ToString() };
            result["native_value"] = ModelFinite(NativeRead(() => native.Value));
            result["native_units"] = ConnectionUnits(NativeRead(() => native.Units));
            result["database_value"] = ModelFinite(NativeRead(() => native.DatabaseValue));
            result["database_units"] = ConnectionUnits(NativeRead(() => dimension.DatabaseUnits));
            if (standard != DbDimension.BORE)
                throw new InvalidOperationException(name + " returned a dimension other than BORE.");
            DbDoubleUnits units = NativeRead(() => DbDoubleUnits.GetUnits("mm", dimension));
            if (ReferenceEquals(units, null) || !NativeRead(() => units.Set) || NativeRead(() => units.Dimension != dimension))
                throw new InvalidOperationException("Explicit millimetre units could not be resolved for the native bore dimension.");
            Dictionary<string, object> requested = ConnectionUnits(units);
            DbDouble converted = NativeRead(() => native.ConvertUnits(units));
            if (ReferenceEquals(converted, null))
                throw new InvalidOperationException(name + " conversion returned no value in explicit millimetre units.");
            DbDoubleDimension convertedDimension = NativeRead(() => converted.Dimension);
            bool dimensionMatches = !ReferenceEquals(convertedDimension, null) && NativeRead(() => convertedDimension.Set) &&
                NativeRead(() => convertedDimension == dimension) && NativeRead(() => convertedDimension.StandardDimension == standard);
            if (!ReferenceEquals(convertedDimension, null) && NativeRead(() => convertedDimension.Set))
                result["converted_dimension"] = new Dictionary<string, object> { ["name"] = NativeRead(() => convertedDimension.Name),
                    ["standard_dimension"] = NativeRead(() => convertedDimension.StandardDimension).ToString() };
            if (!dimensionMatches)
                throw new InvalidOperationException(name + " conversion returned a different bore dimension.");
            DbDoubleUnits convertedUnits = NativeRead(() => converted.Units);
            Dictionary<string, object> convertedInfo = ConnectionUnits(convertedUnits);
            bool unitMatches = ConnectionUnitMetadataMatches(convertedInfo, requested);
            result["converted_units"] = convertedInfo;
            result["conversion_validation"] = new Dictionary<string, object> {
                ["dimension_matches"] = dimensionMatches, ["unit_name_short_name_and_factor_match"] = unitMatches,
                ["requested_units"] = requested, ["converted_units"] = convertedInfo
            };
            if (!unitMatches)
                throw new InvalidOperationException(name + " conversion units do not match explicit millimetres.");
            double value = ModelFinite(NativeRead(() => converted.Value));
            result["value_mm"] = value;
            result["unit"] = "mm";
            result["positive"] = ConnectionBoreIsPositive(value);
            result["available"] = true;
            result["reason"] = ConnectionBoreIsPositive(value) ? null : "non_positive";
        }
        catch (Exception error) { ThrowIfNativeFaulted(); result["error"] = error.Message; }
        return result;
    }
}
