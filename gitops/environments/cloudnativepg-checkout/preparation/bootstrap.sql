-- CloudNativePG runs this as postgres in the initial application database.
BEGIN;
SET LOCAL search_path = pg_catalog, pg_temp;
CREATE SCHEMA perfeng_preparation AUTHORIZATION postgres;
REVOKE ALL ON SCHEMA perfeng_preparation FROM PUBLIC;
GRANT USAGE ON SCHEMA perfeng_preparation TO perfeng_checkout_provisioner;

CREATE FUNCTION perfeng_preparation.check_logging_policy() RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $body$
BEGIN
    IF current_setting('log_duration') <> 'off'
       OR current_setting('log_min_duration_statement') <> '-1'
       OR current_setting('log_min_duration_sample') <> '-1'
       OR current_setting('log_transaction_sample_rate') <> '0'
       OR current_setting('log_parameter_max_length') <> '0'
       OR current_setting('log_parameter_max_length_on_error') <> '0'
       OR current_setting('debug_print_parse') <> 'off'
       OR current_setting('debug_print_rewritten') <> 'off'
       OR current_setting('debug_print_plan') <> 'off' THEN
        RAISE EXCEPTION 'Checkout preparation requires the reviewed PostgreSQL logging settings';
    END IF;
END;
$body$;

-- Reject an unsafe server configuration before the private bootstrap credential
-- is reconciled. A transaction sampled at entry can log even after SET LOCAL.
SELECT perfeng_preparation.check_logging_policy();

ALTER DATABASE perfeng OWNER TO postgres;
REVOKE ALL ON DATABASE perfeng FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
ALTER ROLE perfeng_checkout_provisioner LOGIN CREATEDB NOCREATEROLE NOSUPERUSER NOREPLICATION NOBYPASSRLS;
GRANT CONNECT ON DATABASE perfeng TO perfeng_checkout_provisioner;
ALTER ROLE perfeng_checkout_provisioner IN DATABASE perfeng SET log_parameter_max_length TO 0;
ALTER ROLE perfeng_checkout_provisioner IN DATABASE perfeng SET log_parameter_max_length_on_error TO 0;

CREATE TABLE perfeng_preparation.keycloak_creation (
    database_oid oid PRIMARY KEY,
    login_oid oid NOT NULL,
    backend_pid integer NOT NULL,
    backend_start timestamptz NOT NULL
);
REVOKE ALL ON perfeng_preparation.keycloak_creation FROM PUBLIC;

CREATE FUNCTION perfeng_preparation.check_provisioner() RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $body$
BEGIN
    IF session_user <> 'perfeng_checkout_provisioner'
       OR current_database() <> 'perfeng'
       OR NOT EXISTS (
           SELECT FROM pg_stat_ssl
           WHERE pid = pg_backend_pid() AND ssl AND version IN ('TLSv1.2','TLSv1.3')
       )
       OR NOT EXISTS (
           SELECT FROM pg_roles login WHERE rolname = session_user AND rolcanlogin AND rolcreatedb
             AND NOT (rolsuper OR rolcreaterole OR rolreplication OR rolbypassrls)
             AND NOT EXISTS (SELECT FROM pg_auth_members WHERE login.oid IN (roleid, member))
             AND has_database_privilege(login.oid, 'perfeng', 'CONNECT')
             AND NOT has_database_privilege(login.oid, 'perfeng',
                 'CREATE, TEMPORARY, CONNECT WITH GRANT OPTION')
       )
       OR NOT EXISTS (
           SELECT FROM pg_database
           WHERE datname = 'perfeng' AND datdba = 'postgres'::regrole AND datallowconn AND NOT datistemplate
       ) THEN
        RAISE EXCEPTION 'Provisioning requires the reviewed TLS session, perfeng owner and provisioner authority';
    END IF;
END;
$body$;

CREATE FUNCTION perfeng_preparation.check_bind_policy() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $body$
BEGIN
    PERFORM perfeng_preparation.check_provisioner();
    PERFORM perfeng_preparation.check_logging_policy();
END;
$body$;

CREATE FUNCTION perfeng_preparation.check_keycloak_absence() RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $body$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'perfeng_checkout_keycloak')
       OR EXISTS (SELECT FROM pg_database WHERE datname = 'keycloak')
       OR EXISTS (SELECT FROM perfeng_preparation.keycloak_creation) THEN
        RAISE EXCEPTION 'Keycloak ownership or absence differs';
    END IF;
END;
$body$;

CREATE FUNCTION perfeng_preparation.check_control_absence() RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $body$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname IN ('perfeng_migration','perfeng_runtime'))
       OR EXISTS (SELECT FROM pg_namespace WHERE nspname = 'perfeng_control') THEN
        RAISE EXCEPTION 'Control Plane ownership or absence differs';
    END IF;
END;
$body$;

CREATE FUNCTION perfeng_preparation.admit_first_install() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $body$
BEGIN
    IF current_setting('transaction_read_only') <> 'on' THEN
        RAISE EXCEPTION 'First-install admission requires a read-only transaction';
    END IF;
    PERFORM perfeng_preparation.check_provisioner();
    PERFORM perfeng_preparation.check_keycloak_absence();
    PERFORM perfeng_preparation.check_control_absence();
END;
$body$;

CREATE FUNCTION perfeng_preparation.check_keycloak_lock() RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $body$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_locks
        WHERE locktype = 'advisory' AND pid = pg_backend_pid() AND granted
          AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
          AND classid = 706572 AND objid = 448 AND objsubid = 2 AND mode = 'ExclusiveLock'
    ) THEN
        RAISE EXCEPTION 'Keycloak preparation requires the checkout advisory lock';
    END IF;
END;
$body$;

CREATE FUNCTION perfeng_preparation.create_login(login_name name, login_password text) RETURNS void
LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp
SET log_statement = 'none'
SET log_duration = 'off'
SET log_min_duration_statement = '-1'
SET log_min_duration_sample = '-1'
SET log_transaction_sample_rate = '0'
SET log_parameter_max_length = '0'
SET log_parameter_max_length_on_error = '0'
SET log_min_error_statement = 'panic'
SET log_error_verbosity = 'terse'
SET password_encryption = 'scram-sha-256'
AS $body$
BEGIN
    IF login_password IS NULL OR login_password = ''
       OR login_name NOT IN ('perfeng_checkout_keycloak','perfeng_migration','perfeng_runtime') THEN
        RAISE EXCEPTION 'Reviewed login input is missing';
    END IF;
    BEGIN
        EXECUTE format('CREATE ROLE %I LOGIN PASSWORD %L', login_name, login_password);
    EXCEPTION WHEN query_canceled OR assert_failure OR OTHERS THEN
        -- An inner utility statement can put the literal in its error context.
        RAISE EXCEPTION 'Provisioning role creation failed';
    END;
END;
$body$;

CREATE FUNCTION perfeng_preparation.start_keycloak(login_password text) RETURNS oid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $body$
DECLARE
    reserved_oid oid;
BEGIN
    PERFORM perfeng_preparation.check_provisioner();
    PERFORM perfeng_preparation.check_keycloak_lock();
    PERFORM perfeng_preparation.check_keycloak_absence();
    PERFORM perfeng_preparation.create_login('perfeng_checkout_keycloak', login_password);
    COMMENT ON ROLE perfeng_checkout_keycloak IS 'perfeng CloudNativePG checkout Keycloak login v1';

    -- Reserve a catalog identity before the top-level CREATE DATABASE. Bind the
    -- handoff to the role OID and this backend's lifetime as well as the lock.
    reserved_oid := pg_nextoid('pg_database'::regclass, 'oid', 'pg_database_oid_index'::regclass);
    INSERT INTO perfeng_preparation.keycloak_creation
    SELECT reserved_oid, 'perfeng_checkout_keycloak'::regrole, pg_backend_pid(), backend_start
    FROM pg_stat_activity WHERE pid = pg_backend_pid();
    RETURN reserved_oid;
END;
$body$;

CREATE FUNCTION perfeng_preparation.finish_keycloak() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $body$
BEGIN
    PERFORM perfeng_preparation.check_provisioner();
    PERFORM perfeng_preparation.check_keycloak_lock();
    -- Serialize the catalog validation and owner transfer against shared DDL.
    LOCK TABLE pg_authid, pg_database IN SHARE ROW EXCLUSIVE MODE;
    IF NOT EXISTS (
        SELECT
        FROM perfeng_preparation.keycloak_creation ticket
        JOIN pg_stat_activity backend ON backend.pid = ticket.backend_pid
                                      AND backend.backend_start = ticket.backend_start
        JOIN pg_roles login ON login.oid = ticket.login_oid
        JOIN pg_database db ON db.oid = ticket.database_oid
        JOIN pg_database template ON template.datname = 'template0'
        WHERE backend.pid = pg_backend_pid()
          AND login.rolname = 'perfeng_checkout_keycloak' AND login.rolcanlogin AND login.rolinherit
          AND NOT (login.rolsuper OR login.rolcreatedb OR login.rolcreaterole OR login.rolreplication OR login.rolbypassrls)
          AND login.rolconnlimit = -1 AND login.rolvaliduntil IS NULL
          AND shobj_description(login.oid, 'pg_authid') = 'perfeng CloudNativePG checkout Keycloak login v1'
          AND NOT EXISTS (SELECT FROM pg_auth_members WHERE login.oid IN (roleid, member))
          AND NOT EXISTS (SELECT FROM pg_database WHERE datdba = login.oid)
          AND db.datname = 'keycloak' AND db.datdba = session_user::regrole
          AND NOT db.datallowconn AND NOT db.datistemplate AND db.datconnlimit = -1 AND db.datacl IS NULL
          AND (db.encoding, db.datlocprovider, db.dattablespace, db.datcollate, db.datctype,
               db.datlocale, db.daticurules, db.datcollversion) IS NOT DISTINCT FROM
              (template.encoding, template.datlocprovider, template.dattablespace,
               template.datcollate, template.datctype, template.datlocale, template.daticurules,
               template.datcollversion)
          AND shobj_description(db.oid, 'pg_database') IS NULL
          AND NOT EXISTS (SELECT FROM pg_db_role_setting WHERE setdatabase = db.oid OR setrole = login.oid)
    ) THEN
        RAISE EXCEPTION 'Keycloak database does not match the guarded creation';
    END IF;
    ALTER DATABASE keycloak OWNER TO perfeng_checkout_keycloak;
    REVOKE ALL ON DATABASE keycloak FROM PUBLIC;
    COMMENT ON DATABASE keycloak IS 'perfeng CloudNativePG checkout Keycloak database v1';
    ALTER DATABASE keycloak ALLOW_CONNECTIONS true;
    DELETE FROM perfeng_preparation.keycloak_creation;
END;
$body$;

CREATE FUNCTION perfeng_preparation.prepare_control_roles(migration_password text, runtime_password text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $body$
BEGIN
    PERFORM pg_advisory_xact_lock(706572, 448);
    PERFORM perfeng_preparation.check_provisioner();
    PERFORM perfeng_preparation.check_control_absence();
    IF migration_password = runtime_password THEN
        RAISE EXCEPTION 'Control Plane logins require separate credentials';
    END IF;
    PERFORM perfeng_preparation.create_login('perfeng_migration', migration_password);
    PERFORM perfeng_preparation.create_login('perfeng_runtime', runtime_password);
    COMMENT ON ROLE perfeng_migration IS 'perfeng CloudNativePG checkout Control Plane login v1';
    COMMENT ON ROLE perfeng_runtime IS 'perfeng CloudNativePG checkout Control Plane login v1';
    GRANT CONNECT, CREATE ON DATABASE perfeng TO perfeng_migration;
    GRANT CONNECT ON DATABASE perfeng TO perfeng_runtime;
END;
$body$;

REVOKE ALL ON ALL FUNCTIONS IN SCHEMA perfeng_preparation FROM PUBLIC;
GRANT EXECUTE ON FUNCTION perfeng_preparation.admit_first_install(), perfeng_preparation.check_bind_policy(),
    perfeng_preparation.start_keycloak(text), perfeng_preparation.finish_keycloak(),
    perfeng_preparation.prepare_control_roles(text,text) TO perfeng_checkout_provisioner;
COMMIT;
