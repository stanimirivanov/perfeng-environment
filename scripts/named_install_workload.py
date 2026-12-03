"""Verify current workload readiness on the approved named checkout."""

import argparse
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from . import named_install_connectivity as connectivity
from . import named_install_jobs as jobs
from . import named_install_preparation as preparation
from . import named_install_preparation_evidence as evidence
from . import named_install_substrate as substrate
from . import named_install_workload_resources as resources
from .control_plane_release import CLUSTER_UID, SHA256, mapping, string
from .named_install_foundations import DATASTORES, RETAINED_FIELDS, verify_foundations
from .named_install_handoff import (
    DB_STEPS,
    ROLE_NAME,
    Journal,
    locked_handoff,
    open_journal,
    write_record,
)

IMAGE_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


@dataclass(frozen=True)
class WorkloadApproval:
    preparation: preparation.PreparationApproval
    prior: dict
    identity: dict
    owner: str
    applications: dict
    laptop_ca_digest: str
    runtime_images: dict[str, set[str]]


def verify_preparation(
    prior: dict, approved: preparation.PreparationApproval, state: Journal
) -> None:
    message = "Completed preparation checkpoint differs from the approved binding or journal"
    if state.pending is not None or state.next_step() is not None:
        raise ValueError("Workload verification requires all seven preparation Jobs to be verified")
    for attempt, result in state.completed:
        jobs.verify_recorded_result(
            attempt, result, approved.substrate.revision, approved.runtime_images
        )
    expected = preparation.completed_checkpoint_fields(state, approved)
    mapping(
        prior, set(expected) | {"datastores", "receiptSha256"}, "completed preparation checkpoint"
    )
    substrate.require_fields(prior, expected, message)
    receipts = mapping(
        prior["receiptSha256"],
        set(approved.substrate.receipt_digests) | {"postgresTLS", "checkoutPolicyRead"},
        "completed preparation receipt digests",
    )
    substrate.require_fields(receipts, approved.substrate.receipt_digests, message)
    for name in ("postgresTLS", "checkoutPolicyRead"):
        string(receipts[name], SHA256, f"completed preparation {name} receipt digest")
    datastores = mapping(prior["datastores"], set(DATASTORES), "completed preparation datastores")
    for name, retained in approved.datastores.items():
        extra_containers = {"proxyContainerID"} if name == "seaweedfs" else set()
        observed = mapping(
            datastores[name],
            RETAINED_FIELDS | {"podUID", "containerID"} | extra_containers,
            f"completed preparation {name} datastore",
        )
        substrate.require_fields(observed, retained, message)
        string(observed["podUID"], CLUSTER_UID, f"completed preparation {name} Pod UID")
        for field in {"containerID"} | extra_containers:
            string(observed[field], substrate.CONTAINER_ID, f"completed preparation {name} {field}")


def validate_options(args: argparse.Namespace) -> None:
    if args.action not in (None, "verify") or any(
        option is not None
        for option in (
            args.installer,
            args.step,
            args.reviewed_job,
            args.owner_decision,
            args.postgres_tls,
            args.schema_absence,
            args.policy_receipt,
            args.policy_bytes,
        )
    ):
        raise ValueError("Workload readiness supports read-only verification")
    live_inputs = (args.checkpoint, args.laptop_ca, args.console_connectivity)
    if args.execute and not all(live_inputs):
        raise ValueError(
            "Live workload verification requires a checkpoint path, laptop CA and Console connectivity evidence"
        )
    if not args.execute and any(live_inputs):
        raise ValueError(
            "The checkpoint path, laptop CA and Console connectivity evidence require --execute"
        )


def observe_workloads(
    kube: substrate.LiveReads,
    approved: WorkloadApproval,
    app_names: dict[str, str],
    workloads: dict[str, tuple[dict, dict]],
) -> dict:
    return {
        name: resources.verify_workload(
            kube, app_names[name], deployment, service, approved.runtime_images[name]
        )
        for name, (deployment, service) in workloads.items()
    }


def observe_console_scope(
    kube: substrate.LiveReads, approved: WorkloadApproval, selected: resources.WorkloadSelection
) -> tuple[dict, dict]:
    applications, workloads, gateway_manifests = selected
    names = (*connectivity.BACKENDS.values(), "console")
    app_names = resources.verify_applications(
        kube, {name: applications[name] for name in (*names, "https")}, approved.applications
    )
    gateway, routes = resources.verify_gateway(
        kube, approved.preparation.substrate, app_names["https"], gateway_manifests
    )
    trust = connectivity.console_trust(kube)
    observed = observe_workloads(
        kube, approved, app_names, {name: workloads[name] for name in names}
    )
    return connectivity.console_scope(observed, gateway, routes, trust), routes


def live_checkpoint(
    args: argparse.Namespace, approved: WorkloadApproval, receipt: dict, receipt_digest: str
) -> dict:
    preparation_approval = approved.preparation
    substrate_approval = preparation_approval.substrate
    binding = substrate_approval.binding
    prior = approved.prior
    ca = connectivity.laptop_ca(args.laptop_ca, approved.laptop_ca_digest)
    selected = resources.selected_resources(substrate_approval.revision, args.k8s_root)
    applications, workloads, gateway_manifests = selected
    kube = substrate.LiveReads(args.kubeconfig, binding)
    substrate.verify_observations(kube, substrate_approval)
    datastores = verify_foundations(
        kube,
        substrate_approval.revision,
        preparation_approval.datastores,
        preparation_approval.applications,
    )
    if datastores != prior["datastores"]:
        raise ValueError(
            "Current datastore Pods or containers changed. Refresh the preparation checkpoint"
        )
    current_ca = evidence.live_ca(kube, preparation_approval.postgres_ca)
    if any(
        any(prior["jobInputs"][step][field] != value for field, value in current_ca.items())
        for step in DB_STEPS
    ):
        raise ValueError("Current PostgreSQL trust identity differs from preparation")
    app_names = resources.verify_applications(kube, applications, approved.applications)
    observed = observe_workloads(kube, approved, app_names, workloads)
    gateway, routes = resources.verify_gateway(
        kube, substrate_approval, app_names["https"], gateway_manifests
    )
    trust = connectivity.console_trust(kube)
    scope = connectivity.console_scope(observed, gateway, routes, trust)
    laptop = connectivity.laptop_https(ca)
    connectivity.verify_console_receipt(receipt, scope, laptop)
    if observe_console_scope(kube, approved, selected) != (scope, routes):
        raise ValueError(
            "Console, Gateway, routes, backend endpoints or public trust changed during verification. "
            "Obtain fresh Console connectivity evidence"
        )
    substrate.verify_live_identity(kube, binding)
    return approved.identity | {
        "stage": "workload",
        "status": "completed",
        "lastVerifiedStep": "console-connectivity",
        "expectedResult": "ready-for-authenticated-walkthrough",
        "datastores": datastores,
        "workloads": observed,
        "gateway": gateway,
        "routes": routes,
        "console": observed["console"],
        "consoleTrust": trust,
        "laptopHTTPS": laptop,
        "receiptSha256": prior["receiptSha256"]
        | {
            "laptopCA": approved.laptop_ca_digest,
            "consoleConnectivity": receipt_digest,
        },
    }


@contextmanager
def approved_workload(
    args: argparse.Namespace, approved: substrate.Approval, substrate_digest: str
) -> Iterator[WorkloadApproval]:
    if args.handoff is None or args.prior_checkpoint is None or args.workload_approval is None:
        raise ValueError(
            "Workload verification requires the handoff, prior checkpoint and workload approval"
        )
    prior, prior_digest = substrate.record(
        args.prior_checkpoint, "completed preparation checkpoint"
    )
    handoff = args.handoff.absolute()
    preparation_approval = preparation.approved_preparation(handoff, approved, substrate_digest)
    identity = preparation_approval.identity() | {"preparationCheckpointSha256": prior_digest}
    approval, approval_digest = evidence.owner_record(
        args.workload_approval,
        "workload owner approval",
        identity,
        {"owner", "applications", "laptopCASha256", "runtimeImageDigests"},
    )
    owner = string(approval["owner"], ROLE_NAME, "approved Console owner")
    laptop_ca_digest = string(approval["laptopCASha256"], SHA256, "approved laptop CA digest")
    for name, uid in mapping(
        approval["applications"],
        {*resources.WORKLOADS, "https"},
        "approved workload Application UIDs",
    ).items():
        string(uid, CLUSTER_UID, f"approved {name} Application UID")
    runtime_images = {}
    for name, values in mapping(
        approval["runtimeImageDigests"],
        set(resources.WORKLOADS),
        "approved workload runtime image digests",
    ).items():
        if not isinstance(values, list):
            raise ValueError(f"Approved {name} runtime image digests must be a list")
        runtime_images[name] = {
            string(value, IMAGE_DIGEST, f"approved {name} runtime digest") for value in values
        }
    identity |= {"workloadApprovalSha256": approval_digest}
    with locked_handoff(handoff):
        state = open_journal(
            handoff / "journal",
            preparation_approval.identity(),
            preparation_approval.installer,
            preparation_approval.digest,
        )
        verify_preparation(prior, preparation_approval, state)
        yield WorkloadApproval(
            preparation_approval,
            prior,
            identity,
            owner,
            approval["applications"],
            laptop_ca_digest,
            runtime_images,
        )


def run(args: argparse.Namespace, approved: substrate.Approval, substrate_digest: str) -> dict:
    validate_options(args)
    with approved_workload(args, approved, substrate_digest) as workload_approval:
        private_address = resources.approved_worker_address(approved)
        if args.execute:
            path = args.checkpoint
            if (
                path.parent.resolve() != args.handoff.absolute()
                or path.exists()
                or path.is_symlink()
            ):
                raise ValueError(
                    "Select an unused private workload checkpoint path inside the handoff"
                )
            receipt, receipt_digest = connectivity.read_console_receipt(
                args.console_connectivity,
                workload_approval.identity,
                workload_approval.owner,
                private_address,
            )
            checkpoint = live_checkpoint(args, workload_approval, receipt, receipt_digest)
            write_record(path, checkpoint, label="workload checkpoint")
            return checkpoint
        return workload_approval.identity | {"stage": "workload", "status": "preview"}
