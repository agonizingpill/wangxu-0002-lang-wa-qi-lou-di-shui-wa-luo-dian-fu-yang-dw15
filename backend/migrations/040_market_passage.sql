-- Weather-driven market passage control on top of the signed arcade drip curve.
CREATE TABLE passage_channels (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    channel_code text NOT NULL UNIQUE,
    span_id bigint NOT NULL UNIQUE REFERENCES arcade_spans(id),
    calibration_id bigint NOT NULL REFERENCES tile_calibrations(id),
    slope_deg double precision NOT NULL CHECK (slope_deg BETWEEN 3 AND 40),
    gate_status text NOT NULL DEFAULT 'closed' CHECK (gate_status IN ('open', 'closed')),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE forecast_revisions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    channel_id bigint NOT NULL REFERENCES passage_channels(id),
    revision integer NOT NULL CHECK (revision >= 1),
    issued_at timestamptz NOT NULL,
    recalc_status text NOT NULL CHECK (recalc_status IN ('advisory', 'committed')),
    UNIQUE (channel_id, revision)
);
CREATE INDEX forecast_revisions_by_channel ON forecast_revisions (channel_id, revision DESC);

CREATE TABLE forecast_slots (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    revision_id bigint NOT NULL REFERENCES forecast_revisions(id) ON DELETE CASCADE,
    slot_index integer NOT NULL CHECK (slot_index >= 1),
    starts_at timestamptz NOT NULL,
    ends_at timestamptz NOT NULL,
    rain_low_mm_h double precision NOT NULL CHECK (rain_low_mm_h BETWEEN 0 AND 300),
    rain_high_mm_h double precision NOT NULL CHECK (rain_high_mm_h BETWEEN 0 AND 300),
    wind_low_m_s double precision NOT NULL CHECK (wind_low_m_s BETWEEN -25 AND 25),
    wind_high_m_s double precision NOT NULL CHECK (wind_high_m_s BETWEEN -25 AND 25),
    worst_rain_mm_h double precision NOT NULL,
    worst_wind_m_s double precision NOT NULL,
    predicted_from_wall_mm double precision,
    estimated_upper_mm double precision,
    out_of_range text,
    UNIQUE (revision_id, slot_index),
    CHECK (ends_at > starts_at),
    CHECK (rain_high_mm_h >= rain_low_mm_h),
    CHECK (wind_high_m_s >= wind_low_m_s)
);
CREATE INDEX forecast_slots_by_revision ON forecast_slots (revision_id, slot_index);

CREATE TABLE passage_permits (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    channel_id bigint NOT NULL REFERENCES passage_channels(id),
    forecast_revision_id bigint NOT NULL UNIQUE REFERENCES forecast_revisions(id),
    revision integer NOT NULL,
    decision text NOT NULL CHECK (decision IN ('valid', 'advisory', 'closed')),
    valid_from timestamptz NOT NULL,
    valid_to timestamptz NOT NULL,
    worst_upper_mm double precision,
    limit_mm integer,
    reason text,
    superseded_by bigint REFERENCES passage_permits(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (valid_to > valid_from),
    CHECK (
        (decision = 'valid' AND worst_upper_mm IS NOT NULL AND reason IS NULL)
        OR (decision <> 'valid' AND reason IS NOT NULL)
    )
);
CREATE UNIQUE INDEX single_active_permit ON passage_permits (channel_id) WHERE superseded_by IS NULL;

CREATE TABLE gate_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    channel_id bigint NOT NULL REFERENCES passage_channels(id),
    idempotency_key text NOT NULL UNIQUE,
    permit_id bigint REFERENCES passage_permits(id),
    outcome text NOT NULL CHECK (outcome IN ('opened', 'refused')),
    refusal text,
    replayed boolean NOT NULL DEFAULT false,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((outcome = 'opened') = (permit_id IS NOT NULL)),
    CHECK ((outcome = 'refused') = (refusal IS NOT NULL))
);
CREATE INDEX gate_events_by_channel ON gate_events (channel_id, id DESC);
