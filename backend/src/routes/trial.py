"""HTTP surface for the 试关单 (trial-close-order) handover workflow.

Primary resources follow the project's top-level ``/api/<resource>`` style:

* ``/api/blind-tests``              八场轮流开漏盲测校准（试前成数）
* ``/api/valve-branches``           八根同读数支线阀号名册
* ``/api/trial-plans``              整套试关单（排好、逐单领）
* ``/api/trial-orders/{order_no}``  单号查单（唯一索引，SLA 300ms）
* ``/api/trial-orders/{order_no}/claim|receipts|restore``
* ``/api/forbidden-combinations``   晚到禁关组合记录与并发重排

A few ``/api/trial/...`` aliases are registered for discoverability.
"""
import time
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response

from src.enums import Role
from src.principal import current_user, require_roles
from src.schemas.trial import (
    BlindSessionCreate,
    BlindSessionOut,
    ClaimIn,
    ForbiddenCombinationIn,
    ForbiddenCombinationOut,
    ForbiddenIngestResult,
    ReceiptIn,
    ReceiptSubmitResult,
    RestoreIn,
    TrialPlanCreate,
    TrialPlanOut,
    TrialOrderDetail,
    TrialOrderOut,
    ValveBranchOut,
    ResolutionOut,
)
from src.services import trial as service

router = APIRouter(tags=["Trial close orders"])

OPERATORS = Depends(require_roles(Role.ANALYST, Role.REVIEWER))
READER = Depends(current_user)


# ---------------------------------------------------------------------------
# Valve roster + blind-test calibration
# ---------------------------------------------------------------------------


@router.get("/api/valve-branches", response_model=list[ValveBranchOut])
@router.get("/api/trial/branches", response_model=list[ValveBranchOut])
def valve_branches(_user=READER):
    return service.list_branches()


@router.get("/api/blind-tests", response_model=list[BlindSessionOut])
@router.get("/api/trial/blind-sessions", response_model=list[BlindSessionOut])
def list_blind_tests(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=READER,
):
    return service.list_blind_sessions(limit, offset)


@router.post("/api/blind-tests", response_model=BlindSessionOut, status_code=201)
@router.post("/api/trial/blind-sessions", response_model=BlindSessionOut, status_code=201)
def create_blind_test(data: BlindSessionCreate, user=OPERATORS):
    return service.create_blind_session(data, user["id"])


@router.get("/api/blind-tests/{session_id}", response_model=BlindSessionOut)
def get_blind_test(session_id: UUID, _user=READER):
    # Reuse the session list path indirectly through a dedicated model read.
    from src.database import pool
    from src.models import trial as models

    with pool.connection() as conn:
        row = models.get_blind_session(conn, session_id=session_id)
    if row is None:
        from src.errors import Problem

        raise Problem(404, "blind_session_missing", "盲测记录不存在。")
    return service._blind_dict(row)  # noqa: SLF001 - serializer


# ---------------------------------------------------------------------------
# Trial plans (the whole arranged set)
# ---------------------------------------------------------------------------


@router.post("/api/trial-plans", response_model=TrialPlanOut, status_code=201)
@router.post("/api/trial/plans", response_model=TrialPlanOut, status_code=201)
@router.post("/api/trial-orders", response_model=TrialPlanOut, status_code=201)
def create_trial_plan(data: TrialPlanCreate, user=OPERATORS):
    return service.create_plan(data, user["id"])


@router.get("/api/trial-plans", response_model=list[TrialPlanOut])
@router.get("/api/trial/plans", response_model=list[TrialPlanOut])
def list_trial_plans(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=READER,
):
    return service.list_plans(limit, offset)


@router.get("/api/trial-orders", response_model=list[TrialOrderDetail])
def list_trial_orders(
    plan_no: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=READER,
):
    return service.list_all_orders(limit, offset, plan_no)


@router.get("/api/trial-plans/{plan_no}", response_model=TrialPlanOut)
@router.get("/api/trial/plans/{plan_no}", response_model=TrialPlanOut)
def get_trial_plan(plan_no: str, _user=READER):
    return service.get_plan(plan_no)


@router.get("/api/trial-plans/{plan_no}/resolution", response_model=ResolutionOut)
@router.get("/api/trial/plans/{plan_no}/resolution", response_model=ResolutionOut)
def plan_resolution(plan_no: str, _user=READER):
    return service.get_plan(plan_no, with_resolution=True)["resolution"]


@router.post("/api/trial-plans/{plan_no}/resolve", response_model=ResolutionOut)
@router.post("/api/trial/plans/{plan_no}/resolve", response_model=ResolutionOut)
def resolve_trial_plan(plan_no: str, user=OPERATORS):
    return service.resolve_plan(plan_no, user)


# ---------------------------------------------------------------------------
# Orders: fast lookup, claim, receipt, restore
# ---------------------------------------------------------------------------


@router.get("/api/trial-orders/{order_no}", response_model=TrialOrderDetail)
@router.get("/api/trial/orders/{order_no}", response_model=TrialOrderDetail)
def get_trial_order(order_no: str, response: Response, _user=READER):
    started = time.perf_counter()
    order = service.get_order(order_no)
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    response.headers["X-Order-Lookup-Ms"] = f"{elapsed_ms:.3f}"
    response.headers["Cache-Control"] = "no-store"
    return order


@router.post("/api/trial-orders/{order_no}/claim", response_model=TrialOrderOut)
@router.post("/api/trial/orders/{order_no}/claim", response_model=TrialOrderOut)
def claim_trial_order(order_no: str, data: ClaimIn, user=OPERATORS):
    return service.claim_order(order_no, data, user)


@router.post("/api/trial-orders/{order_no}/receipts", response_model=ReceiptSubmitResult)
@router.post("/api/trial/orders/{order_no}/receipts", response_model=ReceiptSubmitResult)
def submit_receipt(order_no: str, data: ReceiptIn, user=OPERATORS):
    return service.submit_receipt(order_no, data, user)


@router.post("/api/trial-orders/{order_no}/restore", response_model=TrialOrderDetail)
@router.post("/api/trial/orders/{order_no}/restore", response_model=TrialOrderDetail)
def restore_trial_order(order_no: str, data: RestoreIn, user=OPERATORS):
    return service.restore_order(order_no, data, user)


# ---------------------------------------------------------------------------
# Late forbidden-close combination records
# ---------------------------------------------------------------------------


@router.get("/api/forbidden-combinations", response_model=list[ForbiddenCombinationOut])
@router.get("/api/forbidden-records", response_model=list[ForbiddenCombinationOut])
def list_forbidden_combinations(
    plan_no: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=READER,
):
    return service.list_forbidden(limit, offset, plan_no)


@router.post("/api/forbidden-combinations", response_model=ForbiddenIngestResult)
@router.post("/api/forbidden-records", response_model=ForbiddenIngestResult)
def record_forbidden_combination(data: ForbiddenCombinationIn, user=OPERATORS):
    return service.add_forbidden(data, user)
