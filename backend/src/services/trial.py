"""Business orchestration for the 试关单 handover extension.

Concurrency model
-----------------
Every mutation of a plan takes the plan row ``FOR UPDATE`` first and then the
order row(s).  A late forbidden-combination record therefore serialises with
order claiming:

* claim wins the plan lock first -> the order is frozen as ``claimed`` with
  its issued valve set; the later forbidden replan only touches ``planned``
  orders, and the claimed order is closed out by original order number with
  its read-back actual valves and restored water;
* forbidden record wins first -> all still-planned orders are redesigned to
  avoid the combinations and remain decodable before they are claimable.
"""
from datetime import datetime, timezone
from uuid import uuid4

from src.database import pool
from src.domain import trial
from src.errors import Problem
from src.models import audit, trial as models


_HTTP_BY_DOMAIN_CODE = {
    "blind_rounds_empty": 422,
    "blind_score_range": 422,
    "blind_confidence_missing": 422,
    "blind_confidence_below_threshold": 422,
    "confidence_mismatch": 422,
    "branches_too_few": 422,
    "bad_objective": 422,
    "receipt_shape": 422,
    "design_infeasible": 409,
    "no_legal_row": 409,
    "design_degenerate": 409,
}


def _problem(exc: trial.TrialDomainError) -> Problem:
    return Problem(_HTTP_BY_DOMAIN_CODE.get(exc.code, 422), exc.code, exc.detail)


def _clean(value):
    """Convert psycopg Decimal values to float for response validation."""
    from decimal import Decimal

    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    return value


def _order_dict(row, plan_no: str | None = None) -> dict:
    data = dict(row)
    if plan_no is not None:
        data["plan_no"] = plan_no
    return _clean(data)


def _blind_dict(row) -> dict:
    return _clean(dict(row))


def _optimization_payload(design: trial.Design) -> dict:
    return {
        "objective": design.objective,
        "code_kind": design.code_kind,
        "proven_optimal": design.proven_optimal,
        "trips": design.trips,
        "outage_root_times": design.outage_root_times,
        "min_trips_reference": design.min_trips_reference,
        "min_outage_reference": design.min_outage_reference,
        "trips_optimal": bool(
            design.proven_optimal
            and design.objective == trial.OBJECTIVE_TRIPS_FIRST
            and design.min_trips_reference == design.trips
        ),
        "outage_optimal": bool(
            design.proven_optimal
            and design.objective == trial.OBJECTIVE_OUTAGE_FIRST
            and design.min_outage_reference == design.outage_root_times
        ),
        "notes": list(design.notes),
    }


def _resolution_dict(plan_row, orders: list[dict]) -> dict:
    ordered = sorted(orders, key=lambda o: o["seq"])
    total = len(ordered)
    received = [o for o in ordered if o["receipt"] is not None]
    base = {
        "plan_no": plan_row["plan_no"],
        "receipts_count": len(received),
        "orders_count": total,
    }
    if len(received) < total:
        received_nos = {o["order_no"] for o in received}
        missing = [o["order_no"] for o in ordered if o["order_no"] not in received_nos]
        result = trial.DecodeResult(
            status="awaiting_receipts", leak_valve=None, leak_index=None,
            min_distance=0, tolerance=plan_row["tolerance"], candidates=(),
            corrections=(), missing_orders=tuple(missing),
        ).to_dict()
        return {**result, **base}
    rows = [list(o["actual_valves"] or o["planned_valves"]) for o in ordered]
    dropped = [bool(o["meter_dropped"]) for o in ordered]
    nos = [o["order_no"] for o in ordered]
    result = trial.decode_receipts(
        plan_row["branches"], rows, dropped, nos,
        tolerance=plan_row["tolerance"],
    )
    return {**result.to_dict(), **base}


def _plan_dict(plan_row, orders: list[dict] | None = None, resolution: dict | None = None) -> dict:
    data = _clean(dict(plan_row))
    data["orders"] = [_order_dict(o) for o in (orders or [])]
    data["resolution"] = resolution
    return data


# ---------------------------------------------------------------------------
# Read models
# ---------------------------------------------------------------------------


def list_branches() -> list[dict]:
    with pool.connection() as conn:
        return [_clean(dict(r)) for r in models.list_branches(conn)]


def list_blind_sessions(limit: int, offset: int) -> list[dict]:
    with pool.connection() as conn:
        return [_blind_dict(r) for r in models.list_blind_sessions(conn, limit, offset)]


def create_blind_session(data, actor_id) -> dict:
    rounds = [r.model_dump() for r in data.rounds]
    try:
        calibration = trial.calibrate_blind(rounds)
        trial.require_blind_confidence(calibration, None)
    except trial.TrialDomainError as exc:
        raise _problem(exc) from None
    session_no = data.session_no or f"BLIND-{uuid4().hex[:10].upper()}"
    with pool.connection() as conn:
        row = models.insert_blind_session(
            conn, session_no=session_no, name=data.name, rounds=rounds,
            calibration=calibration, actor_id=actor_id,
        )
        audit.record(conn, actor_id, "trial.blind_recorded", session_no,
                     {"round_count": calibration["round_count"],
                      "confidence": calibration["confidence"]})
    return _blind_dict(row)


def list_plans(limit: int, offset: int) -> list[dict]:
    with pool.connection() as conn:
        return [_plan_dict(r) for r in models.list_plans(conn, limit, offset)]


def get_plan(plan_no: str, with_resolution: bool = True) -> dict:
    with pool.connection() as conn:
        plan = models.get_plan(conn, plan_no=plan_no)
        if plan is None:
            raise Problem(404, "plan_missing", f"试关单整套计划 {plan_no} 不存在。")
        orders = models.list_orders(conn, plan["id"])
        resolution = _resolution_dict(plan, orders) if with_resolution else None
        return _plan_dict(plan, orders, resolution)


def get_order(order_no: str) -> dict:
    with pool.connection() as conn:
        row = conn.execute(
            """SELECT o.*, p.plan_no AS plan_no
               FROM trial_orders o JOIN trial_plans p ON p.id = o.plan_id
               WHERE o.order_no=%s""",
            (order_no,),
        ).fetchone()
    if row is None:
        raise Problem(404, "order_missing", f"查无单号 {order_no}。")
    return _order_dict(row, row["plan_no"])


def list_all_orders(limit: int, offset: int, plan_no: str | None = None) -> list[dict]:
    with pool.connection() as conn:
        if plan_no is not None and models.get_plan(conn, plan_no=plan_no) is None:
            raise Problem(404, "plan_missing", f"计划 {plan_no} 不存在。")
        return [_order_dict(r, r.get("plan_no"))
                for r in models.list_all_orders(conn, limit, offset, plan_no)]


def list_forbidden(limit: int, offset: int, plan_no: str | None = None) -> list[dict]:
    with pool.connection() as conn:
        plan_id = None
        if plan_no:
            plan = models.get_plan(conn, plan_no=plan_no)
            if plan is None:
                raise Problem(404, "plan_missing", f"计划 {plan_no} 不存在。")
            plan_id = plan["id"]
        return [_clean(dict(r)) for r in models.list_forbidden(conn, plan_id, limit, offset)]


# ---------------------------------------------------------------------------
# Plan creation
# ---------------------------------------------------------------------------


def create_plan(data, actor_id) -> dict:
    branches = list(data.branches or trial.CANONICAL_BRANCHES)
    if len(set(branches)) != len(branches):
        raise Problem(422, "duplicate_branch", "支线阀号在整套计划中必须唯一。")
    name = data.name or f"试关单整套-{uuid4().hex[:8].upper()}"

    with pool.connection() as conn:
        blind_session_id = data.blind_session_id
        calibration: dict
        if data.blind_rounds is not None:
            rounds = [r.model_dump() for r in data.blind_rounds]
            try:
                calibration = trial.calibrate_blind(rounds)
                confidence = trial.require_blind_confidence(calibration, data.pre_trial_confidence)
            except trial.TrialDomainError as exc:
                raise _problem(exc) from None
            session = models.insert_blind_session(
                conn,
                session_no=f"BLIND-{uuid4().hex[:10].upper()}",
                name=f"{name}-八场盲测校准", rounds=rounds,
                calibration=calibration, actor_id=actor_id,
            )
            blind_session_id = session["id"]
        elif blind_session_id is not None:
            session = models.get_blind_session(conn, session_id=blind_session_id)
            if session is None:
                raise Problem(404, "blind_session_missing", "引用的盲测记录不存在。")
            calibration = session["calibration"]
            try:
                confidence = trial.require_blind_confidence(calibration, data.pre_trial_confidence)
            except trial.TrialDomainError as exc:
                raise _problem(exc) from None
        else:
            session = models.get_blind_session(conn, session_no=trial.CANONICAL_BLIND_SESSION_NO)
            if session is not None:
                calibration = session["calibration"]
                blind_session_id = session["id"]
            else:
                calibration = trial.calibrate_blind(trial.CANONICAL_BLIND_ROUNDS)
                try:
                    confidence = trial.require_blind_confidence(calibration, data.pre_trial_confidence)
                except trial.TrialDomainError as exc:
                    raise _problem(exc) from None
                session = models.insert_blind_session(
                    conn, session_no=trial.CANONICAL_BLIND_SESSION_NO,
                    name="绿道 w32 八场轮流开漏盲测",
                    rounds=list(trial.CANONICAL_BLIND_ROUNDS),
                    calibration=calibration, actor_id=actor_id,
                )
                blind_session_id = session["id"]
            if data.pre_trial_confidence is not None:
                try:
                    confidence = trial.require_blind_confidence(calibration, data.pre_trial_confidence)
                except trial.TrialDomainError as exc:
                    raise _problem(exc) from None
            else:
                confidence = round(float(calibration["confidence"]), 4)

        try:
            design = trial.plan_design(
                branches,
                tolerance=data.tolerance,
                objective=data.objective,
                forbidden_combinations=data.forbidden_combinations or [],
            )
        except trial.TrialDomainError as exc:
            raise _problem(exc) from None

        optimization = _optimization_payload(design)
        plan_no = models.next_plan_no(conn)
        plan = models.insert_plan(
            conn,
            plan_no=plan_no, name=name, branches=branches,
            dataset_id=data.dataset_id, blind_session_id=blind_session_id,
            calibration=calibration, confidence=confidence,
            tolerance=design.tolerance, min_distance=design.min_distance,
            objective=design.objective, design_code=design.code_kind,
            trips=design.trips, outage_root_times=design.outage_root_times,
            min_trips_reference=design.min_trips_reference,
            min_outage_reference=design.min_outage_reference,
            trips_optimal=optimization["trips_optimal"],
            outage_optimal=optimization["outage_optimal"],
            optimization=optimization, actor_id=actor_id,
        )
        for seq, valve_row in enumerate(design.rows, start=1):
            models.insert_order(
                conn, plan_id=plan["id"], order_no=models.next_order_no(conn),
                seq=seq, title=f"试关单 {seq:02d}/{design.trips:02d}",
                planned_valves=list(valve_row),
            )
        audit.record(
            conn, actor_id, "trial.plan_created", plan_no,
            {"objective": design.objective, "trips": design.trips,
             "outage_root_times": design.outage_root_times,
             "min_distance": design.min_distance,
             "confidence": confidence, "forbidden": data.forbidden_combinations or []},
        )
        plan_row = models.get_plan(conn, plan_id=plan["id"])
        orders = models.list_orders(conn, plan["id"])
        result = _plan_dict(plan_row, orders, resolution=None)
    return result


# ---------------------------------------------------------------------------
# Claim / receipt / restore
# ---------------------------------------------------------------------------


def claim_order(order_no: str, data, user: dict) -> dict:
    claimant = data.claimant_name or data.crew or user.get("username") or "值班员"
    with pool.connection() as conn:
        ref = models.get_order(conn, order_no)
        if ref is None:
            raise Problem(404, "order_missing", f"查无单号 {order_no}。")
        # Consistent lock order: plan row first, then the order row.
        plan = models.get_plan(conn, plan_id=ref["plan_id"], lock=True)
        order = models.get_order(conn, order_no, lock=True)
        if order["state"] == "blocked":
            raise Problem(409, "order_blocked",
                           "该单因晚到禁关组合重排后无法保证认漏，已冻结，不得领取。")
        if order["state"] != "planned":
            raise Problem(409, "order_not_claimable",
                           f"单号 {order_no} 当前状态为 {order['state']}，不能重复领取。")
        combos = [r["valves"] for r in models.list_forbidden(conn, plan_id=plan["id"])]
        forbidden_idx = trial._forbidden_index_sets(plan["branches"], combos)
        row_idx = frozenset(plan["branches"].index(v) for v in order["planned_valves"]
                            if v in plan["branches"])
        if any(bad <= row_idx for bad in forbidden_idx):
            raise Problem(409, "forbidden_combo_conflict",
                           f"单号 {order_no} 的阀组命中现行禁关组合，等待重排后再领。")
        updated = models.claim_order(conn, order["id"], user["id"], str(claimant))
        if updated is None:  # pragma: no cover - row lock makes this defensive
            raise Problem(409, "order_not_claimable", "领取竞争失败，请刷新单号状态。")
        audit.record(conn, user["id"], "trial.order_claimed", order_no,
                     {"seq": order["seq"], "claimant": str(claimant),
                      "issued_valves": order["planned_valves"]})
        fresh = models.get_order(conn, order_no)
        return _order_dict(fresh, plan["plan_no"])


def submit_receipt(order_no: str, data, user: dict) -> dict:
    with pool.connection() as conn:
        ref = models.get_order(conn, order_no)
        if ref is None:
            raise Problem(404, "order_missing", f"查无单号 {order_no}。")
        plan = models.get_plan(conn, plan_id=ref["plan_id"], lock=True)
        order = models.get_order(conn, order_no, lock=True)
        if order["state"] != "claimed":
            raise Problem(409, "receipt_state_invalid",
                           f"单号 {order_no} 状态为 {order['state']}；仅已领取未回单的单可提交回单。")
        branches = list(plan["branches"])
        unplanned = [v for v in data.actual_closed_valves if v not in branches]
        payload = {
            "meter_dropped": data.meter_dropped,
            "actual_closed_valves": list(data.actual_closed_valves),
            "meter_before": data.meter_before,
            "meter_after": data.meter_after,
            "note": data.note,
            "submitted_by": user.get("username"),
        }
        models.insert_receipt(
            conn, order=order, payload=payload, meter_dropped=data.meter_dropped,
            actual_valves=list(data.actual_closed_valves), actor_id=user["id"],
        )
        updated = models.apply_receipt(
            conn, order["id"], receipt=payload, meter_dropped=data.meter_dropped,
            actual_valves=list(data.actual_closed_valves), note=data.note,
            restore=data.restore,
        )
        audit.record(
            conn, user["id"], "trial.receipt_submitted", order_no,
            {"meter_dropped": data.meter_dropped,
             "actual_closed_valves": list(data.actual_closed_valves),
             "restored": data.restore},
        )
        if data.restore:
            audit.record(conn, user["id"], "trial.water_restored", order_no,
                         {"restored_valves": list(data.actual_closed_valves),
                          "rule": "按原单号回读实关阀号复水"})
        orders = models.list_orders(conn, plan["id"])
        resolution = _resolution_dict(plan, orders)
        if resolution["status"] in ("identified", "identified_with_reversal"):
            conclusion = {
                "status": resolution["status"],
                "leak_valve": resolution["leak_valve"],
                "corrections": resolution["corrections"],
                "resolved_at": datetime.now(timezone.utc).isoformat(),
                "method": "receipt-code-decoding-d3",
            }
            models.set_plan_state(conn, plan["id"], "completed", conclusion=conclusion)
            audit.record(conn, user["id"], "trial.plan_resolved", plan["plan_no"],
                         {"leak_valve": resolution["leak_valve"],
                          "status": resolution["status"],
                          "corrections": len(resolution["corrections"])})
        fresh = models.get_order(conn, order_no)
        return {
            "order": _order_dict(fresh, plan["plan_no"]),
            "resolution": resolution,
            "unplanned_valves": unplanned,
        }


def restore_order(order_no: str, data, user: dict) -> dict:
    with pool.connection() as conn:
        ref = models.get_order(conn, order_no)
        if ref is None:
            raise Problem(404, "order_missing", f"查无单号 {order_no}。")
        plan = models.get_plan(conn, plan_id=ref["plan_id"], lock=True)
        order = models.get_order(conn, order_no, lock=True)
        valves = order["actual_valves"]
        if not valves:
            raise Problem(409, "no_readback",
                           f"单号 {order_no} 尚无回单实关阀号，不能按原单号复水。")
        note = data.note or "值班员按原单号回读实关阀号复水"
        updated = models.mark_restored(conn, order["id"], list(valves), note)
        audit.record(conn, user["id"], "trial.water_restored", order_no,
                     {"restored_valves": list(valves), "rule": "按原单号回读实关阀号复水"})
        return _order_dict(updated, plan["plan_no"])


def resolve_plan(plan_no: str, user: dict) -> dict:
    with pool.connection() as conn:
        plan = models.get_plan(conn, plan_no=plan_no, lock=True)
        if plan is None:
            raise Problem(404, "plan_missing", f"计划 {plan_no} 不存在。")
        orders = models.list_orders(conn, plan["id"])
        resolution = _resolution_dict(plan, orders)
        if resolution["status"] in ("identified", "identified_with_reversal"):
            conclusion = {
                "status": resolution["status"],
                "leak_valve": resolution["leak_valve"],
                "corrections": resolution["corrections"],
                "resolved_at": datetime.now(timezone.utc).isoformat(),
                "method": "receipt-code-decoding-d3",
            }
            models.set_plan_state(conn, plan["id"], "completed", conclusion=conclusion)
            audit.record(conn, user["id"], "trial.plan_resolved", plan_no,
                         {"leak_valve": resolution["leak_valve"],
                          "status": resolution["status"]})
        return resolution


# ---------------------------------------------------------------------------
# Late forbidden-combination records + concurrent replanning
# ---------------------------------------------------------------------------


def add_forbidden(data, user: dict) -> dict:
    combo = list(dict.fromkeys(data.valves))
    combo_key = "|".join(sorted(combo))
    arrived_at = data.arrived_at or datetime.now(timezone.utc)
    replan_summaries: list[dict] = []
    infeasible: list[dict] = []
    named_plan_no = data.plan_no

    with pool.connection() as conn:
        target_plans = models.list_target_plans(conn, named_plan_no)
        if named_plan_no and not target_plans:
            raise Problem(404, "plan_missing", f"计划 {named_plan_no} 不存在。")
        named_plan_id = target_plans[0]["id"] if named_plan_no and target_plans else None
        record_no = models.next_forbidden_no(conn)
        record = models.insert_forbidden(
            conn, record_no=record_no, plan_id=named_plan_id, valves=combo,
            combo_key=combo_key, reason=data.reason, source=data.source,
            arrived_at=arrived_at, actor_id=user["id"],
        )

        for plan in target_plans:
            locked = models.get_plan(conn, plan_id=plan["id"], lock=True)
            orders = models.list_orders(conn, plan["id"])
            pending = sorted((o for o in orders if o["state"] == "planned"),
                             key=lambda o: o["seq"])
            if not pending:
                replan_summaries.append({
                    "plan_no": locked["plan_no"], "status": "no_pending_orders",
                    "replanned_orders": [], "pending_count": 0,
                })
                continue

            all_records = models.list_forbidden(conn, plan_id=plan["id"])
            combos = [list(r["valves"]) for r in all_records]
            fixed_rows: list[list[str]] = []
            fixed_count = 0
            for o in sorted(orders, key=lambda o: o["seq"]):
                if o["state"] == "planned":
                    continue
                fixed_count += 1
                fixed_rows.append(list(o["actual_valves"] or o["issued_valves"]
                                       or o["planned_valves"] or []))

            try:
                replanned = trial.replan_pending(
                    list(locked["branches"]),
                    tolerance=int(locked["tolerance"]),
                    forbidden_combinations=combos,
                    fixed_rows=fixed_rows,
                    pending_slots=len(pending),
                )
            except trial.TrialDomainError as exc:
                replanned = None
                domain_error = exc
            else:
                domain_error = None

            if replanned is None or not replanned.identifiable:
                detail = (getattr(domain_error, "detail", None)
                          or "约束下无法保证整套回单仍能认准唯一漏管。")
                code = getattr(domain_error, "code", "replan_infeasible")
                models.block_pending_orders(conn, plan["id"])
                models.set_plan_state(conn, plan["id"], "blocked")
                infeasible.append({
                    "plan_no": locked["plan_no"], "code": code, "detail": detail,
                    "blocked_order_nos": [o["order_no"] for o in pending],
                })
                replan_summaries.append({
                    "plan_no": locked["plan_no"], "status": "infeasible",
                    "pending_count": len(pending),
                    "blocked_order_nos": [o["order_no"] for o in pending],
                })
                audit.record(conn, user["id"], "trial.forbidden_blocked",
                             locked["plan_no"],
                             {"record_no": record_no, "code": code,
                              "blocked": [o["order_no"] for o in pending]})
                continue

            replaced = []
            for order, new_row in zip(pending, replanned.rows):
                models.replace_planned_valves(conn, order["id"], list(new_row))
                replaced.append({
                    "order_no": order["order_no"], "seq": order["seq"],
                    "planned_valves": list(new_row),
                })
            models.set_plan_state(conn, plan["id"], "active")
            replan_summaries.append({
                "plan_no": locked["plan_no"], "status": "applied",
                "min_distance": replanned.min_distance,
                "tolerance_achieved": replanned.tolerance_achieved,
                "new_outage_root_times": replanned.outage_root_times_new,
                "solver": "milp-exact",
                "pending_count": len(pending),
                "replanned_orders": replaced,
            })
            audit.record(
                conn, user["id"], "trial.forbidden_replanned", locked["plan_no"],
                {"record_no": record_no,
                 "orders": [r["order_no"] for r in replaced],
                 "min_distance": replanned.min_distance,
                 "tolerance_achieved": replanned.tolerance_achieved},
            )

        final_status = "infeasible" if infeasible else "applied"
        aggregate = {"plans": replan_summaries, "infeasible": infeasible}
        record = models.update_forbidden_result(
            conn, record["id"], final_status, aggregate
        )
        audit.record(conn, user["id"], "trial.forbidden_recorded", record_no,
                     {"valves": combo, "status": final_status,
                      "plans": [s["plan_no"] for s in replan_summaries]})
        record_dict = _clean(dict(record))

    result = {"record": record_dict, "replans": replan_summaries,
              "infeasible": infeasible}
    if named_plan_no and infeasible:
        bad = next((i for i in infeasible if i["plan_no"] == named_plan_no), infeasible[0])
        raise Problem(409, bad["code"] or "replan_infeasible",
                      f"禁关组合记录已留存，但余单无法避开组合并认漏，已冻结：{bad['detail']}")
    return result
