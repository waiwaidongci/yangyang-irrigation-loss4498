"""Idempotent demo fixtures for the 试关单 workflow.

Creates the eight identical-reading greenway branches (GV-01..GV-08), the
eight rotated-leak blind tests whose calibrated confidence is 0.94125
(“九成多”), and one complete trips-first trial plan (6 orders, 24 closure
root-times, d=3 code) ready to claim one by one.
"""
from src.database import pool
from src.domain.trial import (
    CANONICAL_BLIND_ROUNDS,
    CANONICAL_BLIND_SESSION_NO,
    CANONICAL_BRANCHES,
)
from src.models import trial as models
from src.models import users
from src.schemas.trial import BlindRoundIn, BlindSessionCreate, TrialPlanCreate
from src.services import trial as service

DEMO_PLAN_NAME = "绿道w32八支线试关单示范"
BRANCH_NAMES = {f"GV-{i:02d}": f"绿道支线{i:02d}" for i in range(1, 9)}


def seed_trial_demo() -> dict:
    with pool.connection() as conn:
        analyst = users.by_username(conn, "analyst")
        actor_id = analyst["id"] if analyst else None
        for valve_no in CANONICAL_BRANCHES:
            models.upsert_branch(
                conn, valve_no, BRANCH_NAMES[valve_no], "greenway-w32", 12.000
            )
        blind_exists = models.get_blind_session(conn, session_no=CANONICAL_BLIND_SESSION_NO) is not None
        plan_exists = conn.execute(
            "SELECT 1 FROM trial_plans WHERE name=%s", (DEMO_PLAN_NAME,)
        ).fetchone() is not None

    if actor_id is None:
        return {"branches": len(CANONICAL_BRANCHES), "seeded": False,
                "reason": "analyst user missing"}

    if not blind_exists:
        rounds = [BlindRoundIn(**round_) for round_ in CANONICAL_BLIND_ROUNDS]
        service.create_blind_session(
            BlindSessionCreate(
                name="绿道w32 八场轮流开漏盲测",
                session_no=CANONICAL_BLIND_SESSION_NO,
                rounds=rounds,
            ),
            actor_id,
        )

    if not plan_exists:
        plan = service.create_plan(
            TrialPlanCreate(name=DEMO_PLAN_NAME, objective="trips_first"),
            actor_id,
        )
        return {
            "branches": len(CANONICAL_BRANCHES),
            "blind_session": CANONICAL_BLIND_SESSION_NO,
            "plan_no": plan["plan_no"],
            "orders": len(plan["orders"]),
            "trips": plan["trips"],
            "outage_root_times": plan["outage_root_times"],
        }
    return {"branches": len(CANONICAL_BRANCHES), "blind_session": "present",
            "plan": "present"}


if __name__ == "__main__":
    import json

    pool.open(wait=True)
    try:
        print(json.dumps(seed_trial_demo(), ensure_ascii=False))
    finally:
        pool.close()
