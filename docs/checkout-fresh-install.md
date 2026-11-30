# Prepare the checkout-only deployment

## TL;DR

- #436 supplies an offline selection and a fresh-install procedure. The first live use belongs to the separately approved disposable rehearsal.
- Verify the approved Environment revision, Deployment Lock and private cluster binding before creating resources.
- Let Argo CD reconcile the foundations. Run the existing native preparation Jobs one at a time and verify the stored checkout policy.
- Manually sync Control Plane after reviewing preparation. Check the synced selection before handing it to the Run operator.

## Reviewed selection

Use the [checkout Deployment Lock](../deployments/local-checkout-control-plane.json)
and [GitOps composition](../gitops/environments/local-checkout/kustomization.yaml).
The approved source and content pins below identify the candidate for rehearsal.

| Input | Pin |
|:--|:--|
| Environment root | Full reviewed Environment Git revision supplied by the owner at render time |
| Environment foundation charts | `8a61a8e02733dc90214bc94eca9de36f7862a3ae` |
| Deployment Lock SHA-256 | `d08724236c2adcdc701c74a3bf92ad1354b8774a9aacd8e2cee6bed4f9d130c8` |
| Control Plane | `2a74a20f69773fd9d43072e41668087612cdbf9e`, image digest `sha256:e251a378be0915c68f30c7c1e5fa523ecd6d3efaae996b430933718c19e9c3b3` |
| Chart and runtime package | `226554ce56be6ff73dccb40d1329e7d7b0c47457`, chart 0.4.0, checkout package 1.0.0 |
| Package provenance | `9d2c153608ce19552ada82291dd7c74cc118e44f` |
| Runtime and registry ConfigMaps | `perfeng-control-plane-runtime-315a2eede8ff` and `perfeng-runtime-registry-dc50bed2238f` |
| Checkout environment identity | `local-kind-checkout-linux` 1.0.0, fingerprint `dbf7130efe97be5235cc1f786843ec2f2d6de15ddbc87c94cc972078ebca542d` |
| Shared Linux kind profile | Infrastructure `a9b6eb0e69c6314a7b04c82e5c51f248be09229e`, pinned Kubernetes 1.35.0 node image, one control plane and workers labeled for generator and SUT |
| Sample and policy | `sample-sut` 0.2.0 in normal fixture mode with the pinned Python digest, `checkout-api` policy 1.0.0, Contracts 0.13.0 |

Use a private JSON binding for one approved target. Use exactly these fields.

| Field | Value |
|:--|:--|
| `schemaVersion` | Integer `1` |
| `environmentRevision` | Separately approved full Environment Git revision |
| `deploymentLockSha256` | Lowercase hexadecimal SHA-256 of the exact committed lock bytes |
| `profileFingerprint` | Lowercase hexadecimal fingerprint of the reviewed Linux kind profile |
| `clusterName` | Approved kind cluster name without the `kind-` context prefix |
| `clusterUID` | Independently observed `kube-system` UID |
| `apiServer` | Exact loopback HTTPS API endpoint with its explicit port |

Keep the dedicated kubeconfig, scoped operator access, credential delivery,
and checkpoint with the binding in the private handoff. Put only pins,
sanitized results, and rollout decisions in the review record. The
[Environment selection record] describes the owner roles and the retained
review boundary.

## Offline preview

Use a clean checkout at the reviewed Environment revision and prepare the pinned
sibling Git objects ahead of time. In the following commands, `ENV_REVISION` is
the separately approved full commit and `BINDING` points to the private binding.
The three sibling-root variables identify local Git checkouts.

```bash
uv run --locked --offline python scripts/control_plane_health.py \
  --checkout-binding "$BINDING" --revision "$ENV_REVISION" \
  --k8s-root "$K8S_ROOT" --control-plane-root "$CONTROL_PLANE_ROOT" \
  --infrastructure-root "$INFRASTRUCTURE_ROOT"
uv run --locked --offline python scripts/gitops.py render-checkout-root --revision "$ENV_REVISION"
kubectl kustomize gitops/environments/local-checkout
```

Verify the root source uses the exact Environment revision. The graph contains
the checkout AppProject, three namespaces, the three foundation Applications, and
the manually synced Control Plane Application. Review its five registry mounts,
external Secret references, and exclusion of benchmark authority. Stop on a
lock, profile, source, or binding mismatch. Preserve the existing mixed selection
for its own targets.

## Check the target and foundations

For the separately authorized disposable rehearsal, run the preview command
again with `--execute --kubeconfig "$CHECKOUT_KUBECONFIG" --stage substrate`.
The check uses the context derived from the approved kind name and compares
the observed UID with the binding. Set `CHECKOUT_CONTEXT` to
`kind-<binding.clusterName>` and carry the same explicit kubeconfig and context
into every mutation. Infrastructure owns the substrate and Argo CD installation.

Before first root creation, preflight must confirm the absence of
`perf-platform`, `perf-generators` and `perf-sut`. A lookup failure or any
existing workload namespace without the exact owned root blocks this procedure,
including when Argo CD lists zero Applications. Use the retained-state owner
review and the adopted-release procedures for an existing deployment. If
preflight finds the exact owned checkout root, continue an approved, staged
first install from its recorded checkpoint and verify the existing resources.
Stop on an unexpected Application or resource owner.

Before creating the root, deliver the private
`argocd/perfeng-github-repository-credentials` Secret out of band so Argo CD
can read the exact Git sources. Verify its ownership and scope privately.
Environment then creates the reviewed root on the verified context.

```bash
uv run --locked --offline python scripts/gitops.py render-checkout-root --revision "$ENV_REVISION" \
  > "$CHECKOUT_REVIEW_DIR/root.yaml"
kubectl --kubeconfig "$CHECKOUT_KUBECONFIG" --context "$CHECKOUT_CONTEXT" \
  --namespace argocd --request-timeout=10s create -f "$CHECKOUT_REVIEW_DIR/root.yaml"
```

Confirm the root synced the approved revision and created the reviewed
namespaces and child Applications. Deliver the foundation Secrets
`perfeng-postgres-auth` and `perfeng-s3-server-auth-v3` out of band before waiting
for their Applications to become Healthy. Deliver the remaining reviewed
Secrets in time for their preparation or activation step. Verify ownership,
key names, and scope privately. Use metadata and the owner's verification
record for public observations.

| Namespace | Approved input | Purpose |
|:--|:--|:--|
| `perf-platform` | `perfeng-postgres-auth`, `perfeng-control-plane-database` | PostgreSQL administrator and reviewed migration/runtime connections |
| `perf-platform` | `perfeng-s3-auth`, `perfeng-s3-server-auth-v3`, `perfeng-s3-uploader-auth` | Bootstrap bucket and policy access, server authorization, and restricted artifact access |
| `perf-platform` | `perfeng-control-plane-registry`, `perfeng-control-plane-runtime`, `perfeng-control-plane-authentication` | API and migrator image access, runtime connection and storage access, and scoped operator principal |
| `perf-generators` | `perfeng-execution-registry`, `perfeng-s3-uploader-auth` | Pull the checkout execution images and transfer approved evidence |

Before creating any preparation Job, confirm the foundation Applications are
Synced at their reviewed revisions and Healthy, and verify the expected
Services and the sample SUT's readiness. Verify Argo CD tracks the PostgreSQL
and SeaweedFS StatefulSets under the approved Applications. Verify each
StatefulSet's Pods use the expected PVC, that each claim is Bound, and that
the bound PV's claim reference matches the claim UID. Record those identities.
Keep Control Plane sync manual with pruning disabled.

Confirm the database named `perfeng` has no existing `perfeng_control` schema
through the owner's approved read connection to the verified PostgreSQL Service.
Confirm the Control Plane Deployment and its Pods are absent. An existing
schema, ambiguous API read, or
unexpected preparation Job requires review of retained state before choosing an
admission path. The existing adopted-release procedures govern an adopted database.

## Run the native preparation Jobs

The existing GitOps command renders only the selected native Job or immutable
input ConfigMaps. It uses the checked-in templates and SQL and requires no
workflow controller. Review the output from the clean pinned checkout before
submitting it. The owner submits one Job at a time with an identity scoped to
create Jobs and observe Jobs, Pods, and logs in the two named namespaces. The
Pods have service-account token automount disabled.

Render the reviewed input ConfigMaps with
`uv run --locked --offline python scripts/gitops.py render-checkout-preparation --step configmaps`.
The output contains the existing bucket and database-role inputs and the two
immutable SQL ConfigMaps. Create absent maps on the verified context. For existing
maps require the exact reviewed content, identity, and immutable flag before reuse.

| Step | Namespace and prerequisite | Deadline | Observable result |
|:--|:--|:--|:--|
| `bucket` | `perf-platform`. Ready SeaweedFS, bootstrap access and the external-state input map | 180 s | Current bucket verified or created after confirmed absence |
| `database-roles` | `perf-platform`. Fresh PostgreSQL, reviewed administrator and migration/runtime Secrets, and the external-state input map | 240 s | Fixed owner/runtime roles and both logins verified |
| `migration` | `perf-platform`. Confirmed fresh schema, quiescent Control Plane, migration role and selected image access | 180 s | Selected migrator Job completes |
| `schema-qualification` | `perf-platform`. Migration complete, owner read connection and immutable qualification SQL | 180 s | Read-only migration ledger and ownership checks pass |
| `runtime-grants` | `perf-platform`. Qualified schema, matching owner role and immutable grant SQL | 180 s | Transaction and privilege checks succeed, including reservation-table access for the shared worker contract |
| `execution-registry` | `perf-generators`. Owned `perfeng-execution-registry` pull Secret is available | 240 s | The `perfeng-checkout-execution-registry-v1-` Job's k6 and Analysis containers report the selected digests |

For each step render its Job to a new file in the private review directory, then
review and create it on the bound context. The bucket command illustrates the
procedure. Use the specified step and namespace for each later Job.

```bash
uv run --locked --offline python scripts/gitops.py render-checkout-preparation --step bucket \
  > "$CHECKOUT_REVIEW_DIR/bucket-job.yaml"
kubectl --kubeconfig "$CHECKOUT_KUBECONFIG" --context "$CHECKOUT_CONTEXT" \
  --namespace perf-platform --request-timeout=10s create \
  -f "$CHECKOUT_REVIEW_DIR/bucket-job.yaml" -o name
```

Record the returned Job name and UID, the owned Pod UID, and the terminal
condition and sanitized result for each stage. Use the same explicit context
with `kubectl get`, bounded `kubectl wait`, and `kubectl logs --tail=80`.
Set the wait timeout to the step's deadline plus a short allowance for
observation. Verify `Complete=True`; a timeout or Failed condition stops the
sequence. Check the Pod owner reference matches the observed Job UID.
On failure, timeout, or uncertain creation, retain the attempt and inspect its
actual resources and affected external state. Require a reviewed retry decision
before submitting a new attempt. The registry check verifies manifest access.
The disposable rehearsal separately observes actual image pulls.

## Verify or publish the checkout policy

Extract the exact 498 policy bytes from the selected package Git revision into
a new private file. Verify SHA-256
`e64925fbc0c95880be672687c123a182917d129bc472edff07cac3e1f699abf1`.
Use an approved storage endpoint for the verified target and owner-provided
AWS CLI profiles from the private handoff. Use the bootstrap policy writer for
an authorized publication and the scoped runtime reader for the final check.

```bash
git -C "$K8S_ROOT" show \
  226554ce56be6ff73dccb40d1329e7d7b0c47457:bundles/local-kind-checkout/1.0.0/policies/checkout-smoke.json \
  > "$CHECKOUT_REVIEW_DIR/policy.reviewed.json"
sha256sum "$CHECKOUT_REVIEW_DIR/policy.reviewed.json"
timeout 30s aws --profile "$CHECKOUT_POLICY_WRITER" --endpoint-url "$CHECKOUT_STORE_ENDPOINT" \
  --no-cli-pager --cli-connect-timeout 5 --cli-read-timeout 10 s3api get-object \
  --bucket perfeng-artifacts --key policies/checkout-api/1.0.0/performance-policy.json \
  --range bytes=0-498 --query ContentRange --output text \
  "$CHECKOUT_REVIEW_DIR/policy.observed.json" > "$CHECKOUT_REVIEW_DIR/policy.content-range"
test "$(cat "$CHECKOUT_REVIEW_DIR/policy.content-range")" = 'bytes 0-497/498' &&
  cmp "$CHECKOUT_REVIEW_DIR/policy.reviewed.json" "$CHECKOUT_REVIEW_DIR/policy.observed.json"
```

Reuse a successful object read only when its range response proves the total
object size is exactly 498 bytes and `cmp` confirms byte equality with the
reviewed file. Stop on missing or unexpected range metadata, a length or digest
mismatch, access denial, or an ambiguous result. Only a definite `NoSuchKey`
and owner authorization permit conditional creation using the reviewed source file.

```bash
timeout 30s aws --profile "$CHECKOUT_POLICY_WRITER" --endpoint-url "$CHECKOUT_STORE_ENDPOINT" \
  --no-cli-pager --cli-connect-timeout 5 --cli-read-timeout 10 s3api put-object \
  --bucket perfeng-artifacts --key policies/checkout-api/1.0.0/performance-policy.json \
  --if-none-match '*' --body "$CHECKOUT_REVIEW_DIR/policy.reviewed.json" \
  --content-type application/json \
  --metadata policy-id=checkout-api,policy-version=1.0.0,sha256=e64925fbc0c95880be672687c123a182917d129bc472edff07cac3e1f699abf1,format=policy/v1
```

With the restricted runtime-reader profile, read the same bounded range into a
fresh private file. Require the same exact `ContentRange` and use `cmp` and
`sha256sum` to verify the bytes and digest. Record the versioned key, digest
and verified result. An uncertain write or a precondition conflict requires an
exact owner read and review before any further publication attempt.

## Manually activate Control Plane

Review the owner substrate check, successful Job results, exact policy read,
storage and database scope, and registry evidence. Confirm the Control Plane
Application still points at the reviewed chart and package, with only the five
checkout mounts. Use the existing Argo CD operator path for the verified target
to manually sync `perfeng-local-checkout-control-plane`.

Run the checkout health command with `--execute --kubeconfig "$CHECKOUT_KUBECONFIG"
--stage synced` to verify the selected Application and workload before handoff.
Record sanitized readiness and the exact Environment revision and Deployment Lock
digest. The [Control Plane rehearsal] owns the disposable checkout Run,
exact report verification, and benchmark dispatch refusal. Retained activation
uses the separate owner review and the existing #407 and #408 operator passes.
Draft [Environment PR #409] remains an unmerged follow-up. Its operator will
reuse the checkout binding and the preview and health route described here.

[Environment selection record]: retained-checkout-selection.md
[Control Plane rehearsal]: https://github.com/stanimirivanov/perfeng-control-plane/issues/379
[Environment PR #409]: https://github.com/stanimirivanov/perfeng-environment/pull/409
