-- 试关单 (trial-close orders) handover extension.
-- Adds blind-test calibration, the arranged trial plan + per-order receipts,
-- append-only return receipts and late-arriving forbidden-close combinations.

CREATE SEQUENCE IF NOT EXISTS trial_plan_no_seq START WITH 1 INCREMENT BY 1;
CREATE SEQUENCE IF NOT EXISTS trial_order_no_seq START WITH 1 INCREMENT BY 1;
CREATE SEQUENCE IF NOT EXISTS trial_forbidden_no_seq START WITH 1 INCREMENT BY 1;

CREATE TABLE valve_branches (
    valve_no text PRIMARY KEY,
    branch_name text NOT NULL,
    zone text NOT NULL DEFAULT 'greenway-w32',
    meter_reading numeric(12,3) NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE blind_sessions (
    id uuid PRIMARY KEY,
    session_no text NOT NULL UNIQUE,
    name text NOT NULL,
    round_count integer NOT NULL CHECK (round_count >= 1),
    rounds jsonb NOT NULL CHECK (jsonb_typeof(rounds) = 'array'),
    hits integer,
    decidable integer,
    hit_rate numeric(6,4),
    mean_score numeric(6,4),
    min_score numeric(6,4),
    confidence numeric(6,4) NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    calibration jsonb NOT NULL,
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE trial_plans (
    id uuid PRIMARY KEY,
    plan_no text NOT NULL UNIQUE,
    name text NOT NULL,
    dataset_id uuid REFERENCES datasets(id),
    branches jsonb NOT NULL CHECK (jsonb_typeof(branches) = 'array'),
    blind_session_id uuid REFERENCES blind_sessions(id),
    blind_calibration jsonb NOT NULL,
    pre_trial_confidence numeric(6,4) NOT NULL CHECK (pre_trial_confidence BETWEEN 0 AND 1),
    tolerance integer NOT NULL DEFAULT 1 CHECK (tolerance BETWEEN 0 AND 2),
    min_distance integer NOT NULL CHECK (min_distance >= 1),
    objective text NOT NULL CHECK (objective IN ('trips_first','outage_first')),
    design_code text NOT NULL,
    trips integer NOT NULL CHECK (trips >= 1),
    outage_root_times integer NOT NULL CHECK (outage_root_times >= 0),
    min_trips_reference integer,
    min_outage_reference integer,
    trips_optimal boolean NOT NULL DEFAULT false,
    outage_optimal boolean NOT NULL DEFAULT false,
    optimization jsonb NOT NULL DEFAULT '{}'::jsonb,
    status text NOT NULL DEFAULT 'active'
        CHECK (status IN ('active','replanning','blocked','completed','cancelled')),
    conclusion jsonb,
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE trial_orders (
    id uuid PRIMARY KEY,
    plan_id uuid NOT NULL REFERENCES trial_plans(id) ON DELETE CASCADE,
    order_no text NOT NULL UNIQUE,
    seq integer NOT NULL,
    title text NOT NULL DEFAULT '',
    planned_valves jsonb NOT NULL CHECK (jsonb_typeof(planned_valves) = 'array'),
    issued_valves jsonb CHECK (issued_valves IS NULL OR jsonb_typeof(issued_valves) = 'array'),
    actual_valves jsonb CHECK (actual_valves IS NULL OR jsonb_typeof(actual_valves) = 'array'),
    state text NOT NULL DEFAULT 'planned'
        CHECK (state IN ('planned','claimed','receipted','restored','blocked','cancelled')),
    claim_token uuid,
    claimed_by uuid REFERENCES users(id),
    claimant_name text,
    claimed_at timestamptz,
    receipt jsonb,
    meter_dropped boolean,
    report_note text,
    reported_at timestamptz,
    restored_valves jsonb CHECK (restored_valves IS NULL OR jsonb_typeof(restored_valves) = 'array'),
    restored_at timestamptz,
    restore_note text,
    version integer NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (plan_id, seq)
);

-- The unique order_no index is the 查单 (<=300ms) lookup path.
CREATE INDEX trial_orders_plan_seq ON trial_orders(plan_id, seq);
CREATE INDEX trial_orders_state ON trial_orders(state) WHERE state IN ('planned','claimed');
CREATE INDEX trial_orders_claimed_by ON trial_orders(claimed_by) WHERE claimed_by IS NOT NULL;

CREATE TABLE trial_receipts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id uuid NOT NULL REFERENCES trial_orders(id) ON DELETE CASCADE,
    order_no text NOT NULL,
    plan_id uuid NOT NULL REFERENCES trial_plans(id) ON DELETE CASCADE,
    seq integer NOT NULL,
    payload jsonb NOT NULL,
    meter_dropped boolean NOT NULL,
    actual_valves jsonb NOT NULL CHECK (jsonb_typeof(actual_valves) = 'array'),
    actor_id uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX trial_receipts_order ON trial_receipts(order_id, id);
CREATE INDEX trial_receipts_plan_seq ON trial_receipts(plan_id, seq, id);

CREATE TABLE trial_forbidden_combinations (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    record_no text NOT NULL UNIQUE,
    plan_id uuid REFERENCES trial_plans(id) ON DELETE CASCADE,
    valves jsonb NOT NULL CHECK (jsonb_typeof(valves) = 'array'),
    combo_key text NOT NULL,
    reason text,
    source text,
    arrived_at timestamptz NOT NULL DEFAULT now(),
    applied_at timestamptz,
    status text NOT NULL DEFAULT 'received'
        CHECK (status IN ('received','applied','infeasible')),
    replan jsonb,
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX trial_forbidden_plan ON trial_forbidden_combinations(plan_id, id DESC);
CREATE INDEX trial_forbidden_status ON trial_forbidden_combinations(status, id);
