set +x
set -eu
. /preparation/approval.sh
approve_database_hook
if [ "$mode" = repeat ]; then
    echo 'Checkout native migration skipped on repeat.'
    exit 0
fi
credential /inputs/migration/password
export PGPASSWORD="$value"
export PERFENG_DATABASE_URL="postgresql://perfeng_migration@$host:5432/perfeng?sslmode=verify-full&sslrootcert=$trust&connect_timeout=5"
if ! /usr/local/bin/migrate >/dev/null 2>&1; then
    refuse '[CHECKOUT_MIGRATION] Native migration failed. Review retained state.'
fi
echo 'Checkout native migration verified.'
