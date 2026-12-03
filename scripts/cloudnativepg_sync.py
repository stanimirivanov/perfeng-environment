"""Review and operate the approved, pinned CloudNativePG checkout full sync."""

import argparse
import sys
from pathlib import Path

import yaml

from scripts.cloudnativepg_sync_lifecycle import launch, reconcile
from scripts.cloudnativepg_sync_manifests import render
from scripts.cloudnativepg_sync_target import Argo, Target, approval


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    preview = commands.add_parser(
        "render", help="Render the candidate foundation resources offline"
    )
    preview.add_argument("--revision", required=True)
    for action in ("launch", "reconcile"):
        command = commands.add_parser(action)
        command.add_argument("--execute", action="store_true", required=True)
        for option in ("approval", "state-dir", "provider-binding", "kubeconfig"):
            command.add_argument(f"--{option}", type=Path, required=True)
        if action == "launch":
            command.add_argument("--argo-token-file", type=Path, required=True)
            command.add_argument("--argo-ca-file", type=Path, required=True)
            command.add_argument("--database-review", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "render":
            yaml.safe_dump_all(render(args.revision), sys.stdout, sort_keys=False)
        else:
            binding = approval(args.approval)
            target = Target(binding, args.kubeconfig.absolute())
            target.verify(args.provider_binding)
            if args.action == "launch":
                argo = Argo.from_files(
                    binding["argoEndpoint"], args.argo_ca_file, args.argo_token_file
                )
                run_id = launch(target, argo, args.state_dir, args.database_review)
                print(f"Submitted run {run_id}. Reconcile before another attempt.")
            else:
                phase = reconcile(target, args.state_dir)
                print(f"Run {binding['runId']} is {phase}.")
                return 0 if phase == "Succeeded" else 1
    except ValueError as exc:
        print(f"Checkout sync refused: {exc}", file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError, yaml.YAMLError):
        print("Checkout sync refused: unavailable input or invalid resource data.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
