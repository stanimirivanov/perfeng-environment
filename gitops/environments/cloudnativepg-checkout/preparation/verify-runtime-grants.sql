-- Qualify the same effective privileges as the schema-owner grant transaction.
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL search_path = pg_catalog, pg_temp;
DO $guard$
BEGIN
  IF current_user <> 'perfeng_migration' OR session_user <> 'perfeng_migration' THEN
    RAISE EXCEPTION 'Runtime grants require the migration owner connection';
  END IF;
  IF EXISTS (SELECT FROM pg_roles WHERE rolname=current_user
             AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)) THEN
    RAISE EXCEPTION 'Migration owner has unexpected authority';
  END IF;
  IF NOT EXISTS (SELECT FROM pg_namespace WHERE nspname='perfeng_control'
                 AND pg_get_userbyid(nspowner)=current_user) THEN
    RAISE EXCEPTION 'Reviewed schema owner is missing';
  END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='perfeng_runtime' AND rolcanlogin
                 AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls))
     OR EXISTS (SELECT FROM pg_auth_members WHERE member=(SELECT oid FROM pg_roles WHERE rolname='perfeng_runtime'))
     OR has_database_privilege('perfeng_runtime',current_database(),'CREATE') THEN
    RAISE EXCEPTION 'Runtime identity has unexpected authority';
  END IF;
  IF EXISTS (SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
             WHERE n.nspname='perfeng_control' AND pg_get_userbyid(c.relowner)<>current_user) THEN
    RAISE EXCEPTION 'Schema contains an object owned by another identity';
  END IF;
  IF EXISTS (
    SELECT FROM (VALUES ('runs'),('create_bindings'),('baselines'),('artifacts'),
                 ('kubernetes_executions'),('reconciliation_leases'),
                 ('benchmark_target_reservations'),('schema_migrations'),('run_services'),
                 ('service_grants'),('service_administrators'),('service_access_audit'),
                 ('identity_enrollments'),('identity_delegations'),('identity_policy_audit')) required(name)
    LEFT JOIN pg_namespace n ON n.nspname='perfeng_control'
    LEFT JOIN pg_class c ON c.relnamespace=n.oid AND c.relname=required.name
    WHERE c.oid IS NULL OR c.relkind<>'r' OR pg_get_userbyid(c.relowner)<>current_user
  ) THEN
    RAISE EXCEPTION 'Required migration-owned tables are missing';
  END IF;
  IF EXISTS (SELECT FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
             JOIN pg_namespace n ON n.oid=c.relnamespace
             WHERE n.nspname='perfeng_control' AND a.attacl IS NOT NULL) THEN
    RAISE EXCEPTION 'Column grants require separate review';
  END IF;
END;
$guard$;
DO $verify$
DECLARE object record; privilege text; expected text[];
BEGIN
  IF NOT has_schema_privilege('perfeng_runtime','perfeng_control','USAGE')
     OR has_schema_privilege('perfeng_runtime','perfeng_control','CREATE')
     OR has_schema_privilege('perfeng_runtime','perfeng_control','USAGE WITH GRANT OPTION') THEN
    RAISE EXCEPTION 'Runtime schema privileges differ from policy';
  END IF;
  IF EXISTS (
    SELECT FROM (VALUES
      ('perfeng_control.lock_named_checkout_authority(text,text,text,text,text)', true),
      ('perfeng_control.bind_named_checkout(text,text,text,text,text,text,text,text)', true),
      ('perfeng_control.set_service_grant(text,text,text,text,text,boolean,text)', false)
    ) AS expected_function(signature, runtime_execute)
    WHERE to_regprocedure(signature) IS NULL
       OR has_function_privilege('perfeng_runtime', signature, 'EXECUTE') IS DISTINCT FROM runtime_execute
       OR has_function_privilege('perfeng_runtime', signature, 'EXECUTE WITH GRANT OPTION')
  ) THEN
    RAISE EXCEPTION 'Runtime function privileges differ from policy';
  END IF;
  FOR object IN SELECT c.oid,c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname='perfeng_control' AND c.relkind IN ('r','p','v','m','f') LOOP
    expected := CASE WHEN object.relname IN ('runs','create_bindings','baselines',
                        'reconciliation_leases','benchmark_target_reservations')
                     THEN ARRAY['SELECT','INSERT','UPDATE']
                     WHEN object.relname IN ('artifacts','kubernetes_executions')
                     THEN ARRAY['SELECT','INSERT']
                     WHEN object.relname IN ('identity_enrollments','identity_delegations','run_services','service_grants')
                     THEN ARRAY['SELECT'] ELSE ARRAY[]::text[] END;
    FOREACH privilege IN ARRAY ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER','MAINTAIN'] LOOP
      IF has_table_privilege('perfeng_runtime',object.oid,privilege) IS DISTINCT FROM (privilege=ANY(expected))
         OR has_table_privilege('perfeng_runtime',object.oid,privilege || ' WITH GRANT OPTION') THEN
        RAISE EXCEPTION 'Runtime table privileges differ from policy';
      END IF;
    END LOOP;
  END LOOP;
END;
$verify$;
DO $verify_additional_authority$
BEGIN
  -- PostgreSQL cannot call a trigger routine directly; its trigger ACL semantics
  -- belong to the pinned migrations. Deny every additional callable routine.
  IF EXISTS (
    SELECT FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
    WHERE n.nspname='perfeng_control' AND (
      has_function_privilege('perfeng_runtime', p.oid, 'EXECUTE WITH GRANT OPTION')
      OR (p.prorettype NOT IN ('trigger'::regtype, 'event_trigger'::regtype)
          AND p.oid NOT IN (
              'perfeng_control.lock_named_checkout_authority(text,text,text,text,text)'::regprocedure,
              'perfeng_control.bind_named_checkout(text,text,text,text,text,text,text,text)'::regprocedure
          )
          AND has_function_privilege('perfeng_runtime', p.oid, 'EXECUTE'))
    )
  ) THEN
    RAISE EXCEPTION 'Runtime callable routine privileges differ from policy';
  END IF;
  IF EXISTS (
    SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
    WHERE n.nspname='perfeng_control'
      AND CASE WHEN c.relkind='S'
        THEN has_sequence_privilege('perfeng_runtime', c.oid, 'USAGE, SELECT, UPDATE')
      END
  ) THEN
    RAISE EXCEPTION 'Runtime sequence privileges differ from policy';
  END IF;
END;
$verify_additional_authority$;
COMMIT;
