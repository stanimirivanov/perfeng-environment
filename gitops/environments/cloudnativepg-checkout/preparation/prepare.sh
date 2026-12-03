set +x
set -eu
if [ "$#" -ne 2 ]; then
    echo '[CHECKOUT_MODE] Supply the reviewed checkout stage and mode.' >&2
    exit 64
fi
stage=$1
mode=$2
case "$mode:$stage" in
    first-install:admission|first-install:keycloak|first-install:control-roles|first-install:migration-admission|\
    first-install:qualification|first-install:runtime-grants|\
    repeat:keycloak|repeat:control-roles|repeat:qualification|repeat:runtime-grants) ;;
    *) echo '[CHECKOUT_MODE] Unsupported checkout stage or mode.' >&2; exit 64 ;;
esac

# A mounted public CA and its independently reviewed digest travel separately.
if ! ca=$(sha256sum /etc/perfeng/postgres-trust/ca.pem 2>/dev/null) ||
   [ "${ca%% *}" != "${CHECKOUT_CA_SHA256:-}" ]; then
    echo '[CHECKOUT_TRUST] The mounted PostgreSQL CA differs from the reviewed digest.' >&2
    exit 64
fi
unset PGHOSTADDR PGSERVICE PGSERVICEFILE PGPASSFILE PGOPTIONS
export PGHOST=perfeng-checkout-db-rw.perf-platform.svc.cluster.local PGPORT=5432
export PGSSLMODE=verify-full PGSSLROOTCERT=/etc/perfeng/postgres-trust/ca.pem PGSSLMINPROTOCOLVERSION=TLSv1.2
export PGREQUIREAUTH=scram-sha-256 PGGSSENCMODE=disable PGCONNECT_TIMEOUT=5
export PGAPPNAME="perfeng-cnpg-$mode-$stage"
export PGOPTIONS='-c statement_timeout=30000 -c lock_timeout=5000'
if [ "$mode" = repeat ]; then
    if [ -n "${PROVISIONING_PASSWORD+x}" ]; then
        echo '[CHECKOUT_INPUT] Repeat must omit the provisioning credential.' >&2
        exit 64
    fi
    PGOPTIONS="$PGOPTIONS -c default_transaction_read_only=on"
fi

require_password() {
    if [ -z "$1" ]; then
        echo '[CHECKOUT_INPUT] A required database credential is absent.' >&2
        exit 64
    fi
}
run_sql() {
    if ! PGUSER="$1" PGPASSWORD="$2" PGDATABASE="$3" \
        psql -X -w -qAt -v ON_ERROR_STOP=1 -f "$4" >/dev/null 2>&1; then
        printf '[CHECKOUT_DATABASE] %s refused. Check TLS and retained state privately.\n' "$stage" >&2
        exit 1
    fi
}

dir=$(dirname "$0")
case "$stage" in
    admission)
        require_password "${PROVISIONING_PASSWORD:-}"
        run_sql perfeng_checkout_provisioner "$PROVISIONING_PASSWORD" perfeng "$dir/first-install-admission.sql"
        ;;
    keycloak)
        require_password "${KEYCLOAK_PASSWORD:-}"
        if [ "$mode" = first-install ]; then
            require_password "${PROVISIONING_PASSWORD:-}"
            if [ "$KEYCLOAK_PASSWORD" = "$PROVISIONING_PASSWORD" ]; then
                echo '[CHECKOUT_INPUT] Provisioning and application credentials must be distinct.' >&2
                exit 64
            fi
            run_sql perfeng_checkout_provisioner "$PROVISIONING_PASSWORD" perfeng "$dir/keycloak-database.sql"
        fi
        run_sql perfeng_checkout_keycloak "$KEYCLOAK_PASSWORD" keycloak "$dir/verify-keycloak.sql"
        ;;
    control-roles)
        require_password "${MIGRATION_PASSWORD:-}"
        require_password "${RUNTIME_PASSWORD:-}"
        if [ "$mode" = first-install ]; then
            require_password "${PROVISIONING_PASSWORD:-}"
            if [ "$MIGRATION_PASSWORD" = "$PROVISIONING_PASSWORD" ] ||
               [ "$RUNTIME_PASSWORD" = "$PROVISIONING_PASSWORD" ] ||
               [ "$MIGRATION_PASSWORD" = "$RUNTIME_PASSWORD" ]; then
                echo '[CHECKOUT_INPUT] Provisioning and application credentials must be distinct.' >&2
                exit 64
            fi
            run_sql perfeng_checkout_provisioner "$PROVISIONING_PASSWORD" perfeng "$dir/control-roles.sql"
        fi
        run_sql perfeng_migration "$MIGRATION_PASSWORD" perfeng "$dir/verify-control-roles.sql"
        run_sql perfeng_runtime "$RUNTIME_PASSWORD" perfeng "$dir/verify-runtime-login.sql"
        ;;
    migration-admission)
        require_password "${MIGRATION_PASSWORD:-}"
        run_sql perfeng_migration "$MIGRATION_PASSWORD" perfeng "$dir/migration-admission.sql"
        ;;
    qualification)
        require_password "${MIGRATION_PASSWORD:-}"
        run_sql perfeng_migration "$MIGRATION_PASSWORD" perfeng /release-sql/schema-qualification.sql
        ;;
    runtime-grants)
        require_password "${MIGRATION_PASSWORD:-}"
        case "$mode" in
            first-install) sql=/release-sql/runtime-grants.sql ;;
            repeat) sql="$dir/verify-runtime-grants.sql" ;;
        esac
        run_sql perfeng_migration "$MIGRATION_PASSWORD" perfeng "$sql"
        ;;
esac
printf 'Checkout %s verified (%s).\n' "$stage" "$mode"
