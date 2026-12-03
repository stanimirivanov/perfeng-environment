"""Verify checkpoints in the approved named checkout install."""

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

import yaml

from . import gitops
from . import named_install_substrate as substrate
from .control_plane_release import (
    REVISION,
    ROOT,
    checkout_profile,
    git,
    load_lock,
    string,
)


def preview(args: argparse.Namespace) -> tuple[substrate.Approval, dict]:
    """Verify the bound inputs before consuming a kubeconfig or making an API request."""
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
    checkpoint = approval.checkpoint()
    if args.prior_checkpoint is not None:
        prior, _ = substrate.record(args.prior_checkpoint, "prior Named Install Checkpoint")
        message = "Prior Named Install Checkpoint differs from the approved substrate inputs"
        if set(prior) != set(checkpoint):
            raise ValueError(message)
        substrate.require_fields(prior, checkpoint, message)
    return approval, checkpoint


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", required=True, choices=["substrate"])
    parser.add_argument("--revision", required=True)
    parser.add_argument("--checkout-binding", required=True, type=Path)
    parser.add_argument("--k8s-root", required=True, type=Path)
    parser.add_argument("--infrastructure-root", required=True, type=Path)
    parser.add_argument("--evidence-dir", required=True, type=Path)
    parser.add_argument("--prior-checkpoint", type=Path)
    parser.add_argument("--execute", action="store_true", help="Enable bounded live reads")
    parser.add_argument("--kubeconfig", type=Path)
    args = parser.parse_args()
    # Inspect pinned local objects without replacements or lazy fetches.
    os.environ["GIT_ALLOW_PROTOCOL"] = ""
    os.environ["GIT_NO_REPLACE_OBJECTS"] = "1"
    try:
        if args.execute != (args.kubeconfig is not None):
            raise ValueError(
                "Live observation requires both --execute and the dedicated --kubeconfig"
            )
        approval, checkpoint = preview(args)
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
