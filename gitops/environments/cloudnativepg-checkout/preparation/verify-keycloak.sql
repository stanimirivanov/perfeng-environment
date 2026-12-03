BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL search_path = pg_catalog, pg_temp;
DO $body$
BEGIN
    IF current_user <> 'perfeng_checkout_keycloak' OR session_user <> current_user
       OR current_database() <> 'keycloak'
       OR NOT EXISTS (
           SELECT FROM pg_stat_ssl WHERE pid = pg_backend_pid() AND ssl AND version IN ('TLSv1.2','TLSv1.3')
       )
       OR NOT EXISTS (
           SELECT FROM pg_roles login WHERE rolname = current_user AND rolcanlogin AND rolinherit
             AND rolconnlimit = -1 AND rolvaliduntil IS NULL
             AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
             AND shobj_description(login.oid, 'pg_authid') = 'perfeng CloudNativePG checkout Keycloak login v1'
             AND NOT EXISTS (SELECT FROM pg_auth_members WHERE login.oid IN (roleid, member))
             AND NOT EXISTS (SELECT FROM pg_db_role_setting WHERE setrole = login.oid)
             AND NOT EXISTS (SELECT FROM pg_database WHERE datdba = login.oid AND datname <> 'keycloak')
       )
       OR NOT EXISTS (
           SELECT FROM pg_database db WHERE db.datname = 'keycloak' AND db.datdba = current_user::regrole
             AND db.datallowconn AND NOT db.datistemplate AND db.datconnlimit = -1
             AND db.datacl::text = '{perfeng_checkout_keycloak=CTc/perfeng_checkout_keycloak}'
             AND shobj_description(db.oid, 'pg_database') = 'perfeng CloudNativePG checkout Keycloak database v1'
             AND NOT EXISTS (SELECT FROM pg_db_role_setting WHERE setdatabase = db.oid)
       )
       OR NOT EXISTS (
           SELECT FROM pg_namespace
           WHERE nspname = 'public' AND nspowner = 'pg_database_owner'::regrole
             AND has_schema_privilege(current_user, oid, 'CREATE')
             AND has_schema_privilege(current_user, oid, 'USAGE')
       ) THEN
        RAISE EXCEPTION 'Keycloak database, login or public schema differs from the reviewed state';
    END IF;
END;
$body$;
COMMIT;
