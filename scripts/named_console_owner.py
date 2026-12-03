"""Collect Console connectivity evidence with the separately approved pods/exec permission."""

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

from . import named_install as install
from . import named_install_connectivity as connectivity
from . import named_install_substrate as substrate
from . import named_install_workload as workload
from . import named_install_workload_resources as resources
from .control_plane_release import ROOT, git, mapping
from .workspace import unique_object


def collect(args: argparse.Namespace) -> dict:
    approved, substrate_digest = install.preview(args)
    assert substrate_digest is not None
    private_address = resources.approved_worker_address(approved)
    binding = approved.binding
    with (
        workload.approved_workload(args, approved, substrate_digest) as inputs,
        tempfile.TemporaryDirectory(prefix="named-console-auth-") as directory,
    ):
        selected = resources.selected_resources(approved.revision, args.k8s_root)
        source = args.kubeconfig
        if not source.is_file() or source.absolute() != source.resolve(strict=True):
            raise ValueError("Select the approved dedicated Console owner kubeconfig")
        # Use the same private configuration bytes for all owner reads and kubectl exec.
        with source.open("rb") as file:
            raw = file.read(substrate.KUBECONFIG_MAX_BYTES + 1)
        if len(raw) > substrate.KUBECONFIG_MAX_BYTES:
            raise ValueError("The Console owner kubeconfig exceeds the size limit")
        config = Path(directory) / "kubeconfig"
        config.touch(mode=0o600)
        config.write_bytes(raw)
        kube = substrate.LiveReads(config, binding)
        substrate.verify_live_identity(kube, binding)
        scope, routes = workload.observe_console_scope(kube, inputs, selected)
        payload = git(ROOT, "show", f"{approved.revision}:scripts/named_console_probe.cjs")
        observations = exec_checks(config, binding.context, scope, private_address, payload)
        if workload.observe_console_scope(kube, inputs, selected) != (scope, routes):
            raise ValueError(
                "Console, Gateway, routes, backend endpoints or public trust changed during the owner probe"
            )
        substrate.verify_live_identity(kube, binding)
        return (
            inputs.identity
            | {"owner": inputs.owner, "outcome": "verified"}
            | connectivity.scoped_observations(scope, observations)
        )


def exec_checks(
    config: Path, context: str, scope: dict, private_address: str, payload: bytes
) -> dict:
    try:
        result = subprocess.run(
            [
                "kubectl",
                "--kubeconfig",
                str(config),
                "--context",
                context,
                "--request-timeout=8s",
                "-n",
                resources.PLATFORM,
                "exec",
                "-i",
                scope["console"]["podName"],
                "-c",
                "console",
                "--",
                "node",
                "-",
                private_address,
            ],
            input=payload,
            capture_output=True,
            check=True,
            timeout=20,
        )
        if len(result.stdout) > substrate.MAX_RECORD_BYTES:
            raise ValueError
        checks = json.loads(result.stdout, object_pairs_hook=unique_object)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        raise ValueError("The approved Console owner HTTPS probe failed") from None
    mapping(checks, set(connectivity.BACKENDS), "Console owner probe output")
    for name, check in checks.items():
        mapping(check, connectivity.CHECK_FIELDS | {"caSha256"}, f"Console owner {name} probe")
        connectivity.check_observation(
            check, name, private_address, f"The Console owner {name} probe differs from its scope"
        )
        substrate.require_fields(
            check,
            {"caSha256": scope["trust"][f"{name}CASha256"]},
            f"Console mounted {name} CA differs from the current public trust ConfigMap",
        )
    return checks


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    install.add_workload_binding_options(parser)
    parser.add_argument("--execute", action="store_true", required=True)
    parser.set_defaults(stage="workload")
    args = parser.parse_args()
    try:
        if args.kubeconfig is None:
            raise ValueError("The Console owner probe requires the dedicated --kubeconfig")
        print(json.dumps(collect(args), sort_keys=True))
    except ValueError as error:
        print(f"Console owner probe stopped: {error}", file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError, RecursionError, AttributeError, yaml.YAMLError):
        print("Console owner probe stopped: cannot verify the approved inputs", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
