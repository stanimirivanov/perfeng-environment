# The provisioner and operator never share API credentials with this pod.
readonly trust=/etc/perfeng/postgres-trust/ca.pem
readonly host=perfeng-checkout-db-rw.perf-platform.svc.cluster.local

refuse() {
    printf '%s\n' "$1" >&2
    exit 64
}

approval_value() {
    value=
    IFS= read -r value < "/approval/$1" || [ -n "$value" ]
    [ -n "$value" ] || refuse '[CHECKOUT_APPROVAL] Missing approved input.'
}

credential() {
    value=
    IFS= read -r value < "$1" || [ -n "$value" ]
    [ -n "$value" ] || refuse '[CHECKOUT_INPUT] Missing required credential.'
}

checksum() {
    if [ -x /checkout-bin/busybox ]; then
        /checkout-bin/busybox sha256sum "$1"
    else
        sha256sum "$1"
    fi
}

approve_database_hook() {
    [ -s /approval/binding.json ] || refuse '[CHECKOUT_APPROVAL] Missing selection binding.'
    approval_value mode
    mode=$value
    case "$mode" in
        first-install|repeat) ;;
        *) refuse '[CHECKOUT_APPROVAL] Unknown checkout mode.' ;;
    esac
    approval_value run-id
    run_id=$value
    case "$run_id" in
        *[!A-Za-z0-9-]*|'') refuse '[CHECKOUT_APPROVAL] Invalid run identity.' ;;
    esac
    [ "${#run_id}" -le 80 ] || refuse '[CHECKOUT_APPROVAL] Invalid run identity.'
    printf 'Checkout run %s.\n' "$run_id"
    approval_value ca-sha256
    CHECKOUT_CA_SHA256=$value
    stamp=$(checksum "$trust" 2>/dev/null) ||
        refuse '[CHECKOUT_TRUST] Unable to verify the mounted PostgreSQL CA.'
    [ "${stamp%% *}" = "$CHECKOUT_CA_SHA256" ] ||
        refuse '[CHECKOUT_TRUST] The mounted PostgreSQL CA differs from the reviewed digest.'
    export CHECKOUT_CA_SHA256
}
