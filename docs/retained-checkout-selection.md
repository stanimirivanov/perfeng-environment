# Retained checkout selection preparation

Status: Offline review record for [Environment #434]. Owner approval and the deployment selection are pending.

## TL;DR

- A prior read-only check matched the retained kind substrate to the owner's private cluster UID record. Three nodes and all seven Argo CD workloads were Ready. Argo CD listed zero Applications.
- The current locks are reference inputs. The mixed runtime package binds benchmark execution to the old cluster, and the draft operator preview uses that same binding to identify the deployment.
- A checkout-only package and a separately reviewed deployment identity must pass the actual consumers before the owner authorizes activation. [Packaging #73]
- Keep the substrate and Argo CD installation with Infrastructure, the Application selection with Environment, and the same deployed identity and private evidence available through [Environment #408].

## Observed substrate and decision boundary

On 2026-11-30, read-only Kubernetes GETs on the dedicated context returned a
`kube-system` UID matching the owner's private substrate record, three Ready
nodes, seven Argo CD Deployment/StatefulSet workloads with their requested
replicas Ready, and zero Argo CD Applications. A fresh bounded, read-only owner
check must confirm this substrate, installation and Application inventory
before reviewing the first-pass selection. The private inventory decision in
#434 remains with the Environment owner, who must explicitly approve any new
first-pass deployment binding. A new binding starts its own first pass.
[Environment #434]

The compatibility blocker is in `perfeng-k8s` bundle
`local-kind-integration/1.0.1`. Its `pod-startup-k8s` registry entry and benchmark
environment descriptor bind the old `kube-system` UID. A separate comparison of
the registry entry with the private substrate record confirmed the UIDs differ.
Draft PR #409 derives the reviewed deployment UID from the registry's benchmark
entries and requires exactly one distinct UID even for checkout preview. It
reads the current control-plane and infrastructure locks and uses the old
profile's fixed kubeconfig/context and GitOps validation.
`checkout_policies.py` selects both `checkout-api` and `pod-startup-k8s`.
The reference root and several Environment-sourced children track `main`.
Substituting the observed substrate UID in the draft command will fail
selection, and updating the old descriptor would alter previously qualified
immutable bytes. The draft's live `check --execute` expects a retained Control
Plane child Application and fails against the observed empty Argo CD inventory.
[Environment draft PR #409]
[Packaging #73]

The pinned Control Plane registry permits a checkout-only configuration.
`HasBenchmarks()` determines whether reconciliation requires a benchmark-capable
store and a benchmark controller. The actual package, GitOps render, API
admission and dispatch behavior still need qualification under #73. Require a
successful checkout with the selected inputs and an authenticated
`pod-startup-k8s` request refused by the actual selected Control Plane. Confirm
that refusal creates no benchmark Run, reservation, workload Job, or benchmark
authority. Keep benchmark promotion behind separate qualification and review.
[Pinned Control Plane registry] [Pinned Control Plane reconciliation]
[Packaging #73]

## Immutable reference inputs

The comparison revision of `perfeng-environment` is
`9fd91043488ff2b15b415b14813cb8fdd33aafc5`. Hashes cover the raw checked-in
bytes at that revision. Components and images below are reference pins for
reviewing the new selection. A checked-in reference does not approve that
input for the observed substrate.

| Reference lock | SHA-256 |
|:--|:--|
| [Local infrastructure](../deployments/local-infrastructure.json) | `c26e242e2d72c475733e5e0c8fb4d477daa31f955437d898038858f6dcbfd038` |
| [Local control plane](../deployments/local-control-plane.json) | `a0d206a41e14c06d2d019dbb0dda7c50e07f93a72d52e0cd6a0b76e7ec9601ec` |
| [Local native target](../deployments/local-native-target.json) | `67710e2e9366cd8080437487741eeee667f044440bcf44aecf1a1ab5ce705573` |

| Component | Reference pins |
|:--|:--|
| Infrastructure | `k8s-infrastructure` at `59b175492aad9d4b0900d03fe04dd0b2ff60c8eb`, profile `local-kind/perfeng-local`, node `kindest/node:v1.35.0@sha256:452d707d4862f52530247495d180205e029056831160e22870e37e3f6c1ac31f`, Argo CD `v3.5.2` in `argocd` |
| Control Plane | `perfeng-control-plane` at `2a74a20f69773fd9d43072e41668087612cdbf9e`, image `ghcr.io/stanimirivanov/perfeng-control-plane@sha256:e251a378be0915c68f30c7c1e5fa523ecd6d3efaae996b430933718c19e9c3b3` |
| Packaging | `perfeng-k8s` at `4c762262422420a1a223e1d56c2c469ab1c38c89`, `charts/control-plane` `0.4.0`, registry-mode `bundles/local-kind-integration/1.0.1` with per-entry Contracts `0.13.0` and `0.22.0`, `packages/runtime-inputs/local-kind-integration-1.0.1` `1.0.1` with provenance revision `04e4de13c72f3bc5d61f8ecb4aff7eb22b57183b` |
| Runtime inputs | `perfeng-control-plane-runtime-315a2eede8ff` and `perfeng-runtime-registry-37bfeb2a30f6` are the selected mixed-package ConfigMap names |
| Checkout k6 | `perfeng-k6` `2.2.0` at `a916ef3bcbfe9337504bdba6ddddcafe46f32b81`, image `ghcr.io/stanimirivanov/perfeng-k6@sha256:f40f15780dd4eb8124a327c5d7a051848276494bec77f2c18590520be5c5c962` |
| Checkout Analysis and reporting | `perfeng-analysis` `0.8.1` at `4eba58456f9b8dd3e75e2e986da60db51b13fb99`, image `ghcr.io/stanimirivanov/perfeng-analysis@sha256:450de3e28fe4b61627d49e053549c94e7f0a6bb4dc3df8d53bbabe5474f02ed9` |
| Sample SUT | Environment reference revision, `charts/sample-sut` `0.2.0`, image `python:3.12.14-slim-bookworm@sha256:782412e85d0f0984994c290652577d4018aff08145c85b262bb63dc0c7522254` |
| PostgreSQL | Environment reference revision, `charts/postgres` `0.2.0`, image `postgres:17.11-bookworm@sha256:051f7b7b3abdd564d5d1bd1e8c4b9c1b6e77087d1dd22020ede611c096a272e0` |
| SeaweedFS | Environment reference revision, `charts/seaweedfs` `0.3.0`, images `chrislusf/seaweedfs:4.45@sha256:fc9f76fa993ad69966ffeb2f65d0318fcae39c6f8e20cf68ef7b3a5cb97769e5` and `haproxy:3.2.23-alpine@sha256:6343ce34a132a5dceaa24767d739df2bd519f8f7c1079ae39e4821334e8eb42e` |
| Native browser target | Environment candidate `1.0.0` at `753022c24bbf2f30fd3a620e0788f9b53ae16dd7`, image `ghcr.io/stanimirivanov/perfeng-native-search@sha256:3f6179c9f3784be884761e7c6ceb4229c48631b8290d5cc65d0b488eef3b4386`, `perfeng-k8s` at `a20633e150db4e940aba4355a32a7931b9a7f45a` and `charts/native-search` `1.0.0`, target bytes SHA-256 `ff03e1d7a7544557a3f035218b6b3e3bcce7e434996be5dd3b895af10cbc0fb4` |

The mixed bundle has checkout test ID `checkout-api`, Contracts `0.13.0`,
principal `local-operator`, and its `checkout-smoke.json` policy version `1.0.0`
with p95 maximum 500 ms in observe mode. These provide a concrete comparator
for the first pass in [Environment #407]. The separately locked native browser
target, benchmark authority and benchmark package are outside the checkout path.

## Ownership and order for a later approved rollout

1. **Substrate and Argo CD.** Infrastructure owns the kind profile, dedicated
   cluster identity and Argo CD installation. The Infrastructure and Environment
   owners verify the selected host, capacity and backup coverage privately.
   Verify the local Docker endpoint and named kind cluster before mutation.
   Independently use bounded owner `GET`s through the dedicated kubeconfig and
   explicit context to verify the cluster's `kube-system` UID, API readiness,
   node Ready conditions, Argo CD workload readiness and Application inventory.
   Compare the cluster UID with the owner's private record before any mutation.
2. **GitOps root and children.** Environment owns the review and release of the
   AppProjects, namespace declarations and Application graph. Pin the root
   and every selected child source to full reviewed Git commits, including all
   sources of a multi-source child. Review exact chart paths and values,
   namespaces, resource ownership, sync order and manual activation with pruning
   disabled. Argo CD is the workload reconciler. Keep unrelated workloads and
   benchmark authority out of the checkout graph. The existing local renderer
   and `gitops.py validate` check the reference graph and its `main` assumptions.
   The validator requires the benchmark authority AppProject and Application
   and the mixed registry mounts. Review candidate-aware validation alongside
   the new selection.
3. **Sample SUT.** Reconcile the selected deterministic sample and verify the
   pinned image, Ready workload, Service and expected checkout response before
   test traffic is enabled.
4. **PostgreSQL and SeaweedFS.** Reconcile the pinned stateful children. Verify
   Service reachability, owned StatefulSet/PVC/PV and credential identities,
   then follow the owner-approved bucket, database role, migration and grant
   steps in order. A retained database needs an independent maintenance and
   quiescence check. Check the exact checkout policy object's bytes, publication
   rights and access route before activation. Preserve data and existing
   credentials through both passes. [Local GitOps] [Database preparation]
5. **Control Plane, k6 and Analysis.** Verify execution digest pull/read access
   and the reviewed immutable, checkout-only runtime bytes. Manually sync the
   pinned Control Plane and verify native Deployment/Service and API readiness.
   Run the adapted operator's live `check --execute` after the approved Control
   Plane child Application exists and is Ready.
   Confirm the package's actual-consumer qualification covers k6 collection,
   Analysis normalization and reporting, and benchmark dispatch refusal. The
   real Run and report decision on this target are tracked by [Environment #407].
   The same deployment, principal and first report digest carry into
   [Environment #408].

## Bounded native Jobs

FleetIQ's merged OCI qualification PR #157 at reviewed revision
`b8a2a8944f9e8dfce6c6c6e4ae1fde4287860f12` demonstrates the operating pattern.
An exact-target caller checks cluster and namespace UIDs, launches a finite
Job with digest-pinned tools and immutable non-secret input, observes the
owned Job and Pod UIDs and captures bounded evidence before UID-guarded cleanup.
The Job has a deadline, `backoffLimit: 0`, `restartPolicy: Never`, and no Pod
API token. The scoped caller, native Job and evidence checks are the precedent.
Its Pod-local OCI registry and TTL are specific to disposable qualification.
[FleetIQ PR #157] [FleetIQ native Job template]

Environment already has these finite `batch/v1` Job definitions inside staged
WorkflowTemplates. They are the starting points for reviewing a checkout path.

| Need | Checked-in native child | Qualification boundary |
|:--|:--|:--|
| Bucket initialization | [prepare-bucket](../gitops/release-workflows/prepare-bucket.yaml) | Pinned S3 client, named bucket and existing owned Secret. Require clear absence before creation and stop on denied or ambiguous lookup. |
| Database roles | [prepare-database-roles](../gitops/release-workflows/prepare-database-roles.yaml) | Pinned PostgreSQL client, existing administrator/application Secrets, audited migration/runtime roles. Refuse foreign or unsafe existing roles. |
| Migration, schema and grants | [schema-migration-job-v1](../gitops/release-workflows/schema-migration-job-v1.yaml), [schema-qualification-job-v1](../gitops/release-workflows/schema-qualification-job-v1.yaml), [runtime-grants-job-v1](../gitops/release-workflows/runtime-grants-job-v1.yaml) | Pinned migrator or SQL client, versioned inputs, scoped workflow callers and retained execution evidence. The existing database preparation parent assumes an adopted, paused release with an owned ledger and prerequisites. The selected first installation needs separate admission and evidence. |
| Execution image access | [prepare-execution-registry](../gitops/release-workflows/prepare-execution-registry.yaml) | Pinned `crane` and read credentials. Its three hard-coded execution images include the benchmark runner. A checked manifest proves access to the named digest. A checkout-only definition needs the reviewed checkout image set and its own acceptance. |

The external-state wrappers also check the old profile and mixed Deployment
Lock digest. Schema/grant parents bind exact release, migration and authority
inputs. Qualify existing definitions and caller contracts against the new
selection where they fit, and version the owning definitions where inputs or
preconditions differ. A rendered child proves structure. Its invocation still
requires a reviewed wrapper, scoped ServiceAccount and selected immutable
inputs. Environment retains failed Job evidence for diagnosis. Cleanup of a
specific transient object requires owner approval, recorded evidence, an
identity match and confirmation of the intended outcome. [External state]
[Database preparation]

Keep orchestration in its existing owner paths with zero duplicate scripts.
Use an additional smoke Job only when it replaces an identified finite
operational step and provides the required evidence. Use the direct owner API
read for cluster UID verification and preserve the product Run as the
acceptance boundary for the operator passes.

## Offline verification of the reference

Run from the comparison revision with the locked Python environment, `kubectl`,
and reviewed sibling Git objects already local. For `make release-selection-check`,
have the pinned Helm v4.1.4 binary on `PATH` before running offline. The
[harness guide](development/harness.md#verification-tiers) describes the
verification tiers and sibling-repository prerequisites. The commands inspect
local content and render manifests.

```sh
git rev-parse HEAD
sha256sum deployments/local-infrastructure.json deployments/local-control-plane.json \
  deployments/local-native-target.json
uv run --locked --offline python scripts/gitops.py validate
kubectl kustomize gitops/environments/local
kubectl kustomize gitops/release-workflows
UV_OFFLINE=1 make release-selection-check
```

The SHA-256 output matches the table. GitOps validation reports
`Validated local GitOps Applications and composition.` The local composition
renders three AppProjects, seven Applications and four Namespaces. The staged
release-workflows render contains six embedded native Job definitions. The root
points to the Environment composition. The sample, PostgreSQL and SeaweedFS
children point to Environment charts. The Control Plane child points to a
`perfeng-k8s` chart and a separate package source at the same pinned revision.
These Application definitions are distinct from the staged release Workflows
and the provider-owned Argo CD installation. Inspect the rendered kinds, names,
source revisions, namespaces and sync policies when reviewing the candidate.
The release selection check passed for the comparison revision using local sibling Git
objects. These checks establish the old reference's composition and pin
consistency. Run `UV_OFFLINE=1 make docs-check` from the review branch to check
the documentation. The future candidate needs its own render, pin verification and
operator preview against its reviewed bytes. Draft #409's preview requires the
old benchmark UID until its selection dependency changes. [Environment draft PR #409]

## Approval, refusal and recovery

The Packaging owner must provide an immutable checkout-only chart/package
with the exact Git revision, chart path/version, bundle and package
path/version and provenance, content-addressed configuration, digest-pinned
images, checkout binding, policy bytes/digest and matching Contracts versions.
The Control Plane owner must review compatibility, run the actual consumer
qualification and provide the dispatch-refusal evidence. Existing package
bytes and prior qualified deployment bindings remain their own identities.
[Packaging #73]

The Environment owner must review and record the exact Environment revision,
raw Deployment Lock SHA-256, immutable root and children, matching owner-approved
profile and fresh `kube-system` binding, and the approved readiness and recovery
plan. Adapt the draft operator path to verify that selection independently of a
benchmark descriptor and verify the checkout policy without requiring a
benchmark policy. Prove the offline preview before activation. Use the
pre-activation owner checks for the substrate and run the adapted operator's
bounded live check after the approved Control Plane child is synced and Ready.
Review any deployment execution separately on this exact target. [Environment #434]
[Environment draft PR #409]

Keep the following in the approved private handoff with accountability through
the return visit.

| Owner | Handoff evidence |
|:--|:--|
| Environment owner and named backup, with Infrastructure custodian | Host and operational capacity, endpoints, target/context access, independently matched cluster UID and immutable selection, operational window, backup/recovery and who can release the deployment after both passes |
| API credential owner | Same scoped operator principal for both passes, credential issuer, private delivery, renewal route and access validation |
| Storage owner and named backup | Approved scoped report-object read or brokered original bytes, identity of the fulfiller, and validated delivery through the return visit |
| Operator and Environment owner | Durable private single-writer checkpoint, custodian and backup, access proof, retention review date, and preservation of both Runs and the original report digest through #408 |

Pause on any target or pin mismatch, missing package or owner approval,
unhealthy prerequisite, unexpected Application or resource owner, readiness
timeout, uncertain write or denied exact-object read. Preserve the original
cluster, credentials, workloads/data and available partial evidence. The owner
reads the actual state and verifies object ownership before choosing a reviewed
recovery. Use a fresh identity and readiness check after correction. Resume an
acknowledged or ambiguous checkout from its existing private checkpoint. Keep
an unavailable or changed first report as a retention failure for #408. A
replacement target or changed lock requires a newly reviewed selection. Record
only sanitized outcomes in Git and issue evidence. [Environment #434]
[Environment #408]

[Environment #434]: https://github.com/stanimirivanov/perfeng-environment/issues/434
[Environment #407]: https://github.com/stanimirivanov/perfeng-environment/issues/407
[Environment #408]: https://github.com/stanimirivanov/perfeng-environment/issues/408
[Environment draft PR #409]: https://github.com/stanimirivanov/perfeng-environment/pull/409
[Packaging #73]: https://github.com/stanimirivanov/perfeng-k8s/issues/73
[Pinned Control Plane registry]: https://github.com/stanimirivanov/perfeng-control-plane/blob/2a74a20f69773fd9d43072e41668087612cdbf9e/internal/registry/benchmark.go
[Pinned Control Plane reconciliation]: https://github.com/stanimirivanov/perfeng-control-plane/blob/2a74a20f69773fd9d43072e41668087612cdbf9e/internal/app/reconciliation.go
[FleetIQ PR #157]: https://github.com/stanimirivanov/fleetiq-deploy/pull/157
[FleetIQ native Job template]: https://github.com/stanimirivanov/fleetiq-deploy/blob/b8a2a8944f9e8dfce6c6c6e4ae1fde4287860f12/charts/fleetiq-oci-qualification-draft/templates/_fixture.tpl
[Local GitOps]: local-gitops.md
[External state]: release-external-state.md
[Database preparation]: release-database-preparation.md
