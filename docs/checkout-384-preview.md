# Checkout-384 Environment preview

## TL;DR

- Preview the disposable `perfeng/checkout-384` selection against an exact Environment commit and private target binding.
- The Deployment Lock selects the published Linux AMD64 Control Plane, the qualification chart and runtime package, and the reviewed bundle provenance.
- The preview checks the registered kind profile and renders the reviewed graph with automatic sync, pruning, and self-healing disabled.
- The graph pins PostgreSQL TLS, Keycloak, and the HTTPS routes. Complete the private handoffs and get approval before deployment.

## Verify the selection offline

Use the reviewed Environment checkout and stage its pinned Control Plane,
Packaging, and Infrastructure Git objects locally. Set `ENV_REVISION` to the
exact Environment commit and `BINDING` to the private binding. It must carry
the exact SHA-256 of [`deployments/checkout-384-control-plane.json`](../deployments/checkout-384-control-plane.json), the selected profile fingerprint,
and the observed `checkout-384` identity and loopback API endpoint. Keep the
binding and kubeconfig outside Git.

```bash
uv run --locked --offline python scripts/control_plane_health.py \
  --checkout-384 --checkout-binding "$BINDING" --revision "$ENV_REVISION" \
  --k8s-root "$K8S_ROOT" --control-plane-root "$CONTROL_PLANE_ROOT" \
  --infrastructure-root "$INFRASTRUCTURE_ROOT"
uv run --locked --offline python scripts/gitops.py render-checkout-root \
  --checkout-384 --revision "$ENV_REVISION"
kubectl kustomize gitops/environments/checkout-384
```

Expect the preview to verify the Environment commit, lock, profile and
private binding. The graph contains three namespaces, one AppProject and six
child Applications. SeaweedFS and the sample SUT retain their existing source
pins. The new PostgreSQL, Keycloak, and HTTPS children select one immutable
Environment source revision. Control Plane still selects the approved chart
and runtime package. All six children and the root disable automated sync,
prune, and self-heal. The `checkout-384` selection refuses live execution flags.

## TLS and routing

PostgreSQL requires TLS 1.2 or newer for TCP connections. Its HBA rules admit
only the documented database and login pairs with SCRAM authentication. The
local PostgreSQL process uses Unix socket peer authentication. PostgreSQL runs
in `perf-platform` as `postgres`, with server certificate SAN
`postgres.perf-platform.svc.cluster.local`. Client connections use
`sslmode=verify-full` with that hostname and the supplied PostgreSQL CA.
Keycloak connects to a separate `keycloak` database as
`perfeng_checkout_keycloak` and uses the same server trust. The PostgreSQL
NetworkPolicy admits the two application clients and the reviewed DB Jobs
whose Pod templates carry `perfeng.io/checkout-384-db-client: "true"`. Verify
the target pod CIDR and the private DBA connection path during the authorized
preflight. [PostgreSQL host-based authentication](https://www.postgresql.org/docs/17/auth-pg-hba-conf.html) · [Client certificate verification](https://www.postgresql.org/docs/17/libpq-ssl.html)

The Gateway terminates TLS on port `18458`. The two routes have exact
hostnames. `issuer.checkout-384.test` exposes the checkout realm and Keycloak
login resources. The issuer is
`https://issuer.checkout-384.test:18458/realms/checkout-384` and its JWKS path
appends `/protocol/openid-connect/certs`. `api.checkout-384.test` exposes the
Control Plane `/v1/runs` path and its descendants. Keycloak management probes
remain on the Pod. Keycloak imports the privately supplied realm on first
creation. Review the persisted realm before a restart or credential rotation.
[Keycloak reverse proxy guidance](https://www.keycloak.org/server/reverseproxy) · [Realm import behavior](https://www.keycloak.org/server/importExport)

## Complete the private deployment handoffs

Use the approved private channel for the values below and record only the
locator and evidence in the access-controlled operations record.

| Owner | Inputs and evidence to deliver |
| --- | --- |
| Database and PKI | In `perf-platform`, supply `perfeng-checkout-384-postgres-server-tls` with `tls.crt` and `tls.key`, and `perfeng-checkout-384-postgres-ca` with `ca.pem`. Supply `perfeng-postgres-auth/password` and the two verify-full DSNs in `perfeng-control-plane-database` as `migration-url` and `runtime-url`. Provision the separate Keycloak database and its owner, and supply `perfeng-checkout-384-keycloak-db/password`. Hand over the approved DBA path and restricted `perfeng_service_admin` and `perfeng_evidence_reader` access. |
| Identity and Service | Supply `perfeng-checkout-384-keycloak-realm/checkout-384-realm.json` and the temporary `perfeng-checkout-384-keycloak-bootstrap` Secret with `username` and `password`. Register the CI client for `private_key_jwt` and the human login/delegation clients for PKCE S256 and same-subject token exchange. Supply the distinct CI and named-reader identities, prove the intended Service grants and denial, and hand over the scoped Service administrator. |
| Gateway and client trust | Supply `perfeng-checkout-384-gateway-tls` with `tls.crt` and `tls.key`, a chain trusted by callers, and DNS SANs `issuer.checkout-384.test` and `api.checkout-384.test`. Arrange resolution to loopback on the laptop and to the selected Gateway from inside the cluster. Provide the observed proxy CIDRs in `perfeng-checkout-384-gateway-proxy/proxy-trusted-addresses`. Supply the reviewed named-admission configuration and issuer CA as `perfeng-checkout-384-named-admission/config.json` and `ca.pem`. |
| Operations and release | Deliver the scoped repository and image-pull access, release-operator credentials, restricted `perfeng-artifacts` bucket and policy access, CI credential and request-header Secret, and the private evidence checkpoint. Confirm the new Environment revisions will be reachable by Argo CD after review. Verify the live cluster UID again before any authorized deployment. |

The migration Job uses the Control Plane digest in the approved lock. The
offline preview checks configuration, source identity and object wiring.
Verify the actual certificate chains, DNS, issuer discovery, database
connections and live grants at authorized preflight. Review the completed
graph and its immutable Environment commit before activating it.
[Control Plane #384](https://github.com/stanimirivanov/perfeng-control-plane/issues/384)
