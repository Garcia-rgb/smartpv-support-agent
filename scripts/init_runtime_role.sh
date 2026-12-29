#!/bin/sh
set -eu

RUNTIME_USER="${POSTGRES_RUNTIME_USER:-agent_runtime}"
RUNTIME_PASSWORD="${POSTGRES_RUNTIME_PASSWORD:-agent_runtime_local}"
MIGRATION_USER="${POSTGRES_USER:-agent}"
TARGET_DB="${POSTGRES_DB:-agent}"

psql -v ON_ERROR_STOP=1 --username "${MIGRATION_USER}" --dbname "${TARGET_DB}" \
  -v runtime_user="${RUNTIME_USER}" \
  -v runtime_password="${RUNTIME_PASSWORD}" \
  -v migration_user="${MIGRATION_USER}" \
  -v target_db="${TARGET_DB}" <<'EOSQL'
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT', :'runtime_user', :'runtime_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'runtime_user')
\gexec

SELECT format('ALTER ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT', :'runtime_user', :'runtime_password')
\gexec

SELECT format('GRANT CONNECT ON DATABASE %I TO %I', :'target_db', :'runtime_user')
\gexec

SELECT format('GRANT USAGE ON SCHEMA public TO %I', :'runtime_user')
\gexec

SELECT format('REVOKE CREATE ON SCHEMA public FROM %I', :'runtime_user')
\gexec

SELECT format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO %I', :'runtime_user')
\gexec

SELECT format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO %I', :'runtime_user')
\gexec

SELECT format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I', :'migration_user', :'runtime_user')
\gexec

SELECT format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO %I', :'migration_user', :'runtime_user')
\gexec
EOSQL
