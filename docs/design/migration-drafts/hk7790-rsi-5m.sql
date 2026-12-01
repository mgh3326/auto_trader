-- Draft for the design session's migration queue. Apply through Alembic.
CREATE TABLE research.kr_rsi_5m (
    symbol text NOT NULL,
    venue text NOT NULL CHECK (venue IN ('KRX', 'NTX')),
    bucket_start timestamptz NOT NULL,
    policy_version text NOT NULL,
    rsi double precision CHECK (rsi BETWEEN 0 AND 100),
    reason text CHECK (reason IN ('insufficient_bars', 'undefined_rsi')),
    first_received_at timestamptz NOT NULL,
    late boolean NOT NULL,
    stored_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (symbol, venue, bucket_start, policy_version),
    CHECK ((rsi IS NULL) = (reason IS NOT NULL))
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_app') THEN
        GRANT USAGE ON SCHEMA research TO at_app;
        GRANT SELECT, INSERT ON research.kr_rsi_5m TO at_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_factortrail_reader') THEN
        GRANT USAGE ON SCHEMA research TO at_factortrail_reader;
        GRANT SELECT ON research.kr_rsi_5m TO at_factortrail_reader;
    END IF;
END
$$;

CREATE FUNCTION research.kr_rsi_5m_reject_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'research.kr_rsi_5m is append-only' USING ERRCODE = 'restrict_violation';
END
$$;

CREATE TRIGGER reject_mutation BEFORE UPDATE OR DELETE OR TRUNCATE
ON research.kr_rsi_5m FOR EACH STATEMENT
EXECUTE FUNCTION research.kr_rsi_5m_reject_mutation();
