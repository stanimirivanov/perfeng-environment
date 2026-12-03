"""Verify and resume preparation through the approved private handoff."""

import argparse
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from . import named_install_jobs as jobs
from . import named_install_preparation_evidence as evidence
from . import named_install_substrate as substrate
from .control_plane_release import CLUSTER_UID, SHA256, mapping, string
from .named_install_create import create_job, verify_create_target
from .named_install_foundations import retained_datastores, verify_foundations
from .named_install_handoff import (
    CONFIG_STEPS,
    DB_STEPS,
    ROLE_NAME,
    STEPS,
    Attempt,
    Journal,
    digest,
    encoded,
    locked_handoff,
    open_journal,
    write_record,
)

OWNERS = {"operations", "database", "storage", "registry"}


@dataclass(frozen=True)
class PreparationApproval:
    substrate: substrate.Approval
    digest: str
    substrate_digest: str
    installer: str
    owners: dict[str, str]
    datastores: dict[str, dict[str, str]]
    applications: dict[str, str]
    postgres_ca: str
    runtime_images: dict[str, set[str]]

    def identity(self) -> dict:
        return binding_fields(self.substrate, self.substrate_digest) | {
            "preparationApprovalSha256": self.digest,
        }


def binding_fields(approval: substrate.Approval, prior_digest: str) -> dict:
    return {
        "schemaVersion": 1,
        "environmentRevision": approval.revision,
        "deploymentLockSha256": approval.lock_sha,
        "checkoutBindingSha256": approval.binding_sha,
        "substrateCheckpointSha256": prior_digest,
        "clusterUID": approval.binding.cluster_uid,
    }


def approved_preparation(
    path: Path, approval: substrate.Approval, prior_digest: str
) -> PreparationApproval:
    if (
        not path.is_dir()
        or path.absolute() != path.resolve(strict=True)
        or path.stat().st_uid != os.geteuid()
        or path.stat().st_mode & 0o077
    ):
        raise ValueError(
            "Use the authoritative private preparation directory with owner-only access"
        )
    raw, digest = substrate.record(path / "preparation-approval.json", "preparation owner approval")
    expected = binding_fields(approval, prior_digest)
    substrate.require_fields(
        raw,
        expected,
        "Preparation approval differs from the approved binding or substrate checkpoint",
    )
    mapping(
        raw,
        set(expected)
        | {
            "installer",
            "owners",
            "datastores",
            "applications",
            "postgresCASha256",
            "runtimeImageDigests",
        },
        "preparation owner approval",
    )
    owners = {
        role: string(name, ROLE_NAME, f"approved {role} owner")
        for role, name in mapping(raw["owners"], OWNERS, "preparation owner names").items()
    }
    return PreparationApproval(
        approval,
        digest,
        prior_digest,
        string(raw["installer"], ROLE_NAME, "initial active installer"),
        owners,
        retained_datastores(raw["datastores"]),
        {
            name: string(uid, CLUSTER_UID, f"approved {name} Application UID")
            for name, uid in mapping(
                raw["applications"], {"root", "postgres", "seaweedfs"}, "approved Application UIDs"
            ).items()
        },
        string(raw["postgresCASha256"], SHA256, "approved PostgreSQL CA digest"),
        jobs.approved_runtime_images(raw["runtimeImageDigests"], approval.revision),
    )


@dataclass
class CurrentReads:
    kube: substrate.LiveReads
    approval: PreparationApproval
    datastores: dict[str, dict[str, str]]
    _config: dict[str, str] | None = None
    _ca: dict[str, str] | None = None

    def postgres_ca(self) -> dict[str, str]:
        if self._ca is None:
            self._ca = evidence.live_ca(self.kube, self.approval.postgres_ca)
        return self._ca

    def inputs(self, step: str) -> dict[str, str]:
        observed = {}
        if step in CONFIG_STEPS:
            if self._config is None:
                self._config = jobs.verify_config_map(self.kube, self.approval.substrate.revision)
            observed.update(self._config)
        if step in DB_STEPS:
            observed.update(self.postgres_ca())
        return observed

    def observed_job(self, attempt: Attempt, inventory: dict[str, dict]) -> dict | None:
        if attempt.name not in inventory:
            raise ValueError(f"The recorded {attempt.step} Job is missing")
        if any(
            attempt.inputs.get(field) != value for field, value in self.inputs(attempt.step).items()
        ):
            raise ValueError(f"Current {attempt.step} inputs differ from the recorded Job attempt")
        return jobs.verify_job(
            self.kube,
            attempt,
            self.approval.substrate.revision,
            inventory[attempt.name],
            self.approval.runtime_images,
        )


def verify_completed(state: Journal, current: CurrentReads, inventory: dict[str, dict]) -> None:
    for attempt, recorded in state.completed:
        if current.observed_job(attempt, inventory) != recorded:
            raise ValueError(f"The recorded {attempt.step} Pod or result changed")


def observe(state: Journal, current: CurrentReads, inventory: dict[str, dict]) -> None:
    verify_completed(state, current, inventory)
    if state.pending is None:
        return
    if state.pending.uid is None:
        raise ValueError(
            f"Pending {state.pending.step} attempt {state.pending.id} requires the owner to resolve its Job creation"
        )
    verified = current.observed_job(state.pending, inventory)
    if verified is not None:
        state.append("verified", verified)


def resolve(state: Journal, current: CurrentReads, inventory: dict[str, dict], path: Path) -> dict:
    attempt = state.pending
    if attempt is None or attempt.uid is not None:
        raise ValueError("No unconfirmed preparation attempt awaits owner resolution")
    owner_role = {"bucket": "storage", "execution-registry": "registry"}.get(
        attempt.step, "database"
    )
    owner = current.approval.owners[owner_role]
    if owner == state.installer:
        raise ValueError("Job resolution requires an independent owner")
    verify_completed(state, current, inventory)
    expected = (
        current.approval.identity()
        | attempt.identity()
        | {
            "owner": owner,
            "journalSha256": state.head,
        }
    )
    decision, _ = substrate.record(path, "preparation owner decision")
    if decision.get("decision") == "confirm-job":
        decision, receipt_sha = evidence.owner_record(
            path, "preparation owner decision", expected | {"decision": "confirm-job"}, {"jobUID"}
        )
        uid = string(decision["jobUID"], CLUSTER_UID, "owner-confirmed Job UID")
        if attempt.name not in inventory:
            raise ValueError("The owner-confirmed preparation Job is missing")
        reviewed = jobs.already_reviewed(attempt, current.approval.substrate.revision)
        jobs.identified_job(inventory[attempt.name], reviewed, uid)
        namespace = reviewed["metadata"]["namespace"]
        found = current.kube.obj(
            f"{jobs.job_collection(namespace)}/{attempt.name}",
            "owner-confirmed Job",
            "Job",
            "batch/v1",
        )
        jobs.identified_job(found, reviewed, uid)
        substrate.verify_live_identity(current.kube, current.approval.substrate.binding)
        state.append(
            "acknowledged", attempt.identity() | {"jobUID": uid, "decisionSha256": receipt_sha}
        )
        observe(state, current, inventory)
        return {"resolution": "confirmed-job", "attemptID": attempt.id}
    if decision.get("decision") == "no-job-no-effects":
        _, receipt_sha = evidence.owner_record(
            path,
            "preparation owner decision",
            expected
            | {"decision": "no-job-no-effects", "jobNeverCreated": True, "noExternalEffects": True},
            set(),
        )
        if attempt.name in inventory:
            raise ValueError("The original preparation Job is present and must be investigated")
        reviewed = jobs.already_reviewed(attempt, current.approval.substrate.revision)
        jobs.require_job_absent(current.kube, reviewed["metadata"]["namespace"], attempt.name)
        substrate.verify_live_identity(current.kube, current.approval.substrate.binding)
        state.append("no-effects", attempt.identity() | {"decisionSha256": receipt_sha})
        return {"resolution": "confirmed-no-job-no-effects", "attemptID": attempt.id}
    raise ValueError("The owner has not conclusively resolved the pending preparation attempt")


def submit(args: argparse.Namespace, state: Journal, current: CurrentReads) -> dict:
    if state.pending is not None:
        raise ValueError(
            f"Wait for the recorded {state.pending.step} Job before another submission"
        )
    step = state.next_step()
    if step is None or args.step != step:
        raise ValueError(
            f"The requested Job is not the next authorized step ({step or 'preparation already complete'})"
        )
    approval = current.approval
    attempt_id = str(uuid4())
    manifest = jobs.attempt_manifest(
        step, approval.substrate.revision, attempt_id, args.reviewed_job
    )
    name = manifest["metadata"]["name"]
    inputs = current.inputs(step)
    if step in DB_STEPS:
        tls = evidence.postgres_tls(
            args.postgres_tls,
            approval.identity(),
            approval.owners["database"],
            current.datastores["postgres"],
            current.postgres_ca(),
        )
        inputs["tlsReceiptSha256"] = tls
        if step == "migration":
            evidence.migration_quiescent(current.kube)
            _, roles = state.completed[-1]
            inputs["schemaAbsenceSha256"] = evidence.schema_absence(
                args.schema_absence,
                approval.identity(),
                approval.owners["database"],
                state.head,
                tls,
                roles["jobUID"],
            )
    kubectl = shutil.which("kubectl")
    if kubectl is None:
        raise ValueError("Preparation submission requires kubectl on PATH")
    kubectl = os.path.abspath(kubectl)
    verify_create_target(current.kube, approval.substrate.binding, approval.substrate.daemon_id)
    substrate.verify_live_identity(current.kube, approval.substrate.binding)
    identity = {"step": step, "attemptID": attempt_id, "jobName": name}
    state.append("attempt", identity | {"manifestSha256": digest(manifest), "inputs": inputs})
    try:
        live = create_job(current.kube, encoded(manifest), kubectl=kubectl)
        uid = jobs.identified_job(live, manifest)
    except (ValueError, AttributeError, KeyError, TypeError):
        raise ValueError(
            f"Pending {step} attempt {attempt_id} has no verified create acknowledgement. Obtain owner resolution."
        ) from None
    state.append("acknowledged", identity | {"jobUID": uid})
    return identity | {"status": "submitted", "jobUID": uid, "journalSha256": state.head}


def transfer(state: Journal, current: CurrentReads, path: Path) -> dict:
    owner = current.approval.owners["operations"]
    if owner == state.installer:
        raise ValueError("Installer transfer requires an independent Operations owner")
    decision, receipt_sha = evidence.owner_record(
        path,
        "installer transfer approval",
        current.approval.identity()
        | {
            "owner": owner,
            "journalSha256": state.head,
            "activeInstaller": state.installer,
            "decision": "transfer",
        },
        {"incomingInstaller"},
    )
    incoming = string(decision["incomingInstaller"], ROLE_NAME, "incoming installer")
    substrate.verify_live_identity(current.kube, current.approval.substrate.binding)
    state.append(
        "transfer", {"from": state.installer, "to": incoming, "decisionSha256": receipt_sha}
    )
    return {"transfer": "verified"}


def progress(state: Journal, approval: PreparationApproval) -> dict:
    records = [result for _, result in state.completed]
    first_unstarted = len(state.completed) + int(state.pending is not None)
    result = approval.identity() | {
        "stage": "preparation",
        "status": "verified-progress",
        "activeInstaller": state.installer,
        "journalSha256": state.head,
        "lastVerifiedStep": records[-1]["step"] if records else "foundations",
        "nextStep": state.next_step() if state.pending is None else None,
        "firstUnstartedStep": STEPS[first_unstarted] if first_unstarted < len(STEPS) else None,
        "verifiedJobs": records,
    }
    if state.pending is not None:
        result["awaitingJob"] = state.pending.identity() | {"jobUID": state.pending.uid}
    return result


def completed_checkpoint_fields(state: Journal, approval: PreparationApproval) -> dict:
    """Return the completed preparation fields derived from the approved journal."""
    return progress(state, approval) | {
        "status": "completed",
        "lastVerifiedStep": "checkout-policy",
        "expectedResult": "preparation-ready-for-workload-activation",
        "checkoutPolicySha256": evidence.POLICY_SHA256,
        "jobResultSha256": {result["step"]: digest(result) for _, result in state.completed},
        "jobInputs": {
            attempt.step: attempt.inputs | {"manifestSha256": attempt.manifest}
            for attempt, _ in state.completed
        },
    }


def complete(args: argparse.Namespace, state: Journal, current: CurrentReads) -> dict:
    approval = current.approval
    path = args.checkpoint
    if path is None or path.parent.resolve() != args.handoff or path.exists() or path.is_symlink():
        raise ValueError("Select an unused private preparation checkpoint path inside the handoff")
    tls = evidence.postgres_tls(
        args.postgres_tls,
        approval.identity(),
        approval.owners["database"],
        current.datastores["postgres"],
        current.postgres_ca(),
        journal_head=state.head,
    )
    _, policy_receipt = evidence.selected_policy(
        args.policy_bytes,
        args.policy_receipt,
        args.k8s_root,
        approval.identity(),
        approval.owners["storage"],
        current.datastores["seaweedfs"],
    )
    substrate.verify_live_identity(current.kube, approval.substrate.binding)
    checkpoint = completed_checkpoint_fields(state, approval) | {
        "datastores": current.datastores,
        "receiptSha256": approval.substrate.receipt_digests
        | {
            "postgresTLS": tls,
            "checkoutPolicyRead": policy_receipt,
        },
    }
    write_record(path, checkpoint)
    return checkpoint


def validate_options(args: argparse.Namespace) -> str:
    action = args.action or "verify"
    if args.handoff is None or args.installer is None:
        raise ValueError("Preparation requires --handoff and --installer")
    if action != "verify" and not args.execute:
        raise ValueError("Preparation actions other than verification require --execute")
    if action == "submit" and (args.step is None or args.reviewed_job is None):
        raise ValueError("Submission requires the authorized --step and exact --reviewed-job")
    if action != "submit" and (args.step is not None or args.reviewed_job is not None):
        raise ValueError("The step and reviewed Job apply only to submission")
    if (action in {"resolve", "transfer"}) != (args.owner_decision is not None):
        raise ValueError(
            "Select an --owner-decision only when resolving or transferring the handoff"
        )
    return action


def run(
    args: argparse.Namespace, substrate_approval: substrate.Approval, prior_digest: str
) -> dict:
    """Verify local and live prerequisites before continuing at a safe preparation boundary."""
    action = validate_options(args)
    handoff = args.handoff.absolute()
    args.handoff = handoff
    approval = approved_preparation(handoff, substrate_approval, prior_digest)
    with locked_handoff(handoff):
        state = open_journal(
            handoff / "journal", approval.identity(), approval.installer, approval.digest
        )
        if args.installer != state.installer:
            raise ValueError("Only the active installer may use the preparation handoff")
        for attempt, result in state.completed:
            jobs.verify_recorded_result(
                attempt, result, substrate_approval.revision, approval.runtime_images
            )
        if not args.execute:
            result = progress(state, approval)
            result.pop("verifiedJobs")
            return result | {"status": "preview"}
        kube = substrate.LiveReads(args.kubeconfig, substrate_approval.binding)
        substrate.verify_observations(kube, substrate_approval)
        observed = verify_foundations(
            kube, substrate_approval.revision, approval.datastores, approval.applications
        )
        current = CurrentReads(kube, approval, observed)
        inventory = jobs.inventory(kube)
        known = {attempt.name for attempt, _ in state.completed}
        if state.pending is not None:
            known.add(state.pending.name)
        if inventory.keys() - known:
            raise ValueError("Unexpected preparation Jobs require owner review")
        if action == "resolve":
            resolution = resolve(state, current, inventory, args.owner_decision)
            return progress(state, approval) | resolution
        if action == "transfer":
            verify_completed(state, current, inventory)
            transfer_result = transfer(state, current, args.owner_decision)
            return progress(state, approval) | transfer_result
        observe(state, current, inventory)
        if action == "submit":
            return approval.identity() | {"stage": "preparation"} | submit(args, state, current)
        if state.next_step() is None and args.checkpoint is not None:
            return complete(args, state, current)
        substrate.verify_live_identity(kube, substrate_approval.binding)
        return progress(state, approval) | {"datastores": observed}
