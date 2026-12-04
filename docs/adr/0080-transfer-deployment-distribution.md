# ADR 0080 — Transfer installation and upgrade ownership to Perfeng Deploy

- Status: Accepted
- Date: 2026-12-04
- Decider: Project owner
- Partially supersedes: [ADR 0004](0004-separate-kubernetes-infrastructure.md) for deployment distribution

## TL;DR

[Perfeng Deploy](https://github.com/stanimirivanov/perfeng-deploy) owns new deployment releases and proves the operator journey across stage boundaries. Environment owns contributor workspace composition and the shared roadmap. Each existing deployment path transfers after its replacement qualifies.

## Context and decision

ADR 0004 deliberately kept workspace integration and product distribution together. The named checkout exposed the cost of qualifying stages in isolation. The substrate verifier ends before root activation. The preparation fixture then constructs a synced root. Both checks can pass while the operator still needs to supply the transition.

A dedicated distribution gives the installer a release independent of a contributor workspace. Keep reusable substrate lifecycle with Infrastructure and immutable charts and runtime bundles with Packaging. Deploy selects them, declares target requirements, and owns enrollment, manual sync, preparation, recovery, upgrade and acceptance. Extracting the workspace instead would preserve deployment history in place but would couple the new operator path to the legacy checkout during qualification.

## Rollout and verification

Follow the [shared milestones](../roadmap/milestones.md#named-checkout-deployment). Qualify a released root on a fresh registered target, including interrupted resume and foreign-owner refusal. For each later transfer identify the existing writer and callers, prove the replacement through the published procedure, and record target-owner approval and retirement. Retain the original verification and resume path for V1 evidence. Existing targets and approvals stay with their recorded owners until cutover.

Independent installation and the authenticated walkthrough retain separate evidence in [#443](https://github.com/stanimirivanov/perfeng-environment/issues/443) and [#439](https://github.com/stanimirivanov/perfeng-environment/issues/439).
