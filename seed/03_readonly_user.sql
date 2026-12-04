-- Defense-in-depth: even if the guardrail layer is bypassed, the LLM-driven
-- queries run as a user with SELECT-only privileges and a locked-down set of
-- callable functions.
--
-- The password comes from the psql variable `readonly_password`:
--   psql -v readonly_password="$READONLY_PASSWORD" -f seed/03_readonly_user.sql
-- In Docker this is done by seed/03_readonly_user.sh. Without the variable a
-- throwaway dev password is used and a warning is printed.

\if :{?readonly_password}
\else
  \echo 'WARNING: readonly_password not set, using insecure dev default'
  \set readonly_password 'readonly_dev_only'
\endif

CREATE ROLE readonly_user LOGIN PASSWORD :'readonly_password' CONNECTION LIMIT 20;

GRANT CONNECT ON DATABASE shop TO readonly_user;
GRANT USAGE   ON SCHEMA   public TO readonly_user;
GRANT SELECT  ON ALL TABLES IN SCHEMA public TO readonly_user;

-- Future tables created by admin should also be readable.
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT SELECT ON TABLES TO readonly_user;

-- Explicitly deny everything else (Postgres has no implicit grants here, but
-- being explicit makes intent obvious in audits).
REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER
    ON ALL TABLES IN SCHEMA public FROM readonly_user;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE TEMPORARY ON DATABASE shop FROM PUBLIC;

-- Server-side limits that hold even if the app forgets to set them.
ALTER ROLE readonly_user SET statement_timeout = '15s';
ALTER ROLE readonly_user SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE readonly_user SET default_transaction_read_only = on;

-- Functions every role can call by default that a generated query has no
-- business calling: killing other sessions (every app query shares this
-- role), sleeping, and session-wide advisory locks that survive the
-- transaction and stay on the pooled connection.
DO $$
DECLARE fn regprocedure;
BEGIN
    FOR fn IN
        SELECT p.oid::regprocedure
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'pg_catalog'
          AND (p.proname IN ('pg_terminate_backend', 'pg_cancel_backend',
                             'pg_sleep', 'pg_sleep_for', 'pg_sleep_until')
               OR p.proname LIKE 'pg\_advisory\_%'
               OR p.proname LIKE 'pg\_try\_advisory\_%')
    LOOP
        EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC', fn);
    END LOOP;
END
$$;
