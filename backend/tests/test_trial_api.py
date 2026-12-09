"""HTTP/transaction integration tests for the 试关单 workflow."""
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from conftest import auth, blind_rounds  # noqa: E402


def _create_plan(client, token, name, **payload):
    body = {"name": name, "objective": "trips_first", **payload}
    response = client.post("/api/trial-plans", headers=auth(token), json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _run_full_campaign(client, token, plan, leak, flip_zero_based=None):
    """Claim + receipt every order of a plan; one report may be reversed."""
    orders = sorted(plan["orders"], key=lambda o: o["seq"])
    flip_seq = None
    if flip_zero_based is not None:
        flip_seq = orders[flip_zero_based]["seq"]
    for order in orders:
        no = order["order_no"]
        claimed = client.post(f"/api/trial-orders/{no}/claim", headers=auth(token),
                              json={"claimant_name": "pytest-crew"})
        assert claimed.status_code == 200, claimed.text
        row = claimed.json()["issued_valves"]
        truth = leak in row
        dropped = truth ^ (order["seq"] == flip_seq)
        receipt = client.post(
            f"/api/trial-orders/{no}/receipts", headers=auth(token),
            json={"meter_dropped": dropped, "actual_closed_valves": row},
        )
        assert receipt.status_code == 200, receipt.text
        assert receipt.json()["order"]["state"] == "restored"
    resolution = client.get(
        f"/api/trial-plans/{plan['plan_no']}/resolution", headers=auth(token)
    ).json()
    return resolution


def test_plan_creation_calibration_and_one_reversal_flow(client, actors):
    token = actors["tokens"]["analyst"]
    plan = _create_plan(client, token, "pytest-报反主流程", blind_rounds=blind_rounds())
    assert plan["trips"] == 6
    assert plan["outage_root_times"] == 24
    assert plan["min_distance"] == 3
    assert plan["pre_trial_confidence"] == pytest.approx(0.9413, abs=1e-4)
    assert plan["trips_optimal"] is True
    assert len(plan["orders"]) == 6

    resolution = _run_full_campaign(client, token, plan, "GV-04", flip_zero_based=2)
    assert resolution["status"] == "identified_with_reversal"
    assert resolution["leak_valve"] == "GV-04"
    assert len(resolution["corrections"]) == 1
    flipped_no = sorted(plan["orders"], key=lambda o: o["seq"])[2]["order_no"]
    assert resolution["corrections"][0]["order_no"] == flipped_no

    detail = client.get(f"/api/trial-plans/{plan['plan_no']}", headers=auth(token)).json()
    assert detail["status"] == "completed"
    assert detail["conclusion"]["leak_valve"] == "GV-04"

    lookup = client.get(f"/api/trial-orders/{flipped_no}", headers=auth(token))
    assert lookup.status_code == 200
    assert float(lookup.headers["X-Order-Lookup-Ms"]) < 300


def test_confidence_mismatch_is_rejected(client, actors):
    token = actors["tokens"]["analyst"]
    response = client.post(
        "/api/trial-plans", headers=auth(token),
        json={"name": "pytest-成数不符", "blind_rounds": blind_rounds(),
              "pre_trial_confidence": 0.5},
    )
    assert response.status_code == 422
    assert response.json()["code"] == "confidence_mismatch"


def test_forbidden_late_record_replans_pending_and_campaign_still_decodes(client, actors):
    token = actors["tokens"]["analyst"]
    plan = _create_plan(client, token, "pytest-晚到禁关重排")
    first_no = plan["orders"][0]["order_no"]

    claim = client.post(f"/api/trial-orders/{first_no}/claim", headers=auth(token),
                        json={"claimant_name": "pytest-crew"})
    assert claim.status_code == 200
    original_first_set = plan["orders"][0]["planned_valves"]
    assert {"GV-02", "GV-03"} <= set(original_first_set)  # the claimed order carries the combo

    forbidden = client.post(
        "/api/forbidden-combinations", headers=auth(token),
        json={"plan_no": plan["plan_no"], "valves": ["GV-02", "GV-03"],
              "reason": "pytest 检修禁关", "source": "pytest"},
    )
    assert forbidden.status_code == 200, forbidden.text
    body = forbidden.json()
    assert body["record"]["status"] == "applied"
    summary = body["replans"][0]
    assert summary["status"] == "applied"
    assert summary["pending_count"] == 5
    assert summary["min_distance"] >= 3
    for item in summary["replanned_orders"]:
        assert not ({"GV-02", "GV-03"} <= set(item["planned_valves"]))

    # Claimed order keeps its original number/set and is not rewritten.
    first = client.get(f"/api/trial-orders/{first_no}", headers=auth(token)).json()
    assert first["state"] == "claimed"
    assert first["planned_valves"] == original_first_set
    assert first["issued_valves"] == original_first_set

    fresh = client.get(f"/api/trial-plans/{plan['plan_no']}", headers=auth(token)).json()
    # Execute the claimed order with its read-back set (no reversal), then the
    # five replanned orders with one reversed report.
    leak = "GV-08"
    flip_seq = 4
    for order in sorted(fresh["orders"], key=lambda o: o["seq"]):
        no = order["order_no"]
        if order["state"] == "claimed":
            row = order["issued_valves"]
            receipt = client.post(f"/api/trial-orders/{no}/receipts", headers=auth(token),
                                 json={"meter_dropped": leak in row,
                                       "actual_closed_valves": row})
        else:
            claimed = client.post(f"/api/trial-orders/{no}/claim", headers=auth(token),
                                 json={"claimant_name": "pytest-crew"})
            assert claimed.status_code == 200, claimed.text
            row = claimed.json()["issued_valves"]
            dropped = (leak in row) ^ (order["seq"] == flip_seq)
            receipt = client.post(f"/api/trial-orders/{no}/receipts", headers=auth(token),
                                  json={"meter_dropped": dropped,
                                        "actual_closed_valves": row})
        assert receipt.status_code == 200, receipt.text

    resolution = client.get(
        f"/api/trial-plans/{plan['plan_no']}/resolution", headers=auth(token)
    ).json()
    assert resolution["leak_valve"] == leak
    assert resolution["status"] == "identified_with_reversal"


def test_double_claim_conflict_and_role_guard(client, actors):
    analyst = actors["tokens"]["analyst"]
    reader = actors["tokens"]["reader"]
    plan = _create_plan(client, analyst, "pytest-权限与重复领单")
    no = plan["orders"][0]["order_no"]
    first = client.post(f"/api/trial-orders/{no}/claim", headers=auth(analyst), json={})
    assert first.status_code == 200
    second = client.post(f"/api/trial-orders/{no}/claim", headers=auth(analyst), json={})
    assert second.status_code == 409
    assert second.json()["code"] == "order_not_claimable"

    denied = client.post("/api/trial-plans", headers=auth(reader), json={"name": "x"})
    assert denied.status_code == 403
    listed = client.get("/api/trial-plans", headers=auth(reader))
    assert listed.status_code == 200


def test_infeasible_forbidden_record_is_persisted_and_orders_blocked(client, actors):
    token = actors["tokens"]["analyst"]
    plan = _create_plan(client, token, "pytest-禁关到无法认漏")
    # One singleton ban is still routable: GV-01 becomes the zero-signature
    # branch of a d>=3 code (the canonical design never closes GV-01).
    first = client.post(
        "/api/forbidden-combinations", headers=auth(token),
        json={"plan_no": plan["plan_no"], "valves": ["GV-01"], "source": "pytest-单阀禁关"},
    )
    assert first.status_code == 200, first.text
    # A second singleton ban leaves two branches that can never be closed;
    # their signatures are identical, so no remaining set can identify the leak.
    response = client.post(
        "/api/forbidden-combinations", headers=auth(token),
        json={"plan_no": plan["plan_no"], "valves": ["GV-02"], "source": "pytest-单阀禁关"},
    )
    # The record is committed; the named plan cannot be replanned -> 409.
    assert response.status_code == 409
    assert response.json()["code"] == "replan_infeasible"

    records = client.get(
        "/api/forbidden-combinations", headers=auth(token),
        params={"plan_no": plan["plan_no"]},
    ).json()
    assert len(records) == 2
    by_valve = {tuple(r["valves"]): r["status"] for r in records}
    assert by_valve[("GV-02",)] == "infeasible"
    assert by_valve[("GV-01",)] == "applied"

    detail = client.get(f"/api/trial-plans/{plan['plan_no']}", headers=auth(token)).json()
    assert detail["status"] == "blocked"
    assert all(o["state"] == "blocked" for o in detail["orders"])

    blocked_claim = client.post(
        f"/api/trial-orders/{plan['orders'][0]['order_no']}/claim",
        headers=auth(token), json={},
    )
    assert blocked_claim.status_code == 409
    assert blocked_claim.json()["code"] == "order_blocked"


def test_concurrent_same_order_claim_has_single_winner(client, actors):
    """Service-level race against the real pool + row locks."""
    from src.schemas.trial import ClaimIn
    from src.services import trial as service
    from src.errors import Problem

    token = actors["tokens"]["analyst"]
    plan = _create_plan(client, token, "pytest-服务层并发领单")
    order_no = plan["orders"][1]["order_no"]
    user = {"id": actors["ids"]["analyst"], "username": "analyst"}
    barrier = threading.Barrier(16)
    outcomes = []
    outcomes_lock = threading.Lock()

    def claim(_):
        barrier.wait()
        try:
            service.claim_order(order_no, ClaimIn(claimant_name="race-crew"), user)
            code = 200
        except Problem as exc:
            code = exc.status
        with outcomes_lock:
            outcomes.append(code)

    with ThreadPoolExecutor(max_workers=16) as pool_exec:
        list(pool_exec.map(claim, range(16)))
    assert outcomes.count(200) == 1
    assert all(code == 409 for code in outcomes if code != 200)

    detail = client.get(f"/api/trial-orders/{order_no}", headers=auth(token)).json()
    assert detail["state"] == "claimed"
    assert detail["claimant_name"] == "race-crew"


def test_receipt_without_restore_then_explicit_restore_by_readback(client, actors):
    token = actors["tokens"]["analyst"]
    plan = _create_plan(client, token, "pytest-显式复水")
    order = plan["orders"][0]
    no = order["order_no"]
    row = order["planned_valves"]

    claimed = client.post(f"/api/trial-orders/{no}/claim", headers=auth(token), json={})
    assert claimed.status_code == 200
    receipt = client.post(
        f"/api/trial-orders/{no}/receipts", headers=auth(token),
        json={"meter_dropped": True, "actual_closed_valves": row, "restore": False},
    )
    assert receipt.status_code == 200, receipt.text
    assert receipt.json()["order"]["state"] == "receipted"
    assert receipt.json()["order"]["restored_at"] is None

    restored = client.post(f"/api/trial-orders/{no}/restore", headers=auth(token), json={})
    assert restored.status_code == 200, restored.text
    body = restored.json()
    assert body["state"] == "restored"
    assert body["restored_valves"] == row
    assert body["restored_at"] is not None

    # Restore is idempotent and always uses the read-back valves by order no.
    again = client.post(f"/api/trial-orders/{no}/restore", headers=auth(token),
                        json={"note": "复水复核"})
    assert again.status_code == 200 and again.json()["state"] == "restored"


def test_explicit_resolve_endpoint_persists_conclusion(client, actors):
    token = actors["tokens"]["analyst"]
    plan = _create_plan(client, token, "pytest-显式认漏")
    resolution = _run_full_campaign(client, token, plan, "GV-02", flip_zero_based=0)
    assert resolution["leak_valve"] == "GV-02"
    resolved = client.post(
        f"/api/trial-plans/{plan['plan_no']}/resolve", headers=auth(token)
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["leak_valve"] == "GV-02"
    detail = client.get(f"/api/trial-plans/{plan['plan_no']}", headers=auth(token)).json()
    assert detail["status"] == "completed"
    assert detail["conclusion"]["leak_valve"] == "GV-02"


def test_order_collection_create_list_and_path_aliases(client, actors):
    token = actors["tokens"]["analyst"]
    # POST /api/trial-orders creates the whole set; name may be omitted.
    created = client.post("/api/trial-orders", headers=auth(token), json={})
    assert created.status_code == 201, created.text
    plan = created.json()
    assert plan["plan_no"].startswith("TPL-")
    assert len(plan["orders"]) == 6
    no = plan["orders"][0]["order_no"]

    listing = client.get("/api/trial-orders", headers=auth(token),
                        params={"plan_no": plan["plan_no"], "limit": 50})
    assert listing.status_code == 200, listing.text
    rows = listing.json()
    assert {r["order_no"] for r in rows} == {o["order_no"] for o in plan["orders"]}
    assert all(r["plan_no"] == plan["plan_no"] for r in rows)

    # Nested alias lookup and forbidden-records alias.
    alias_lookup = client.get(f"/api/trial/orders/{no}", headers=auth(token))
    assert alias_lookup.status_code == 200
    assert alias_lookup.json()["order_no"] == no
    fb_alias = client.get("/api/forbidden-records", headers=auth(token))
    assert fb_alias.status_code == 200
    blind_alias = client.get("/api/trial/blind-sessions", headers=auth(token))
    assert blind_alias.status_code == 200


def test_module_shims_export_core_api():
    try:
        from src.domain.trial_orders import plan_design as pd1, decode_receipts as dr1
        from src.services.trial_orders import create_plan as cp1
        from src.routes.trial_orders import router as r1
    except ImportError as exc:  # minimal unit-only venv without full backend deps
        pytest.skip(f"compatibility shim dependencies unavailable: {exc}")
    assert callable(pd1) and callable(dr1) and callable(cp1)
    assert any(getattr(route, "path", "").startswith("/api/trial-orders") for route in r1.routes)