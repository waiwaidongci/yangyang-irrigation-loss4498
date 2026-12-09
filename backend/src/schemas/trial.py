"""Pydantic contracts for the 试关单 handover extension."""
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from src.domain.trial import OBJECTIVE_OUTAGE_FIRST, OBJECTIVE_TRIPS_FIRST


class BlindRoundIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    seq: int = Field(ge=1, le=64)
    leak_valve: str = Field(min_length=1, max_length=48)
    predicted_valve: str | None = Field(default=None, max_length=48)
    score: float | None = Field(default=None, ge=0, le=1)
    accuracy: float | None = Field(default=None, ge=0, le=1)
    confidence: float | None = Field(default=None, ge=0, le=1)


class BlindSessionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=2, max_length=120)
    session_no: str | None = Field(default=None, min_length=2, max_length=64,
                                   pattern=r"^[A-Za-z0-9._-]+$")
    rounds: list[BlindRoundIn] = Field(min_length=1, max_length=64)


class BlindSessionOut(BaseModel):
    id: UUID
    session_no: str
    name: str
    round_count: int
    hits: int | None
    hit_rate: float | None
    mean_score: float | None
    min_score: float | None
    confidence: float
    calibration: dict[str, Any]
    rounds: list[dict[str, Any]]
    created_at: datetime


class ValveBranchOut(BaseModel):
    valve_no: str
    branch_name: str
    zone: str
    meter_reading: float
    created_at: datetime


class TrialPlanCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str | None = Field(default=None, min_length=2, max_length=120)
    branches: list[str] | None = Field(
        default=None, min_length=2, max_length=64,
        description="支线阀号顺序；缺省为绿道 w32 的八根同读数支线 GV-01..GV-08。",
    )
    dataset_id: UUID | None = None
    blind_session_id: UUID | None = None
    blind_rounds: list[BlindRoundIn] | None = Field(default=None, min_length=8, max_length=64)
    pre_trial_confidence: float | None = Field(default=None, ge=0, le=1)
    tolerance: int = Field(default=1, ge=0, le=2, description="可承受的报反次数（默认 1，要求汉明距离>=3）。")
    objective: Literal[OBJECTIVE_TRIPS_FIRST, OBJECTIVE_OUTAGE_FIRST] = OBJECTIVE_TRIPS_FIRST
    forbidden_combinations: list[list[str]] | None = Field(
        default=None, max_length=200,
        description="建单时已知的禁关组合；每个组合内阀号不得同时出现在任一单的阀组中。",
    )


class TrialOrderOut(BaseModel):
    id: UUID
    plan_id: UUID
    order_no: str
    seq: int
    title: str
    state: str
    planned_valves: list[str]
    issued_valves: list[str] | None
    actual_valves: list[str] | None
    meter_dropped: bool | None
    claimant_name: str | None
    claimed_at: datetime | None
    reported_at: datetime | None
    restored_valves: list[str] | None
    restored_at: datetime | None
    version: int
    created_at: datetime
    updated_at: datetime
    receipt: dict[str, Any] | None = None


class TrialOrderDetail(TrialOrderOut):
    plan_no: str


class ResolutionOut(BaseModel):
    plan_no: str
    status: str
    leak_valve: str | None
    leak_index: int | None
    min_distance: int
    tolerance: int
    candidates: list[dict[str, Any]]
    corrections: list[dict[str, Any]]
    missing_orders: list[str]
    receipts_count: int
    orders_count: int


class TrialPlanOut(BaseModel):
    id: UUID
    plan_no: str
    name: str
    dataset_id: UUID | None
    branches: list[str]
    blind_session_id: UUID | None
    blind_calibration: dict[str, Any]
    pre_trial_confidence: float
    tolerance: int
    min_distance: int
    objective: str
    design_code: str
    trips: int
    outage_root_times: int
    min_trips_reference: int | None
    min_outage_reference: int | None
    trips_optimal: bool
    outage_optimal: bool
    optimization: dict[str, Any]
    status: str
    conclusion: dict[str, Any] | None
    created_at: datetime
    updated_at: datetime
    orders: list[TrialOrderOut] = Field(default_factory=list)
    resolution: ResolutionOut | None = None


class ClaimIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    claimant_name: str | None = Field(default=None, max_length=80)
    crew: str | None = Field(default=None, max_length=80)


class ReceiptIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    meter_dropped: bool = Field(description="总表是否回落（true=关断阀组后总表读数下降）。")
    actual_closed_valves: list[str] = Field(min_length=1, max_length=64,
                                            description="回单回读的实关阀号。")
    meter_before: float | None = Field(default=None, ge=0)
    meter_after: float | None = Field(default=None, ge=0)
    note: str | None = Field(default=None, max_length=600)
    restore: bool = Field(default=True, description="回单确认后是否按实关阀号立即复水。")


class RestoreIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    note: str | None = Field(default=None, max_length=600)


class ForbiddenCombinationIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    plan_no: str | None = Field(default=None, max_length=64,
                                description="限定受影响的整套计划；缺省作用于所有在用计划。")
    valves: list[str] = Field(min_length=1, max_length=64)
    reason: str | None = Field(default=None, max_length=300)
    source: str | None = Field(default=None, max_length=80)
    arrived_at: datetime | None = None


class ForbiddenCombinationOut(BaseModel):
    id: int
    record_no: str
    plan_id: UUID | None
    valves: list[str]
    combo_key: str
    reason: str | None
    source: str | None
    arrived_at: datetime
    applied_at: datetime | None
    status: str
    replan: dict[str, Any] | None
    created_at: datetime


class ForbiddenIngestResult(BaseModel):
    record: ForbiddenCombinationOut
    replans: list[dict[str, Any]]
    infeasible: list[dict[str, Any]]


class ReceiptSubmitResult(BaseModel):
    order: TrialOrderOut
    resolution: ResolutionOut
    unplanned_valves: list[str] = Field(default_factory=list)
