# Review the named-user checkout deployment

## TL;DR

- Use this offline procedure to review the #439 Deployment Lock and the
  separate `perfeng-checkout-439` GitOps graph.
- The lock selects the published Console and Control Plane images, the
  checkout-only Runtime Input Package and the reviewed three-node kind profile.
- Review the manual sync order and the private inputs before authorizing a
  new disposable target. Stage the reviewed sources and image first. Rendering
  and registry validation run offline without kubeconfig or private inputs.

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
| PostgreSQL and SeaweedFS | Verify TLS 1.2 or newer and `sslmode=verify-full` for PostgreSQL callers. Verify storage PVC ownership and the approved private bucket access. |
| Preparation | Use the six native [checkout preparation Jobs](checkout-fresh-install.md#run-the-native-preparation-jobs). The shared templates currently target the older selection and some hardcode `sslmode=disable`. Stop here until the named selection’s TLS inputs, exact migrator digest, and Job network permission checks are verified. |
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
| Database and storage | Deliver `perfeng-checkout-439-postgres-server-tls` and `perfeng-checkout-439-postgres-ca/ca.pem`. Verify the PostgreSQL DNS SAN, the migration and runtime DSNs, the distinct `keycloak` database and `perfeng-checkout-439-keycloak-db/password`, and the scoped SeaweedFS credentials. |
| Identity and Service | Deliver `perfeng-checkout-439-keycloak-realm/checkout-439-realm.json`, startup admin access, and `perfeng-checkout-439-named-admission` config and CA. Register separate login and delegation clients, the exact Console callback, PKCE S256 and same-subject delegation. Verify the CI binding, service administrator and named reader grants. |
| Gateway and Console | Deliver Gateway TLS and the Keycloak trusted-proxy ConfigMap. Supply `perfeng-checkout-439-console-server-tls` with `tls.crt` and `tls.key`, the Gateway backend CA in `perfeng-checkout-439-console-backend-ca/ca.crt`, and the separate login and delegation Secrets with `private.pem` keys. Supply issuer and API trust in `perfeng-checkout-439-console-trust` as `issuer-ca.pem` and `control-plane-ca.pem`. |

Bind the live handoff to the approved clean Environment revision, raw lock
SHA-256, Infrastructure profile fingerprint and observed cluster UID. The
first review in [Environment #439](https://github.com/stanimirivanov/perfeng-environment/issues/439)
covers the offline graph. The native preparation and independent operator
qualification require their own verification evidence.
