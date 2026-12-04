# Architecture decision records

## TL;DR

- Use an ADR for durable decisions affecting compatibility, security, state,
  topology, ownership or multiple components.
- Number ADRs sequentially and never reuse a number.
- Allocate a number from fresh repository state; renumber after a concurrent
  collision instead of forcing a merge.
- Accepted ADRs are historical records; supersede rather than rewrite them.
- Record alternatives, consequences, rollout and validation.

## When an ADR is required

Create an ADR when a decision materially affects one or more of:

- public contracts or compatibility;
- persistence, durability, resource ownership or migration strategy;
- security, credentials, authorization or trust boundaries;
- repository, service or deployment topology;
- environment composition or reconciliation ownership;
- cross-component operational behavior; or
- a constraint future contributors might otherwise simplify away.

Local implementation choices that are cheap to reverse do not need an ADR.

## Naming and lifecycle

Use a four-digit sequence and a short kebab-case name:

```text
0003-centralize-project-roadmap.md
```

Statuses are Proposed, Accepted, Rejected, Deprecated or Superseded. A
superseded ADR links to its replacement. Do not edit the decision or
consequences of an accepted ADR to make history appear cleaner; add a dated note
or a new ADR.

Add every ADR to the index below. Immediately before creating an ADR, refresh
the branch as the current workflow allows and inspect both this index and the
decision directory. Allocate the lowest unused four-digit number from that
state. The filename does not reserve the number outside the proposed change.

If concurrent work uses the same number, refresh the branch, rename the later
ADR to the next available number, and update its title, index entry and
references. Treat this as renumbering, not a content merge. Accepted or
published ADR numbers remain immutable.

## Template

```markdown
# ADR-NNNN: Decision title

- Status: Proposed
- Date: YYYY-MM-DD
- Milestone: MNN — Outcome
- Deciders:
- Supersedes:
- Superseded by:

## Context

What forces a decision now? Include constraints and quality attributes.

## Decision

State the decision and its scope precisely.

## Alternatives considered

### Alternative

- Benefits:
- Costs and risks:
- Reason not selected:

## Consequences

### Positive

### Negative

### Neutral or follow-up

## Compatibility and migration

## Security and operations

## Validation

How will the assumptions and consequences be verified?
```

## Index

| ADR | Status | Decision |
|:--|:--|:--|
| [0001](0001-gitops-environment-composition.md) | Accepted | Adopt an Argo CD-centred GitOps target architecture through a reversible spike and incremental migration. |
| [0002](0002-stateful-gitops-ownership.md) | Accepted | Preserve StatefulSet, PVC, PV and credential identities through staged GitOps adoption and rollback. |
| [0003](0003-centralize-project-roadmap.md) | Accepted | Keep one cross-repository roadmap in the workspace-composition repository while retaining repository-local contributor harnesses. |
| [0004](0004-separate-kubernetes-infrastructure.md) | Accepted | Separate reusable Kubernetes substrates and GitOps bootstrap from Perfeng-specific environment composition. |
| [0005](0005-adopt-k8s-infrastructure-name.md) | Accepted | Adopt the created `k8s-infrastructure` name and separate workspace membership from GitOps source authorization. |
| [0006](0006-loopback-native-worker-connectivity.md) | Proposed | Use an opt-in loopback HTTPS gateway and controlled target for native Windows integration. |
| [0007](0007-package-controlled-browser-candidate.md) | Proposed | Give the controlled fixture an honest immutable candidate image identity without prematurely promoting or deploying it. |
| [0008](0008-separate-four-core-4k-browser-cohort.md) | Proposed | Define a separate explicitly selected four-core 4K laptop cohort without relaxing OS or calibration gates. |
| [0009](0009-select-image-backed-native-target.md) | Proposed | Select the image-backed target declaratively, reuse the owned pull identity and proxy only to its verified Pod without promoting native execution. |
| [0010](0010-manage-native-connectivity-workflow.md) | Proposed | Acquire a reviewed serving binary, diagnose prerequisites and supervise one bounded foreground native session without implicit trust or state repair. |
| [0011](0011-qualify-local-kubernetes-benchmarks.md) | Proposed | Qualify an explicitly integration-only local Kubernetes cohort through guarded reads and immutable receipts without changing infrastructure. |
| [0012](0012-select-verified-resource-metrics.md) | Proposed | Select verified-TLS resource metrics in a separate restricted GitOps project, retaining explicit provider certificate operations and independent benchmark qualification. |
| [0013](0013-select-local-benchmark-runtime.md) | Proposed | Select the mixed-contract benchmark runtime with dedicated-cluster authority, independent pull credentials and an explicit quiescent migration/manual activation boundary. |
| [0014](0014-separate-release-and-run-orchestration.md) | Proposed | Assign finite release operations to Argo Workflows while retaining Argo CD workload reconciliation and control-plane performance Run ownership. |
| [0015](0015-bind-releases-to-reviewed-inputs.md) | Proposed | Bind each release request to an exact environment Git commit, deployment-lock digests, cluster incarnation and compare-and-swap promotion precondition. |
| [0016](0016-compose-versioned-release-templates.md) | Proposed | Compose external-state preparation from versioned namespaced WorkflowTemplates and an immutable script ConfigMap while preserving the v1 parent contract. |
| [0017](0017-record-explicit-local-release-adoption.md) | Proposed | Isolate immutable local adoption receipts and a create-only initial current pointer, keeping adoption distinct from release promotion and cluster recovery. |
| [0018](0018-bound-and-retire-release-verifier-sources.md) | Proposed | Consolidate staged Python in a bounded immutable package and permit audited source retirement while retaining installed versions. |
| [0019](0019-use-ci-identity-for-registry-parity.md) | Proposed | Use the ephemeral repository CI identity with package-read permission for disposable registry manifest-access parity. |
| [0020](0020-publish-disposable-ci-release-requests.md) | Proposed | Publish a run-owned temporary Git request in trusted main CI to accept the unchanged complete preflight against an actual disposable cluster UID. |
| [0021](0021-authorize-trusted-main-external-state-parity.md) | Proposed | Combine existing trusted-main Git publication with owner-approved package-read authority for complete external-state parent parity. |
| [0022](0022-use-pinned-source-for-server-parity.md) | Proposed | Use the existing contents-read credential only for a pinned private chart/package checkout in trusted-main server parity, keeping it out of the cluster. |
| [0023](0023-authorize-disposable-argocd-source-access.md) | Proposed | Extend source-token use to a pinned infrastructure checkout and an exact-URL repository Secret for actual Argo CD reconciliation in disposable trusted-main CI. |
| [0024](0024-authorize-environment-source-for-foundation-parity.md) | Proposed | Extend disposable Argo CD read-token configuration to the exact environment repository URL and accept PostgreSQL Application adoption with retained database/storage state. |
| [0025](0025-bound-disposable-root-reconciliation.md) | Proposed | Reconcile selected root-owned objects in disposable CI with automatic sync disabled and six non-control-plane children skipped, preserving workloads and data. |
| [0026](0026-isolate-disposable-adoption-recovery-scenarios.md) | Proposed | Isolate initial and receipt-only trusted-main acceptance with distinct request refs/artifacts and native quota failure followed by guarded, history-preserving recovery. |
| [0027](0027-inject-disposable-adoption-receipt-identity-faults.md) | Proposed | After retention proof, inject owner-approved receipt deletion/recreation only in disposable CI and require complete-parent refusal without pointer repair. |
| [0028](0028-publish-adoption-request-boundary-fixtures.md) | Proposed | Publish two approved additional CI requests in the same owned commit/ref and prove complete adoption refuses changed retry identity and upgrade intent. |
| [0029](0029-require-patched-native-gateway-toolchain.md) | Proposed | Require owner-approved Go 1.27.3 throughout the gateway boundary and reject old-toolchain setup/start without relabeling the existing selected asset. |
| [0030](0030-inject-disposable-ledger-response-loss.md) | Proposed | Drop one committed native receipt response in disposable CI through an approved TLS proxy; require direct read/retry/retention proof without changing production templates. |
| [0031](0031-exercise-complete-adoption-response-loss.md) | Proposed | Extend the approved proxy to a third trusted-main scenario; bind complete-parent receipt response loss to unchanged-parent pointer-only recovery. |
| [0032](0032-exercise-pointer-create-response-loss.md) | Proposed | Add an isolated pointer-response-loss scenario; require a fresh unchanged parent to reuse both ledger records without rewriting either. |
| [0033](0033-exercise-initial-receipt-create-conflict.md) | Proposed | Add isolated initial receipt-create conflict acceptance; retain the winner and recover with a fresh parent creating only the pointer. |
| [0034](0034-bound-disposable-acceptance-fixture-lifetimes.md) | Proposed | Use the owner-approved 60-minute disposable acceptance budget with aligned observer lifetime, unchanged readiness deadlines and sanitized startup diagnostics. |
| [0035](0035-exercise-initial-pointer-create-conflict.md) | Proposed | Add isolated initial pointer-create conflict acceptance; preserve the real receipt and winning pointer, then require unchanged-parent reuse without either create. |
| [0036](0036-tolerate-root-reconciliation-bookkeeping.md) | Proposed | Validate both root samples and tolerate only generation/resourceVersion/reconciledAt bookkeeping, with immutable v3 sources and audited v2 retirement. |
| [0037](0037-stage-guarded-maintenance-pause.md) | Proposed | Stage three guarded native maintenance writes for an already adopted baseline, preserving read-only checkpoint authority and requiring separate live cutover acceptance. |
| [0038](0038-exercise-maintenance-pause-and-checked-recovery.md) | Proposed | Exercise the complete pause in the existing initial leg, then verify manual recovery and exactly one Pod replacement before advancing the CI retention baseline. |
| [0039](0039-exercise-maintenance-stale-guard-conflicts.md) | Proposed | Prove stale root/child/Deployment native patches refuse after guarded fixture metadata changes, preserving the checked recovered baseline. |
| [0040](0040-exercise-maintenance-partial-pause.md) | Proposed | Stop CI-only parents after the native root/child patches and prove no later write/checkpoint or retained-state change. |
| [0041](0041-exercise-deployment-pause-interruption.md) | Proposed | Stop after the Deployment pause, prove independent quiescence, and verify one additional server Pod replacement before advancing the checked CI baseline. |
| [0042](0042-exercise-lingering-pod-checkpoint-refusal.md) | Proposed | Prove gated matching-Pod refusal, conditional fixture cleanup and a fresh independent checkpoint before existing checked recovery. |
| [0043](0043-exercise-maintenance-write-denial.md) | Proposed | Narrow each existing named PATCH grant, prove complete-parent Forbidden refusal and retained state, then conditionally restore exact original Role rules. |
| [0044](0044-exercise-maintenance-patch-response-loss.md) | Proposed | Prove one committed guarded Deployment PATCH loses its response, then require direct paused-state evidence, independent checkpoint and one checked recovery replacement. |
| [0045](0045-exercise-application-patch-response-loss.md) | Proposed | Prove no-op root/child PATCH response loss with one-target TLS forwarding, unchanged running-state retention and fresh unchanged adoption, preserving Deployment behavior. |
| [0046](0046-exercise-child-auto-sync-transition.md) | Proposed | Prove the child native enabled-to-disabled transition with guarded fixture enablement, strict retained state and fresh unchanged adoption; keep root disabled. |
| [0047](0047-refuse-maintenance-before-initial-adoption.md) | Proposed | Prove complete maintenance refuses the naturally unadopted initial baseline before pause writes, preserving running state and gating first adoption. |
| [0048](0048-refuse-maintenance-during-receipt-only-recovery.md) | Proposed | Prove missing-pointer maintenance refusal with the existing receipt-only adoption snapshot, strict retention and gated quota/adoption recovery. |
| [0049](0049-stage-pinned-schema-migration.md) | Proposed | Stage pinned schema migration behind preflight, exact lock, immutable intent and fresh quiescence with separate trusted Job authority; live execution and cutover deferred. |
| [0050](0050-exercise-paused-schema-migration-repeats.md) | Proposed | Exercise unchanged schema parent repeat runs and none-intent refusal in the paused initial CI leg, retaining data/Jobs before existing recovery. |
| [0051](0051-exercise-schema-job-create-denial.md) | Proposed | Narrow only migration Jobs create, prove exact complete-parent Forbidden and retained state, then guard restoration before repeats/recovery. |
| [0052](0052-exercise-complete-schema-first-install.md) | Proposed | Replace the initial CI migrator with the unchanged complete parent on the naturally empty database, reusing the early immutable pull Secret and retaining installation before later recovery. |
| [0053](0053-exercise-schema-sql-contention.md) | Proposed | Prove exact SQL lock contention, native parent failure and owned-session cleanup before fresh installation, retaining the failed Job/Workflow through recovery gates. |
| [0054](0054-exercise-schema-ddl-rollback.md) | Proposed | Prove complete-parent rollback after attempted DDL, then identity/ownership-guarded fixture-only cleanup before fresh installation and final retention. |
| [0055](0055-stage-native-runtime-grants.md) | Proposed | Stage pinned runtime privilege establishment through a separate trusted native Job using the migration owner, without administrator credentials or host cutover. |
| [0056](0056-exercise-owner-runtime-grants.md) | Proposed | Prove unchanged owner-parent first/repeat grants on the paused initial CI fixture, with runtime TCP policy checks and retained state/Jobs. |
| [0057](0057-refuse-runtime-grant-job-create.md) | Proposed | Prove exact native grant Job-create Forbidden with unchanged ACLs/state, guarded Role restoration and retained failed Workflow before existing successes. |
| [0058](0058-exercise-runtime-grant-sql-contention.md) | Proposed | Prove exact grant SQL lock contention without ACL/state drift, then owned disconnect and fresh first/repeat execution with failed Job/Workflow retention. |
| [0059](0059-exercise-runtime-grant-rollback.md) | Proposed | Prove actual schema GRANT effects roll back after a scoped fixture event-trigger error, then guarded fixture-only cleanup and fresh execution. |
| [0060](0060-exercise-owner-grant-correction.md) | Proposed | Replace only the initial fixture's administrator DELETE correction with the unchanged owner parent, strict drift admission, runtime TCP proof and retained execution. |
| [0061](0061-exercise-grants-on-adopted-paused-application.md) | Proposed | Prove the unchanged grant parent and runtime probe on the real adopted/paused application before existing checked recovery, preserving data and explicitly requiring final evidence. |
| [0062](0062-stage-retained-schema-admission.md) | Proposed | Stage schema-migration v2 with owned ledger/accepted-byte admission and fresh root/child identity binding, preserving bootstrap v1 and deferring live execution/cutover. |
| [0063](0063-exercise-retained-schema-admission.md) | Proposed | Exercise unchanged v2 null-current refusal and the existing two paused repeat Jobs with exact native admission/retention proof before grants/recovery. |
| [0064](0064-stage-retained-runtime-grant-admission.md) | Proposed | Stage runtime-grants v2 using published schema-v2 admission leaves and explicit ledger-get authority, preserving v1 and deferring live acceptance/cutover. |
| [0065](0065-exercise-adopted-runtime-grant-admission.md) | Proposed | Prove grants-v2 null-current refusal and the existing adopted native Job/runtime probe with fresh native/authority retention, preserving v1 bootstrap/fault cases. |
| [0066](0066-stage-read-only-schema-qualification.md) | Proposed | Stage a fixed native read-only selected ledger/ownership qualification Job behind shared admission, with upstream-byte-derived inventory and no new authority. |
| [0067](0067-exercise-read-only-schema-qualification.md) | Proposed | Exercise unchanged read-only qualification twice on the adopted paused initial fixture, retaining native execution and persistent state before recovery and final success. |
| [0068](0068-stage-database-preparation-composition.md) | Proposed | Stage migration, selected-ledger qualification and runtime grants through unchanged native entrypoints under one caller/mutex/deadline, without live execution or cutover. |
| [0069](0069-exercise-complete-database-preparation.md) | Proposed | Prove unchanged complete preparation refusal/first/repeat, six retained native Jobs and bounded inventory accounting in the adopted paused initial fixture, before recovery/final success. |
| [0070](0070-refuse-complete-preparation-job-create.md) | Proposed | Prove exact complete-parent migration Job-create denial, guarded grants Role restoration and retained failure/state proof before fresh runs and final success. |
| [0071](0071-refuse-preparation-qualification-job-create.md) | Proposed | Prove qualification Job-create denial after completed migration, reversible CI suspension, guarded restoration and seven-Job retention before fresh runs/recovery. |

| [0072](0072-support-linux-hosts.md) | Proposed | Support Linux development and native browser hosts; retire active Windows support. |
| [0073](0073-defer-schema-registry-admission.md) | Accepted | Retain Option 0 immutable distributions, record Option C no-go and defer SR-31 recovery qualification. |
| [0074](0074-qualify-disposable-keycloak.md) | Proposed | Qualify a disposable real Keycloak machine profile without enabling provider serving. |
| [0075](0075-qualify-disposable-keycloak-rotation.md) | Proposed | Qualify real signing-key overlap and retirement in the owned temporary realm, keeping Go cache admission separate. |
| [0076](0076-route-configuration-proposals-to-source-owners.md) | Accepted | Keep authored configuration with its service or component owner and route proposals through reviewed Environment mappings. |
| [0077](0077-separate-harness-execution-from-command-route-review.md) | Accepted | Keep harness dispatch authority separate from review of callable command routes. |
| [0078](0078-patch-native-gateway-serving-dependencies.md) | Proposed | Require Go 1.27.4 and patched dependencies for audited gateway serving builds. |
| [0079](0079-bind-named-install-checkpoints.md) | Proposed | Bind named install verification and resume to approved deployment, target and owner evidence. |
| [0080](0080-transfer-deployment-distribution.md) | Accepted | Assign deployment releases and installation qualification to Perfeng Deploy with per-target cutover. |
