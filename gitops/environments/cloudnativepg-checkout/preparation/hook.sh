set +x
set -eu
. /preparation/approval.sh
approve_database_hook
stage=$1

if [ "$stage" = sql-probe ]; then
    credential /inputs/probe/password
    export PGPASSWORD="$value" PGUSER=perfeng_checkout_probe PGDATABASE=postgres
    export PGHOST="$host" PGPORT=5432 PGSSLMODE=verify-full PGSSLROOTCERT="$trust"
    export PGSSLMINPROTOCOLVERSION=TLSv1.2 PGREQUIREAUTH=scram-sha-256 PGGSSENCMODE=disable
    export PGCONNECT_TIMEOUT=5 PGOPTIONS='-c statement_timeout=5000 -c default_transaction_read_only=on'
    for delay in 1 1 2 3 5 8 13; do
        if [ "$(psql -X -w -qAt -v ON_ERROR_STOP=1 \
            -c "SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()" 2>/dev/null)" = t ]; then
            echo 'Checkout verified SQL connection.'
            exit 0
        fi
        sleep "$delay"
    done
    refuse '[CHECKOUT_DATABASE] Verified SQL probe refused.'
fi

case "$stage" in
    keycloak-database|control-roles)
        if [ "$mode" = first-install ]; then
            credential /inputs/provisioning/password
            export PROVISIONING_PASSWORD="$value"
        else
            [ ! -e /inputs/provisioning/password ] ||
                refuse '[CHECKOUT_INPUT] Repeat must omit the provisioning credential.'
        fi
        ;;
esac
case "$stage" in
    keycloak-database)
        credential /inputs/keycloak/password
        export KEYCLOAK_PASSWORD="$value"
        stage=keycloak
        if [ "$mode" = first-install ]; then
            /bin/sh /preparation/prepare.sh admission "$mode"
        fi
        ;;
    control-roles)
        credential /inputs/runtime/password
        export RUNTIME_PASSWORD="$value"
        ;;
    migration-admission)
        if [ "$mode" = repeat ]; then
            echo 'Checkout migration admission skipped on repeat.'
            exit 0
        fi
        ;;
esac
case "$stage" in
    control-roles|migration-admission|qualification|runtime-grants)
        credential /inputs/migration/password
        export MIGRATION_PASSWORD="$value"
        ;;
esac
exec /bin/sh /preparation/prepare.sh "$stage" "$mode"
