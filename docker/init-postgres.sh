#!/bin/sh
(
    set -eu
    REPAIR_OWNER_PASSWORD="$(cat /run/secrets/owner_password)"
    REPAIR_APP_PASSWORD="$(cat /run/secrets/app_password)"
    if [ -z "$REPAIR_OWNER_PASSWORD" ] || [ -z "$REPAIR_APP_PASSWORD" ]; then
        echo "Database role secrets must be filled before initialization." >&2
        exit 1
    fi
    export REPAIR_OWNER_PASSWORD REPAIR_APP_PASSWORD

    psql --no-psqlrc --set=ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv owner_password REPAIR_OWNER_PASSWORD
\getenv app_password REPAIR_APP_PASSWORD

BEGIN;
SET LOCAL password_encryption = 'scram-sha-256';
CREATE ROLE repair_owner LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT PASSWORD :'owner_password';
CREATE ROLE repair_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT PASSWORD :'app_password';
ALTER DATABASE repair OWNER TO repair_owner;
REVOKE ALL ON DATABASE repair FROM PUBLIC;
GRANT CONNECT ON DATABASE repair TO repair_app;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
COMMIT;
SQL
)
