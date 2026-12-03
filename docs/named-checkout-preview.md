# Prepare the named-user checkout deployment

## TL;DR

- Use this offline procedure to review the #439 Deployment Lock and the
  separate `perfeng-checkout-439` GitOps graph.
- The lock selects the published Console and Control Plane images, the
  checkout-only Runtime Input Package and the reviewed three-node kind profile.
- Review the manual sync order and the private inputs before authorizing a
  new disposable target. Stage the reviewed sources and image first.
- Render the native preparation Jobs offline. On the separately approved
  target, verify PostgreSQL TLS, prepare Keycloak's database, and qualify
  Control Plane's migration and grants before syncing workloads.

## Stage the reviewed sources

Use a clean Environment checkout at the exact commit under review. Set
`ENV_REVISION` to its full commit SHA. Set `K8S_ROOT`, `CONTROL_PLANE_ROOT`,
`INFRASTRUCTURE_ROOT` and `CONSOLE_ROOT` to the local checkouts with the reviewed
Git objects. Use the existing scoped repository credential for any required
network staging. The release verifier reads Git objects at the pinned revisions.

| Input | Reviewed selection |
| --- | --- |
| Deployment Lock | [`checkout-439.json`](../deployments/checkout-439.json), SHA-256 `3d794dfc4a23a64b03a3cb07b7de1025b70bafa70f53e62a56f2a7694c866a69` |
| Infrastructure | [`kind-perfeng-checkout`](https://github.com/stanimirivanov/k8s-infrastructure/blob/e0d3cfa938b0d408e149345185582f811c57ec90/docs/registered-kind-targets.md#qualify-the-perfeng-checkout-profile) at `e0d3cfa938b0d408e149345185582f811c57ec90`. The disposable declaration proposes HTTPS port `18459`. |
| Control Plane | Linux AMD64 `ghcr.io/stanimirivanov/perfeng-control-plane@sha256:2eecee71078c1071eefcc48288f242701062dff5ed2c06b2d94548348c8a7bc7`. [Qualification receipt](https://github.com/stanimirivanov/perfeng-control-plane/issues/384#issuecomment-7329989515) |
| Console | Linux AMD64 `ghcr.io/stanimirivanov/perfeng-console@sha256:e0b8fea288ae665da8b3e0aeefd699e5a6eb963b453b5e019b461dc3b66dd3e0`. [Publication receipt](https://github.com/stanimirivanov/perfeng-console/actions/runs/46849993163/attempts/1) |
| Packaging | Deployment `8678185529e58226663d6d253b19c9423fed6e4e`, chart 0.5.0, bundle and package 1.1.0, provenance `4bea55410b473524f842d55ba3944c484a935f39`. Both revisions are reachable from `qualification/checkout-384`. [Review and source retention](https://github.com/stanimirivanov/perfeng-k8s/blob/69bedefa19936ee21122fdb42a9566c45f8796b0/docs/runtime-input-package.md) |

The named PostgreSQL chart and access rules, Keycloak, HTTPS routes and
Console use Environment commit `d61a0724bbd682a790c49a80ed1392821ecdca6a`.
A fresh scoped fetch verified that `qualification/checkout-439` points to
this commit. Keep that ref through named qualification and the planned restore.
From the Environment checkout, run this staging check with the scoped
contents-read credential injected privately as `PERFENG_SOURCE_AUTH`, a Git
`Authorization` header. The check uses a fresh Git repository to verify
remote access and stages the verified object in the Environment checkout for
the offline renderer.

```bash
(
  set +x
  set -euo pipefail
  test -n "${PERFENG_SOURCE_AUTH:-}"
  ref=refs/heads/qualification/checkout-439
  revision=d61a0724bbd682a790c49a80ed1392821ecdca6a
  fresh=$(mktemp -d)
  trap 'rm -rf -- "$fresh"' EXIT
  git -C "$fresh" init --quiet
  GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0 \
    git --config-env=http.https://github.com/.extraHeader=PERFENG_SOURCE_AUTH \
    -C "$fresh" fetch --no-tags \
    https://github.com/stanimirivanov/perfeng-environment.git "$ref:$ref"
  test "$(git -C "$fresh" rev-parse --verify "$ref^{commit}")" = "$revision"
  git fetch --no-tags "$fresh" "$ref"
  test "$(git rev-parse --verify 'FETCH_HEAD^{commit}')" = "$revision"
  git cat-file -t "$revision"
)
```

Expect `commit` after both fetches. Stop if the scoped fetch fails or the
commit differs. In the separately authorized live preflight, verify Argo CD
can fetch this exact revision through its scoped repository credential before
removing the feature branch.

## Verify the lock and render the named checkout

In the Environment checkout, use Bash, the locked `uv` environment, `kubectl`
and Helm. The registry check needs local Docker with the exact reviewed Linux
AMD64 Control Plane image staged by digest from the qualification handoff.
The following block exits on the first failure and removes its temporary files.

```bash
(
  set -euo pipefail
  printf '%s\n' \
    '3d794dfc4a23a64b03a3cb07b7de1025b70bafa70f53e62a56f2a7694c866a69  deployments/checkout-439.json' |
    sha256sum --check
  test "$(git rev-parse HEAD)" = "$ENV_REVISION"
  test -z "$(git status --porcelain --untracked-files=no)"
  uv run --locked --offline python scripts/control_plane_release.py validate \
    --lock deployments/checkout-439.json \
    --k8s-root "$K8S_ROOT" --control-plane-root "$CONTROL_PLANE_ROOT" \
    --infrastructure-root "$INFRASTRUCTURE_ROOT" --console-root "$CONSOLE_ROOT"

  preview=$(mktemp -d)
  trap 'rm -rf -- "$preview"' EXIT
  graph=gitops/environments/checkout-439
  package=packages/runtime-inputs/local-kind-checkout-1.1.0
  uv run --locked --offline python scripts/gitops.py render-checkout-root \
    --named-checkout --revision "$ENV_REVISION" | tee "$preview/root.yaml"
  kubectl kustomize "$graph" | tee "$preview/children.yaml"

  mkdir "$preview/packaging" "$preview/native"
  git -C "$K8S_ROOT" archive 8678185529e58226663d6d253b19c9423fed6e4e \
    charts/control-plane "$package" | tar -xf - -C "$preview/packaging"
  git archive d61a0724bbd682a790c49a80ed1392821ecdca6a \
    charts/postgres "$graph/sources/console" | tar -xf - -C "$preview/native"
  kubectl kustomize "$preview/packaging/$package" > "$preview/package.yaml"

  uv run --locked --offline python - "$preview" "$graph" <<'PY'
from pathlib import Path
import sys

import yaml

preview = Path(sys.argv[1])
graph = Path(sys.argv[2])

def documents(path):
    return yaml.safe_load_all(path.read_text(encoding="utf-8"))

applications = {
    doc["metadata"]["name"]: doc["spec"]
    for doc in documents(preview / "children.yaml")
    if doc["kind"] == "Application"
}
prefix = "perfeng-checkout-439"
values = {}
for workload in ("control-plane", "postgres"):
    values[workload] = applications[f"{prefix}-{workload}"]["sources"][0]["helm"]["valuesObject"]
    (preview / f"{workload}-values.yaml").write_text(yaml.safe_dump(values[workload]), encoding="utf-8")

console = preview / "native" / graph / "sources/console/kustomization.yaml"
console_source = applications[f"{prefix}-console"]["source"]
base = next(documents(console))
base["patches"] = console_source["kustomize"]["patches"]
console.write_text(yaml.safe_dump(base), encoding="utf-8")

control = values["control-plane"]
registry = next(
    doc for doc in documents(preview / "package.yaml")
    if doc["kind"] == "ConfigMap" and doc["metadata"]["name"] == control["registryConfigMap"]
)
items = control["registryItems"]
data = registry["data"]
if registry.get("immutable") is not True or len(items) != 5 or set(data) != {item["key"] for item in items}:
    raise SystemExit("Rendered registry differs from the five reviewed ConfigMap items")
for item in items:
    filename = preview / "registry" / item["path"]
    filename.parent.mkdir(parents=True, exist_ok=True)
    filename.write_bytes(data[item["key"]].encode("utf-8"))
(preview / "image").write_text(control["image"], encoding="utf-8")
PY

  helm template control-plane "$preview/packaging/charts/control-plane" \
    --namespace perf-platform --values "$preview/control-plane-values.yaml"
  helm template postgres "$preview/native/charts/postgres" \
    --namespace perf-platform --values "$preview/postgres-values.yaml"
  kubectl kustomize "$preview/native/$graph/sources/console"

  chmod -R a+rX "$preview/registry"
  docker run --rm --platform linux/amd64 --pull=never --network=none --read-only --cap-drop=ALL \
    --security-opt=no-new-privileges --entrypoint /usr/local/bin/validate-registry \
    --mount "type=bind,src=$preview/registry,dst=/etc/perfeng/registry,readonly" \
    "$(cat "$preview/image")" -root /etc/perfeng/registry -manifest registry.json
)
```

Expect `deployments/checkout-439.json: OK`, the named lock verification
message, and a root targeting `ENV_REVISION`. The graph contains three
namespaces, one AppProject and seven child Applications. The root and each
child disable automatic sync, pruning and self-healing.

The Control Plane chart mounts the five entries from the immutable registry
ConfigMap. The PostgreSQL chart uses the named TLS Secret and access ConfigMap
from the reviewed PostgreSQL Application. Console mounts six individual
read-only files under `/run/perfeng-secrets` so the named image can open them
as regular files. Expect `Registry bundle is valid.` from the exact Control
Plane image. Stop on any refusal, unexpected manifest, authority or loader
output. [Troubleshooting](troubleshooting.md#named-checkout-preview-refusals)

## Inspect the activation boundary

| Review order | Check before the next stage |
| --- | --- |
| Root | Review the owner-bound kube-system UID, context, lock digest, source access and empty workload namespaces in a separately authorized preflight. |
| PostgreSQL and SeaweedFS | Sync the reviewed foundation Applications. Wait for the PostgreSQL StatefulSet to be Ready and confirm the named TLS and ingress objects. Verify both StatefulSets' PVC ownership and the approved private bucket access. |
| Preparation | Run the [named native preparation Jobs](#run-the-named-native-preparation-jobs) on the bound context. Complete the Keycloak database Job before Keycloak sync and the Control Plane schema and runtime-grant Jobs before Control Plane sync. |
| Keycloak, Gateway, Control Plane and sample SUT | Verify the separate Keycloak database and issuer discovery. Confirm CI and named reader grants, HTTPS with trusted certificates, the selected API replica, and the sample SUT health. |
| Console | Verify the named profile is Ready and an independent engineer can sign in, open the real Run link and verify the original report. Record the unrelated-user and revocation results before changing the policy. |

The `console`, `issuer` and `api` names under `checkout-439.test` use one
Gateway port. The Console route preserves the browser Host header and uses
`BackendTLSPolicy` to verify its HTTPS backend. Give Console’s serving
certificate the `console.checkout-439.test` SAN. Verify the three names
resolve to the selected Gateway on the laptop, and verify issuer and API
resolution from the Console pod before sign-in. [Cilium backend TLS](https://docs.cilium.io/en/stable/network/servicemesh/gateway-api/backendtlspolicy/)

## Prepare the private handoff

Keep these inputs and the target binding outside Git. The table names
Kubernetes references so each owner can prepare and check the exact inputs.

| Owner | Deliver and verify |
| --- | --- |
| Infrastructure and Operations | Register `perfeng/checkout-439` using the proposed target declaration. Review port availability, exact OpenTofu plan and SHA-256, three Ready nodes, dedicated context and the independently observed kube-system UID. Deliver scoped repo and image-pull credentials, including `perfeng-checkout-439-console-registry`, and the approved evidence checkpoint. |
| Database and storage | Deliver the PostgreSQL certificate, CA ConfigMap and separate database credentials described below. Verify the scoped SeaweedFS credentials and keep the datastore ownership evidence. |
| Identity and Service | Deliver `perfeng-checkout-439-keycloak-realm/checkout-439-realm.json`, startup admin access, and `perfeng-checkout-439-named-admission` config and CA. Register separate login and delegation clients, the exact Console callback, PKCE S256 and same-subject delegation. Verify the CI binding, service administrator and named reader grants. |
| Gateway and Console | Deliver Gateway TLS and the Keycloak trusted-proxy ConfigMap. Supply `perfeng-checkout-439-console-server-tls` with `tls.crt` and `tls.key`, the Gateway backend CA in `perfeng-checkout-439-console-backend-ca/ca.crt`, and the separate login and delegation Secrets with `private.pem` keys. Supply issuer and API trust in `perfeng-checkout-439-console-trust` as `issuer-ca.pem` and `control-plane-ca.pem`. |

Bind the live handoff to the approved clean Environment revision, raw lock
SHA-256, Infrastructure profile fingerprint and observed cluster UID. The
first review in [Environment #439](https://github.com/stanimirivanov/perfeng-environment/issues/439)
covers the offline graph. The native preparation and independent operator
qualification require their own verification evidence.

## Run the named native preparation Jobs

Use the approved clean checkout, `ENV_REVISION` and exact lock from the
[offline review](#verify-the-lock-and-render-the-named-checkout). For live Job
creation, also require the separately authorized [fresh target in #443].
Load the dedicated `CHECKOUT_KUBECONFIG`, reviewed `CHECKOUT_CONTEXT` and
`CHECKOUT_API_ENDPOINT`, and independently recorded `CHECKOUT_CLUSTER_UID`
from the approved private binding. Run this read-only preflight before using
that kubeconfig and context for any preparation observation or mutation.

```bash
(
  set -euo pipefail
  : "${CHECKOUT_KUBECONFIG:?Set the approved dedicated kubeconfig}"
  : "${CHECKOUT_CONTEXT:?Set the reviewed context}"
  : "${CHECKOUT_API_ENDPOINT:?Set the reviewed Kubernetes API endpoint}"
  : "${CHECKOUT_CLUSTER_UID:?Set the independently recorded kube-system UID}"

  observed_endpoint=$(timeout --kill-after=5s 15s kubectl --kubeconfig "$CHECKOUT_KUBECONFIG" \
    --context "$CHECKOUT_CONTEXT" config view --minify -o jsonpath='{.clusters[0].cluster.server}')
  if [[ "$observed_endpoint" != "$CHECKOUT_API_ENDPOINT" ]]; then
    printf '%s\n' 'Stop: the selected context has a different API endpoint.' >&2
    exit 1
  fi

  observed_uid=$(timeout --kill-after=5s 15s kubectl --kubeconfig "$CHECKOUT_KUBECONFIG" \
    --context "$CHECKOUT_CONTEXT" --request-timeout=10s get namespace kube-system \
    -o jsonpath='{.metadata.uid}')
  if [[ "$observed_uid" != "$CHECKOUT_CLUSTER_UID" ]]; then
    printf '%s\n' 'Stop: the cluster has a different kube-system UID.' >&2
    exit 1
  fi
  printf '%s\n' 'The API endpoint and kube-system UID match the approved target.'
)
```

Stop on any error or mismatch and review the private binding with
Infrastructure and Operations. Confirm the named root and foundation
Applications are Synced at their reviewed revisions, both datastore
StatefulSets and PVCs match their approved owners, and PostgreSQL and
SeaweedFS are Ready. Keep Keycloak and Control Plane unsynced until
preparation succeeds. Stop on any unexpected Application, Job, database,
role, PVC or input owner and review retained state before proceeding.

Deliver the following inputs out of band in `perf-platform`. Confirm their
ownership, exact keys and scope privately. Keep credentials and Secret
contents out of manifests, command arguments, logs and evidence.

| Input | Private handoff |
| --- | --- |
| `perfeng-checkout-439-postgres-server-tls` | `tls.crt` and `tls.key` for `postgres.perf-platform.svc.cluster.local`. Require this DNS SAN and the approved CA chain. |
| `perfeng-checkout-439-postgres-ca` | Required ConfigMap key `ca.pem`, mounted read-only as `/etc/perfeng/postgres-trust/ca.pem`. Compare the mounted input's approved SHA-256 and verify the serving certificate against that CA and DNS name. A missing key, invalid CA, certificate mismatch or connection below TLS 1.2 stops preparation. |
| `perfeng-postgres-auth` | `password` for the existing DBA login `postgres`, used to initialize PostgreSQL and by the two provisioning Jobs. |
| `perfeng-control-plane-database` | `migration-password` and `runtime-password` contain two distinct raw passwords for `perfeng_migration` and `perfeng_runtime`. The Jobs set the endpoint, user and TLS settings independently of the passwords. |
| `perfeng-control-plane-runtime` | Supply the existing runtime inputs. Verify privately that `PERFENG_DATABASE_URL` uses the corresponding `perfeng_runtime` password and the exact PostgreSQL name, port 5432, database `perfeng`, `sslmode=verify-full` and `sslrootcert=/etc/perfeng/postgres-trust/ca.pem`. |
| `perfeng-checkout-439-keycloak-db` | `password` for `perfeng_checkout_keycloak`, a separate login used by the Keycloak Job and Deployment. It owns only the separate `keycloak` database and its initial schema, without cluster-wide role or database creation privileges. |
| `perfeng-s3-auth`, `perfeng-control-plane-registry` | Supply the bucket bootstrap credential and the pinned migrator pull Secret. Also supply `perfeng-execution-registry` in `perf-generators` for the registry Job. |

Immediately before the first Control Plane `migration` Job, have the DBA run
this query in a new session through the approved DBA route, with the private
DBA credential and the approved CA. Use `postgres` on database `perfeng` at
`postgres.perf-platform.svc.cluster.local:5432` with `sslmode=verify-full`,
the approved CA as `sslrootcert`, `gssencmode=disable`,
`ssl_min_protocol_version=TLSv1.2` and `connect_timeout=10`. Keep the approved
route and private credential handling in place.

```sql
BEGIN READ ONLY;
SET LOCAL search_path = pg_catalog;
SET LOCAL statement_timeout = '10s';
SELECT 'schema-absent'
WHERE current_database() = 'perfeng' AND current_user = 'postgres'
  AND EXISTS (
    SELECT FROM pg_stat_ssl WHERE pid = pg_backend_pid() AND ssl
      AND version IN ('TLSv1.2', 'TLSv1.3')
  )
  AND NOT EXISTS (SELECT FROM pg_namespace WHERE nspname = 'perfeng_control');
COMMIT;
```

Require the `schema-absent` row and a successful commit. On any error or
missing row, stop and have the DBA review the connection and retained schema.

Set `CHECKOUT_REVIEW_DIR` to an existing private directory. Render these
files from the repository root. The command checks the exact lock hash and
compares the graph and selected preparation inputs with the reviewed Git
revision. It requires the named option and full revision together.

```bash
uv run --locked --offline python scripts/gitops.py render-checkout-preparation \
  --named-checkout --revision "$ENV_REVISION" --step configmaps > "$CHECKOUT_REVIEW_DIR/configmaps.yaml"
uv run --locked --offline python scripts/gitops.py render-checkout-preparation \
  --named-checkout --revision "$ENV_REVISION" --step bucket > "$CHECKOUT_REVIEW_DIR/bucket.yaml"
uv run --locked --offline python scripts/gitops.py render-checkout-preparation \
  --named-checkout --revision "$ENV_REVISION" --step keycloak-database > "$CHECKOUT_REVIEW_DIR/keycloak-database.yaml"
uv run --locked --offline python scripts/gitops.py render-checkout-preparation \
  --named-checkout --revision "$ENV_REVISION" --step database-roles > "$CHECKOUT_REVIEW_DIR/database-roles.yaml"
uv run --locked --offline python scripts/gitops.py render-checkout-preparation \
  --named-checkout --revision "$ENV_REVISION" --step migration > "$CHECKOUT_REVIEW_DIR/migration.yaml"
uv run --locked --offline python scripts/gitops.py render-checkout-preparation \
  --named-checkout --revision "$ENV_REVISION" --step schema-qualification > "$CHECKOUT_REVIEW_DIR/schema-qualification.yaml"
uv run --locked --offline python scripts/gitops.py render-checkout-preparation \
  --named-checkout --revision "$ENV_REVISION" --step runtime-grants > "$CHECKOUT_REVIEW_DIR/runtime-grants.yaml"
uv run --locked --offline python scripts/gitops.py render-checkout-preparation \
  --named-checkout --revision "$ENV_REVISION" --step execution-registry > "$CHECKOUT_REVIEW_DIR/execution-registry.yaml"
```

Verify the reviewed revision and lock annotations, the exact migrator image in
the selection table, and the CA mount and fixed connection settings for all
five database Jobs. The pinned PostgreSQL NetworkPolicy authorizes the
`perfeng.io/checkout-439-db-client: "true"` label on those Jobs' Pods in
`perf-platform`. Check that the bucket and registry Jobs carry no database
client label, that only the reviewed Control Plane and Keycloak workloads
are also selected, and that the pinned HBA rejects all plaintext and
unlisted database/login pairs.

Create the reviewed immutable input ConfigMap once. On reuse, confirm the
same owner, annotations, immutable flag and exact contents before proceeding.
The ConfigMap contains the reviewed bucket script and the SQL for this
Control Plane selection.

```bash
kubectl --kubeconfig "$CHECKOUT_KUBECONFIG" --context "$CHECKOUT_CONTEXT" \
  --namespace perf-platform --request-timeout=10s create -f "$CHECKOUT_REVIEW_DIR/configmaps.yaml"
```

Submit one reviewed Job at a time in this order. The operator needs authority
to create the reviewed Jobs and observe their Jobs, Pods and logs. Pods use no
Kubernetes API token. Verify each Job completed before submitting the next.

| Step | Namespace and prerequisite | Deadline | Evidence and recovery |
| --- | --- | --- | --- |
| `bucket` | `perf-platform`, Ready SeaweedFS and its bootstrap credential | 180 s | Bucket verified or created after confirmed absence. Inspect bucket ownership after an uncertain result. |
| `keycloak-database` | `perf-platform`, PostgreSQL Ready with certificate and DBA and Keycloak credentials | 240 s | Verified TLS login, exact database owner and ACL, and `public` owned by `pg_database_owner` with usable CREATE and USAGE privileges. An exact repeat preserves credentials and ownership. A conflicting owner or partial role/database pair requires DBA review. |
| `database-roles` | `perf-platform`, verified DBA and separate Control Plane passwords | 240 s | Both Control Plane logins authenticate over TLS. Inspect the database owner, role attributes and scoped grants after a refusal. |
| `migration` | `perf-platform`, initially absent schema, quiescent Control Plane and exact image available | 180 s | Job completes at the selected digest. On failure inspect the ledger and ownership before deciding whether another attempt is safe. |
| `schema-qualification` | `perf-platform`, migration completed | 180 s | Read-only verification of the exact 30 migration hashes, owners and named admission objects. Stop on any mismatch and preserve the ledger. |
| `runtime-grants` | `perf-platform`, schema qualified | 180 s | Reviewed database privileges verified in one transaction. Inspect actual privileges on a failed or uncertain run before choosing recovery. |
| `execution-registry` | `perf-generators`, owned execution-registry pull Secret | 240 s | Both containers report the expected k6 and Analysis digests. Verify pull access separately on the fresh target. |

Set `PREPARATION_STEP` and `PREPARATION_NAMESPACE` from the row. Create the
Job and record the returned name and UID.

```bash
kubectl --kubeconfig "$CHECKOUT_KUBECONFIG" --context "$CHECKOUT_CONTEXT" \
  --namespace "$PREPARATION_NAMESPACE" --request-timeout=10s create \
  -f "$CHECKOUT_REVIEW_DIR/$PREPARATION_STEP.yaml" \
  -o jsonpath='{.metadata.name}{"\t"}{.metadata.uid}{"\n"}'
```

Before running the observation block, verify that creation succeeded and
returned both the Job name and UID. If either check fails, stop and follow the
recovery instructions below. Set `PREPARATION_JOB` to the confirmed name and
`PREPARATION_WAIT` to `200s` for a 180 s deadline or `260s` for a 240 s deadline.

```bash
(
  set -euo pipefail
  kubectl --kubeconfig "$CHECKOUT_KUBECONFIG" --context "$CHECKOUT_CONTEXT" \
    --namespace "$PREPARATION_NAMESPACE" --request-timeout="$PREPARATION_WAIT" \
    wait --for=condition=complete --timeout="$PREPARATION_WAIT" "job/$PREPARATION_JOB"
  kubectl --kubeconfig "$CHECKOUT_KUBECONFIG" --context "$CHECKOUT_CONTEXT" \
    --namespace "$PREPARATION_NAMESPACE" --request-timeout=10s \
    get pods -l "batch.kubernetes.io/job-name=$PREPARATION_JOB" -o yaml
  kubectl --kubeconfig "$CHECKOUT_KUBECONFIG" --context "$CHECKOUT_CONTEXT" \
    --namespace "$PREPARATION_NAMESPACE" --request-timeout=10s \
    logs "job/$PREPARATION_JOB" --all-containers=true --tail=80
)
```

Verify each Pod's owner reference matches the observed Job UID. Record the
Job and Pod UIDs, terminal Job condition, observed image IDs, sanitized
success output, revision, lock digest and approved binding. Stop on failure,
timeout or uncertain creation. Preserve the Job and external state and
obtain a reviewed recovery decision before creating a new Job. For the
Keycloak repeat, use a new Job and verify the same database and login
identities and TLS result. If creation left only the marked login or left the
database closed, preserve the retained objects and keep any closed database
closed. The DBA reviews the exact role and database identities, owners,
ACLs, schema ownership and private credentials before approving recovery.
Retry after the DBA verifies that both objects are absent or that the exact
approved pair and usable login have been restored.

Record the approved checkout policy read as in the
[checkout policy procedure](checkout-fresh-install.md#verify-or-publish-the-checkout-policy),
using the named package at `8678185529e58226663d6d253b19c9423fed6e4e` and
`bundles/local-kind-checkout/1.1.0/policies/checkout-smoke.json` as the source.
Verify all 498 bytes and SHA-256
`e64925fbc0c95880be672687c123a182917d129bc472edff07cac3e1f699abf1`
before syncing Control Plane.

`make verify` checks all Bash fences, runs the preparation renderer against the
exact Deployment Lock, and checks the published Job order, namespaces and
deadlines against the rendered Jobs. When the pinned kubectl and GNU `timeout`
are available, it exercises target refusals, ConfigMap creation, and all seven
Job submissions, completion checks, Pod owner references and logs against a
synthetic loopback API. It verifies that an uncertain creation sends one Job
creation request and returns an error with no Job name or UID. It also checks
that observation stops if the Job is missing. CI requires the loopback checks.

`make named-checkout-database-check` runs the rendered database Jobs and their
TLS refusals with synthetic credentials and certificate trust on an internal
Docker network. CI records the tested
Environment commit, lock SHA-256 and exact database images in the job summary.
See the [fixture prerequisites](development/harness.md#named-checkout-preparation-fixtures) and
[Native preparation review in #445].

The independent operator-book fixture qualification is tracked in #427. Link
its passing evidence before starting the fresh install. [Operator-book evidence in #427]

Use #443 for actual Job admission and image pulls on the approved cluster,
the Cilium ingress policy, mounted credentials and CA, and manual workload
sync and health observations. Record the independent authenticated journey in
#439. [Fresh target in #443]

[native preparation review in #445]: https://github.com/stanimirivanov/perfeng-environment/pull/445
[operator-book evidence in #427]: https://github.com/stanimirivanov/perfeng-environment/issues/427
[fresh target in #443]: https://github.com/stanimirivanov/perfeng-environment/issues/443
