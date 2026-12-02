set +x
if [ -z "${PGPASSWORD:-}" ] || [ -z "${KEYCLOAK_PASSWORD:-}" ] ||
    [ "$KEYCLOAK_PASSWORD" = "$PGPASSWORD" ]; then
    echo '[DATABASE_INPUT] Separate PostgreSQL administrator and Keycloak passwords are required.' >&2
    exit 64
fi

# The pinned HBA admits TCP DBA access to perfeng only. The new login owns
# only the keycloak database, including its initial public schema via
# pg_database_owner. It has no cluster-wide creation or administration.
if ! result=$(psql -X -w -qAt -v ON_ERROR_STOP=1 2>/dev/null <<'SQL'
SET search_path = pg_catalog;
SET lock_timeout = '5s';
SET statement_timeout = '30s';
SELECT pg_advisory_lock(70657266439) AS locked \gset
WITH retained_state AS (
  SELECT NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'perfeng_checkout_keycloak') AS role_absent,
         NOT EXISTS (SELECT FROM pg_database WHERE datname = 'keycloak') AS database_absent
)
SELECT role_absent,
       role_absent = database_absent AND NOT EXISTS (
         SELECT FROM pg_roles r WHERE r.rolname = 'perfeng_checkout_keycloak' AND (
           NOT r.rolcanlogin OR NOT r.rolinherit OR r.rolconnlimit <> -1 OR r.rolvaliduntil IS NOT NULL
           OR r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls
           OR shobj_description(r.oid, 'pg_authid') IS DISTINCT FROM 'perfeng checkout-439 keycloak login v1'
           OR EXISTS (SELECT FROM pg_auth_members m WHERE r.oid IN (m.roleid, m.member))
           OR EXISTS (SELECT FROM pg_db_role_setting s WHERE s.setrole = r.oid)
           OR EXISTS (SELECT FROM pg_database d WHERE d.datdba = r.oid AND d.datname <> 'keycloak')
         )
       ) AND NOT EXISTS (
         SELECT FROM pg_database d WHERE d.datname = 'keycloak' AND (
           pg_get_userbyid(d.datdba) IS DISTINCT FROM 'perfeng_checkout_keycloak'
           OR NOT d.datallowconn OR d.datistemplate OR d.datconnlimit <> -1
           OR d.datacl::text IS DISTINCT FROM '{perfeng_checkout_keycloak=CTc/perfeng_checkout_keycloak}'
           OR shobj_description(d.oid, 'pg_database') IS DISTINCT FROM 'perfeng checkout-439 keycloak database v1'
         )
       ) AS ownership_matches FROM retained_state \gset
\if :ownership_matches
\else
  \echo ownership-conflict
  \quit
\endif
\if :role_absent
  BEGIN;
  -- Authentication uses SCRAM, and neither the SQL client nor the DBA
  -- session emits password-bearing statements or error details.
  SET LOCAL log_statement = 'none';
  SET LOCAL log_duration = off;
  SET LOCAL log_min_duration_statement = -1;
  SET LOCAL log_min_duration_sample = -1;
  SET LOCAL log_transaction_sample_rate = 0;
  SET LOCAL log_min_error_statement = 'panic';
  SET LOCAL log_error_verbosity = 'terse';
  SET LOCAL password_encryption = 'scram-sha-256';
  \getenv keycloak_password KEYCLOAK_PASSWORD
  SELECT format('CREATE ROLE perfeng_checkout_keycloak LOGIN PASSWORD %L', :'keycloak_password') \gexec
  \unset keycloak_password
  COMMENT ON ROLE perfeng_checkout_keycloak IS 'perfeng checkout-439 keycloak login v1';
  COMMIT;
  -- CREATE DATABASE cannot share a transaction with the owner marker and
  -- ACL. A stopped partial creation stays closed and requires owner review.
  CREATE DATABASE keycloak OWNER perfeng_checkout_keycloak TEMPLATE template0 ALLOW_CONNECTIONS false;
  BEGIN;
  REVOKE ALL ON DATABASE keycloak FROM PUBLIC;
  COMMENT ON DATABASE keycloak IS 'perfeng checkout-439 keycloak database v1';
  ALTER DATABASE keycloak ALLOW_CONNECTIONS true;
  COMMIT;
\endif
\echo verified
SQL
); then
    echo '[KEYCLOAK_DATABASE] Database preparation failed. Check verified TLS and the retained database state privately.' >&2
    exit 1
fi
if [ "$result" != verified ]; then
    echo '[KEYCLOAK_OWNERSHIP] The database and login must both be absent or match the reviewed owner and scope.' >&2
    exit 1
fi

# Test the same database, user, server name and CA consumed by Keycloak JDBC.
if ! tls=$(PGPASSWORD="$KEYCLOAK_PASSWORD" PGDATABASE=keycloak PGUSER=perfeng_checkout_keycloak \
    psql -X -w -qAt -v ON_ERROR_STOP=1 2>/dev/null <<'SQL'
SET search_path = pg_catalog;
SELECT version FROM pg_stat_ssl WHERE pid = pg_backend_pid() AND ssl AND EXISTS (
  SELECT FROM pg_namespace n JOIN pg_roles r ON r.oid = n.nspowner
  WHERE n.nspname = 'public' AND r.rolname = 'pg_database_owner'
    AND has_schema_privilege(current_user, n.oid, 'CREATE')
    AND has_schema_privilege(current_user, n.oid, 'USAGE')
);
SQL
); then
    echo '[KEYCLOAK_LOGIN] Keycloak could not authenticate using verified TLS.' >&2
    exit 1
fi
case "$tls" in
    TLSv1.2|TLSv1.3) ;;
    *) echo '[KEYCLOAK_LOGIN] Keycloak connection did not prove the required TLS, public schema owner and privileges.' >&2; exit 1 ;;
esac
printf 'Keycloak database owner and application login verified with %s.\n' "$tls"
