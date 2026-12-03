BEGIN READ ONLY;
DO $body$
BEGIN
    IF current_user <> 'perfeng_runtime' OR session_user <> current_user
       OR current_database() <> 'perfeng'
       OR NOT EXISTS (
           SELECT FROM pg_catalog.pg_stat_ssl
           WHERE pid = pg_catalog.pg_backend_pid() AND ssl AND version IN ('TLSv1.2','TLSv1.3')
       ) THEN
        RAISE EXCEPTION 'Control Plane runtime login did not use the reviewed TLS session';
    END IF;
END;
$body$;
COMMIT;
