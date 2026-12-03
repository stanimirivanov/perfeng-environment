SET lock_timeout = '5s';
SET statement_timeout = '30s';
SELECT pg_catalog.pg_advisory_lock(706572, 448) AS locked \gset

SELECT perfeng_preparation.check_bind_policy() AS checked \gset
\getenv keycloak_password KEYCLOAK_PASSWORD
SELECT perfeng_preparation.start_keycloak($1::text) AS database_oid
\bind :keycloak_password
\gset
\unset keycloak_password

-- CREATE DATABASE is a top-level statement. The approved OID is returned by
-- the protected routine. This session holds the lock through finalization.
CREATE DATABASE keycloak TEMPLATE template0 OID :database_oid ALLOW_CONNECTIONS false;
SELECT perfeng_preparation.finish_keycloak() AS finalized \gset
