# ADR 0079: Bind named install checkpoints to approved inputs

- Status: Proposed
- Date: 2026-12-03
- Milestone: M05 — Operator Visibility and Diagnostics
- Deciders: Workspace owner

## TL;DR

- Validate the revision, lock, binding, owner receipts and saved record before
  any cluster request.
- Use the same read-only stage verifier for first verification and resume.
- Retain completed checkpoints and record preparation attempts before submission.

## Context

The independent named-user checkout install crosses Infrastructure, Argo CD,
database preparation, and workload readiness. A preparation Job can be accepted
while its create response is lost. A subsequent operator needs enough evidence
to identify the attempt and continue on the approved target.

## Decision

Use the same read-only Environment verifier for initial verification and resume.
Bind each of the three checkpoints to the independently approved selection and
cluster identity, verify the preceding checkpoint, and refresh the live checks
that apply to the selected stage. Store the versioned JSON outside Git in the
private handoff. A completed stage earns a checkpoint. An incomplete stage can
produce a separate verified progress result.

Validate the local revision, lock, binding and prior record offline by default.
Require `--execute` for live reads and issue completed checkpoints only after
those checks pass. Record the digests of the required owner receipts and check
that each receipt still applies to the approved inputs and observed identity.
Obtain fresh evidence when its scope changes.

For substrate, use the native Infrastructure qualification and Argo CD
bootstrap receipts. The Argo CD owner supplies exact source access evidence
bound to the running repo-server identity. The verifier checks the approved
receipt digests and that identity without holding Argo CD application rights.

The private handoff names one active installer. An explicit transfer and
verification of the recorded progress precede the incoming installer's first
mutation. Any unresolved attempt blocks that action.

One copyable submission command records a unique attempt ID in the private
handoff and attaches it to the native preparation Job before submitting it.
A failed local write stops submission. The owner resolves an
uncertain submission by confirming the exact existing Job and its UID or by
establishing that the original attempt created no Job and had no external
effects. An inconclusive result stops the install for review. The operator
explicitly starts each approved mutation.

## Trade-off

The operator may have to pause and get evidence from Infrastructure, the DBA,
or the workload owner. That pause prevents an uncertain attempt from causing a
duplicate migration or grant operation. Keeping checkpoint validation read-only
lets the same command prove the install boundary for both the original and the
returning operator.

## Validation and rollout

Track the copyable commands and deterministic offline tests in [#455], a child
of [#427]. Deliver substrate first, then foundations and preparation, then
workload readiness. Exercise the exact documented commands, successful resumes
and refusal cases, and assert zero mutating cluster requests from the verifier.
Prove that a failed pending-record write sends zero Job create requests and
that a lost create response retains the pending attempt.
The approved fresh target rehearsal belongs to [#443]. The authenticated Console
and report walkthrough belongs to [#439].

[#427]: https://github.com/stanimirivanov/perfeng-environment/issues/427
[#439]: https://github.com/stanimirivanov/perfeng-environment/issues/439
[#443]: https://github.com/stanimirivanov/perfeng-environment/issues/443
[#455]: https://github.com/stanimirivanov/perfeng-environment/issues/455
