BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL search_path = pg_catalog, pg_temp;
DO $body$
BEGIN
    IF current_user <> 'perfeng_migration' OR session_user <> current_user
       OR current_database() <> 'perfeng'
       OR NOT EXISTS (
           SELECT FROM pg_stat_ssl WHERE pid = pg_backend_pid() AND ssl AND version IN ('TLSv1.2','TLSv1.3')
       )
       OR NOT EXISTS (
           SELECT FROM pg_database WHERE datname = 'perfeng' AND datdba = 'postgres'::regrole
             AND datallowconn AND NOT datistemplate
       )
       OR (
           SELECT count(*) FROM pg_roles login
           WHERE rolname IN ('perfeng_migration','perfeng_runtime') AND rolcanlogin AND rolinherit
             AND rolconnlimit = -1 AND rolvaliduntil IS NULL
             AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
             AND shobj_description(login.oid, 'pg_authid') = 'perfeng CloudNativePG checkout Control Plane login v1'
             AND NOT EXISTS (SELECT FROM pg_auth_members WHERE login.oid IN (roleid, member))
             AND NOT EXISTS (SELECT FROM pg_db_role_setting WHERE setrole = login.oid)
             AND NOT EXISTS (SELECT FROM pg_database WHERE datdba = login.oid)
             AND has_database_privilege(login.oid, 'perfeng', 'CONNECT')
             AND has_database_privilege(login.oid, 'perfeng', 'CREATE') = (login.rolname = 'perfeng_migration')
             AND NOT has_database_privilege(login.oid, 'perfeng', 'TEMPORARY')
             AND NOT has_database_privilege(login.oid, 'perfeng', 'CONNECT WITH GRANT OPTION')
             AND NOT has_database_privilege(login.oid, 'perfeng', 'CREATE WITH GRANT OPTION')
       ) <> 2 THEN
        RAISE EXCEPTION 'Control Plane logins or database authority differ from the reviewed state';
    END IF;
END;
$body$;
COMMIT;
