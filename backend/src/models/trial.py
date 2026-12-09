"""PostgreSQL access for the 试关单 workflow.

All functions operate on a caller-managed connection/transaction so that the
claim-vs-forbidden arrival race is serialised with ``SELECT ... FOR UPDATE``
on the plan row (always locked before order rows).
"""
from uuid import uuid4

from psycopg.types.json import Jsonb


# ---------------------------------------------------------------------------
# Numbering
# ---------------------------------------------------------------------------


def next_plan_no(conn) -> str:
    value = conn.execute("SELECT nextval('trial_plan_no_seq') AS n").fetchone()["n"]
    return f"TPL-{value:06d}"


def next_order_no(conn) -> str:
    value = conn.execute("SELECT nextval('trial_order_no_seq') AS n").fetchone()["n"]
    return f"TCO-{value:06d}"


def next_forbidden_no(conn) -> str:
    value = conn.execute("SELECT nextval('trial_forbidden_no_seq') AS n").fetchone()["n"]
    return f"FB-{value:06d}"


# ---------------------------------------------------------------------------
# Valve roster / blind sessions
# ---------------------------------------------------------------------------


def upsert_branch(conn, valve_no, branch_name, zone, meter_reading) -> None:
    conn.execute(
        """INSERT INTO valve_branches(valve_no, branch_name, zone, meter_reading)
           VALUES (%s,%s,%s,%s)
           ON CONFLICT (valve_no) DO UPDATE SET
             branch_name=EXCLUDED.branch_name, zone=EXCLUDED.zone,
             meter_reading=EXCLUDED.meter_reading""",
        (valve_no, branch_name, zone, meter_reading),
    )


def list_branches(conn):
    return conn.execute(
        "SELECT valve_no, branch_name, zone, meter_reading, created_at "
        "FROM valve_branches ORDER BY valve_no"
    ).fetchall()


def insert_blind_session(conn, *, session_no, name, rounds, calibration, actor_id):
    row = conn.execute(
        """INSERT INTO blind_sessions
             (id, session_no, name, round_count, rounds, hits, decidable,
              hit_rate, mean_score, min_score, confidence, calibration, created_by)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           RETURNING *""",
        (
            uuid4(), session_no, name, calibration["round_count"], Jsonb(rounds),
            calibration.get("hits"), calibration.get("decidable"),
            calibration.get("hit_rate"), calibration.get("mean_score"),
            calibration.get("min_score"), calibration["confidence"],
            Jsonb(calibration), actor_id,
        ),
    ).fetchone()
    return row


def get_blind_session(conn, session_id=None, session_no=None):
    if session_id is not None:
        return conn.execute("SELECT * FROM blind_sessions WHERE id=%s", (session_id,)).fetchone()
    return conn.execute("SELECT * FROM blind_sessions WHERE session_no=%s", (session_no,)).fetchone()


def list_blind_sessions(conn, limit, offset):
    return conn.execute(
        "SELECT * FROM blind_sessions ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
        (limit, offset),
    ).fetchall()


# ---------------------------------------------------------------------------
# Plans and orders
# ---------------------------------------------------------------------------


def insert_plan(conn, *, plan_no, name, branches, blind_session_id, calibration,
                confidence, tolerance, min_distance, objective, design_code,
                trips, outage_root_times, min_trips_reference, min_outage_reference,
                trips_optimal, outage_optimal, optimization, actor_id, dataset_id=None):
    return conn.execute(
        """INSERT INTO trial_plans
             (id, plan_no, name, dataset_id, branches, blind_session_id,
              blind_calibration, pre_trial_confidence, tolerance, min_distance,
              objective, design_code, trips, outage_root_times,
              min_trips_reference, min_outage_reference, trips_optimal, outage_optimal,
              optimization, created_by)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           RETURNING *""",
        (
            uuid4(), plan_no, name, dataset_id, Jsonb(branches), blind_session_id,
            Jsonb(calibration), confidence, tolerance, min_distance, objective,
            design_code, trips, outage_root_times, min_trips_reference,
            min_outage_reference, trips_optimal, outage_optimal, Jsonb(optimization),
            actor_id,
        ),
    ).fetchone()


def get_plan(conn, plan_id=None, plan_no=None, lock=False):
    if plan_id is not None:
        sql = "SELECT * FROM trial_plans WHERE id=%s"
        args = (plan_id,)
    else:
        sql = "SELECT * FROM trial_plans WHERE plan_no=%s"
        args = (plan_no,)
    if lock:
        sql += " FOR UPDATE"
    return conn.execute(sql, args).fetchone()


def list_plans(conn, limit, offset):
    return conn.execute(
        "SELECT * FROM trial_plans ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
        (limit, offset),
    ).fetchall()


def insert_order(conn, *, plan_id, order_no, seq, title, planned_valves):
    return conn.execute(
        """INSERT INTO trial_orders
             (id, plan_id, order_no, seq, title, planned_valves)
           VALUES (%s,%s,%s,%s,%s,%s) RETURNING *""",
        (uuid4(), plan_id, order_no, seq, title, Jsonb(planned_valves)),
    ).fetchone()


def list_orders(conn, plan_id):
    return conn.execute(
        "SELECT * FROM trial_orders WHERE plan_id=%s ORDER BY seq, id", (plan_id,)
    ).fetchall()


def get_order(conn, order_no, lock=False):
    sql = "SELECT * FROM trial_orders WHERE order_no=%s"
    if lock:
        sql += " FOR UPDATE"
    return conn.execute(sql, (order_no,)).fetchone()


def list_all_orders(conn, limit, offset, plan_no=None):
    if plan_no is None:
        return conn.execute(
            """SELECT o.*, p.plan_no AS plan_no
               FROM trial_orders o JOIN trial_plans p ON p.id = o.plan_id
               ORDER BY o.created_at DESC, o.id DESC LIMIT %s OFFSET %s""",
            (limit, offset),
        ).fetchall()
    return conn.execute(
        """SELECT o.*, p.plan_no AS plan_no
           FROM trial_orders o JOIN trial_plans p ON p.id = o.plan_id
           WHERE p.plan_no=%s ORDER BY o.seq, o.id LIMIT %s OFFSET %s""",
        (plan_no, limit, offset),
    ).fetchall()


def get_order_for_update_by_id(conn, order_id):
    return conn.execute("SELECT * FROM trial_orders WHERE id=%s FOR UPDATE", (order_id,)).fetchone()


def claim_order(conn, order_id, actor_id, claimant_name):
    """Atomic compare-and-set claim.  Returns the updated row or None."""
    return conn.execute(
        """UPDATE trial_orders
           SET state='claimed', claim_token=%s, claimed_by=%s, claimant_name=%s,
               claimed_at=now(), issued_valves=planned_valves,
               version=version+1, updated_at=now()
           WHERE id=%s AND state='planned'
           RETURNING *""",
        (uuid4(), actor_id, claimant_name, order_id),
    ).fetchone()


def insert_receipt(conn, *, order, payload, meter_dropped, actual_valves, actor_id):
    return conn.execute(
        """INSERT INTO trial_receipts
             (order_id, order_no, plan_id, seq, payload, meter_dropped, actual_valves, actor_id)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
        (order["id"], order["order_no"], order["plan_id"], order["seq"],
         Jsonb(payload), meter_dropped, Jsonb(actual_valves), actor_id),
    ).fetchone()


def apply_receipt(conn, order_id, *, receipt, meter_dropped, actual_valves, note, restore):
    if restore:
        return conn.execute(
            """UPDATE trial_orders
               SET receipt=%s, meter_dropped=%s, actual_valves=%s, report_note=%s,
                   reported_at=now(), state='restored',
                   restored_valves=%s, restored_at=now(),
                   restore_note='回单回读实关阀号后复水',
                   version=version+1, updated_at=now()
               WHERE id=%s AND state IN ('claimed')
               RETURNING *""",
            (Jsonb(receipt), meter_dropped, Jsonb(actual_valves), note,
             Jsonb(actual_valves), order_id),
        ).fetchone()
    return conn.execute(
        """UPDATE trial_orders
           SET receipt=%s, meter_dropped=%s, actual_valves=%s, report_note=%s,
               reported_at=now(), state='receipted',
               version=version+1, updated_at=now()
           WHERE id=%s AND state IN ('claimed')
           RETURNING *""",
        (Jsonb(receipt), meter_dropped, Jsonb(actual_valves), note, order_id),
    ).fetchone()


def mark_restored(conn, order_id, valves, note):
    return conn.execute(
        """UPDATE trial_orders
           SET restored_valves=%s, restored_at=now(), state='restored',
               restore_note=%s, version=version+1, updated_at=now()
           WHERE id=%s AND state IN ('receipted','restored')
           RETURNING *""",
        (Jsonb(valves), note, order_id),
    ).fetchone()


def replace_planned_valves(conn, order_id, valves):
    return conn.execute(
        """UPDATE trial_orders
           SET planned_valves=%s, version=version+1, updated_at=now()
           WHERE id=%s AND state='planned'
           RETURNING id""",
        (Jsonb(valves), order_id),
    ).fetchone()


def block_pending_orders(conn, plan_id):
    conn.execute(
        "UPDATE trial_orders SET state='blocked', version=version+1, updated_at=now() "
        "WHERE plan_id=%s AND state='planned'",
        (plan_id,),
    )


def set_plan_state(conn, plan_id, status, conclusion=None):
    if conclusion is None:
        conn.execute(
            "UPDATE trial_plans SET status=%s, updated_at=now() WHERE id=%s",
            (status, plan_id),
        )
    else:
        conn.execute(
            "UPDATE trial_plans SET status=%s, conclusion=%s, updated_at=now() WHERE id=%s",
            (status, Jsonb(conclusion), plan_id),
        )


# ---------------------------------------------------------------------------
# Forbidden-close combination records
# ---------------------------------------------------------------------------


def insert_forbidden(conn, *, record_no, plan_id, valves, combo_key, reason, source,
                     arrived_at, actor_id):
    return conn.execute(
        """INSERT INTO trial_forbidden_combinations
             (record_no, plan_id, valves, combo_key, reason, source, arrived_at, created_by)
           VALUES (%s,%s,%s,%s,%s,%s,COALESCE(%s, now()),%s)
           RETURNING *""",
        (record_no, plan_id, Jsonb(valves), combo_key, reason, source, arrived_at, actor_id),
    ).fetchone()


def get_forbidden(conn, record_id=None, record_no=None):
    if record_id is not None:
        return conn.execute("SELECT * FROM trial_forbidden_combinations WHERE id=%s", (record_id,)).fetchone()
    return conn.execute("SELECT * FROM trial_forbidden_combinations WHERE record_no=%s", (record_no,)).fetchone()


def list_forbidden(conn, plan_id=None, limit=100, offset=0):
    if plan_id is None:
        return conn.execute(
            "SELECT * FROM trial_forbidden_combinations ORDER BY id DESC LIMIT %s OFFSET %s",
            (limit, offset),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM trial_forbidden_combinations WHERE plan_id=%s OR plan_id IS NULL "
        "ORDER BY id DESC LIMIT %s OFFSET %s",
        (plan_id, limit, offset),
    ).fetchall()


def list_target_plans(conn, plan_no):
    """Plans affected by a new forbidden record: one named plan or all active."""
    if plan_no:
        return conn.execute("SELECT * FROM trial_plans WHERE plan_no=%s", (plan_no,)).fetchall()
    return conn.execute(
        "SELECT * FROM trial_plans WHERE status IN ('active','replanning') ORDER BY created_at"
    ).fetchall()


def update_forbidden_result(conn, record_id, status, replan):
    return conn.execute(
        """UPDATE trial_forbidden_combinations
           SET status=%s, replan=%s,
               applied_at=CASE WHEN %s='applied' THEN now() ELSE applied_at END
           WHERE id=%s RETURNING *""",
        (status, Jsonb(replan), status, record_id),
    ).fetchone()
