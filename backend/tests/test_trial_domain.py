"""Exhaustive property tests for the 试关单 planning/decoding core."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.domain import trial as T  # noqa: E402


BRANCHES = list(T.CANONICAL_BRANCHES)


def test_canonical_blind_calibration_matches_九成多():
    cal = T.calibrate_blind(T.CANONICAL_BLIND_ROUNDS)
    assert cal["round_count"] == 8
    assert cal["hits"] == 8
    assert cal["hit_rate"] == 1.0
    assert cal["min_score"] == 0.91
    assert cal["confidence"] == pytest.approx(0.94125, abs=1e-6)
    assert cal["above_floor"] is True
    assert T.require_blind_confidence(cal, None) == 0.9413
    assert T.require_blind_confidence(cal, 0.9413) == 0.9413
    with pytest.raises(T.TrialDomainError) as exc:
        T.require_blind_confidence(cal, 0.8)
    assert exc.value.code == "confidence_mismatch"


def test_low_blind_confidence_blocks_plan():
    rounds = [{"seq": i + 1, "leak_valve": f"GV-{i+1:02d}",
               "predicted_valve": f"GV-{i+1:02d}", "score": 0.8} for i in range(8)]
    cal = T.calibrate_blind(rounds)
    assert cal["confidence"] == 0.8
    with pytest.raises(T.TrialDomainError) as exc:
        T.require_blind_confidence(cal, None)
    assert exc.value.code == "blind_confidence_below_threshold"


@pytest.mark.parametrize("objective,trips,outage,dmin", [
    ("trips_first", 6, 24, 3),
    ("outage_first", 15, 15, 3),
])
def test_canonical_designs_meet_optimality_and_distance(objective, trips, outage, dmin):
    design = T.plan_design(BRANCHES, tolerance=1, objective=objective)
    assert design.trips == trips
    assert design.outage_root_times == outage
    assert design.min_distance == dmin
    assert design.proven_optimal is True
    # every order closes at least one valve and only roster valves
    for row in design.rows:
        assert row
        assert all(v in BRANCHES for v in row)
    codes = design.codewords
    assert len(set(codes)) == 8


@pytest.mark.parametrize("objective", ["trips_first", "outage_first"])
def test_every_leak_and_every_single_reversal_decodes(objective):
    design = T.plan_design(BRANCHES, tolerance=1, objective=objective)
    for leak in BRANCHES:
        for flip in [None] + list(range(design.trips)):
            receipts = T.simulate_receipts(design, leak, flip_order=flip)
            rows = [r["actual_closed_valves"] for r in receipts]
            dropped = [r["meter_dropped"] for r in receipts]
            nos = [r["order_no"] for r in receipts]
            result = T.decode_receipts(BRANCHES, rows, dropped, nos, tolerance=1)
            assert result.leak_valve == leak, (objective, leak, flip, result.to_dict())
            if flip is None:
                assert result.status == "identified"
                assert result.corrections == ()
            else:
                assert result.status == "identified_with_reversal"
                assert len(result.corrections) == 1
                assert result.corrections[0]["order_no"] == nos[flip]
                assert result.corrections[0]["kind"] == "reversed_report"


def test_tolerance_zero_binary_plan_is_three_trips():
    design = T.plan_design(BRANCHES, tolerance=0, objective="trips_first")
    assert design.trips == 3
    assert design.outage_root_times == 12
    assert design.min_distance == 1
    receipts = T.simulate_receipts(design, "GV-05")
    result = T.decode_receipts(
        BRANCHES,
        [r["actual_closed_valves"] for r in receipts],
        [r["meter_dropped"] for r in receipts],
        [r["order_no"] for r in receipts],
        tolerance=0,
    )
    assert result.status == "identified"
    assert result.leak_valve == "GV-05"
    # A d=1 code has no error protection: one reversed report lands on another
    # valid signature and is confidently misread.  This is precisely why the
    # default plan uses d>=3 (tolerance=1) above.
    receipts_bad = T.simulate_receipts(design, "GV-05", flip_order=0)
    bad = T.decode_receipts(
        BRANCHES,
        [r["actual_closed_valves"] for r in receipts_bad],
        [r["meter_dropped"] for r in receipts_bad],
        [r["order_no"] for r in receipts_bad],
        tolerance=0,
    )
    assert bad.status == "identified"
    assert bad.leak_valve != "GV-05"


def test_milp_finds_minimum_weight_for_six_rows():
    pool = T._legal_row_pool(8, [])
    result = T.search_multiset(8, 3, pool, 6)
    assert result["rows"] is not None
    assert result["cost"] == 24
    assert result["proven"] is True


def test_replan_avoids_late_forbidden_pair_and_keeps_one_error_tolerance():
    forbidden = [["GV-02", "GV-03"]]
    claimed_row = [BRANCHES[i] for i in T.CANONICAL_TRIPS_ROW_INDEXES[0]]
    assert {"GV-02", "GV-03"} <= set(claimed_row)  # claimed before record arrived
    replanned = T.replan_pending(
        BRANCHES, tolerance=1, forbidden_combinations=forbidden,
        fixed_rows=[claimed_row], pending_slots=5,
    )
    assert replanned.identifiable is True
    assert replanned.min_distance >= 3
    assert replanned.tolerance_achieved == 1
    for row in replanned.rows:
        assert not ({"GV-02", "GV-03"} <= set(row))
    combined = [claimed_row] + [list(r) for r in replanned.rows]
    codes = T.signatures(
        [[BRANCHES.index(v) for v in row] for row in combined], 8
    )
    assert T.min_pair_distance(codes) >= 3
    for leak in BRANCHES:
        truth = [leak in row for row in combined]
        for flip in (None, 0, 3):
            y = truth[:]
            if flip is not None:
                y[flip] = not y[flip]
            result = T.decode_receipts(
                BRANCHES, combined, y, [f"O{j}" for j in range(len(combined))], tolerance=1
            )
            assert result.leak_valve == leak, (leak, flip, result.to_dict())


def test_replan_blocks_when_constraints_make_identification_impossible():
    # Forbid every non-empty distinction: a singleton combo on each valve plus
    # the requirement of d>=3 with only one slot left and no fixed rows is
    # infeasible -> replan returns identifiable=False.
    forbidden = [[v] for v in BRANCHES]  # no valve may ever be closed
    replanned = T.replan_pending(
        BRANCHES, tolerance=1, forbidden_combinations=forbidden,
        fixed_rows=[], pending_slots=3,
    )
    assert replanned.identifiable is False
    assert replanned.rows == ()


def test_decode_awaiting_receipts_reports_missing_orders():
    rows = [[BRANCHES[0], BRANCHES[1]]]
    result = T.decode_receipts(
        BRANCHES, rows, [True], ["TCO-000001"], tolerance=1,
        all_order_nos=["TCO-000001", "TCO-000002", "TCO-000003"],
        expected_order_count=3,
    )
    assert result.status == "awaiting_receipts"
    assert result.missing_orders == ("TCO-000002", "TCO-000003")


def test_custom_branch_count_trips_first_is_searchable():
    branches = [f"V-{i}" for i in range(1, 6)]  # 5 branches
    design = T.plan_design(branches, tolerance=1, objective="trips_first")
    assert design.min_distance >= 3
    assert design.trips >= T.hamming_sphere_lower_bound(5, 1)
    for leak in branches:
        recs = T.simulate_receipts(design, leak)
        result = T.decode_receipts(
            branches,
            [r["actual_closed_valves"] for r in recs],
            [r["meter_dropped"] for r in recs],
            [r["order_no"] for r in recs],
            tolerance=1,
        )
        assert result.leak_valve == leak
