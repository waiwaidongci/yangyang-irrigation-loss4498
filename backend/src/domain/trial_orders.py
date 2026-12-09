"""Compatibility alias for :mod:`src.domain.trial` (试关单 domain core)."""
from src.domain.trial import *  # noqa: F401,F403
from src.domain.trial import (  # noqa: F401
    CANONICAL_BRANCHES,
    CANONICAL_BLIND_ROUNDS,
    Design,
    DecodeResult,
    TrialDomainError,
    calibrate_blind,
    decode_receipts,
    plan_design,
    replan_pending,
    search_multiset,
    simulate_receipts,
    solve_trial_workflow,
    plan_trial_orders,
    build_trial_plan,
    identify_leak,
)
