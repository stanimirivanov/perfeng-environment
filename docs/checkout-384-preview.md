# Checkout-384 Environment preview

## TL;DR

- Preview the disposable `perfeng/checkout-384` selection against an exact Environment commit and private target binding.
- The Deployment Lock selects the published Linux AMD64 Control Plane, the qualification chart and runtime package, and the reviewed bundle provenance.
- The preview checks the registered kind profile and renders the reviewed graph with automatic sync, pruning, and self-healing disabled.
- Deployment requires the reviewed PostgreSQL TLS, Keycloak, and HTTPS route sources and the remaining private access handoffs.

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
private binding. Rendering selects one AppProject, three namespaces, the
SeaweedFS and sample SUT children, and the pinned Control Plane and runtime
package child. The `checkout-384` selection refuses live execution flags.

## Complete the deployment handoffs

- Environment and data owners supply the versioned PostgreSQL TLS source, reviewed `hostssl` rules, CA, server certificate and role credentials. The migration Job uses the Control Plane digest in the lock.
- Environment and identity owners supply the versioned Keycloak and Gateway sources, canonical issuer, trusted provider and issuer HTTPS routes, and reviewed AppProject permissions for those objects.
- Operations supplies scoped Git and GHCR pull access, release-operator credentials, the private evidence checkpoint, and scoped bucket and policy access.
- Identity and Service owners approve the CI client and credential, both named readers and their distinct grants, and the scoped Service administrator. Verify the live UID again before any authorized deployment.

Review the completed graph and its immutable Environment commit before
activating it. [Control Plane #384](https://github.com/stanimirivanov/perfeng-control-plane/issues/384)
