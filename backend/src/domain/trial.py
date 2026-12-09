"""试关单 (trial-close-order) planning, calibration and receipt decoding.

The module is intentionally stdlib-only so the planning rules can be unit
tested without PostgreSQL or Redis.

Scenario
--------
Eight branch lines carry identical readings and exactly one branch leaks.
Eight blind tests rotate the leaking branch ("轮流开漏"); the screening
reports a calibrated confidence above 0.9 in every round ("筛查都报九成多").

A 试关单 closes one chosen set of branch valves for one field trip.  After
the closure the master meter is read: the flow falls ("回落") iff the
leaking branch belongs to the closed set.  The whole ordered set of orders
is arranged up front and claimed one by one ("整套排好逐单领").

Fault tolerance
---------------
The closure matrix is designed as a binary error-correcting code.  Each
branch receives a signature ``c_b`` (bit j says whether branch b is closed
by order j).  Pairwise signature distance is at least ``2*tolerance + 1``
(default 3), so a single reversed field report ("有一次报反") still decodes
to the true leak from the return receipts (回单), and the reversed order can
be named.

Costs
-----
``trips`` (总趟数)              = number of orders, one trip per order.
``outage_root_times`` (停水根次) = sum of closed-valve counts over orders;
                                  every temporary closure is restored (复水).

The planner honours "总趟数和停水根次至少一项最少，再省另一项":
``objective="trips_first"`` lexicographically minimises ``(trips, outage)``;
``objective="outage_first"`` minimises ``(outage, trips)``.  Both global
optima for the canonical 8-branch / one-reversal case are exact:

* trips_first   -> 6 orders, 24 closure root-times (shortened Hamming code);
* outage_first  -> 15 singleton orders, 15 root-times (disjoint dedicated
                   closures; the weight-sum lower bound is 15).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Sequence

# ---------------------------------------------------------------------------
# Constants tied to the 柳汀市 greenway handover scenario
# ---------------------------------------------------------------------------

CANONICAL_BRANCHES: tuple[str, ...] = tuple(f"GV-{i:02d}" for i in range(1, 9))
CANONICAL_BLIND_SESSION_NO = "BLIND-W32-08"
BLIND_ROUND_COUNT = 8
BLIND_CONFIDENCE_FLOOR = 0.9  # "九成多" -> every calibrated score is > 0.9

# Deterministic scores from the eight rotated-leak blind tests.  Every round
# is a correct screening call with a confidence in the 0.91..0.97 band.
CANONICAL_BLIND_ROUNDS: tuple[dict[str, Any], ...] = (
    {"seq": 1, "leak_valve": "GV-01", "predicted_valve": "GV-01", "score": 0.93},
    {"seq": 2, "leak_valve": "GV-02", "predicted_valve": "GV-02", "score": 0.95},
    {"seq": 3, "leak_valve": "GV-03", "predicted_valve": "GV-03", "score": 0.92},
    {"seq": 4, "leak_valve": "GV-04", "predicted_valve": "GV-04", "score": 0.96},
    {"seq": 5, "leak_valve": "GV-05", "predicted_valve": "GV-05", "score": 0.94},
    {"seq": 6, "leak_valve": "GV-06", "predicted_valve": "GV-06", "score": 0.97},
    {"seq": 7, "leak_valve": "GV-07", "predicted_valve": "GV-07", "score": 0.91},
    {"seq": 8, "leak_valve": "GV-08", "predicted_valve": "GV-08", "score": 0.95},
)

OBJECTIVE_TRIPS_FIRST = "trips_first"
OBJECTIVE_OUTAGE_FIRST = "outage_first"
OBJECTIVES = (OBJECTIVE_TRIPS_FIRST, OBJECTIVE_OUTAGE_FIRST)


class TrialDomainError(ValueError):
    """A planning/decoding rule was violated.  ``code`` maps to HTTP code."""

    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code
        self.detail = detail


# ---------------------------------------------------------------------------
# Blind-test calibration ("试前成数要对得上盲测")
# ---------------------------------------------------------------------------


def _round_score(round_: Mappingish) -> float | None:
    for key in ("score", "confidence", "accuracy", "chengshu"):
        value = round_.get(key)
        if value is not None:
            return float(value)
    return None


# Mappingish = dict-like; kept as Any to avoid importing Mapping at runtime noise.
Mappingish = Any


def calibrate_blind(rounds: Sequence[Mappingish]) -> dict[str, Any]:
    """Aggregate blind rounds into the pre-trial confidence (成数).

    The confidence used before a trial is the mean of the per-round screening
    scores when scores are supplied; otherwise it is the rotated-leak hit
    rate.  Hits are counted when both actual and predicted valves are present.
    """
    if not rounds:
        raise TrialDomainError("blind_rounds_empty", "至少需要一场盲测记录。")
    ordered = sorted(rounds, key=lambda r: int(r.get("seq", 0) or 0))
    scores: list[float] = []
    hits = 0
    decidable = 0
    for round_ in ordered:
        score = _round_score(round_)
        if score is not None:
            if not 0.0 <= score <= 1.0:
                raise TrialDomainError("blind_score_range", "盲测成数必须在 0 到 1 之间。")
            scores.append(score)
        leak = round_.get("leak_valve") or round_.get("actual_valve")
        predicted = round_.get("predicted_valve") or round_.get("prediction")
        if leak and predicted:
            decidable += 1
            if str(leak) == str(predicted):
                hits += 1
    hit_rate = (hits / decidable) if decidable else None
    mean_score = sum(scores) / len(scores) if scores else None
    confidence = mean_score if mean_score is not None else hit_rate
    if confidence is None:
        raise TrialDomainError(
            "blind_confidence_missing",
            "盲测记录需要提供成数 score，或提供 leak_valve/predicted_valve。",
        )
    return {
        "round_count": len(ordered),
        "hits": hits if decidable else None,
        "decidable": decidable,
        "hit_rate": round(hit_rate, 6) if hit_rate is not None else None,
        "mean_score": round(mean_score, 6) if mean_score is not None else None,
        "min_score": round(min(scores), 6) if scores else None,
        "confidence": round(float(confidence), 6),
        "floor": BLIND_CONFIDENCE_FLOOR,
        "above_floor": float(confidence) >= BLIND_CONFIDENCE_FLOOR,
    }


def require_blind_confidence(calibration: Mappingish, expected: float | None) -> float:
    """Validate that a requested pre-trial 成数 matches the blind calibration."""
    confidence = float(calibration["confidence"])
    if confidence < BLIND_CONFIDENCE_FLOOR:
        raise TrialDomainError(
            "blind_confidence_below_threshold",
            f"盲测校准成数 {confidence:.4f} 低于验收门槛 {BLIND_CONFIDENCE_FLOOR:.2f}，不得下发试关单。",
        )
    if expected is not None:
        if abs(float(expected) - confidence) > 5e-5:
            raise TrialDomainError(
                "confidence_mismatch",
                f"试前成数 {float(expected):.4f} 与盲测校准 {confidence:.4f} 对不上。",
            )
    return round(confidence, 4)


# ---------------------------------------------------------------------------
# Binary-code helpers
# ---------------------------------------------------------------------------


def hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def signatures(rows: Sequence[Iterable[int]], n: int) -> list[int]:
    """Build branch codewords.

    ``rows[j]`` is the iterable of branch indices closed by order j.
    Codeword bit j is 1 iff branch i belongs to row j.
    """
    codes = [0] * n
    for j, closed in enumerate(rows):
        for i in closed:
            if not 0 <= int(i) < n:
                raise TrialDomainError("branch_index_out_of_range", f"阀组下标 {i} 越界。")
            codes[int(i)] |= 1 << j
    return codes


def min_pair_distance(codes: Sequence[int]) -> int:
    if len(codes) < 2:
        return 0
    return min(
        hamming(codes[a], codes[b])
        for a in range(len(codes))
        for b in range(a + 1, len(codes))
    )


def required_distance(tolerance: int) -> int:
    if tolerance < 0:
        raise TrialDomainError("bad_tolerance", "容错次数不能为负。")
    return 2 * tolerance + 1


def pair_id(a: int, b: int, n: int) -> int:
    if a > b:
        a, b = b, a
    return a * n - (a * (a + 1)) // 2 + (b - a - 1)


def pair_count(n: int) -> int:
    return n * (n - 1) // 2


def hamming_sphere_lower_bound(n: int, tolerance: int) -> int:
    """Smallest m allowed by the sphere-packing (Hamming bound)."""
    for m in range(0, max(1, n + tolerance + 1)):
        volume = sum(
            _comb(m, k) for k in range(tolerance + 1)
        )
        if n * volume <= 2**m:
            return m
    return n + tolerance


def _comb(m: int, k: int) -> int:
    if k < 0 or k > m:
        return 0
    result = 1
    for i in range(1, k + 1):
        result = result * (m - k + i) // i
    return result


# ---------------------------------------------------------------------------
# Design result
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Design:
    branches: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]  # closed valve codes per order, seq order
    tolerance: int
    min_distance: int
    objective: str
    trips: int
    outage_root_times: int
    code_kind: str
    proven_optimal: bool
    min_trips_reference: int | None = None
    min_outage_reference: int | None = None
    notes: tuple[str, ...] = ()

    @property
    def codewords(self) -> list[int]:
        index = {v: i for i, v in enumerate(self.branches)}
        idx_rows = [[index[v] for v in row] for row in self.rows]
        return signatures(idx_rows, len(self.branches))

    def to_dict(self) -> dict[str, Any]:
        return {
            "branches": list(self.branches),
            "rows": [list(row) for row in self.rows],
            "tolerance": self.tolerance,
            "min_distance": self.min_distance,
            "objective": self.objective,
            "trips": self.trips,
            "outage_root_times": self.outage_root_times,
            "code_kind": self.code_kind,
            "proven_optimal": self.proven_optimal,
            "min_trips_reference": self.min_trips_reference,
            "min_outage_reference": self.min_outage_reference,
            "notes": list(self.notes),
            "codewords": [format(c, f"0{self.trips}b") for c in self.codewords],
        }


# ---------------------------------------------------------------------------
# Canonical, provably optimal designs for the headline 8-branch case
# ---------------------------------------------------------------------------

# trips_first optimum: 6 orders x 8 branches, pairwise signature distance >= 3.
# Rows are branch indices (0 -> GV-01 ... 7 -> GV-08) from an exact
# branch-and-bound search over length-6 d>=3 codebooks (shortened Hamming).
CANONICAL_TRIPS_ROW_INDEXES: tuple[tuple[int, ...], ...] = (
    (1, 2, 5, 6),
    (1, 3, 4, 6),
    (1, 3, 5, 7),
    (2, 3, 4, 5),
    (2, 3, 6, 7),
    (4, 5, 6, 7),
)

# outage_first optimum: weight-sum lower bound W >= 15 for 8 words with
# pairwise distance >= 3.  Profile (1, 2, 2, 2, 2, 2, 2, 2) is realised by
# disjoint dedicated singleton orders: GV-01 closed once, every other branch
# closed twice.  Every order closes exactly one root.
def _canonical_outage_row_indexes(n: int, tolerance: int) -> tuple[tuple[int, ...], ...]:
    d = required_distance(tolerance)
    # Minimal weight profile w1 + w2 >= d built from disjoint singleton rows.
    profile = _minimal_weight_profile(n, d)
    rows: list[tuple[int, ...]] = []
    for branch, weight in enumerate(profile):
        for _ in range(weight):
            rows.append((branch,))
    return tuple(rows)


def _minimal_weight_profile(n: int, d: int) -> tuple[int, ...]:
    """Cheapest sorted weights w_1<=...<=w_n with w_1+w_2 >= d.

    Necessary because the maximum distance between two words of weights
    w_a, w_b is w_a + w_b.  The disjoint-singleton construction realises it.
    """
    best: tuple[int, ...] | None = None
    best_sum = None
    for w1 in range(0, d + 1):
        w2 = max(w1, d - w1)
        profile = tuple([w1] + [w2] * (n - 1)) if n >= 2 else (w1,)
        total = sum(profile)
        if best_sum is None or total < best_sum:
            best_sum = total
            best = profile
    return best  # type: ignore[return-value]


def _rows_to_valves(rows_idx: Sequence[Iterable[int]], branches: Sequence[str]) -> tuple[tuple[str, ...], ...]:
    return tuple(tuple(branches[i] for i in row) for row in rows_idx)


def canonical_design(
    branches: Sequence[str], tolerance: int, objective: str
) -> Design | None:
    branches = tuple(branches)
    n = len(branches)
    if branches != CANONICAL_BRANCHES or tolerance not in (0, 1, 2):
        return None
    d = required_distance(tolerance)
    if objective == OBJECTIVE_TRIPS_FIRST and tolerance == 1:
        rows = _rows_to_valves(CANONICAL_TRIPS_ROW_INDEXES, branches)
        codes = signatures(CANONICAL_TRIPS_ROW_INDEXES, len(branches))
        dmin = min_pair_distance(codes)
        return Design(
            branches=tuple(branches), rows=rows, tolerance=tolerance,
            min_distance=dmin, objective=objective, trips=len(rows),
            outage_root_times=sum(len(r) for r in rows),
            code_kind="shortened-hamming-[6,3,3]-d3", proven_optimal=True,
            min_trips_reference=6, min_outage_reference=15,
            notes=("总趟数取信息论下界 6；在 6 单方案中停水根次最小为 24。",),
        )
    if objective == OBJECTIVE_OUTAGE_FIRST:
        row_idx = _canonical_outage_row_indexes(len(branches), tolerance)
        rows = _rows_to_valves(row_idx, branches)
        codes = signatures(row_idx, len(branches))
        return Design(
            branches=tuple(branches), rows=rows, tolerance=tolerance,
            min_distance=min_pair_distance(codes), objective=objective,
            trips=len(rows), outage_root_times=sum(len(r) for r in rows),
            code_kind="disjoint-dedicated-singleton-optimal-W", proven_optimal=True,
            min_trips_reference=hamming_sphere_lower_bound(len(branches), tolerance),
            min_outage_reference=sum(_minimal_weight_profile(len(branches), d)),
            notes=("停水根次取重量和下界；各阀组互不重叠，故每单只关一根。",),
        )
    if objective == OBJECTIVE_TRIPS_FIRST and tolerance == 0:
        # Plain binary coding: all 2^m patterns assigned to branches (n=8 -> 3).
        m = 3
        row_idx = tuple(
            tuple(i for i in range(n) if (i >> j) & 1) for j in range(m)
        )
        rows = _rows_to_valves(row_idx, branches)
        return Design(
            branches=branches, rows=rows, tolerance=0,
            min_distance=min_pair_distance(signatures(row_idx, n)),
            objective=objective, trips=m, outage_root_times=sum(len(r) for r in rows),
            code_kind="binary-all-patterns-d1", proven_optimal=True,
            min_trips_reference=m, min_outage_reference=7,
            notes=("无容错时 3 单即可区分 8 根；不能容忍报反。",),
        )
    return None


# ---------------------------------------------------------------------------
# Constrained exact search (used for non-canonical sizes and late forbidden
# combinations / replanning around already-claimed orders)
# ---------------------------------------------------------------------------


def _forbidden_index_sets(
    branches: Sequence[str], forbidden: Sequence[Sequence[str]] | None
) -> list[frozenset[int]]:
    index = {v: i for i, v in enumerate(branches)}
    result: list[frozenset[int]] = []
    for combo in forbidden or ():
        idxs = frozenset(index[v] for v in combo if v in index)
        # A combination naming a valve outside this plan can never be contained
        # in a plan row -> vacuous constraint.  A partially-known combo is NOT
        # reduced (the unknown member makes it vacuous as a whole).
        if all(v in index for v in combo):
            result.append(idxs)
    return result


def _legal_row_pool(n: int, forbidden_idx: Sequence[frozenset[int]]) -> list[frozenset[int]]:
    pool: list[frozenset[int]] = []
    for mask in range(1, 1 << n):
        row = frozenset(i for i in range(n) if (mask >> i) & 1)
        if all(not (bad <= row) for bad in forbidden_idx):
            pool.append(row)
    return pool


def _split_pairs(row: frozenset[int], n: int) -> tuple[int, ...]:
    ids = []
    for a in range(n):
        for b in range(a + 1, n):
            if (a in row) != (b in row):
                ids.append(pair_id(a, b, n))
    return tuple(ids)


def _dfs_multiset(
    n: int,
    distance: int,
    pool: Sequence[frozenset[int]],
    k: int,
    *,
    fixed_pair_sep: Sequence[int] | None = None,
    node_budget: int = 300_000,
) -> dict[str, Any]:
    """Pure-stdlib branch-and-bound fallback for :func:`search_multiset`."""
    p_count = pair_count(n)
    base_sep = tuple(fixed_pair_sep or (0,) * p_count)
    row_pairs = [_split_pairs(row, n) for row in pool]
    min_row_size = min((len(r) for r in pool), default=0)
    best_cost = 10**12
    best_indexes: list[int] | None = None
    nodes = 0
    proven = True

    def dfs(start: int, depth: int, chosen: list[int], cost: int, sep: tuple[int, ...]) -> None:
        nonlocal best_cost, best_indexes, nodes, proven
        nodes += 1
        if nodes > node_budget:
            proven = False
            return
        remaining = k - depth
        if depth == k:
            if all(sep[p] >= distance for p in range(p_count)) and cost < best_cost:
                best_cost = cost
                best_indexes = chosen[:]
            return
        # Pair-distance feasibility: each remaining row adds at most one split.
        for p in range(p_count):
            if sep[p] + remaining < distance:
                return
        # Cost branch-and-bound.
        if cost + remaining * min_row_size >= best_cost:
            return
        for j in range(start, len(pool)):
            add = len(pool[j])
            nsep = list(sep)
            for p in row_pairs[j]:
                nsep[p] += 1
            chosen.append(j)
            dfs(j, depth + 1, chosen, cost + add, tuple(nsep))
            chosen.pop()

    dfs(0, 0, [], 0, base_sep)
    if best_indexes is None:
        return {"rows": None, "cost": None, "nodes": nodes, "proven": False, "solver": "dfs"}
    rows = tuple(pool[j] for j in best_indexes)
    return {"rows": rows, "cost": sum(len(r) for r in rows), "nodes": nodes,
            "proven": proven, "solver": "dfs"}


def _milp_multiset(
    n: int,
    distance: int,
    pool: Sequence[frozenset[int]],
    k: int,
    *,
    fixed_pair_sep: Sequence[int] | None = None,
) -> dict[str, Any] | None:
    """Exact integer program over row multiplicities.

    Variables x_r = how many of the ``k`` orders use candidate row ``r``.
    Pair-distance constraints are linear in the split indicators; the
    objective minimises total closure root-times.  Returns ``None`` when
    scipy/HiGHS is unavailable or the solver fails.
    """
    try:
        import numpy as np
        from scipy.optimize import LinearConstraint, Bounds, milp
    except Exception:  # pragma: no cover - optional accelerator
        return None
    if not pool or k <= 0:
        return None
    p_count = pair_count(n)
    base_sep = tuple(fixed_pair_sep or (0,) * p_count)
    v_count = len(pool)
    split_matrix = np.zeros((p_count, v_count), dtype=float)
    cost_vec = np.array([len(r) for r in pool], dtype=float)
    for j, row in enumerate(pool):
        for p in _split_pairs(row, n):
            split_matrix[p, j] = 1.0
    pair_lower = np.array([max(0, distance - base_sep[p]) for p in range(p_count)], dtype=float)
    equality = np.ones((1, v_count), dtype=float)
    constraints = [
        LinearConstraint(split_matrix, pair_lower, np.full(p_count, np.inf)),
        LinearConstraint(equality, k, k),
    ]
    try:
        result = milp(
            c=cost_vec,
            integrality=np.ones(v_count),
            bounds=Bounds(lb=np.zeros(v_count), ub=np.full(v_count, k)),
            constraints=constraints,
            options={"time_limit": 15.0, "mip_rel_gap": 0.0},
        )
    except Exception:
        return None
    if not getattr(result, "success", False) or result.x is None:
        return {"rows": None, "cost": None, "nodes": 0, "proven": False, "solver": "milp-failed"}
    counts = [int(round(float(x))) for x in result.x]
    if sum(counts) != k or any(c < 0 for c in counts):
        return {"rows": None, "cost": None, "nodes": 0, "proven": False, "solver": "milp-bad"}
    rows: list[frozenset[int]] = []
    cost = 0
    for j, count in enumerate(counts):
        rows.extend([pool[j]] * count)
        cost += count * len(pool[j])
    if len(rows) != k:
        return {"rows": None, "cost": None, "nodes": 0, "proven": False, "solver": "milp-bad"}
    return {"rows": tuple(rows), "cost": cost, "nodes": 0, "proven": True, "solver": "milp"}


def search_multiset(
    n: int,
    distance: int,
    pool: Sequence[frozenset[int]],
    k: int,
    *,
    fixed_pair_sep: Sequence[int] | None = None,
    cost_offset: int = 0,
    node_budget: int = 300_000,
) -> dict[str, Any]:
    """Find the minimum-cost multiset of ``k`` rows from ``pool``.

    Rows are unordered coordinates (every order keeps its own number and the
    decoder aligns coordinates by order number); the result is canonicalised
    by the caller.  An exact MILP is used when scipy is available; otherwise
    a bounded branch-and-bound DFS runs.
    """
    milp_result = _milp_multiset(n, distance, pool, k, fixed_pair_sep=fixed_pair_sep)
    if milp_result is not None and milp_result["rows"] is not None:
        milp_result["cost"] = (milp_result["cost"] or 0) + cost_offset
        return milp_result
    dfs_result = _dfs_multiset(
        n, distance, pool, k,
        fixed_pair_sep=fixed_pair_sep, node_budget=node_budget,
    )
    if dfs_result["rows"] is not None:
        dfs_result["cost"] = (dfs_result["cost"] or 0) + cost_offset
    return dfs_result


def plan_design(
    branches: Sequence[str],
    *,
    tolerance: int = 1,
    objective: str = OBJECTIVE_TRIPS_FIRST,
    forbidden_combinations: Sequence[Sequence[str]] | None = None,
    node_budget: int = 300_000,
) -> Design:
    """Build the complete ordered trial-close set for ``branches``."""
    branches = tuple(branches)
    n = len(branches)
    if n < 2:
        raise TrialDomainError("branches_too_few", "至少需要两根支线才能定位唯一漏管。")
    if objective not in OBJECTIVES:
        raise TrialDomainError("bad_objective", f"objective 必须是 {OBJECTIVES} 之一。")
    d = required_distance(tolerance)
    forbidden_idx = _forbidden_index_sets(branches, forbidden_combinations)

    canonical = canonical_design(branches, tolerance, objective)
    if canonical is not None and not forbidden_idx:
        return canonical

    pool = _legal_row_pool(n, forbidden_idx)
    if not pool:
        raise TrialDomainError("no_legal_row", "禁关组合使所有阀组都不可关闭，无法排单。")

    if objective == OBJECTIVE_TRIPS_FIRST:
        lower_m = hamming_sphere_lower_bound(n, tolerance)
        max_m = max(lower_m, min(2 * n, lower_m + 6))
        last: dict[str, Any] | None = None
        for k in range(lower_m, max_m + 1):
            result = search_multiset(n, d, pool, k, node_budget=node_budget)
            last = result
            if result["rows"] is not None and result["proven"]:
                rows_idx = _canonicalize_rows(result["rows"])
                return _make_design(
                    branches, rows_idx, tolerance, objective,
                    code_kind="exact-search-trips-first", proven=True,
                    min_trips_reference=k,
                    min_outage_reference=_outage_reference(n, tolerance),
                )
        # Budget/exhaustion fallback: accept best found even if not proven.
        if last is not None and last["rows"] is not None:
            rows_idx = _canonicalize_rows(last["rows"])
            return _make_design(
                branches, rows_idx, tolerance, objective,
                code_kind="search-best-effort", proven=last["proven"],
                min_trips_reference=lower_m,
                min_outage_reference=_outage_reference(n, tolerance),
                notes=("搜索预算内未完成最优性证明，已返回可行方案。",),
            )
        raise TrialDomainError("design_infeasible", "在禁关组合约束下无法排出满足容错要求的试关单。")

    # outage_first: minimise W across row counts, then k.  The sparse
    # dedicated construction is the unconstrained optimum; with forbidden
    # constraints search k over a generous range and take (W, k).
    best: dict[str, Any] | None = None
    lower_k = hamming_sphere_lower_bound(n, tolerance)
    max_k = max(lower_k, 2 * n + d)
    for k in range(lower_k, max_k + 1):
        result = search_multiset(n, d, pool, k, node_budget=node_budget)
        if result["rows"] is None:
            continue
        candidate = (result["cost"], k, result)
        if best is None or (candidate[0], candidate[1]) < (best[0], best[1]):
            best = candidate
        if result["proven"] and result["cost"] == _outage_reference(n, tolerance) and not forbidden_idx:
            break
    if best is None:
        raise TrialDomainError("design_infeasible", "在禁关组合约束下无法排出满足容错要求的试关单。")
    _, k, result = best
    rows_idx = _canonicalize_rows(result["rows"])
    return _make_design(
        branches, rows_idx, tolerance, objective,
        code_kind="exact-search-outage-first", proven=bool(result["proven"]),
        min_trips_reference=hamming_sphere_lower_bound(n, tolerance),
        min_outage_reference=_outage_reference(n, tolerance),
    )


def _outage_reference(n: int, tolerance: int) -> int:
    return sum(_minimal_weight_profile(n, required_distance(tolerance)))


def _canonicalize_rows(rows: Sequence[frozenset[int]]) -> tuple[tuple[int, ...], ...]:
    """Sort the row multiset deterministically for stable order numbers."""
    return tuple(tuple(sorted(row)) for row in sorted(rows, key=lambda r: (len(r), sorted(r))))


def _make_design(
    branches: Sequence[str],
    rows_idx: Sequence[Iterable[int]],
    tolerance: int,
    objective: str,
    *,
    code_kind: str,
    proven: bool,
    min_trips_reference: int | None,
    min_outage_reference: int | None,
    notes: Sequence[str] = (),
) -> Design:
    rows_idx = tuple(tuple(r) for r in rows_idx)
    codes = signatures(rows_idx, len(branches))
    dmin = min_pair_distance(codes)
    required = required_distance(tolerance)
    if dmin < 1:
        raise TrialDomainError("design_degenerate", "排单未区分任何支线。")
    return Design(
        branches=tuple(branches),
        rows=_rows_to_valves(rows_idx, branches),
        tolerance=tolerance,
        min_distance=dmin,
        objective=objective,
        trips=len(rows_idx),
        outage_root_times=sum(len(r) for r in rows_idx),
        code_kind=code_kind,
        proven_optimal=proven and dmin >= required,
        min_trips_reference=min_trips_reference,
        min_outage_reference=min_outage_reference,
        notes=tuple(notes),
    )


# ---------------------------------------------------------------------------
# Late forbidden-combination replanning of the still-unclaimed orders
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Replanned:
    rows: tuple[tuple[str, ...], ...]       # new valve sets, aligned to pending seq
    min_distance: int
    tolerance_achieved: int
    outage_root_times_new: int
    proven: bool
    identifiable: bool


def replan_pending(
    branches: Sequence[str],
    *,
    tolerance: int,
    forbidden_combinations: Sequence[Sequence[str]] | None,
    fixed_rows: Sequence[Sequence[str]],
    pending_slots: int,
    node_budget: int = 400_000,
) -> Replanned:
    """Redesign only the unclaimed order slots.

    ``fixed_rows`` are the immutable coordinates of already-claimed orders
    (using read-back actual valves when available, otherwise the issued set).
    Returns new sets for the ``pending_slots`` remaining orders.  The combined
    code must stay identifiable (distance >= 1); the requested one-reversal
    distance (>= 2*tolerance+1) is targeted first and relaxed only if the
    constraints make it impossible.  The caller decides whether to issue.
    """
    branches = tuple(branches)
    n = len(branches)
    index = {v: i for i, v in enumerate(branches)}
    forbidden_idx = _forbidden_index_sets(branches, forbidden_combinations)
    pool = _legal_row_pool(n, forbidden_idx)
    if pending_slots <= 0:
        codes = signatures([[index[v] for v in row if v in index] for row in fixed_rows], n)
        dmin = min_pair_distance(codes)
        return Replanned((), dmin, tolerance if dmin >= required_distance(tolerance) else max(0, (dmin - 1) // 2),
                         0, True, dmin >= 1)

    fixed_idx = [[index[v] for v in row if v in index] for row in fixed_rows]
    fixed_codes = signatures(fixed_idx, n)
    fixed_sep = [0] * pair_count(n)
    for a in range(n):
        for b in range(a + 1, n):
            fixed_sep[pair_id(a, b, n)] = hamming(fixed_codes[a], fixed_codes[b])

    target_tolerance = tolerance
    last_feasible: dict[str, Any] | None = None
    while target_tolerance >= 0:
        d = required_distance(target_tolerance)
        result = search_multiset(
            n, d, pool, pending_slots,
            fixed_pair_sep=fixed_sep, node_budget=node_budget,
        )
        if result["rows"] is not None:
            rows_idx = _canonicalize_rows(result["rows"])
            combined = list(fixed_idx) + [list(r) for r in rows_idx]
            dmin = min_pair_distance(signatures(combined, n))
            achieved = max(0, (dmin - 1) // 2) if dmin >= 1 else 0
            rows_valves = _rows_to_valves(rows_idx, branches)
            return Replanned(
                rows=rows_valves,
                min_distance=dmin,
                tolerance_achieved=min(target_tolerance, achieved),
                outage_root_times_new=sum(len(r) for r in rows_valves),
                proven=bool(result["proven"]),
                identifiable=dmin >= 1,
            )
        target_tolerance -= 1
    return Replanned((), 0, -1, 0, False, False)


# ---------------------------------------------------------------------------
# Receipt decoding: one reversed report is correctable
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DecodeResult:
    status: str  # identified | identified_with_reversal | ambiguous | contradictory | incomplete
    leak_valve: str | None
    leak_index: int | None
    min_distance: int
    tolerance: int
    candidates: tuple[dict[str, Any], ...]
    corrections: tuple[dict[str, Any], ...]
    missing_orders: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "leak_valve": self.leak_valve,
            "leak_index": self.leak_index,
            "min_distance": self.min_distance,
            "tolerance": self.tolerance,
            "candidates": list(self.candidates),
            "corrections": list(self.corrections),
            "missing_orders": list(self.missing_orders),
        }


def decode_receipts(
    branches: Sequence[str],
    rows: Sequence[Sequence[str]],
    dropped: Sequence[bool],
    order_nos: Sequence[str] | None = None,
    *,
    tolerance: int = 1,
    expected_order_count: int | None = None,
    all_order_nos: Sequence[str] | None = None,
) -> DecodeResult:
    """Decode the leak from return receipts.

    ``rows[j]`` is the ACTUAL closed valve set read back on order j (the
    receipt's 实关阀号); ``dropped[j]`` is the reported master-meter result.
    The observation vector is compared against every branch signature using
    nearest-codeword decoding with at most ``tolerance`` reversed reports.
    """
    branches = tuple(branches)
    n = len(branches)
    index = {v: i for i, v in enumerate(branches)}
    if len(rows) != len(dropped):
        raise TrialDomainError("receipt_shape", "回单阀组与表计结果数量不一致。")
    m = len(rows)
    order_nos = tuple(order_nos or (f"O{j + 1:02d}" for j in range(m)))
    if len(order_nos) != m:
        raise TrialDomainError("receipt_shape", "单号数量与回单数不一致。")

    idx_rows = []
    for row in rows:
        idx_rows.append([index[v] for v in row if v in index])
    codes = signatures(idx_rows, n)
    observed = 0
    for j, fell in enumerate(dropped):
        if fell:
            observed |= 1 << j

    distances = sorted(
        (hamming(observed, codes[b]), b) for b in range(n)
    )
    best_d, best_b = distances[0]
    required = required_distance(tolerance)

    missing: tuple[str, ...] = ()
    if all_order_nos is not None and expected_order_count is not None:
        received = set(order_nos)
        missing = tuple(no for no in all_order_nos if no not in received)
        if missing:
            return DecodeResult(
                status="awaiting_receipts", leak_valve=None, leak_index=None,
                min_distance=best_d, tolerance=tolerance,
                candidates=tuple({"valve": branches[b], "distance": d} for d, b in distances[:3]),
                corrections=(), missing_orders=missing,
            )

    if best_d > tolerance:
        return DecodeResult(
            status="contradictory", leak_valve=None, leak_index=None,
            min_distance=best_d, tolerance=tolerance,
            candidates=tuple({"valve": branches[b], "distance": d} for d, b in distances[:3]),
            corrections=(), missing_orders=missing,
        )

    nearest = [(d, b) for d, b in distances if d == best_d]
    if len(nearest) > 1:
        return DecodeResult(
            status="ambiguous", leak_valve=None, leak_index=None,
            min_distance=best_d, tolerance=tolerance,
            candidates=tuple({"valve": branches[b], "distance": d} for d, b in nearest),
            corrections=(), missing_orders=missing,
        )

    corrections: list[dict[str, Any]] = []
    if best_d == 1:
        code = codes[best_b]
        for j in range(m):
            obs_bit = (observed >> j) & 1
            exp_bit = (code >> j) & 1
            if obs_bit != exp_bit:
                corrections.append({
                    "order_no": order_nos[j],
                    "seq": j + 1,
                    "reported_dropped": bool(obs_bit),
                    "expected_dropped": bool(exp_bit),
                    "kind": "reversed_report",
                    "detail": "该单表计回传与回读阀组的编码预期相反，按整套回单编码校正。",
                })
    status = "identified" if best_d == 0 else "identified_with_reversal"
    return DecodeResult(
        status=status,
        leak_valve=branches[best_b],
        leak_index=best_b,
        min_distance=best_d,
        tolerance=tolerance,
        candidates=tuple({"valve": branches[b], "distance": d} for d, b in distances[:3]),
        corrections=tuple(corrections),
        missing_orders=missing,
    )


# ---------------------------------------------------------------------------
# Deterministic field simulator (tests / demo / dry runs)
# ---------------------------------------------------------------------------


def simulate_receipts(
    design: Design | Sequence[Sequence[str]],
    leak_valve: str | int,
    *,
    flip_order: int | str | None = None,
    meter_before: float = 12.5,
    meter_after_drop: float = 11.2,
) -> list[dict[str, Any]]:
    """Generate receipt payloads for a hypothetical leak.

    ``flip_order`` is a zero-based row index or an order number prefix? Here
    it is a zero-based row index to invert (the "一次报反" scenario).
    """
    if isinstance(design, Design):
        rows = design.rows
        branches = design.branches
        order_nos = [f"TCO-DEMO-{j + 1:02d}" for j in range(len(rows))]
    else:
        rows = tuple(tuple(r) for r in design)
        branches = CANONICAL_BRANCHES
        order_nos = [f"TCO-DEMO-{j + 1:02d}" for j in range(len(rows))]
    leak = leak_valve if isinstance(leak_valve, str) else branches[leak_valve]
    receipts = []
    for j, row in enumerate(rows):
        truth = leak in row
        reported = truth
        if flip_order is not None and j == int(flip_order):
            reported = not reported
        receipts.append({
            "order_no": order_nos[j],
            "actual_closed_valves": list(row),
            "meter_dropped": reported,
            "meter_before": meter_before,
            "meter_after": meter_after_drop if truth else meter_before,
            "report_note": "模拟回单",
        })
    return receipts


# ---------------------------------------------------------------------------
# Convenience aliases for callers that prefer the Chinese-workflow vocabulary
# ---------------------------------------------------------------------------

plan_trial_orders = plan_design
build_trial_plan = plan_design
generate_trial_set = plan_design
identify_leak = decode_receipts
decode_return_receipts = decode_receipts
calibrate_blind_tests = calibrate_blind


def solve_trial_workflow(
    branches: Sequence[str] = CANONICAL_BRANCHES,
    *,
    tolerance: int = 1,
    objective: str = OBJECTIVE_TRIPS_FIRST,
    forbidden_combinations: Sequence[Sequence[str]] | None = None,
) -> dict[str, Any]:
    """One-call entry point returning the full serialisable plan design."""
    design = plan_design(
        branches, tolerance=tolerance, objective=objective,
        forbidden_combinations=forbidden_combinations,
    )
    return design.to_dict()
