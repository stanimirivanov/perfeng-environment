# Approve a CloudNativePG checkout sync

## TL;DR

- Register a separate disposable kind checkout with the Infrastructure database capability.
- Render and review the exact Application sources and both Kubernetes admission policies offline.
- Stage the reviewed external inputs and reserve the candidate launcher token for Foundation Operations.
- Approve one launch at a time. Reconcile the exact run before approving another.

## Foundation and offline review

Use the [candidate registration](../targets/cloudnativepg-checkout.json), its pinned
[Infrastructure release](../deployments/cloudnativepg-checkout-infrastructure.json),
and the candidate [Deployment Lock](../deployments/cloudnativepg-checkout.json).
Infrastructure Operations owns the reviewed plan, its `binding.json`, the target kubeconfig,
CloudNativePG controllers and the retained StorageClass. Record the observed UID of the
target's `kube-system` namespace through the dedicated kubeconfig and context. Keep that
binding and all subsequent receipts in private files outside Git.

From the clean Environment checkout of the exact reviewed revision, render the resources
for the foundation owner. Argo CD needs access to all four ordered Git sources at their pins.

```bash
uv run --locked --offline python -m scripts.cloudnativepg_sync render \
  --revision "$ENV_REVISION" > "$CHECKOUT_REVIEW_DIR/foundation.yaml"
```

Review the AppProject, both policy/binding pairs and the Application. The handoff starts idle.
Create these resources on the reviewed target through the foundation owner. Use create-only
installation so existing private evidence cannot be replaced by an idle handoff. Check that the
admission policies have no type-checking warnings before issuing a short-lived AppProject
token for role `launcher`. Role `observer` grants candidate read access. Verify Argo's TLS
endpoint and use its approved CA. Keep launcher credentials with Foundation Operations.
Argo CD owns workload synchronization.

## Staged inputs

Continue using the [checkout foundation procedures](checkout-fresh-install.md) to qualify
SeaweedFS, the private `perfeng-artifacts` bucket, exact policy bytes and scoped policy read
access. Retain the completed bucket and policy access Jobs and the image-pull verification Job
in `perf-platform`. Record each Job's observed name and UID for review. Keep Job evidence
with the owner who can verify the exact scripts, selected pull digest and credential scope.

| Input | Foundation owner stages in `perf-platform` |
| --- | --- |
| PostgreSQL serving TLS | `perfeng-checkout-db-tls` contains `tls.crt` and `tls.key` for `perfeng-checkout-db-rw.perf-platform.svc.cluster.local`. `perfeng-checkout-db-server-ca` has the same approved public CA as the client ConfigMap, with key `ca.crt`. |
| PostgreSQL client CA | `perfeng-cloudnativepg-postgres-ca` contains `ca.pem`, the public-only bundle whose exact bytes are reviewed. |
| Bootstrap and probe | `perfeng-checkout-db-bootstrap` contains `username` set to `perfeng_checkout_provisioner` and `password`. `perfeng-checkout-db-probe` contains `username` set to `perfeng_checkout_probe` and its separate `password`. |
| Temporary first-install provisioning | `perfeng-checkout-provisioning/password` matches the bootstrap input. Retain the CloudNativePG bootstrap Secret. The database owner withdraws the temporary copy after a terminal and reviewed attempt and before the repeat. |
| Database credentials for hooks | `perfeng-cloudnativepg-keycloak-db`, `perfeng-checkout-migration` and `perfeng-checkout-runtime` each hold their own `password`. |
| Keycloak issuer | `perfeng-cloudnativepg-keycloak-bootstrap` contains `username` and `password`. `perfeng-cloudnativepg-keycloak-realm/checkout-realm.json` supplies realm `perfeng`. Stage `perfeng-cloudnativepg-issuer-tls` with `tls.crt` and `tls.key` for `perfeng-cloudnativepg-keycloak.perf-platform.svc.cluster.local`. Stage the reviewed public CA in `perfeng-cloudnativepg-issuer-ca/ca.pem`. |
| Control Plane | Supply `perfeng-control-plane-registry` with the scoped registry pull credentials, `perfeng-control-plane-authentication/credentials.json`, and `perfeng-cloudnativepg-named-admission` with `config.json` and the approved issuer `ca.pem`. Supply `perfeng-control-plane-runtime` with the scoped uploader credentials and the `PERFENG_DATABASE_URL` using the exact runtime password, service DNS, port 5432, database `perfeng`, `sslmode=verify-full` and `sslrootcert=/etc/perfeng/postgres-trust/ca.pem`. |

Use synthetic credentials and certificate subjects on the disposable target. The issuer
hook verifies HTTPS discovery directly against Keycloak's in-cluster TLS Service. This
qualification path covers startup and readiness with the pinned identity inputs.

## Approve and launch

Keep the approval, dedicated kubeconfig and Argo CD token as separate operator-owned
private files. The state directory must already exist and be accessible only to the
operator. Use the same state directory for every attempt on this target.

Create an approval JSON document with these exact fields. SHA-256 values are lowercase
hexadecimal without a prefix.

| Fields | Reviewed value |
| --- | --- |
| `schemaVersion`, `runId`, `mode` | `1`, a unique 32-character lowercase hexadecimal run ID, and `first-install` or `repeat`. |
| `revision`, `deploymentLockSha256`, `providerProfileSha256` | Full Environment commit and exact raw SHA-256 digests of the candidate Deployment Lock and the Infrastructure plan's `binding.json`. |
| `registration`, `clusterName`, `context`, `apiEndpoint`, `clusterUid` | Reviewed Infrastructure target, cluster name and dedicated kind context, exact local HTTPS API endpoint and independently observed kube-system UID. |
| `applicationUid`, `argoEndpoint` | UID of the installed candidate Application and the verified Argo CD HTTPS origin reachable through its trusted CA. |
| `caSha256`, `issuerCaSha256` | Exact public CA digests for verified PostgreSQL and issuer connections. |
| `checks` | An object with keys `bucket`, `policy`, and `imagePull`. Each value is an object containing the completed Job's `name` and observed `uid`. |
| `priorRunId`, `successfulRunId`, `databaseReviewSha256` | Initially `null`. Later approvals bind the last observed terminal run, matching retained success for a repeat, and the digest of the private database owner review. |

```bash
uv run --locked --offline python -m scripts.cloudnativepg_sync launch --execute \
  --approval "$APPROVAL" --state-dir "$CHECKOUT_STATE_DIR" \
  --kubeconfig "$CHECKOUT_KUBECONFIG" --provider-binding "$PROVIDER_BINDING" \
  --argo-token-file "$ARGO_TOKEN_FILE" --argo-ca-file "$ARGO_CA_FILE"
```

The launcher checks the local kind engine and kubeconfig, the exact target and live
Application, the installed admission resources, the owner Jobs and staged inputs. A
first install requires absent candidate storage and workloads. It writes the pending run
receipt before changing the private handoff. The handoff update uses the observed
Kubernetes resource version to serialize Foundation operators across host processes.
The launcher sends one manual full-sync request. The controller runs the verified
PostgreSQL probe, guarded database hooks, Keycloak and the HTTPS discovery hook, and
then the default-wave Control Plane deployment.

## Qualify native admission

Before the first approved launch, exercise the scoped Argo CD token and the
native Kubernetes policy on the idle disposable handoff. The Kubernetes requests
use server-side dry run. The Argo API requests exercise live refusals while the
handoff is idle. The fixture checks the resulting Application operation.

```bash
uv run --locked --offline python -m tests.integration.cloudnativepg_checkout_admission \
  --execute --approval "$APPROVAL" --kubeconfig "$CHECKOUT_KUBECONFIG" \
  --provider-binding "$PROVIDER_BINDING" \
  --argo-token-file "$ARGO_TOKEN_FILE" --argo-ca-file "$ARGO_CA_FILE"
```

## Reconcile a run and approve a repeat

Use the same approval, kubeconfig and evidence directory.

```bash
uv run --locked --offline python -m scripts.cloudnativepg_sync reconcile --execute \
  --approval "$APPROVAL" --state-dir "$CHECKOUT_STATE_DIR" \
  --kubeconfig "$CHECKOUT_KUBECONFIG" --provider-binding "$PROVIDER_BINDING"
```

A successful reconciliation retains the exact selection, target and Application,
CloudNativePG Cluster UID, bound PVC/PV identities, verified hook outcomes and
workload UIDs. It retains only fixed status and log markers. When the live operation
is running or readiness is still converging, keep observing the same run.

For a repeat, request fresh database-owner review of the database state and exact
retained storage. The private review JSON contains `schemaVersion` set to `1`,
`priorRunId`, `clusterUid`, `applicationUid`, `decision` set to `verify-repeat`
and `storage` copied from the verified success record. With the temporary provisioning
copy withdrawn, approve a fresh run ID. Bind the last terminal run, the retained
successful run and the exact database review digest. Include
`--database-review "$DATABASE_REVIEW"` on the next launch. The live storage and
selected workloads must match, and the full operation reruns the read-only checks
even when manifest comparison finds zero changes.

On the disposable qualification target, compare the successful first and
repeat runs after reconciliation. The observer checks actual Job completion
order, both Deployment identities, the retained PVC and PV, and a digest of
database catalog and migration ledger observations. Keep both outputs
privately with the approved run receipts. Start the repeat observer before
launching the approved repeat so it can sample both workloads during the run.

```bash
uv run --locked --offline python -m tests.integration.cloudnativepg_checkout_kind \
  --execute --approval "$FIRST_APPROVAL" --kubeconfig "$CHECKOUT_KUBECONFIG" \
  > "$CHECKOUT_STATE_DIR/first-snapshot.json"
uv run --locked --offline python -m tests.integration.cloudnativepg_checkout_kind \
  --execute --approval "$REPEAT_APPROVAL" --kubeconfig "$CHECKOUT_KUBECONFIG" \
  --watch-repeat --compare-to "$CHECKOUT_STATE_DIR/first-snapshot.json"
```

For a seeded first-install database refusal on a separately approved disposable
target, pass `--failed-database-hook` with the refused Job's name to the same
observer. It checks the earlier Jobs, the failed Job, the absence of later
waves and the retained PVC/PV binding. Compare the database owner's before
and after observations for the stage under test.

For refusal or a lost response, retain all Jobs and database state. Follow
[CloudNativePG checkout sync recovery](troubleshooting.md#cloudnativepg-checkout-sync-recovery).
