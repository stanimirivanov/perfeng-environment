set +x
if [ -z "${PGPASSWORD:-}" ] || [ -z "${MIGRATION_PASSWORD:-}" ] || [ -z "${RUNTIME_PASSWORD:-}" ] ||
    [ "$MIGRATION_PASSWORD" = "$RUNTIME_PASSWORD" ] || [ "$MIGRATION_PASSWORD" = "$PGPASSWORD" ] ||
    [ "$RUNTIME_PASSWORD" = "$PGPASSWORD" ]; then
    echo '[DATABASE_INPUT] Separate PostgreSQL administrator, migration and runtime passwords are required.' >&2
    exit 64
fi

if ! result=$(psql -X -w -qAt -v ON_ERROR_STOP=1 2>/dev/null <<'SQL'
BEGIN;
SET LOCAL search_path = pg_catalog;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '15s';
SELECT pg_advisory_xact_lock(70657266439) AS locked \gset
SELECT count(*) = 0 AS roles_absent, count(*) = 2 AND bool_and(
         r.rolcanlogin AND r.rolinherit AND r.rolconnlimit = -1 AND r.rolvaliduntil IS NULL
         AND NOT (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls)
         AND shobj_description(r.oid, 'pg_authid') = 'perfeng checkout-439 control plane login v1'
         AND NOT EXISTS (SELECT FROM pg_auth_members m WHERE r.oid IN (m.roleid, m.member))
         AND NOT EXISTS (SELECT FROM pg_db_role_setting s WHERE s.setrole = r.oid)
         AND NOT EXISTS (SELECT FROM pg_database d WHERE d.datdba = r.oid)
         AND has_database_privilege(r.oid, current_database(), 'CONNECT')
         AND has_database_privilege(r.oid, current_database(), 'CREATE') = (r.rolname = 'perfeng_migration')
         AND NOT has_database_privilege(r.oid, current_database(), 'CONNECT WITH GRANT OPTION')
         AND NOT has_database_privilege(r.oid, current_database(), 'CREATE WITH GRANT OPTION')
       ) IS TRUE AS roles_match
  FROM pg_roles r WHERE r.rolname IN ('perfeng_migration', 'perfeng_runtime') \gset
SELECT current_user = 'postgres' AND session_user = current_user AND EXISTS (
         SELECT FROM pg_database WHERE datname = 'perfeng' AND datname = current_database()
           AND datdba = current_user::regrole AND datallowconn AND NOT datistemplate
       ) AND NOT EXISTS (
         SELECT FROM pg_namespace WHERE nspname = 'perfeng_control' AND (
           :'roles_absent'::boolean OR pg_get_userbyid(nspowner) <> 'perfeng_migration'
         )
       ) AS database_matches \gset
\if :database_matches
\else
  \echo ownership-conflict
  \quit
\endif
\if :roles_absent
  -- Keep password-bearing role creation out of client and server logs.
  SET LOCAL log_statement = 'none';
  SET LOCAL log_duration = off;
  SET LOCAL log_min_duration_statement = -1;
  SET LOCAL log_min_duration_sample = -1;
  SET LOCAL log_transaction_sample_rate = 0;
  SET LOCAL log_min_error_statement = 'panic';
  SET LOCAL log_error_verbosity = 'terse';
  SET LOCAL password_encryption = 'scram-sha-256';
  \getenv migration_password MIGRATION_PASSWORD
  \getenv runtime_password RUNTIME_PASSWORD
  SELECT format('CREATE ROLE perfeng_migration LOGIN PASSWORD %L', :'migration_password') \gexec
  SELECT format('CREATE ROLE perfeng_runtime LOGIN PASSWORD %L', :'runtime_password') \gexec
  \unset migration_password
  \unset runtime_password
  COMMENT ON ROLE perfeng_migration IS 'perfeng checkout-439 control plane login v1';
  COMMENT ON ROLE perfeng_runtime IS 'perfeng checkout-439 control plane login v1';
  REVOKE CREATE ON DATABASE perfeng FROM PUBLIC;
  GRANT CONNECT, CREATE ON DATABASE perfeng TO perfeng_migration;
  GRANT CONNECT ON DATABASE perfeng TO perfeng_runtime;
\elif :roles_match
\else
  \echo ownership-conflict
  \quit
\endif
COMMIT;
\echo verified
SQL
); then
    echo '[DATABASE_ROLES] Database role preparation failed. Check verified TLS and the retained database state privately.' >&2
    exit 1
fi
if [ "$result" != verified ]; then
    echo '[DATABASE_OWNERSHIP] Existing database or roles differ from the reviewed owner and scope.' >&2
    exit 1
fi

tls='SELECT version FROM pg_catalog.pg_stat_ssl WHERE pid = pg_backend_pid() AND ssl'
verify_login() {
    if version=$(PGUSER="$1" PGPASSWORD="$2" psql -X -w -qAt -v ON_ERROR_STOP=1 -c "$tls" 2>/dev/null); then
        case "$version" in TLSv1.2|TLSv1.3) return 0 ;; esac
    fi
    echo '[DATABASE_LOGIN] A Control Plane connection did not prove the required authentication and TLS.' >&2
    exit 1
}
verify_login perfeng_migration "$MIGRATION_PASSWORD"
verify_login perfeng_runtime "$RUNTIME_PASSWORD"
echo 'Control Plane database roles and logins verified with TLS.'
