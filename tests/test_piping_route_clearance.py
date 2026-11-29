from copy import deepcopy
import json
import math
from unittest.mock import patch

import pytest

from aveva_e3d_mcp.piping_route_clearance import (
    MAX_ARC_CHORDS,
    MAX_ROUTE_ELEMENTS,
    prepare_route_envelope,
    route_envelope_contact,
)


def straight(start, end):
    return {"kind": "straight", "start_world_mm": start, "end_world_mm": end}


def arc_point(arc, angle):
    return [arc["center_world_mm"][axis] + arc["radius_mm"] * (
        arc["radial_x_world"][axis] * math.cos(angle) + arc["radial_y_world"][axis] * math.sin(angle))
            for axis in range(3)]


def arc(radius=100, center=None, radial_x=None, radial_y=None):
    result = {"kind": "circular_bend", "radius_mm": radius, "center_world_mm": center or [0, 0, 0],
              "radial_x_world": radial_x or [1, 0, 0], "radial_y_world": radial_y or [0, 1, 0],
              "sweep_radians": math.pi / 2}
    result.update(start_world_mm=arc_point(result, 0), end_world_mm=arc_point(result, math.pi / 2))
    return result


def plan(*elements):
    return {"geometric_fit": True, "elements": list(elements)}


@pytest.mark.parametrize("gap,expected", [(105, True), (105.0001, False), (100, True), (1, True)])
def test_parallel_pipe_envelopes_include_both_outer_radii_and_requested_clearance(gap, expected):
    first = prepare_route_envelope(plan(straight([0, 0, 0], [1000, 0, 0])), pipe_outer_radius_mm=40)
    second = prepare_route_envelope(plan(straight([0, gap, 0], [1000, gap, 0])), pipe_outer_radius_mm=60)
    result = route_envelope_contact(first, second, clearance_mm=5)
    assert (result is not None) is expected
    if expected:
        assert result["status"] == "potential_contact"
        assert result["lower_bound_mm"] <= 5
        assert result["pipe_outer_radius_sum_mm"] == 100
        assert result["chord_separation_mm"] == pytest.approx(gap)
        assert [row["kind"] for row in result["segments"]] == ["straight", "straight"]


def test_skew_straights_use_finite_3d_distance_and_reject_extension_only_intersection():
    first = prepare_route_envelope(plan(straight([0, 0, 0], [10, 0, 0])))
    crossing_above = prepare_route_envelope(plan(straight([5, -1, 3], [5, 1, 3])))
    assert route_envelope_contact(first, crossing_above, clearance_mm=3) is not None
    assert route_envelope_contact(first, crossing_above, clearance_mm=2.999) is None
    outside = prepare_route_envelope(plan(straight([11, -1, 0], [11, 1, 0])))
    assert route_envelope_contact(first, outside) is None


@pytest.mark.parametrize("point,gap", [([5, 0, 0], 0), ([5, 3, 0], 3), ([-1, 0, 0], 1), ([11, 0, 0], 1)])
def test_zero_length_element_is_a_point_with_correct_projection_on_other_segment(point, gap):
    first = prepare_route_envelope(plan(straight([0, 0, 0], [10, 0, 0])))
    second = prepare_route_envelope(plan(straight(point, point)))
    result = route_envelope_contact(first, second, clearance_mm=gap)
    assert result is not None
    assert result["chord_separation_mm"] == pytest.approx(gap)
    assert route_envelope_contact(second, first, clearance_mm=gap) is not None
    if gap:
        assert route_envelope_contact(first, second, clearance_mm=gap - 0.01) is None


def test_two_degenerate_elements_and_zero_requested_clearance_still_work():
    origin = prepare_route_envelope(plan(straight([0, 0, 0], [0, 0, 0])))
    other = prepare_route_envelope(plan(straight([0, 0, 1], [0, 0, 1])))
    assert route_envelope_contact(origin, origin) is not None
    assert route_envelope_contact(origin, other) is None
    assert route_envelope_contact(origin, other, clearance_mm=1) is not None


@pytest.mark.parametrize("radius,requested,capped", [(100, 0.1, False), (1_000_000, 0.001, True)])
def test_true_arc_contacts_are_not_lost_between_chord_vertices_or_when_subdivision_is_capped(radius, requested, capped):
    bend = arc(radius)
    curve = prepare_route_envelope(plan(bend), arc_chord_error_mm=requested)
    summary = curve.summary
    assert bool(summary["capped_arc_count"]) is capped
    assert summary["primitive_count"] <= MAX_ARC_CHORDS
    if capped:
        assert summary["max_actual_chord_error_mm"] > requested
        assert summary["primitive_count"] == MAX_ARC_CHORDS
    else:
        assert summary["max_actual_chord_error_mm"] <= requested + 1e-9
    # None of these positions need coincide with subdivision endpoints. Every
    # exact arc point must remain covered by the conservative chord capsules.
    for fraction in (0, 0.00001, 0.123456789, 0.4, 0.7654321, 0.99999, 1):
        point = arc_point(bend, fraction * math.pi / 2)
        probe = prepare_route_envelope(plan(straight(point, point)))
        result = route_envelope_contact(curve, probe)
        assert result is not None
        assert result["lower_bound_mm"] == 0
        assert result["segments"][0]["kind"] == "circular_bend"


def test_arc_chord_error_is_a_bound_not_a_claim_of_exact_geometric_contact():
    bend = arc()
    curve = prepare_route_envelope(plan(bend), arc_chord_error_mm=1)
    count = curve.summary["primitive_count"]
    first, second = arc_point(bend, 0), arc_point(bend, math.pi / 2 / count)
    chord_midpoint = [(a + b) / 2 for a, b in zip(first, second)]
    # This point lies inside the circle, off the true arc. A potential-contact
    # witness is deliberate because the chord capsule is conservative.
    assert math.hypot(*chord_midpoint) < bend["radius_mm"]
    probe = prepare_route_envelope(plan(straight(chord_midpoint, chord_midpoint)))
    result = route_envelope_contact(curve, probe)
    assert result["status"] == "potential_contact"
    assert "not measured net clearance" in result["scope"]


def test_aabb_inside_empty_quarter_circle_does_not_imply_contact():
    curve = prepare_route_envelope(plan(arc()))
    origin = prepare_route_envelope(plan(straight([0, 0, 0], [0, 0, 0])))
    assert route_envelope_contact(curve, origin) is None


def test_oblique_arc_with_both_envelope_radii_has_conservative_clearance_at_mid_sweep():
    bend = arc(100, [1000, -2000, 3000],
               [1 / math.sqrt(2), -1 / math.sqrt(2), 0],
               [1 / math.sqrt(6), 1 / math.sqrt(6), -2 / math.sqrt(6)])
    curve = prepare_route_envelope(plan(bend), pipe_outer_radius_mm=10)
    point = arc_point(bend, math.pi / 7)
    normal = [1 / math.sqrt(3)] * 3
    point = [value + 25 * component for value, component in zip(point, normal)]
    probe = prepare_route_envelope(plan(straight(point, point)), pipe_outer_radius_mm=10)
    assert route_envelope_contact(curve, probe, clearance_mm=5) is not None
    assert route_envelope_contact(curve, probe, clearance_mm=4) is None


def test_supplied_arc_endpoints_are_used_and_small_rounding_difference_is_bounded():
    bend = arc(100, [999_999_000, 0, 0])
    bend["start_world_mm"][1] += 1e-6
    curve = prepare_route_envelope(plan(bend))
    point = bend["start_world_mm"]
    probe = prepare_route_envelope(plan(straight(point, point)))
    assert route_envelope_contact(curve, probe) is not None
    assert curve.summary["max_actual_chord_error_mm"] >= 1e-6


def test_large_world_coordinates_include_numeric_padding_but_do_not_hide_a_meaningful_gap():
    origin = 999_999_000
    first = prepare_route_envelope(plan(straight([origin, 0, 0], [origin + 500, 0, 0])))
    near = prepare_route_envelope(plan(straight([origin, 1e-6, 0], [origin + 500, 1e-6, 0])))
    clear = prepare_route_envelope(plan(straight([origin, 1e-3, 0], [origin + 500, 1e-3, 0])))
    assert route_envelope_contact(first, near) is not None
    assert route_envelope_contact(first, clear) is None
    assert first.summary["max_numeric_padding_mm"] >= 64 * math.ulp(origin)


@pytest.mark.parametrize("first_length,second_length,angle,origin", [
    (1e-7, 1e-7, 0.1, 0),
    (1e-8, 1e-8, math.pi / 2, 0),
    (1e-5, 1e-5, 1e-5, 0),
    (1e6, 1e6, 1e-10, 0),
    (0.001, 0.001, 1e-4, 999_999_000),
    (1e-7, 2e6, 0.1, 0),
    (2e9, 1e-6, 0.1, 0),
])
def test_intersecting_segments_are_not_lost_at_microscopic_units_or_shallow_angles(
        first_length, second_length, angle, origin):
    first = prepare_route_envelope(plan(straight(
        [origin - first_length / 2, 0, 0], [origin + first_length / 2, 0, 0])))
    cosine, sine = math.cos(angle), math.sin(angle)
    second = prepare_route_envelope(plan(straight(
        [origin - second_length / 2 * cosine, -second_length / 2 * sine, 0],
        [origin + second_length / 2 * cosine, second_length / 2 * sine, 0])))
    result = route_envelope_contact(first, second)
    assert result is not None
    assert result["lower_bound_mm"] == 0
    assert result["chord_separation_mm"] <= result["numeric_padding_sum_mm"]
    assert route_envelope_contact(second, first) is not None


def test_subnormal_segments_are_covered_by_numeric_allowance_without_division_overflow():
    first = prepare_route_envelope(plan(straight([0, 0, 0], [1e-300, 0, 0])))
    second = prepare_route_envelope(plan(straight([0, -1e-300, 0], [0, 1e-300, 0])))
    assert route_envelope_contact(first, second) is not None
    nearby = prepare_route_envelope(plan(straight([1e6, 0, 0], [1e6, 1e-300, 0])), pipe_outer_radius_mm=1e6)
    assert route_envelope_contact(first, nearby) is not None


@pytest.mark.parametrize("p0,p1,q0,q1", [
    ([-1., -2., -3.], [2., 4., 6.], [-10., -20., -29.999999], [20., 40., 59.999998]),
    ([-1., -2., -3.], [2., 4., 6.], [-10000., -20000., -29999.9999999],
     [20000., 40000., 59999.9999998]),
    ([5.135385498216624, 7.323449851123063, -25.184899119175693],
     [-6.437409276632764, -9.180234672732212, 31.570269316128964],
     [1599.9294953933768, 2281.6208324489226, -7846.355403561159],
     [-3208.22325201488, -4575.169735929154, 15733.730718607836]),
])
def test_ill_conditioned_near_parallel_counterexamples_are_not_misclassified_as_clear(p0, p1, q0, q1):
    first = prepare_route_envelope(plan(straight(p0, p1)))
    second = prepare_route_envelope(plan(straight(q0, q1)))
    result = route_envelope_contact(first, second)
    assert result is not None
    assert result["lower_bound_mm"] == 0
    assert result["chord_separation_mm"] < 1e-12
    assert route_envelope_contact(second, first) is not None


@pytest.mark.parametrize("angle", [0.1, 0.01, 0.001, 1e-6, 1e-9, 1e-13])
@pytest.mark.parametrize("scale,origin", [(1, [0, 0, 0]), (1e4, [1e7, -2e7, 3e7])])
def test_near_parallel_contact_survives_rotations_translation_and_length_ratio(angle, scale, origin):
    # A fixed oblique orthonormal basis; p1=-2*p0 and q1=-2*q0 ensure both
    # lines pass through the origin exactly before translation in float units.
    x = [1 / math.sqrt(2), -1 / math.sqrt(2), 0]
    y = [1 / math.sqrt(6), 1 / math.sqrt(6), -2 / math.sqrt(6)]
    first_base = [3 * component for component in x]
    second_base = [scale * (math.cos(angle) * a + math.sin(angle) * b) for a, b in zip(x, y)]
    first = prepare_route_envelope(plan(straight(
        [offset + value for offset, value in zip(origin, first_base)],
        [offset - 2 * value for offset, value in zip(origin, first_base)])))
    second = prepare_route_envelope(plan(straight(
        [offset + value for offset, value in zip(origin, second_base)],
        [offset - 2 * value for offset, value in zip(origin, second_base)])))
    assert route_envelope_contact(first, second) is not None
    assert route_envelope_contact(second, first) is not None


def test_whole_route_broadphase_avoids_all_narrowphase_work_for_separated_complex_routes():
    first = prepare_route_envelope(plan(arc(1_000_000)), arc_chord_error_mm=0.001)
    second = prepare_route_envelope(plan(arc(1_000_000, [0, 0, 1000])), arc_chord_error_mm=0.001)
    with patch("aveva_e3d_mcp.piping_route_clearance._distance") as distance:
        assert route_envelope_contact(first, second) is None
    distance.assert_not_called()


def test_prepared_geometry_is_immutable_and_result_summary_are_json_safe_and_deterministic():
    original = plan(arc())
    saved = deepcopy(original)
    first = prepare_route_envelope(original, pipe_outer_radius_mm=20)
    second = prepare_route_envelope(plan(straight([0, 0, 0], [100, 100, 0])), pipe_outer_radius_mm=30)
    result = route_envelope_contact(first, second, clearance_mm=5)
    assert result == route_envelope_contact(first, second, clearance_mm=5)
    json.dumps({"summary": first.summary, "contact": result}, allow_nan=False)
    assert original == saved
    first.summary["bounds_world_mm"]["min"][0] = -999
    assert first.summary["bounds_world_mm"]["min"][0] != -999
    original["elements"][0]["radius_mm"] = 1000
    assert first.summary == prepare_route_envelope(saved, pipe_outer_radius_mm=20).summary


@pytest.mark.parametrize("value", [-1, True, None, "10", float("nan"), float("inf"), 1_000_001, 10 ** 400])
def test_explicit_outer_radius_and_clearance_are_strict_finite_bounded_numbers(value):
    geometry = plan(straight([0, 0, 0], [10, 0, 0]))
    with pytest.raises(ValueError):
        prepare_route_envelope(geometry, pipe_outer_radius_mm=value)
    envelope = prepare_route_envelope(geometry)
    with pytest.raises(ValueError):
        route_envelope_contact(envelope, envelope, clearance_mm=value)


@pytest.mark.parametrize("value", [0, 0.0001, True, None, "0.1", float("nan"), float("inf"), 1001, 10 ** 400])
def test_chord_error_is_strict_and_matches_the_bounded_batch_schema(value):
    with pytest.raises(ValueError):
        prepare_route_envelope(plan(arc()), arc_chord_error_mm=value)


@pytest.mark.parametrize("change", [
    lambda value: value.update(geometric_fit=False),
    lambda value: value.update(geometric_fit=1),
    lambda value: value.update(elements=[]),
    lambda value: value.update(elements=value["elements"] * (MAX_ROUTE_ELEMENTS + 1)),
    lambda value: value["elements"][0].update(kind="unsupported"),
    lambda value: value["elements"][0].update(radius_mm=True),
    lambda value: value["elements"][0].update(sweep_radians=math.pi),
    lambda value: value["elements"][0].update(radial_y_world=[1, 0, 0]),
    lambda value: value["elements"][0].update(center_world_mm=[0, False, 0]),
    lambda value: value["elements"][0].update(start_world_mm=[0, 0, 0]),
    lambda value: value["elements"][0].pop("end_world_mm"),
])
def test_incomplete_or_contradictory_geometry_is_rejected_without_polyline_fallback(change):
    geometry = plan(arc())
    change(geometry)
    with pytest.raises(ValueError):
        prepare_route_envelope(geometry)


def test_unprepared_inputs_are_never_treated_as_no_contact():
    with pytest.raises(ValueError, match="prepared"):
        route_envelope_contact({}, {})
