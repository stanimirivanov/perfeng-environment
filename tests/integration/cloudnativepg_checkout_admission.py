"""Qualify native admission and the scoped Argo API on the disposable checkout."""

import argparse
import copy
import http.client
import json
import ssl
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from scripts.cloudnativepg_sync_manifests import (
    APP,
    ARGO_NS,
    ARGO_SERVER,
    LAUNCHER,
    ROOT,
    RUN_INFO,
    application_spec,
)
from scripts.cloudnativepg_sync_target import ENVIRONMENT, Argo, Target, approval, require

WRONG_REVISION = "8840b15"
SHAPE_REFUSAL = "requires an exact pinned full sync"
ACTOR_REFUSAL = "requires the reserved launcher and a new run ID"
HANDOFF_REFUSAL = "handoff must name this exact run ID"


def kubernetes_admission(target: Target, run_id: str) -> list[str]:
    """Exercise the API server's admission stage with dry-run requests only."""
    application = target.application()
    sources = application["spec"]["sources"]
    revisions = [source["targetRevision"] for source in sources]
    namespace = ARGO_NS
    command = [
        "kubectl",
        "--kubeconfig",
        str(target.kubeconfig),
        "--context",
        target.binding["context"],
        "--namespace",
        namespace,
        "--request-timeout=15s",
    ]
    baseline = {
        "initiatedBy": {"username": LAUNCHER},
        "info": [{"name": RUN_INFO, "value": run_id}],
        "sync": {"syncStrategy": {"hook": {}}, "sources": sources, "revisions": revisions},
    }
    cases = (
        ("selective", {"resources": [{"kind": "Deployment", "name": "control-plane"}]}),
        ("apply-only", {"syncStrategy": {"apply": {}}}),
        ("force", {"syncStrategy": {"hook": {"force": True}}}),
        ("prune", {"prune": True}),
        ("replace", {"syncOptions": ["Replace=true"]}),
        ("out-of-sync-only", {"syncOptions": ["ApplyOutOfSyncOnly=true"]}),
        ("revision", {"revisions": ["a" * 40, *revisions[1:]]}),
        ("source override", {"sources": [sources[-1], *sources[1:]]}),
        ("manifest override", {"manifests": ["{}"]}),
    )
    outcomes = []
    for name, changes in cases:
        op = baseline | {"sync": baseline["sync"] | changes}
        result = subprocess.run(
            [
                *command,
                f"--as={ARGO_SERVER}",
                "patch",
                "application",
                APP,
                "--dry-run=server",
                "--type=merge",
                "--patch",
                json.dumps({"operation": op}),
            ],
            cwd=ROOT,
            env=ENVIRONMENT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        require(
            result.returncode != 0 and SHAPE_REFUSAL in result.stderr,
            f"Native admission did not identify the {name} refusal",
        )
        outcomes.append(f"Kubernetes denied {name}")
    result = subprocess.run(
        [
            *command,
            "patch",
            "application",
            APP,
            "--dry-run=server",
            "--type=merge",
            "--patch",
            json.dumps({"operation": baseline}),
        ],
        cwd=ROOT,
        env=ENVIRONMENT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    require(
        result.returncode != 0 and ACTOR_REFUSAL in result.stderr,
        "Native admission did not identify the unapproved Kubernetes caller",
    )
    outcomes.append("Kubernetes denied direct submission by the foundation caller")
    result = subprocess.run(
        [
            *command,
            f"--as={ARGO_SERVER}",
            "patch",
            "application",
            APP,
            "--dry-run=server",
            "--type=merge",
            "--patch",
            json.dumps({"operation": baseline}),
        ],
        cwd=ROOT,
        env=ENVIRONMENT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    require(
        result.returncode != 0 and HANDOFF_REFUSAL in result.stderr,
        "Native admission did not identify the missing approval for the correctly shaped run",
    )
    outcomes.append("Kubernetes denied full sync without a matching approval")
    unrelated = {
        "apiVersion": "argoproj.io/v1alpha1",
        "kind": "Application",
        "metadata": {"name": "unrelated-checkout-admission-probe", "namespace": namespace},
        # An apply-only operation and the unrelated project exercise name scoping.
        "operation": baseline | {"sync": {"syncStrategy": {"apply": {}}, "revisions": revisions}},
        "spec": application_spec(target.binding["revision"]) | {"project": "default"},
    }
    result = subprocess.run(
        [*command, "create", "--dry-run=server", "-f", "-"],
        cwd=ROOT,
        env=ENVIRONMENT,
        input=json.dumps(unrelated),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    require(result.returncode == 0, "Candidate admission unexpectedly denied an unrelated App")
    outcomes.append("Kubernetes admitted an unrelated Application's dry-run operation")
    return outcomes


def argo_admission(argo: Argo, target: Target, run_id: str) -> list[str]:
    """Exercise denied sync forms through the real, authenticated Argo CD API."""
    target.check_application(argo.application())
    origin = urlsplit(argo.origin)
    host = origin.hostname
    if host is None:
        raise ValueError("Invalid reviewed Argo CD origin")
    trust = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    trust.minimum_version = ssl.TLSVersion.TLSv1_2
    trust.load_verify_locations(cadata=argo.ca.read_text(encoding="ascii"))
    route = f"/api/v1/applications/{APP}/sync?" + urlencode(
        {"appNamespace": ARGO_NS, "project": APP}
    )
    baseline: dict[str, Any] = {
        "name": APP,
        "appNamespace": ARGO_NS,
        "project": APP,
        "strategy": {"hook": {}},
        "infos": [{"name": RUN_INFO, "value": run_id}],
    }
    comparison = subprocess.run(
        ["git", "rev-parse", WRONG_REVISION],
        cwd=ROOT,
        env=ENVIRONMENT,
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    ).stdout.strip()
    cases = (
        ("selective", {"resources": [{"kind": "Deployment", "name": "control-plane"}]}),
        ("apply-only", {"strategy": {"apply": {}}}),
        ("force", {"strategy": {"hook": {"force": True}}}),
        ("prune", {"prune": True}),
        ("out-of-sync-only", {"syncOptions": {"items": ["ApplyOutOfSyncOnly=true"]}}),
        ("revision", {"revisions": [comparison], "sourcePositions": [1]}),
        ("unapproved full sync", {}),
    )
    outcomes = []
    for label, overrides in cases:
        connection = http.client.HTTPSConnection(host, origin.port, timeout=20, context=trust)
        try:
            connection.request(
                "POST",
                route,
                body=json.dumps(baseline | overrides).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {argo.token}",
                    "Content-Type": "application/json",
                },
            )
            response = connection.getresponse()
            raw = response.read(1024 * 1024 + 1)
        finally:
            connection.close()
        require(response.status >= 400, f"Argo API unexpectedly accepted {label}")
        response_body = raw.decode("utf-8", errors="replace")
        if label == "revision":
            observed = SHAPE_REFUSAL in response_body or (
                response.status == 403 and "override" in response_body
            )
        elif label == "unapproved full sync":
            observed = HANDOFF_REFUSAL in response_body
        else:
            observed = SHAPE_REFUSAL in response_body
        require(observed, f"Argo API did not reach the expected {label} policy refusal")
        outcomes.append(f"Argo API denied {label}")
    return outcomes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", required=True)
    for option in ("approval", "provider-binding", "kubeconfig", "argo-token-file", "argo-ca-file"):
        parser.add_argument(f"--{option}", type=Path, required=True)
    args = parser.parse_args()
    try:
        binding = approval(args.approval)
        target = Target(binding, args.kubeconfig)
        target.verify(args.provider_binding)
        target.verify_admission()
        argo = Argo.from_files(binding["argoEndpoint"], args.argo_ca_file, args.argo_token_file)
        before = target.application()
        handoff = target.handoff()
        require(
            not before.get("operation")
            and handoff["data"]["run-id"] == "aWRsZQ=="
            and handoff["metadata"]["annotations"]["perfeng.io/run-id"] == "idle",
            "Run native refusal qualification before the first approved launch",
        )
        prior_state = copy.deepcopy(before.get("status", {}).get("operationState"))
        outcomes = kubernetes_admission(target, binding["runId"])
        outcomes.extend(argo_admission(argo, target, binding["runId"]))
        after = target.application()
        require(
            not after.get("operation")
            and after.get("status", {}).get("operationState") == prior_state,
            "An admission refusal changed the live Argo CD operation",
        )
        print("\n".join(outcomes))
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        http.client.HTTPException,
        subprocess.SubprocessError,
    ) as exc:
        # Our ValueErrors contain stable messages. External errors may include response or path data.
        message = str(exc) if type(exc) is ValueError else "Bound admission fixture request failed"
        print(message, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
