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
       OR EXISTS (SELECT FROM pg_namespace WHERE nspname = 'perfeng_control')
       OR EXISTS (SELECT FROM pg_stat_activity WHERE datname = 'perfeng' AND usename = 'perfeng_runtime') THEN
        RAISE EXCEPTION 'Migration requires reviewed ownership, an absent schema and quiescent runtime';
    END IF;
END;
$body$;
COMMIT;
