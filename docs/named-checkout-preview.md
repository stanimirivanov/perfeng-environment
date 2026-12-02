# Review the named-user checkout deployment

## TL;DR

- Use this offline procedure to review the #439 Deployment Lock and the
  separate `perfeng-checkout-439` GitOps graph.
- The lock selects the published Console and Control Plane images, the
  checkout-only Runtime Input Package and the reviewed three-node kind profile.
- Review the manual sync order and the private inputs before authorizing a
  new disposable target. The preview needs no kubeconfig or credentials.

## Verify the release selection

Use a clean Environment checkout. Stage the reviewed Git objects in local
checkouts before starting. The four `*_ROOT` variables point to those local
checkouts. The source verifier reads Git objects at the pinned revisions.

| Input | Reviewed selection |
| --- | --- |
| Deployment Lock | [`checkout-439.json`](../deployments/checkout-439.json), SHA-256 `3d794dfc4a23a64b03a3cb07b7de1025b70bafa70f53e62a56f2a7694c866a69` |
| Infrastructure | [`kind-perfeng-checkout`](https://github.com/stanimirivanov/k8s-infrastructure/blob/e0d3cfa938b0d408e149345185582f811c57ec90/docs/registered-kind-targets.md#qualify-the-perfeng-checkout-profile) at `e0d3cfa938b0d408e149345185582f811c57ec90`. The disposable declaration proposes HTTPS port `18459`. |
| Control Plane | Linux AMD64 `ghcr.io/stanimirivanov/perfeng-control-plane@sha256:2eecee71078c1071eefcc48288f242701062dff5ed2c06b2d94548348c8a7bc7`. [Qualification receipt](https://github.com/stanimirivanov/perfeng-control-plane/issues/384#issuecomment-7329989515) |
| Console | Linux AMD64 `ghcr.io/stanimirivanov/perfeng-console@sha256:e0b8fea288ae665da8b3e0aeefd699e5a6eb963b453b5e019b461dc3b66dd3e0`. [Publication receipt](https://github.com/stanimirivanov/perfeng-console/actions/runs/46849993163/attempts/1) |
| Packaging | Deployment `8678185529e58226663d6d253b19c9423fed6e4e`, chart 0.5.0, bundle and package 1.1.0, provenance `4bea55410b473524f842d55ba3944c484a935f39`. [Review and source retention](https://github.com/stanimirivanov/perfeng-k8s/blob/69bedefa19936ee21122fdb42a9566c45f8796b0/docs/runtime-input-package.md) |

Set `ENV_REVISION` to the exact Environment commit under review and run:

```bash
uv run --locked --offline python scripts/control_plane_release.py validate \
  --lock deployments/checkout-439.json \
  --k8s-root "$K8S_ROOT" --control-plane-root "$CONTROL_PLANE_ROOT" \
  --infrastructure-root "$INFRASTRUCTURE_ROOT" --console-root "$CONSOLE_ROOT"
sha256sum deployments/checkout-439.json
uv run --locked --offline python scripts/gitops.py render-checkout-root \
  --named-checkout --revision "$ENV_REVISION"
kubectl kustomize gitops/environments/checkout-439
```

Expect the validator to report a verified named checkout lock. The rendered
root source must match `ENV_REVISION`. The graph contains three namespaces,
one AppProject and seven child Applications. The root and each child disable
automatic sync, pruning and self-healing. Stop on a changed lock, mismatched
Git object, unexpected owner, or a child with extra authority. See
[troubleshooting](troubleshooting.md#named-checkout-preview-refusals).

The native PostgreSQL access rules, Keycloak, HTTPS routes and Console select
the Environment source commit `d61a0724bbd682a790c49a80ed1392821ecdca6a`.
Preserve its reachability on an approved remote branch through live
qualification. If merging rewrites that commit, keep a reviewed remote ref
that already contains it and verify it is still retrievable by Argo CD.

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
