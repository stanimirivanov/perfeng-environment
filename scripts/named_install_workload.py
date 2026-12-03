"""Verify current workload readiness on the approved named checkout."""

import argparse
import re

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
    digest,
    locked_handoff,
    open_journal,
    write_record,
)

IMAGE_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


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
    expected = preparation.progress(state, approved) | {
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
    if args.handoff is None or args.prior_checkpoint is None or args.workload_approval is None:
        raise ValueError(
            "Workload verification requires the handoff, prior checkpoint and workload approval"
        )
    live_inputs = (args.checkpoint, args.laptop_ca, args.console_connectivity)
    if args.execute and not all(live_inputs):
        raise ValueError(
            "Live workload verification requires a checkpoint path, laptop CA and Console connectivity evidence"
        )
    if not args.execute and any(live_inputs):
        raise ValueError(
            "The checkpoint path, laptop CA and Console connectivity evidence require --execute"
        )


def live_checkpoint(
    args: argparse.Namespace,
    approved: preparation.PreparationApproval,
    prior: dict,
    approval: dict,
    identity: dict,
    runtime_images: dict[str, set[str]],
) -> dict:
    substrate_approval = approved.substrate
    binding = substrate_approval.binding
    ca = connectivity.laptop_ca(args.laptop_ca, approval["laptopCASha256"])
    applications, workloads, gateway_manifests = resources.selected_resources(
        substrate_approval.revision, args.k8s_root
    )
    kube = substrate.LiveReads(args.kubeconfig, binding)
    substrate.verify_observations(kube, substrate_approval)
    datastores = verify_foundations(
        kube, substrate_approval.revision, approved.datastores, approved.applications
    )
    if datastores != prior["datastores"]:
        raise ValueError(
            "Current datastore Pods or containers changed. Refresh the preparation checkpoint"
        )
    current_ca = evidence.live_ca(kube, approved.postgres_ca)
    if any(
        any(prior["jobInputs"][step][field] != value for field, value in current_ca.items())
        for step in DB_STEPS
    ):
        raise ValueError("Current PostgreSQL trust identity differs from preparation")
    app_names = resources.verify_applications(kube, applications, approval["applications"])
    observed = {
        name: resources.verify_workload(
            kube, app_names[name], *workloads[name], runtime_images[name]
        )
        for name in resources.WORKLOADS
    }
    gateway, routes = resources.verify_gateway(
        kube, substrate_approval, app_names["https"], gateway_manifests
    )
    console = observed["console"]
    trust = connectivity.console_trust(kube)
    laptop = connectivity.laptop_https(ca)
    receipt = connectivity.verify_console_receipt(
        args.console_connectivity,
        identity,
        approval["owner"],
        console,
        trust,
        gateway,
        routes,
        laptop,
    )
    resources.verify_applications(
        kube,
        {name: applications[name] for name in ("console", "https")},
        approval["applications"],
    )
    current_console = resources.verify_workload(
        kube, app_names["console"], *workloads["console"], runtime_images["console"]
    )
    if current_console != console or connectivity.console_trust(kube) != trust:
        raise ValueError(
            "Console Pod, container or public trust changed during verification. Obtain fresh Console connectivity evidence"
        )
    if resources.verify_gateway(
        kube, substrate_approval, app_names["https"], gateway_manifests
    ) != (gateway, routes):
        raise ValueError(
            "Gateway or route identity changed during verification. Obtain fresh Console connectivity evidence"
        )
    substrate.verify_live_identity(kube, binding)
    return identity | {
        "stage": "workload",
        "status": "completed",
        "lastVerifiedStep": "console-connectivity",
        "expectedResult": "ready-for-authenticated-walkthrough",
        "datastores": datastores,
        "workloads": observed,
        "gateway": gateway,
        "routes": routes,
        "console": console,
        "consoleTrust": trust,
        "laptopHTTPS": laptop,
        "receiptSha256": prior["receiptSha256"]
        | {
            "laptopCA": approval["laptopCASha256"],
            "consoleConnectivity": receipt,
        },
    }


def run(args: argparse.Namespace, approved: substrate.Approval, substrate_digest: str) -> dict:
    validate_options(args)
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
    string(approval["owner"], ROLE_NAME, "approved Console owner")
    string(approval["laptopCASha256"], SHA256, "approved laptop CA digest")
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
        resources.approved_worker_address(approved)
        if args.execute:
            path = args.checkpoint
            if path.parent.resolve() != handoff or path.exists() or path.is_symlink():
                raise ValueError(
                    "Select an unused private workload checkpoint path inside the handoff"
                )
            checkpoint = live_checkpoint(
                args, preparation_approval, prior, approval, identity, runtime_images
            )
            write_record(path, checkpoint, label="workload checkpoint")
            return checkpoint
    return identity | {
        "stage": "workload",
        "status": "preview",
    }
