"""Verify checkpoints in the approved named checkout install."""

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

import yaml

from . import gitops
from . import named_install_preparation as preparation
from . import named_install_substrate as substrate
from . import named_install_workload as workload
from .control_plane_release import (
    REVISION,
    ROOT,
    checkout_profile,
    git,
    load_lock,
    string,
)


def preview(args: argparse.Namespace) -> tuple[substrate.Approval, str | None]:
    """Verify the bound inputs before consuming a kubeconfig or making an API request."""
    # Inspect pinned local objects without replacements or lazy fetches.
    os.environ["GIT_ALLOW_PROTOCOL"] = ""
    os.environ["GIT_NO_REPLACE_OBJECTS"] = "1"
    revision = string(args.revision, REVISION, "approved Environment revision")
    if git(ROOT, "rev-parse", "HEAD").decode("ascii").strip() != revision:
        raise ValueError("Checkout HEAD differs from the approved Environment revision")
    lock_path = ROOT / gitops.NAMED_CHECKOUT_LOCK
    lock_sha = hashlib.sha256(lock_path.read_bytes()).hexdigest()
    if lock_sha != gitops.NAMED_CHECKOUT_LOCK_SHA256:
        raise ValueError("Named install requires the exact reviewed Deployment Lock SHA-256")
    root = gitops.checkout_root_application(ROOT, revision, named_checkout=True)
    lock = load_lock(lock_path)
    profile, fingerprint = checkout_profile(lock, args.k8s_root, args.infrastructure_root)
    approval = substrate.approved_inputs(
        args.checkout_binding, args.evidence_dir, root, profile, fingerprint, lock_sha
    )
    prior_digest = None
    substrate_path = (
        args.substrate_checkpoint if args.stage == "workload" else args.prior_checkpoint
    )
    if args.stage != "substrate" and substrate_path is None:
        raise ValueError("Later stages require a completed substrate checkpoint")
    if substrate_path is not None:
        prior, prior_digest = substrate.record(substrate_path, "prior Named Install Checkpoint")
        checkpoint = approval.checkpoint()
        message = "Prior Named Install Checkpoint differs from the approved substrate inputs"
        if set(prior) != set(checkpoint):
            raise ValueError(message)
        substrate.require_fields(prior, checkpoint, message)
    return approval, prior_digest


def add_workload_binding_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--revision", required=True)
    parser.add_argument("--checkout-binding", required=True, type=Path)
    parser.add_argument("--k8s-root", required=True, type=Path)
    parser.add_argument("--infrastructure-root", required=True, type=Path)
    parser.add_argument("--evidence-dir", required=True, type=Path)
    parser.add_argument("--handoff", type=Path)
    parser.add_argument("--prior-checkpoint", type=Path)
    parser.add_argument("--substrate-checkpoint", type=Path)
    parser.add_argument("--workload-approval", type=Path)
    parser.add_argument("--kubeconfig", type=Path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_workload_binding_options(parser)
    parser.add_argument("--stage", required=True, choices=["substrate", "preparation", "workload"])
    parser.add_argument("--action", choices=["verify", "submit", "resolve", "transfer"])
    parser.add_argument("--installer")
    parser.add_argument("--step", choices=preparation.STEPS)
    parser.add_argument("--reviewed-job", type=Path)
    parser.add_argument("--owner-decision", type=Path)
    parser.add_argument("--postgres-tls", type=Path)
    parser.add_argument("--schema-absence", type=Path)
    parser.add_argument("--policy-receipt", type=Path)
    parser.add_argument("--policy-bytes", type=Path)
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--laptop-ca", type=Path)
    parser.add_argument("--console-connectivity", type=Path)
    parser.add_argument("--execute", action="store_true", help="Enable bounded live reads")
    args = parser.parse_args()
    try:
        if args.execute != (args.kubeconfig is not None):
            raise ValueError(
                "Live observation requires both --execute and the dedicated --kubeconfig"
            )
        if args.stage != "workload" and (
            args.substrate_checkpoint is not None
            or args.workload_approval is not None
            or args.laptop_ca is not None
            or args.console_connectivity is not None
        ):
            raise ValueError("Workload options require --stage workload")
        approval, prior_digest = preview(args)
        if args.stage == "preparation":
            assert prior_digest is not None
            print(json.dumps(preparation.run(args, approval, prior_digest), sort_keys=True))
            return 0
        if args.stage == "workload":
            assert prior_digest is not None
            print(json.dumps(workload.run(args, approval, prior_digest), sort_keys=True))
            return 0
        if any(
            value is not None
            for value in (
                args.action,
                args.handoff,
                args.installer,
                args.step,
                args.reviewed_job,
                args.owner_decision,
                args.postgres_tls,
                args.schema_absence,
                args.policy_receipt,
                args.policy_bytes,
                args.checkpoint,
            )
        ):
            raise ValueError("Preparation options require --stage preparation")
        checkpoint = approval.checkpoint()
        if args.execute:
            substrate.verify_live(args.kubeconfig, approval)
            result = checkpoint
        else:
            result = {
                "schemaVersion": checkpoint["schemaVersion"],
                "stage": checkpoint["stage"],
                "status": "preview",
                "environmentRevision": checkpoint["environmentRevision"],
                "deploymentLockSha256": checkpoint["deploymentLockSha256"],
            }
        print(json.dumps(result, sort_keys=True))
    except ValueError as error:
        print(f"Named install stopped: {error}", file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError, RecursionError, AttributeError, yaml.YAMLError):
        print("Named install stopped: cannot verify the approved local inputs", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
