# Prepare the named-user checkout deployment

## TL;DR

- Use this offline procedure to review the #439 Deployment Lock and the
  separate `perfeng-checkout-439` GitOps graph.
- The lock selects the published Console and Control Plane images, the
  checkout-only Runtime Input Package and the reviewed three-node kind profile.
- Review the manual sync order and the private inputs before authorizing a
  new disposable target. Stage the reviewed sources and image first.
- Verify and save the named install substrate checkpoint before root activation.
- Render the native preparation Jobs offline. On the separately approved
  target, verify PostgreSQL TLS, prepare Keycloak's database, and qualify
  Control Plane's migration and grants before syncing workloads.
- Save the workload readiness checkpoint after manual sync and fresh
  HTTPS evidence from the laptop and Console.
- Submit one named CI Run for each approved policy selection. Verify original
  bytes through the Console and keep both private attempt directories.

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
| Root | Complete the [substrate checkpoint](#verify-the-named-install-substrate) and review empty workload namespaces before separately authorized activation. |
| PostgreSQL and SeaweedFS | Sync the reviewed foundation Applications. Wait for the PostgreSQL StatefulSet to be Ready and confirm the named TLS and ingress objects. Verify both StatefulSets' PVC ownership and the approved private bucket access. |
| Preparation | Run the [named native preparation Jobs](#run-the-named-native-preparation-jobs) on the bound context. Complete the Keycloak database Job before Keycloak sync and the Control Plane schema and runtime-grant Jobs before Control Plane sync. |
| Keycloak, Gateway, Control Plane and sample SUT | Verify the separate Keycloak database and issuer discovery. Confirm CI and named reader grants, HTTPS with trusted certificates, the selected API replica, and the sample SUT health. |
| Console | Complete the [workload readiness checkpoint](#verify-named-workload-readiness) before starting the authenticated walkthrough. An independent engineer then signs in, opens the real Run link and verifies the original report. Record the unrelated-user and revocation results before changing the policy. |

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
| Infrastructure and Operations | Register `perfeng/checkout-439` using the proposed target declaration. Review port availability, exact OpenTofu plan and SHA-256, three Ready nodes, dedicated context and the independently observed kube-system UID. Deliver scoped repository credentials, pull credentials for private images, and the approved substrate inputs below. The Console pulls its public image by digest anonymously. |
| Database and storage | Deliver the PostgreSQL certificate, CA ConfigMap and separate database credentials described below. Verify the scoped SeaweedFS credentials and keep the datastore ownership evidence. |
| Identity and Service | Deliver `perfeng-checkout-439-keycloak-realm/checkout-439-realm.json`, startup admin access, and `perfeng-checkout-439-named-admission` config and CA. Register separate login and delegation clients, the exact Console callback, PKCE S256 and same-subject delegation. Verify the CI binding, service administrator and named reader grants. |
| Gateway and Console | Deliver Gateway TLS and the Keycloak trusted-proxy ConfigMap. Supply `perfeng-checkout-439-console-server-tls` with `tls.crt` and `tls.key`, the Gateway backend CA in `perfeng-checkout-439-console-backend-ca/ca.crt`, and the separate login and delegation Secrets with `private.pem` keys. Supply issuer and API trust in `perfeng-checkout-439-console-trust` as `issuer-ca.pem` and `control-plane-ca.pem`. |

Bind the live handoff to the approved clean Environment revision, raw lock
SHA-256, Infrastructure profile fingerprint and observed cluster UID. The
first review in [Environment #439](https://github.com/stanimirivanov/perfeng-environment/issues/439)
covers the offline graph. The native preparation and independent operator
qualification require their own verification evidence.

## Verify the named install substrate

Name one active installer in the private handoff. Transfer responsibility
explicitly and have the incoming installer recheck the selected record before
any later mutation. Follow [ADR 0079](adr/0079-bind-named-install-checkpoints.md)
for the checkpoint boundaries.

Use the approved clean Environment checkout at `ENV_REVISION` and stage the
pinned Packaging and Infrastructure objects at `K8S_ROOT` and
`INFRASTRUCTURE_ROOT`. Set `CHECKOUT_SUBSTRATE_EVIDENCE` to a private directory
outside Git containing the owner's exact `substrate-qualification.json` and
`bootstrapped.json` from the Infrastructure registration, plus
`argo-source-access.json` from the Argo CD owner. Keep the provider records
intact, including `privateAccess`, in the private handoff. They attest the
qualified network and `standard` storage, and the reviewed Argo CD bootstrap
on `perfeng/checkout-439`.

Set `CHECKOUT_BINDING` to the owner's approved binding JSON. The owner records
the independently observed `kube-system` UID and dedicated HTTPS loopback API
endpoint. Include all of these fields, using exact raw-file SHA-256 values for
the receipt digests and lower-case hashes without a `sha256:` prefix.

| Field | Approved value |
| --- | --- |
| `schemaVersion` | `1` |
| `environmentRevision` | Full approved `ENV_REVISION` |
| `deploymentLockSha256` | Exact published Deployment Lock SHA-256 above |
| `profileFingerprint` | `a5fb296614ad57a19598edbbae0c8754d69d1094ca89f1d1ffa46cf6d6ee585d` from the pinned checkout bundle |
| `clusterName` | `perfeng-checkout-439` |
| `clusterUID` | Independently observed `kube-system` Namespace UID |
| `apiServer` | The approved `https://127.0.0.1:<port>` or equivalent IPv6 loopback endpoint |
| `receiptSha256` | Object with digests for `infrastructureQualification` (`substrate-qualification.json`), `infrastructureArgoBootstrap` (`bootstrapped.json`), and `argoSourceAccess` (`argo-source-access.json`) |

### Obtain the Argo CD owner's evidence before root activation

The separately authorized Argo CD owner uses a TLS-verified authenticated
session after the scoped repository credentials are in place. The owner needs
permission to read the repositories and to create or update the named
Application in a project that allows the sources. Keep access tokens, logs
and responses private.

1. Before first verification and again before resume, check each distinct
   repository using the credentials selected by Argo CD. For the approved
   `repo-creds` template, call the native `RepositoryService.ValidateAccess`
   RPC with `repo` set to the exact URL, `type` set to `git`, and `project` set
   to `default`. Omit credential fields so Argo CD loads the matching template.
   This probe uses the owner's existing Argo CD repository-create permission,
   tests connectivity through repo-server, and leaves configuration intact.
   For an explicitly configured repository in the `default` project, use
   `/api/v1/repositories/{repo}?appProject=default&forceRefresh=true` with the
   exact URL encoded as a path segment. Require successful validation or a
   refreshed `connectionState.status` of `Successful` for both repositories.
   [Pinned Argo CD repository checks](https://github.com/argoproj/argo-cd/blob/e258ee23c3e52266d407572f4bcdfe7d9ed36cb5/server/repository/repository.go)
2. Verify each listed path at its full pinned `revision` using the pinned
   `RepositoryService.ListApps` GET at `/api/v1/repositories/{repo}/apps`, with
   the exact URL encoded as a path segment, `appProject=default`, and
   `appName=perfeng-checkout-439-root`. The GET works before the Application
   exists. Corroborate discovery with private
   observations of the current repo-server fetching with the active
   credentials and checking out the exact commits it inspected. One fetch may
   supply several pinned revisions of the same repository. Cached discovery,
   a successful connectivity check, and a laptop fetch each lack part of this
   evidence. Stop if exact revision discovery through the current repo-server
   cannot be established for every pair.
   [Pinned repo-server discovery](https://github.com/argoproj/argo-cd/blob/e258ee23c3e52266d407572f4bcdfe7d9ed36cb5/reposerver/repository/repository.go#L234)

| Git repository | Exact revision | Discovery path |
| --- | --- | --- |
| `https://github.com/stanimirivanov/perfeng-environment.git` | `ENV_REVISION` | `gitops/environments/checkout-439` |
| `https://github.com/stanimirivanov/perfeng-environment.git` | `8a61a8e02733dc90214bc94eca9de36f7862a3ae` | `charts/seaweedfs` |
| `https://github.com/stanimirivanov/perfeng-environment.git` | `d61a0724bbd682a790c49a80ed1392821ecdca6a` | `charts/postgres` |
| `https://github.com/stanimirivanov/perfeng-k8s.git` | `8678185529e58226663d6d253b19c9423fed6e4e` | `charts/control-plane` |

The owner supplies `argo-source-access.json` only after all four observations
succeed. Include exactly these fields.

| Field | Value |
| --- | --- |
| `schemaVersion` | `1` |
| `target` | `perfeng/checkout-439` |
| `environmentRevision`, `deploymentLockSha256`, `profileFingerprint`, `clusterUID` | Same values as the approved binding |
| `repoServer` | Object with `deploymentUID`, integer `deploymentGeneration`, `podUID`, and the `containerID` of the running `argocd-repo-server` container that performed the reads |
| `sources` | Array of four objects with only `repoURL` and `revision`, one per pair above |
| `outcome` | `verified` |

Before resume, obtain the owner's confirmation in the private handoff that the
fresh connectivity results and exact-revision proof still apply to the active
repository configuration and credential scope. Changes to credentials,
repository configuration, upstream access grants, or repo-server identity
require new owner observations, a fresh receipt, and a newly approved binding.
This applies even when the repo-server Deployment, Pod, and container identities
stay the same. Withhold approval if current access is unclear. Keep earlier
records and use first verification with the newly approved binding. The
Infrastructure receipts must still cover that exact target, profile and revision.

### Preview, verify, and resume

Run the offline preview from the approved Environment checkout. Set
`CHECKOUT_PRIOR_CHECKPOINT` to a selected record if you want to validate it
offline as well. A successful response has `status` set to `preview`.

```bash
(
  set +x
  set -euo pipefail
  prior=()
  if [[ -n "${CHECKOUT_PRIOR_CHECKPOINT:-}" ]]; then
    prior=(--prior-checkpoint "$CHECKOUT_PRIOR_CHECKPOINT")
  fi
  uv run --locked --offline python -m scripts.named_install --stage substrate \
    --revision "$ENV_REVISION" --checkout-binding "$CHECKOUT_BINDING" \
    --k8s-root "$K8S_ROOT" --infrastructure-root "$INFRASTRUCTURE_ROOT" \
    --evidence-dir "$CHECKOUT_SUBSTRATE_EVIDENCE" "${prior[@]}"
)
```

For live verification, set `CHECKOUT_KUBECONFIG` to the dedicated kubeconfig
with the `kind-perfeng-checkout-439` context, embedded API CA, and static
scoped token or client certificate and key. The verifier checks the bound
endpoint, live `kube-system` UID, API readiness, exact three-node inventory
and each node's Ready condition. It observes the Infrastructure-owned Argo CD
namespace and seven workloads, then matches the repo-server Deployment,
ReplicaSet, Ready Pod and container to the approved source-access evidence.
Each Kubernetes GET goes directly to the bound HTTPS API and has response-size
and time limits. Source access freshness comes from the approved owner handoff.
The installer uses only the Kubernetes permissions for these inspection reads.

Run the first live verification and save its completed checkpoint as a new
private record. Set `CHECKOUT_FIRST_CHECKPOINT` to an unused path in the
handoff. A successful invocation writes JSON with `status` set to `completed`,
the approved revision, lock and binding digests, live cluster UID, last verified
step, expected result and each approved receipt digest.

```bash
(
  set +x
  set -euo pipefail
  umask 077
  temporary=$(mktemp -- "$(dirname -- "$CHECKOUT_FIRST_CHECKPOINT")/.substrate.XXXXXXXX")
  trap 'rm -f -- "$temporary"' EXIT
  uv run --locked --offline python -m scripts.named_install --stage substrate \
    --revision "$ENV_REVISION" --checkout-binding "$CHECKOUT_BINDING" \
    --k8s-root "$K8S_ROOT" --infrastructure-root "$INFRASTRUCTURE_ROOT" \
    --evidence-dir "$CHECKOUT_SUBSTRATE_EVIDENCE" \
    --execute --kubeconfig "$CHECKOUT_KUBECONFIG" > "$temporary"
  ln -T -- "$temporary" "$CHECKOUT_FIRST_CHECKPOINT"
)
```

To resume, select the saved record as `CHECKOUT_PRIOR_CHECKPOINT` and set
`CHECKOUT_NEXT_CHECKPOINT` to an unused path in the handoff. The same live
checks run again and the prior record stays in place.

```bash
(
  set +x
  set -euo pipefail
  umask 077
  temporary=$(mktemp -- "$(dirname -- "$CHECKOUT_NEXT_CHECKPOINT")/.substrate.XXXXXXXX")
  trap 'rm -f -- "$temporary"' EXIT
  uv run --locked --offline python -m scripts.named_install --stage substrate \
    --revision "$ENV_REVISION" --checkout-binding "$CHECKOUT_BINDING" \
    --k8s-root "$K8S_ROOT" --infrastructure-root "$INFRASTRUCTURE_ROOT" \
    --evidence-dir "$CHECKOUT_SUBSTRATE_EVIDENCE" \
    --prior-checkpoint "$CHECKOUT_PRIOR_CHECKPOINT" \
    --execute --kubeconfig "$CHECKOUT_KUBECONFIG" > "$temporary"
  ln -T -- "$temporary" "$CHECKOUT_NEXT_CHECKPOINT"
)
```

Both capture blocks stage the completed output privately and create the
requested record only if its path is unused. On any refusal, keep the
existing records and stop at the reported condition. A completed substrate
checkpoint allows review to continue at the root boundary. Root creation,
Argo CD sync and Infrastructure bootstrap each require separate authorization.
[Substrate refusals](troubleshooting.md#named-install-substrate-refusals)

## Verify named foundations and preparation

Set `CHECKOUT_PRIOR_CHECKPOINT` to the completed substrate record. Work
from one authoritative private directory outside Git with owner-only access.
Set `CHECKOUT_HANDOFF` to that directory, provision its owner-only `journal`
subdirectory once, and set `CHECKOUT_INSTALLER` to the active installer's
name. Use the same directory throughout the stage. Transfer custody of the
directory and scoped access together. Keep the original journal and owner
records during recovery.

After the authorized root and foundation sync, Operations, Database and
Storage owners verify and retain the exact approved identities. Together
with the Registry owner they deliver `preparation-approval.json` in the
handoff. Use the exact versioned fields below and lower-case hashes without
a prefix unless the field contains an OCI digest.

| Field | Approved value |
| --- | --- |
| `schemaVersion` | `1` |
| `environmentRevision`, `deploymentLockSha256`, `clusterUID` | Values from the approved binding |
| `checkoutBindingSha256`, `substrateCheckpointSha256` | SHA-256 of the exact approved binding and completed substrate record bytes |
| `installer` | The single initial active installer |
| `owners` | Object with the independently approved `operations`, `database`, `storage` and `registry` owner names |
| `applications` | Object with the UIDs of the exact `root`, `postgres` and `seaweedfs` Applications |
| `datastores` | Object with `postgres` and `seaweedfs`, each with `statefulSetUID`, `claimUID`, `volumeName`, `volumeUID` and `serviceUID` |
| `postgresCASha256` | SHA-256 of the approved PostgreSQL CA PEM bytes, including terminal newlines |
| `runtimeImageDigests` | Object keyed by the reviewed Job image digest. If containerd reports a platform manifest or its config digest, record the applicable Linux AMD64 digests in an array of up to two entries after the Registry owner verifies their relationship to the pinned index. Use an empty object when the runtime reports the exact pinned digests. |

Database and Storage inspect the Ready `postgres-0` and `seaweedfs-0`
Pods under the tracked StatefulSets, their `data-postgres-0` and
`data-seaweedfs-0` PVCs, both PVs' claim references, and the headless
Services and their current endpoints. Keep the reviewed Deployments and
manual workload sync boundary in place. The verifier expects Argo CD's
resource tracking annotation. [Argo CD resource tracking](https://argo-cd.readthedocs.io/en/release-3.5/user-guide/resource_tracking/)

Run offline preview to check the selected substrate checkpoint against the
revision, lock and target binding and read the private preparation approval
and journal. The result names the installer and the journal's current digest.

```bash
uv run --locked --offline python -m scripts.named_install --stage preparation --action verify \
  --revision "$ENV_REVISION" --checkout-binding "$CHECKOUT_BINDING" \
  --k8s-root "$K8S_ROOT" --infrastructure-root "$INFRASTRUCTURE_ROOT" \
  --evidence-dir "$CHECKOUT_SUBSTRATE_EVIDENCE" --prior-checkpoint "$CHECKOUT_PRIOR_CHECKPOINT" \
  --handoff "$CHECKOUT_HANDOFF" --installer "$CHECKOUT_INSTALLER"
```

Use the same live command for first verification and resume. Run it again
after a confirmed Job has finished. Leave `CHECKOUT_PREPARATION_CHECKPOINT`
unset until all seven Jobs are verified and the owners deliver the completion
evidence. To save that checkpoint, set the variable to an unused path directly
inside the handoff and supply the three evidence paths.

```bash
(
  set +x
  set -euo pipefail
  evidence=()
  if [[ -n "${CHECKOUT_PREPARATION_CHECKPOINT:-}" ]]; then
    evidence+=(--checkpoint "$CHECKOUT_PREPARATION_CHECKPOINT")
  fi
  if [[ -n "${CHECKOUT_POSTGRES_TLS:-}" ]]; then
    evidence+=(--postgres-tls "$CHECKOUT_POSTGRES_TLS")
  fi
  if [[ -n "${CHECKOUT_POLICY_RECEIPT:-}" && -n "${CHECKOUT_POLICY_BYTES:-}" ]]; then
    evidence+=(--policy-receipt "$CHECKOUT_POLICY_RECEIPT" --policy-bytes "$CHECKOUT_POLICY_BYTES")
  fi
  uv run --locked --offline python -m scripts.named_install --stage preparation --action verify \
    --revision "$ENV_REVISION" --checkout-binding "$CHECKOUT_BINDING" \
    --k8s-root "$K8S_ROOT" --infrastructure-root "$INFRASTRUCTURE_ROOT" \
    --evidence-dir "$CHECKOUT_SUBSTRATE_EVIDENCE" --prior-checkpoint "$CHECKOUT_PRIOR_CHECKPOINT" \
    --handoff "$CHECKOUT_HANDOFF" --installer "$CHECKOUT_INSTALLER" \
    --execute --kubeconfig "$CHECKOUT_KUBECONFIG" "${evidence[@]}"
)
```

Check for `verified-progress` with `nextStep` before proceeding.
`firstUnstartedStep` also shows the order while a confirmed Job is running.
The check
rereads the applicable substrate, root, foundations, retained datastores,
known Job UIDs, terminal Pods and reviewed inputs. When a confirmed Job is
running, `awaitingJob` identifies that attempt. Observe it again when the Job
has had time to reach its deadline. A nonzero exit reports the first
unresolved condition. Keep existing records and investigate missing Job or
Pod identities, ownership changes, denied reads, or terminal failures with
the responsible owner.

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

### Record PostgreSQL owner evidence

Before submitting a database Job and again before completing the checkpoint,
the DBA uses the approved route to the current PostgreSQL Service. Verify
the server certificate chain and DNS identity against the approved CA, and
record the SHA-256 of the serving certificate in DER form. Verify an
authenticated `psql` session on database `perfeng` with the connection
settings below. Query `version` in `pg_catalog.pg_stat_ssl` for
`pid = pg_backend_pid()` with `ssl` true. Require `TLSv1.2` or `TLSv1.3`.
Refresh the observation when the CA, certificate, endpoint, Pod or container
changes. A failed hostname, CA, or session check withholds approval.

Deliver the DBA's new private TLS receipt at `CHECKOUT_POSTGRES_TLS`. All
preparation owner receipts repeat the six binding fields from the approval
(`schemaVersion`, `environmentRevision`, `deploymentLockSha256`,
`checkoutBindingSha256`, `substrateCheckpointSha256`, `clusterUID`) and
`preparationApprovalSha256`, the raw approval file SHA-256. Use the values
shown by preview.

| Additional TLS receipt fields | Value |
| --- | --- |
| `owner`, `outcome` | Approved database owner and `verified` |
| `endpoint`, `database`, `sslMode` | `postgres.perf-platform.svc.cluster.local:5432`, `perfeng`, `verify-full` |
| `datastore` | PostgreSQL object from live verified progress, including the approved resource identities and the current `podUID` and `containerID` |
| `caUID`, `caSha256` | UID of the exact CA ConfigMap and SHA-256 of its `ca.pem` value |
| `protocol`, `serverCertificateSha256` | Verified TLS version and serving certificate digest |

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
For the first migration submission, set `CHECKOUT_SCHEMA_ABSENCE` to a
separate DBA receipt with the common binding fields plus `owner`, the
current `journalSha256`, `postgresTLSReceiptSha256` for the selected TLS
receipt, the recorded `databaseRolesJobUID`, the same `endpoint` and
`database`, `user: postgres` and `outcome: schema-absent`. Obtain this
evidence immediately before submission. Resume after an accepted migration
using the retained Job and its results. The schema-absence query applies
before a migration attempt.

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

Submit one reviewed Job at a time in this order. The installer uses the
substrate read permissions plus reads for the named Argo CD Applications,
foundation StatefulSets, Pods, PVCs, PVs, Services and EndpointSlices,
preparation Jobs, ConfigMaps and per-container results. The first migration
also requires Deployment and Pod inventory reads. Grant the separately
authorized installer Job create in the two reviewed namespaces. The Jobs'
Pods use no Kubernetes API token. Verify each Job completed before
submitting the next.

| Step | Namespace and prerequisite | Deadline | Evidence and recovery |
| --- | --- | --- | --- |
| `bucket` | `perf-platform`, Ready SeaweedFS and its bootstrap credential | 180 s | Bucket verified or created after confirmed absence. Inspect bucket ownership after an uncertain result. |
| `keycloak-database` | `perf-platform`, PostgreSQL Ready with certificate and DBA and Keycloak credentials | 240 s | Verified TLS login, exact database owner and ACL, and `public` owned by `pg_database_owner` with usable CREATE and USAGE privileges. An exact repeat preserves credentials and ownership. A conflicting owner or partial role/database pair requires DBA review. |
| `database-roles` | `perf-platform`, verified DBA and separate Control Plane passwords | 240 s | Both Control Plane logins authenticate over TLS. Inspect the database owner, role attributes and scoped grants after a refusal. |
| `migration` | `perf-platform`, initially absent schema, quiescent Control Plane and exact image available | 180 s | Job completes at the selected digest. On failure inspect the ledger and ownership before deciding whether another attempt is safe. |
| `schema-qualification` | `perf-platform`, migration completed | 180 s | Read-only verification of the exact 30 migration hashes, owners and named admission objects. Stop on any mismatch and preserve the ledger. |
| `runtime-grants` | `perf-platform`, schema qualified | 180 s | Reviewed database privileges verified in one transaction. Inspect actual privileges on a failed or uncertain run before choosing recovery. |
| `execution-registry` | `perf-generators`, owned execution-registry pull Secret | 240 s | Both containers report the expected k6 and Analysis digests. Verify pull access separately on the fresh target. |

Set `PREPARATION_STEP` to the next step from live verification. Use that
step's reviewed render in `CHECKOUT_REVIEW_DIR`. Submission checks the local
Docker socket and daemon against the approved Infrastructure bootstrap
receipt, then matches the named kind cluster's endpoint and trust to the
verified API connection. The command saves the attempt before invoking
native kubectl for one Job creation.

```bash
(
  set +x
  set -euo pipefail
  evidence=()
  if [[ -n "${CHECKOUT_POSTGRES_TLS:-}" ]]; then
    evidence+=(--postgres-tls "$CHECKOUT_POSTGRES_TLS")
  fi
  if [[ -n "${CHECKOUT_SCHEMA_ABSENCE:-}" && "$PREPARATION_STEP" == migration ]]; then
    evidence+=(--schema-absence "$CHECKOUT_SCHEMA_ABSENCE")
  fi
  uv run --locked --offline python -m scripts.named_install --stage preparation --action submit \
    --revision "$ENV_REVISION" --checkout-binding "$CHECKOUT_BINDING" \
    --k8s-root "$K8S_ROOT" --infrastructure-root "$INFRASTRUCTURE_ROOT" \
    --evidence-dir "$CHECKOUT_SUBSTRATE_EVIDENCE" --prior-checkpoint "$CHECKOUT_PRIOR_CHECKPOINT" \
    --handoff "$CHECKOUT_HANDOFF" --installer "$CHECKOUT_INSTALLER" \
    --execute --kubeconfig "$CHECKOUT_KUBECONFIG" --step "$PREPARATION_STEP" \
    --reviewed-job "$CHECKOUT_REVIEW_DIR/$PREPARATION_STEP.yaml" "${evidence[@]}"
)
```

Run the live verification command again to observe the retained Job. A
running Job produces verified progress while the installer waits within its
documented deadline. Stop on failure or an uncertain create. Preserve Job
identity and external state for owner review before deciding how to continue.

### Resolve an uncertain submission or transfer the handoff

The journal records the intended name and unique attempt ID before
submission. If there is no verified create acknowledgement, use offline
preview to find `awaitingJob` and `journalSha256`. Keep the original Job
and its external state. The independent Storage owner resolves the bucket
step, the Registry owner resolves execution registry, and the DBA resolves
the database steps. A failed or missing acknowledged Job requires owner
investigation.

Set `CHECKOUT_OWNER_DECISION` to the owner's approved private receipt with
the common binding fields, `owner`, `journalSha256`, and the pending
`step`, `attemptID` and `jobName`:

- For exactly one existing matching Job, the owner checks the attempt
  annotation, reviewed Job and UID. Use `decision: confirm-job` with
  `jobUID`. The command confirms its identity and resumes observation.
- To allow a new explicit submission, the owner must establish from
  available Job and external-state evidence that the first attempt created
  no Job and had no effects. Use `decision: no-job-no-effects`,
  `jobNeverCreated: true` and `noExternalEffects: true` only after that
  determination. An empty API lookup alone establishes current absence.
- If the owner cannot establish either outcome, keep the pending attempt
  and stop.

```bash
uv run --locked --offline python -m scripts.named_install --stage preparation --action resolve \
  --revision "$ENV_REVISION" --checkout-binding "$CHECKOUT_BINDING" \
  --k8s-root "$K8S_ROOT" --infrastructure-root "$INFRASTRUCTURE_ROOT" \
  --evidence-dir "$CHECKOUT_SUBSTRATE_EVIDENCE" --prior-checkpoint "$CHECKOUT_PRIOR_CHECKPOINT" \
  --handoff "$CHECKOUT_HANDOFF" --installer "$CHECKOUT_INSTALLER" \
  --execute --kubeconfig "$CHECKOUT_KUBECONFIG" --owner-decision "$CHECKOUT_OWNER_DECISION"
```

For transfer, obtain a separate receipt from the Operations owner. Include
the common binding fields plus `owner`, `decision: transfer`, the current
`journalSha256`, `activeInstaller` and `incomingInstaller`. Run the
transfer as the current installer after verifying recorded progress. The
incoming installer sets `CHECKOUT_INSTALLER` to their approved name and
runs against the same handoff. Transfer preserves any pending attempt. The
incoming installer uses preview to identify an uncertain attempt and obtain
owner resolution, or observes an acknowledged Job through live verification.
Wait for that result before submitting the next Job.

```bash
uv run --locked --offline python -m scripts.named_install --stage preparation --action transfer \
  --revision "$ENV_REVISION" --checkout-binding "$CHECKOUT_BINDING" \
  --k8s-root "$K8S_ROOT" --infrastructure-root "$INFRASTRUCTURE_ROOT" \
  --evidence-dir "$CHECKOUT_SUBSTRATE_EVIDENCE" --prior-checkpoint "$CHECKOUT_PRIOR_CHECKPOINT" \
  --handoff "$CHECKOUT_HANDOFF" --installer "$CHECKOUT_INSTALLER" \
  --execute --kubeconfig "$CHECKOUT_KUBECONFIG" --owner-decision "$CHECKOUT_OWNER_DECISION"
```

### Verify the policy and save the completed checkpoint

With the checkpoint path unset, verify live progress until
`lastVerifiedStep` is `execution-registry` and `nextStep` is null. Give that
`journalSha256` to the DBA and obtain a fresh observation through the
approved DBA route to the current PostgreSQL Service. Obtain the serving
leaf certificate from the live PostgreSQL TLS handshake, validate the chain
and Service DNS identity against the approved CA, and hash the leaf's DER
bytes. Use the certificate presented on the connection so this observation
requires no Kubernetes Secret reads. Verify the authenticated session and
protocol as described above. The completion TLS receipt includes the common
TLS fields and this exact `journalSha256`. Point `CHECKOUT_POSTGRES_TLS`
to this new receipt. The DBA's first-install schema-absence receipt belongs
to the migration attempt.

Set `CHECKOUT_STORE_ENDPOINT` to the approved route to the verified
SeaweedFS Service, `CHECKOUT_POLICY_READER` to the owner's restricted
runtime-reader AWS profile, and `CHECKOUT_POLICY_BYTES` to an unused private
file path. From the named package at the reviewed revision, compare the
selected policy bytes with the bounded object read.

```bash
(
  set +x
  set -euo pipefail
  umask 077
  temporary=$(mktemp -d -- "$CHECKOUT_REVIEW_DIR/.checkout-policy.XXXXXXXX")
  trap 'rm -rf -- "$temporary"' EXIT

  GIT_ALLOW_PROTOCOL= GIT_NO_REPLACE_OBJECTS=1 git -C "$K8S_ROOT" show \
    8678185529e58226663d6d253b19c9423fed6e4e:bundles/local-kind-checkout/1.1.0/policies/checkout-smoke.json \
    > "$temporary/reviewed.json"
  printf '%s  %s\n' e64925fbc0c95880be672687c123a182917d129bc472edff07cac3e1f699abf1 \
    "$temporary/reviewed.json" | sha256sum --check --status
  content_range=$(AWS_MAX_ATTEMPTS=1 timeout --kill-after=5s 30s aws \
    --profile "$CHECKOUT_POLICY_READER" --endpoint-url "$CHECKOUT_STORE_ENDPOINT" \
    --no-cli-pager --cli-connect-timeout 5 --cli-read-timeout 10 s3api get-object \
    --bucket perfeng-artifacts --key policies/checkout-api/1.0.0/performance-policy.json \
    --range bytes=0-498 --query ContentRange --output text "$temporary/observed.json")
  test "$content_range" = 'bytes 0-497/498'
  cmp -s -- "$temporary/reviewed.json" "$temporary/observed.json"
  ln -T -- "$temporary/observed.json" "$CHECKOUT_POLICY_BYTES"
)
```

Stop on an unavailable object, missing range, or mismatched bytes. If the
Storage owner separately authorizes initial publication, use the same named
package bytes and a create-only conditional write. Repeat the restricted read
after publication and preserve its observed bytes for verification.

Set `CHECKOUT_POLICY_RECEIPT` to the storage owner's verified read receipt
with the common binding fields and the following values.

| Additional policy receipt fields | Value |
| --- | --- |
| `owner`, `outcome` | Approved storage owner and `verified` |
| `datastore` | SeaweedFS object from live verified progress, with the current Pod, datastore container and S3 proxy container identities |
| `endpoint` | Approved backing Service `http://seaweedfs.perf-platform.svc.cluster.local:8333` |
| `bucket`, `key` | `perfeng-artifacts`, `policies/checkout-api/1.0.0/performance-policy.json` |
| `packageRevision`, `contentRange` | Named package revision above and `bytes 0-497/498` |
| `policySha256` | `e64925fbc0c95880be672687c123a182917d129bc472edff07cac3e1f699abf1` |

Run the live preparation verification with the current DBA TLS receipt,
both policy paths and an unused `CHECKOUT_PREPARATION_CHECKPOINT`. When all
seven Jobs and owner evidence pass, it saves a new private JSON record with
`status: completed` and `expectedResult: preparation-ready-for-workload-activation`.
Keep the receipt files and prior checkpoints. Use the completed preparation
checkpoint before the separately authorized manual workload sync.
[Preparation refusals](troubleshooting.md#named-install-preparation-refusals)

## Verify named workload readiness

Set `CHECKOUT_SUBSTRATE_CHECKPOINT` to the completed substrate record,
`CHECKOUT_PREPARATION_CHECKPOINT` to the completed preparation record, and
`CHECKOUT_WORKLOAD_APPROVAL` to the Operations owner's private approval for
this activation. Keep the preparation approval and seven verified Job records
in `CHECKOUT_HANDOFF`. The workload approval copies these fields from the
completed preparation checkpoint.

- `schemaVersion`, `environmentRevision`, `deploymentLockSha256`,
  `checkoutBindingSha256`, `substrateCheckpointSha256`, `clusterUID` and
  `preparationApprovalSha256`

The Operations owner adds the following fields to the approved selection.

| Additional approval fields | Value |
| --- | --- |
| `preparationCheckpointSha256` | SHA-256 of the completed preparation record's exact bytes |
| `owner` | Name of the approved Console connectivity owner |
| `applications` | Object with the approved live Argo CD Application UIDs keyed by `keycloak`, `https`, `control-plane`, `sample-sut` and `console` |
| `runtimeImageDigests` | Object keyed by `keycloak`, `control-plane`, `sample-sut` and `console`. Each list contains any independently verified `sha256:…` runtime image digests for the reviewed pin and target platform. An empty list requires the running container to report the selected pin's digest. |
| `laptopCASha256` | SHA-256 of the exact approved laptop Gateway public CA bundle |

Run the local check before contacting the cluster. Expect `status: preview`
and the approved preparation checkpoint and workload approval digests.

```bash
uv run --locked --offline python -m scripts.named_install --stage workload \
  --revision "$ENV_REVISION" --checkout-binding "$CHECKOUT_BINDING" \
  --k8s-root "$K8S_ROOT" --infrastructure-root "$INFRASTRUCTURE_ROOT" \
  --evidence-dir "$CHECKOUT_SUBSTRATE_EVIDENCE" --handoff "$CHECKOUT_HANDOFF" \
  --substrate-checkpoint "$CHECKOUT_SUBSTRATE_CHECKPOINT" \
  --prior-checkpoint "$CHECKOUT_PREPARATION_CHECKPOINT" \
  --workload-approval "$CHECKOUT_WORKLOAD_APPROVAL"
```

After separately authorized Argo CD sync, wait for the five workload
Applications to reconcile their pinned sources. Keep the two retained
datastores and the verified preparation results. The verifier checks the
selected Deployments, their single current Ready Pods and Service endpoints,
and the current Cilium Gateway, three HTTPRoutes and Console BackendTLSPolicy.
Its Kubernetes permissions are limited to the required reads of the named
Applications, workloads, Pods, Services, EndpointSlices, retained resources,
Gateway API objects and public trust ConfigMaps, along with the substrate
read permissions.

On the laptop, resolve `issuer.checkout-439.test`, `api.checkout-439.test`
and `console.checkout-439.test` exclusively to `127.0.0.1` through the
normal resolver. The verifier requires Linux `getent`, Helm for offline
rendering and an OpenSSL-backed curl 7.88 or later for bounded HTTPS and
certificate observations. It uses the approved public CA, the original
hostnames and port `18459`, and the verified loopback address. It expects
issuer discovery with the exact issuer, the protected API's HTTP 401 Bearer
challenge for the synthetic Run ID, and an HTTP 200 named Console session.

The Console owner separately obtains approval to use `pods/exec` in the
selected Console container and read the resources that scope the evidence.
The owner command uses the approved binding and dedicated kubeconfig. It checks
the Console Pod's selector, pinned image and controller ownership chain before
entering the container. It rechecks the Pod, container, trust ConfigMap,
Gateway, routes and ready backend endpoints after probing. The command emits
the complete receipt only after both mounted public CA files match the current
ConfigMap bytes and the observed identities agree.

Save the successful output at an unused owner-only path and set
`CHECKOUT_CONSOLE_CONNECTIVITY` to that file.

```bash
(
  set +x
  set -euo pipefail
  uv run --locked --offline python -m scripts.named_console_owner --execute \
    --revision "$ENV_REVISION" --checkout-binding "$CHECKOUT_BINDING" \
    --k8s-root "$K8S_ROOT" --infrastructure-root "$INFRASTRUCTURE_ROOT" \
    --evidence-dir "$CHECKOUT_SUBSTRATE_EVIDENCE" --handoff "$CHECKOUT_HANDOFF" \
    --substrate-checkpoint "$CHECKOUT_SUBSTRATE_CHECKPOINT" \
    --prior-checkpoint "$CHECKOUT_PREPARATION_CHECKPOINT" \
    --workload-approval "$CHECKOUT_WORKLOAD_APPROVAL" --kubeconfig "$CHECKOUT_KUBECONFIG"
)
```

Keep the owner receipt outside Git. Repeat the owner probe after a change to
the Pod, container, endpoint or trust input. If Console's CA ConfigMap changes,
the mounted `subPath` files must also match its current bytes. Obtain an
approved Console rollout if the mounted files still contain the prior trust.
[Console runtime and mounted files](https://github.com/stanimirivanov/perfeng-console/blob/b06f4a6f0e78eff696043b788b788d87344e3bdf/docs/development/named-console-image.md#runtime-inputs)
[Cilium Gateway API](https://github.com/cilium/cilium/tree/v1.20.3/operator/pkg/gateway-api)

Use the same read-only live command for first verification and resume. Set
`CHECKOUT_WORKLOAD_CHECKPOINT` to an unused path in the private handoff,
`CHECKOUT_LAPTOP_CA` to the approved Gateway public CA bundle,
and `CHECKOUT_CONSOLE_CONNECTIVITY` to the current Console owner's receipt.

```bash
(
  set +x
  set -euo pipefail
  uv run --locked --offline python -m scripts.named_install --stage workload \
    --revision "$ENV_REVISION" --checkout-binding "$CHECKOUT_BINDING" \
    --k8s-root "$K8S_ROOT" --infrastructure-root "$INFRASTRUCTURE_ROOT" \
    --evidence-dir "$CHECKOUT_SUBSTRATE_EVIDENCE" --handoff "$CHECKOUT_HANDOFF" \
    --substrate-checkpoint "$CHECKOUT_SUBSTRATE_CHECKPOINT" \
    --prior-checkpoint "$CHECKOUT_PREPARATION_CHECKPOINT" \
    --workload-approval "$CHECKOUT_WORKLOAD_APPROVAL" \
    --laptop-ca "$CHECKOUT_LAPTOP_CA" --console-connectivity "$CHECKOUT_CONSOLE_CONNECTIVITY" \
    --checkpoint "$CHECKOUT_WORKLOAD_CHECKPOINT" \
    --execute --kubeconfig "$CHECKOUT_KUBECONFIG"
)
```

Expect `status: completed` and `expectedResult: ready-for-authenticated-walkthrough`
in a new private checkpoint. It records the previous checkpoint and approval
digests, current workload and route identities, and public TLS evidence.
Keep earlier checkpoints on any refusal. Repeat verification with current
owner evidence and a new output path before the authenticated walkthrough.
[Workload readiness refusals](troubleshooting.md#named-install-workload-readiness-refusals)

## Submit one named checkout Run

Keep the completed workload checkpoint, checkout binding, and exact
stored policy bytes and signed-off read receipt from preparation. Set
`CHECKOUT_RUN_LOCK` to the reviewed [named Deployment Lock](../deployments/checkout-439.json)
for the first pass. Set `CONTRACTS_ROOT` to the local `perfeng-contracts` checkout
with the reviewed 0.13.0 Git objects at
`badd9206a88a48042dda54a25c6e362088d23858`. The selection uses the Registry
and Policy bytes from the selected Packaging Git objects and the candidate
revision pinned by the sample SUT Application.

Have the Operations owner provide `CHECKOUT_RUN_APPROVAL` as an owner-only
JSON file in the private handoff. The approval records these fields.

| Fields | Source |
| --- | --- |
| `schemaVersion`, `environmentRevision`, `checkoutBindingSha256`, `clusterUID` | Completed workload checkpoint for this target |
| `deploymentLockSha256`, `workloadCheckpointSha256`, `policyReadReceiptSha256` | SHA-256 of the exact selected lock, completed workload checkpoint and storage owner's verified policy receipt bytes |
| `owner`, `controlPlaneApplicationUID` | Approving Operations owner and UID of the bound Control Plane Application |
| `controlPlaneOwner`, `servingAdmissionReceiptSha256` | Independently approved Control Plane owner and SHA-256 of their exact serving admission observation bytes |
| `ciSubject`, `ciClientId`, `serviceIssuer`, `serviceId` | Exact signed machine subject, unprefixed client ID and enforced Service tuple from the approved named admission configuration |

Set `CHECKOUT_WORKLOAD_CHECKPOINT`, `CHECKOUT_POLICY_BYTES` and
`CHECKOUT_POLICY_RECEIPT` to the corresponding owner-only files. Keep them
outside Git with the original binding and approval. Run the offline preview
before obtaining a CI credential. Expect the reviewed package revision
and the selected policy ID, version and digest.

```bash
uv run --locked --offline python -m scripts.named_checkout_run preview \
  --revision "$ENV_REVISION" --checkout-binding "$CHECKOUT_BINDING" \
  --workload-checkpoint "$CHECKOUT_WORKLOAD_CHECKPOINT" --lock "$CHECKOUT_RUN_LOCK" \
  --approval "$CHECKOUT_RUN_APPROVAL" --k8s-root "$K8S_ROOT" \
  --contracts-root "$CONTRACTS_ROOT" --policy-bytes "$CHECKOUT_POLICY_BYTES" \
  --policy-receipt "$CHECKOUT_POLICY_RECEIPT"
```

Set `CHECKOUT_RUN_ATTEMPT` to an unused directory path in the owner-only
handoff. Set `CHECKOUT_CI_BEARER_FILE` to a mode-0600 file provisioned through
the approved dedicated CI credential delivery path. It contains only the
short-lived bearer token. Keep the token out of command history and logs.
Set `CHECKOUT_ARGO_BOOTSTRAP_RECEIPT` to the owner-only
`bootstrapped.json` already bound by `CHECKOUT_BINDING`. Submit from the
approved Docker daemon and named kind cluster. The dedicated Kubernetes
context needs read access to the `kube-system` namespace, the named Control
Plane Application, its Deployment, ReplicaSet, Pods and selected registry
ConfigMap. Use the approved laptop Gateway CA, curl 8.4 or newer and the
bound loopback Gateway on port `18459`.

Have the approved Control Plane owner independently confirm the private
named admission configuration used at startup by the current Ready Control
Plane container. The owner checks the deployed CI actor, Service tuple and
exact policy reference against the planned selection. Preserve that
configuration and serving identity through submission. If they change,
obtain a fresh observation and approval before any new submission. Have the
owner record only the following fields in the owner-only
`CHECKOUT_SERVING_ADMISSION_RECEIPT` file. Operations approves its exact
digest before submission.

| Fields | Source |
| --- | --- |
| `schemaVersion`, `environmentRevision`, `checkoutBindingSha256`, `clusterUID`, `deploymentLockSha256` | Version `1` and the bound target and approved selection |
| `packageRevision`, `controlPlaneApplicationUID` | Selected Packaging Git revision and UID of the bound Application |
| `deploymentUID`, `deploymentGeneration`, `podUID`, `containerID` | Current Ready workload and the exact running Control Plane container whose startup configuration the owner verified |
| `configSha256` | SHA-256 of the precise private admission configuration used by that container |
| `ciIssuer`, `ciSubject`, `ciClientId`, `serviceIssuer`, `serviceId`, `policy` | Observed CI issuer, signed subject, unprefixed client ID, enforced Service tuple and exact `id`, `version` and `sha256` policy reference |
| `owner` | Exact approved Control Plane owner |

Keep the observation in the private handoff. The verifier needs only
the restricted Kubernetes reads and the sanitized observation.

Run the submission command once for the selection. It checks the current
Application pins, immutable registry bytes and the observed Ready Control
Plane container before saving a private attempt. A valid acknowledgement
identifies the Run. [Named CI admission]

```bash
(
  set +x
  uv run --locked --offline python -m scripts.named_checkout_run submit --execute \
    --revision "$ENV_REVISION" --checkout-binding "$CHECKOUT_BINDING" \
    --workload-checkpoint "$CHECKOUT_WORKLOAD_CHECKPOINT" --lock "$CHECKOUT_RUN_LOCK" \
    --approval "$CHECKOUT_RUN_APPROVAL" --k8s-root "$K8S_ROOT" \
    --contracts-root "$CONTRACTS_ROOT" --policy-bytes "$CHECKOUT_POLICY_BYTES" \
    --policy-receipt "$CHECKOUT_POLICY_RECEIPT" --attempt "$CHECKOUT_RUN_ATTEMPT" \
    --kubeconfig "$CHECKOUT_KUBECONFIG" --laptop-ca "$CHECKOUT_LAPTOP_CA" \
    --bootstrap-receipt "$CHECKOUT_ARGO_BOOTSTRAP_RECEIPT" \
    --admission-receipt "$CHECKOUT_SERVING_ADMISSION_RECEIPT" \
    --ci-bearer-file "$CHECKOUT_CI_BEARER_FILE"
)
```

## Verify and resume the original report

Keep the same selection and attempt directory. The reader signs in at
`https://console.checkout-439.test:18459` from the approved browser, with its
usual verified Gateway CA and named reader's current Service grant. Open the
acknowledged or independently correlated Run in the Console. For the copied
verification command, use the approved local session handoff. The signed-in
reader obtains their own `__Host-perfeng-session` value from the browser's
cookie storage for that exact origin and puts only that value in the
mode-0600 `CHECKOUT_CONSOLE_SESSION_FILE` outside Git. Keep that file with the
reader, use it during the approved session, then remove the file and sign out.
The command uses the same Console routes for scoped Run, registrations and
download. [Named Console API]

Leave `CHECKOUT_ORIGINAL_ATTEMPT_RECEIPT` unset for an acknowledged Run. If
the acknowledgement is lost, give the Control Plane owner the private
`attempt.json`. Have that owner independently correlate the accepted Run
against retained idempotency, scoped CI binding and Run evidence. The owner
provides a private JSON receipt at `CHECKOUT_ORIGINAL_ATTEMPT_RECEIPT` with
the following fields.

| Fields | Source |
| --- | --- |
| `schemaVersion`, `attemptSha256` | Version `1` and SHA-256 of the exact private `attempt.json` |
| `idempotencyKey`, `requestSha256` | Same accepted key and request as the attempt. The SHA-256 covers the request serialized as UTF-8 JSON with sorted keys, compact separators, ASCII escapes and a final newline |
| `ciIssuer`, `ciSubject`, `ciClientId`, `serviceIssuer`, `serviceId` | Independently observed original CI actor, caller (unprefixed client ID) and Service tuple |
| `runId`, `createdAt`, `source`, `owner` | Confirmed Run ID, its creation timestamp with offset, independent evidence reference and exact `controlPlaneOwner` from the approval |

If the owner cannot establish one original Run, keep the attempt unresolved.
Resume only sends authenticated reads. It compares the confirmed Run's
identity and creation time before using its evidence. [Original-attempt recovery]

```bash
(
  set +x
  uv run --locked --offline python -m scripts.named_checkout_run resume --execute \
    --revision "$ENV_REVISION" --checkout-binding "$CHECKOUT_BINDING" \
    --workload-checkpoint "$CHECKOUT_WORKLOAD_CHECKPOINT" --lock "$CHECKOUT_RUN_LOCK" \
    --approval "$CHECKOUT_RUN_APPROVAL" --k8s-root "$K8S_ROOT" \
    --contracts-root "$CONTRACTS_ROOT" --policy-bytes "$CHECKOUT_POLICY_BYTES" \
    --policy-receipt "$CHECKOUT_POLICY_RECEIPT" --attempt "$CHECKOUT_RUN_ATTEMPT" \
    --kubeconfig "$CHECKOUT_KUBECONFIG" --laptop-ca "$CHECKOUT_LAPTOP_CA" \
    --console-session-file "$CHECKOUT_CONSOLE_SESSION_FILE" \
    --original-attempt-receipt "${CHECKOUT_ORIGINAL_ATTEMPT_RECEIPT:-}"
)
```

A verified Run returns the policy and original report identifiers, exact
byte count and SHA-256, and the p95 observation. The private attempt retains
the verified report and candidate registrations and the exact original bytes.
Polling progress goes to stderr. `MET` and `EXCEEDED` are
decisive for the selected p95 rule. `UNRESOLVED` reports inconclusive evidence.
After a denied or interrupted read, renew authorized Console access or restore
the verified route and rerun `resume` with the original inputs. See
[Named Run refusals](troubleshooting.md#named-checkout-run-and-report-refusals).

## Repeat with the approved second policy

Keep the first attempt, lock, owner approvals, receipt and exact bytes.
Wait for the reviewed checkout-only package from [Packaging #78]. The second
policy has its own version and changes the checkout p95 maximum. The
registry profile, other rules, named images and chart stay fixed.

The Storage owner uses the approved named SeaweedFS route in
`CHECKOUT_STORE_ENDPOINT`. For the reviewed second package, set
`CHECKOUT_NEXT_POLICY_REVISION` to the Packaging commit in the new lock,
`CHECKOUT_NEXT_POLICY_BUNDLE` to its runtime bundle path, and
`CHECKOUT_NEXT_POLICY_VERSION`, `CHECKOUT_NEXT_POLICY_SHA256` and
`CHECKOUT_NEXT_POLICY_SIZE` to the independently reviewed policy version,
SHA-256 and byte count. Set `CHECKOUT_NEXT_POLICY_SOURCE` to an unused path
in the owner-only review directory. Extract the reviewed bytes from the
pinned Git object.

```bash
(
  set +x
  set -euo pipefail
  umask 077
  [[ "$CHECKOUT_NEXT_POLICY_REVISION" =~ ^[a-f0-9]{40}$ ]]
  [[ "$CHECKOUT_NEXT_POLICY_BUNDLE" =~ ^bundles/local-kind-checkout/[0-9]+\.[0-9]+\.[0-9]+$ ]]
  [[ "$CHECKOUT_NEXT_POLICY_SIZE" =~ ^[1-9][0-9]{0,6}$ ]]
  test "$CHECKOUT_NEXT_POLICY_SIZE" -le 1048576
  temporary=$(mktemp -d -- "$CHECKOUT_REVIEW_DIR/.checkout-policy.XXXXXXXX")
  trap 'rm -rf -- "$temporary"' EXIT

  GIT_ALLOW_PROTOCOL= GIT_NO_REPLACE_OBJECTS=1 timeout --kill-after=5s 30s git -C "$K8S_ROOT" \
    show "$CHECKOUT_NEXT_POLICY_REVISION:$CHECKOUT_NEXT_POLICY_BUNDLE/policies/checkout-smoke.json" \
    > "$temporary/reviewed.json"
  test "$(wc -c < "$temporary/reviewed.json")" -eq "$CHECKOUT_NEXT_POLICY_SIZE"
  test "$(sha256sum < "$temporary/reviewed.json")" = "$CHECKOUT_NEXT_POLICY_SHA256  -"
  ln -T -- "$temporary/reviewed.json" "$CHECKOUT_NEXT_POLICY_SOURCE"
)
```

For separately authorized initial publication, use the restricted
`CHECKOUT_NEXT_POLICY_PUBLISHER` AWS profile. The conditional write creates
the new version's object only when its key is absent. If the key already
exists or the write acknowledgement is uncertain, use the restricted read
to resolve the stored object before taking further action.

```bash
(
  set +x
  set -euo pipefail
  [[ "$CHECKOUT_NEXT_POLICY_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
  test "$(sha256sum < "$CHECKOUT_NEXT_POLICY_SOURCE")" = "$CHECKOUT_NEXT_POLICY_SHA256  -"
  AWS_MAX_ATTEMPTS=1 timeout --kill-after=5s 30s aws \
    --profile "$CHECKOUT_NEXT_POLICY_PUBLISHER" --endpoint-url "$CHECKOUT_STORE_ENDPOINT" \
    --no-cli-pager --cli-connect-timeout 5 --cli-read-timeout 10 s3api put-object \
    --bucket perfeng-artifacts \
    --key "policies/checkout-api/$CHECKOUT_NEXT_POLICY_VERSION/performance-policy.json" \
    --body "$CHECKOUT_NEXT_POLICY_SOURCE" --if-none-match '*' --content-type application/json \
    --metadata "policy-id=checkout-api,policy-version=$CHECKOUT_NEXT_POLICY_VERSION,sha256=$CHECKOUT_NEXT_POLICY_SHA256,format=policy/v1" \
    > /dev/null
)
```

With the restricted `CHECKOUT_NEXT_POLICY_READER` AWS profile, read one
bounded range from the named object and retain the exact bytes at an unused
`CHECKOUT_POLICY_BYTES` path.

```bash
(
  set +x
  set -euo pipefail
  umask 077
  [[ "$CHECKOUT_NEXT_POLICY_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
  [[ "$CHECKOUT_NEXT_POLICY_SIZE" =~ ^[1-9][0-9]{0,6}$ ]]
  test "$CHECKOUT_NEXT_POLICY_SIZE" -le 1048576
  test "$(wc -c < "$CHECKOUT_NEXT_POLICY_SOURCE")" -eq "$CHECKOUT_NEXT_POLICY_SIZE"
  test "$(sha256sum < "$CHECKOUT_NEXT_POLICY_SOURCE")" = "$CHECKOUT_NEXT_POLICY_SHA256  -"
  temporary=$(mktemp -d -- "$CHECKOUT_REVIEW_DIR/.checkout-policy.XXXXXXXX")
  trap 'rm -rf -- "$temporary"' EXIT

  observed=$(AWS_MAX_ATTEMPTS=1 timeout --kill-after=5s 30s aws \
    --profile "$CHECKOUT_NEXT_POLICY_READER" --endpoint-url "$CHECKOUT_STORE_ENDPOINT" \
    --no-cli-pager --cli-connect-timeout 5 --cli-read-timeout 10 s3api get-object \
    --bucket perfeng-artifacts \
    --key "policies/checkout-api/$CHECKOUT_NEXT_POLICY_VERSION/performance-policy.json" \
    --range "bytes=0-$CHECKOUT_NEXT_POLICY_SIZE" --output text \
    --query '[ContentRange,ContentType,Metadata."policy-id",Metadata."policy-version",Metadata.sha256,Metadata.format]' \
    "$temporary/observed.json")
  content_range="bytes 0-$((CHECKOUT_NEXT_POLICY_SIZE - 1))/$CHECKOUT_NEXT_POLICY_SIZE"
  expected=$(printf '%s\tapplication/json\tcheckout-api\t%s\t%s\tpolicy/v1' \
    "$content_range" "$CHECKOUT_NEXT_POLICY_VERSION" "$CHECKOUT_NEXT_POLICY_SHA256")
  test "$observed" = "$expected"
  cmp -s -- "$CHECKOUT_NEXT_POLICY_SOURCE" "$temporary/observed.json"
  ln -T -- "$temporary/observed.json" "$CHECKOUT_POLICY_BYTES"
)
```

Record a new private verified read receipt using the common binding and
datastore fields from preparation. Use the new package revision, exact digest,
versioned key and verified Content-Range. Set `CHECKOUT_POLICY_RECEIPT` to
that receipt.

Have Operations approve the separate immutable Deployment Lock for the same
bound target and the new stored policy receipt. Manually sync the reviewed
package under the existing Argo CD ownership boundary. Have the Control Plane
owner update the matching private admission configuration with the new exact
policy reference, verify the Ready container's startup configuration and
provide a new serving admission observation. Pass the second lock and private
evidence into the same preview, submit and resume commands with an unused
attempt path. Expect a distinct Run and original report tied to the second
policy. A verdict change depends on the observation and the bounds.

Restore the first selection's file paths and attempt path in the invocation
of `resume`. Reauthenticate if needed. The first Run's report is read afresh
from the same deployment and checked against its own policy and retained
bytes. Verify the same digest, size and result after the second pass.

The offline fixture uses a separate synthetic immutable package and lock for
the second pass. Record live review and activation with the approved
independent walkthrough in #439.

`make verify` checks the book renderer, preparation order, checkpoints and
resume commands against a fixture-owned loopback API and pinned kubectl. The
fixture observes the intent record before submission, target and input
refusals, accepted Jobs with missing acknowledgements, transfer and
successful read-only resume without duplicate writes. The named Run fixtures
execute the copied Bash blocks against isolated verified HTTPS endpoints.
They assert both pinned policy decisions, refused evidence and recovery, and
an independent re-fetch of the first registered original after the next pass.
The named chapter test also checks Bash syntax and registered Python command
references.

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

[named ci admission]: https://github.com/stanimirivanov/perfeng-control-plane/blob/1d031b227fd3828f910406e42e50c7986a0023b5/docs/named-checkout-admission.md
[named console api]: https://github.com/stanimirivanov/perfeng-console/blob/b06f4a6f0e78eff696043b788b788d87344e3bdf/tools/server/run-routes.ts
[original-attempt recovery]: https://github.com/stanimirivanov/perfeng-control-plane/issues/376
[packaging #78]: https://github.com/stanimirivanov/perfeng-k8s/issues/78
