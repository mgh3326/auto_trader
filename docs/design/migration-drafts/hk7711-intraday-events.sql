-- Draft for the design session's migration queue. Apply through Alembic.
CREATE TABLE review.intraday_event_runs (
    run_id uuid PRIMARY KEY,
    scope text NOT NULL,
    range_start timestamptz NOT NULL,
    range_end timestamptz NOT NULL CHECK (range_end > range_start),
    detected_at timestamptz NOT NULL,
    coverage jsonb NOT NULL,
    stored_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE review.intraday_events (
    event_id uuid PRIMARY KEY,
    market text NOT NULL CHECK (market = 'kr'),
    scope text NOT NULL,
    symbol text NOT NULL,
    venue text,
    session text,
    kind text NOT NULL CHECK (kind IN ('price', 'disclosure', 'news')),
    event_time timestamptz,
    event_date date NOT NULL,
    precision text NOT NULL,
    first_received_at timestamptz,
    detected_at timestamptz NOT NULL,
    relation text NOT NULL CHECK (relation IN ('direct', 'sector', 'market')),
    payload jsonb NOT NULL,
    stored_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX intraday_events_scope_day ON review.intraday_events
    (scope, event_date, symbol, kind);

CREATE TABLE review.intraday_event_outcomes (
    event_id uuid PRIMARY KEY REFERENCES review.intraday_events (event_id),
    outcome text NOT NULL CHECK (outcome IN ('recorded', 'suppressed')),
    reason text,
    CHECK ((outcome = 'suppressed') = (reason IS NOT NULL)),
    stored_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE review.intraday_event_revisions (
    event_id uuid NOT NULL REFERENCES review.intraday_events (event_id),
    sequence integer NOT NULL CHECK (sequence > 0),
    operation text NOT NULL,
    evidence_ref text NOT NULL,
    evidence_version text NOT NULL,
    payload jsonb NOT NULL,
    PRIMARY KEY (event_id, sequence),
    UNIQUE (event_id, operation, evidence_ref, evidence_version),
    stored_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
        GRANT SELECT, INSERT ON review.intraday_event_runs,
            review.intraday_events, review.intraday_event_outcomes,
            review.intraday_event_revisions TO at_app;
    END IF;
END
$$;

CREATE FUNCTION review.intraday_events_reject_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME USING ERRCODE = 'restrict_violation';
END
$$;

DO $$
DECLARE
    target text;
BEGIN
    FOREACH target IN ARRAY ARRAY[
        'intraday_event_runs', 'intraday_events',
        'intraday_event_outcomes', 'intraday_event_revisions'
    ]
    LOOP
        EXECUTE format(
            'CREATE TRIGGER reject_mutation BEFORE UPDATE OR DELETE OR TRUNCATE
             ON review.%I FOR EACH STATEMENT
             EXECUTE FUNCTION review.intraday_events_reject_mutation()', target
        );
    END LOOP;
END
$$;
