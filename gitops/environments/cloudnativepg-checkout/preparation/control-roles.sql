SET lock_timeout = '5s';
SET statement_timeout = '30s';
SELECT perfeng_preparation.check_bind_policy() AS checked \gset
\getenv migration_password MIGRATION_PASSWORD
\getenv runtime_password RUNTIME_PASSWORD
SELECT perfeng_preparation.prepare_control_roles($1::text, $2::text) AS prepared
\bind :migration_password :runtime_password
\gset
\unset migration_password
\unset runtime_password
