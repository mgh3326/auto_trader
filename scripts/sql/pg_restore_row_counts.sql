SET default_transaction_read_only = on;

SELECT format(
    'SELECT %L || ''='' || count(*) FROM %I.%I;',
    schemaname || '.' || tablename,
    schemaname,
    tablename
)
FROM pg_tables
WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
  AND (
      schemaname NOT LIKE '\_timescaledb\_%' ESCAPE '\'
      OR (
          schemaname = '_timescaledb_internal'
          AND tablename LIKE '\_materialized\_hypertable\_%' ESCAPE '\'
      )
  )
ORDER BY schemaname, tablename
\gexec
