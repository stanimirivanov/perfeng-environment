"""Submit one Run and verify its original report on the approved named checkout."""

import argparse
import base64
import hashlib
import json
import os
import re
import stat
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import yaml

from . import control_plane_release as release
from . import gitops
from . import named_checkout_report as report
from . import named_checkout_run_https as https
from . import named_install_connectivity as connectivity
from . import named_install_substrate as substrate
from .control_plane_smoke import CANDIDATE_IMAGE
from .kubernetes_benchmark_contract import document
from .named_install_foundations import metadata_of, verify_application
from .named_install_handoff import ROLE_NAME, encoded, locked_handoff, write_bytes, write_record


def private_bytes(path: Path, maximum: int, label: str) -> bytes:
    try:
        if path.absolute() != path.resolve():
            raise ValueError
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
                or info.st_nlink != 1
                or info.st_size > maximum
            ):
                raise ValueError
            raw = stream.read(maximum + 1)
        if not raw or len(raw) > maximum:
            raise ValueError
        return raw
    except (OSError, ValueError):
        raise ValueError(f"Missing or invalid private {label}") from None


def private_record(path: Path, label: str) -> tuple[dict, str]:
    try:
        raw = private_bytes(path, 1 << 20, label)
        return document(raw), hashlib.sha256(raw).hexdigest()
    except (ValueError, RecursionError):
        raise ValueError(f"Missing or invalid private {label}") from None


@dataclass(frozen=True)
class Selection:
    binding: release.CheckoutBinding
    identity: dict
    request: dict
    entry: dict
    policy: dict
    registry: dict[str, str]
    application: dict
    application_uid: str
    ca_digest: str


def reviewed_package(lock: release.DeploymentLock, root: Path) -> tuple[dict, bytes, dict]:
    read = release.revision_reader(root, release.DEPLOYMENT_REPOSITORY, lock.deployment_revision)
    registry = document(read(f"{lock.bundle_path}/registry.json"))
    entries = registry.get("entries")
    if registry.get("schemaVersion") != 1 or not isinstance(entries, list) or len(entries) != 1:
        raise ValueError("Reviewed package must select exactly one checkout profile")
    entry = entries[0]
    substrate.require_fields(
        entry,
        {
            "testId": "checkout-api",
            "profile": "smoke",
            "contractsVersion": "0.13.0",
            "policy": "policies/checkout-smoke.json",
            "candidateImages": [CANDIDATE_IMAGE],
        },
        "Reviewed package differs from the named checkout profile",
    )
    if "perfeng:named-checkout" not in entry["principals"]:
        raise ValueError("Reviewed package does not admit the named checkout principal")
    registry_files = {}
    for path in (
        "registry.json",
        entry["policy"],
        "jobs/checkout.json",
        "jobs/analysis.yaml",
        "jobs/reporting.yaml",
    ):
        reviewed = read(f"{lock.bundle_path}/{path}")
        packaged = read(f"{lock.package_path}/files/{path}")
        if reviewed != packaged:
            raise ValueError("Published registry files differ from the reviewed checkout bundle")
        registry_files[path.replace("/", "--")] = reviewed.decode("utf-8")
    return entry, registry_files[entry["policy"].replace("/", "--")].encode(), registry_files


def threshold_pass(policy: dict, baseline: dict) -> None:
    updated = document(json.dumps(baseline).encode())
    updated["metadata"]["version"] = policy["metadata"]["version"]
    current = next(rule for rule in policy["spec"]["rules"] if rule["id"] == "checkout-latency")
    max_ms = current["slo"]["max"]
    previous = next(rule for rule in updated["spec"]["rules"] if rule["id"] == "checkout-latency")
    if (
        max_ms == previous["slo"]["max"]
        or updated["metadata"]["version"] == baseline["metadata"]["version"]
    ):
        raise ValueError("The second selection must have a distinct policy version and p95 maximum")
    previous["slo"]["max"] = max_ms
    if policy != updated:
        raise ValueError("The second policy changes more than its version and checkout p95 maximum")


def select(args: argparse.Namespace) -> Selection:
    os.environ["GIT_ALLOW_PROTOCOL"] = ""
    os.environ["GIT_NO_REPLACE_OBJECTS"] = "1"
    approval, approval_sha = private_record(args.approval, "Run approval")
    revision = release.string(args.revision, release.REVISION, "Environment revision")
    if release.git(release.ROOT, "rev-parse", "HEAD").decode().strip() != revision:
        raise ValueError("Checkout HEAD differs from the approved Environment revision")
    baseline_path = release.ROOT / gitops.NAMED_CHECKOUT_LOCK
    lock_path = args.lock
    baseline_sha = hashlib.sha256(baseline_path.read_bytes()).hexdigest()
    lock_raw = lock_path.read_bytes()
    lock_sha = hashlib.sha256(lock_raw).hexdigest()
    if (
        baseline_sha != gitops.NAMED_CHECKOUT_LOCK_SHA256
        or approval.get("deploymentLockSha256") != lock_sha
    ):
        raise ValueError("Deployment Lock bytes differ from the approved named Run selection")

    binding_doc, binding_sha = private_record(args.checkout_binding, "checkout binding")
    receipt_digests = release.mapping(
        binding_doc.pop("receiptSha256", None), set(substrate.RECEIPTS), "bound receipt digests"
    )
    for kind, digest in receipt_digests.items():
        release.string(digest, release.SHA256, f"bound {kind} receipt digest")
    fingerprint = release.string(
        binding_doc.get("profileFingerprint"), release.SHA256, "binding profile fingerprint"
    )
    binding = release.validate_checkout_binding(binding_doc, revision, baseline_sha, fingerprint)
    if binding.cluster_name != gitops.NAMED_CHECKOUT_PROJECT:
        raise ValueError("Checkout binding targets a different registered cluster name")
    workload, workload_sha = private_record(args.workload_checkpoint, "workload checkpoint")
    base_identity = {
        "schemaVersion": 1,
        "environmentRevision": revision,
        "checkoutBindingSha256": binding_sha,
        "clusterUID": binding.cluster_uid,
    }
    substrate.require_fields(
        workload,
        base_identity
        | {
            "deploymentLockSha256": baseline_sha,
            "stage": "workload",
            "status": "completed",
            "expectedResult": "ready-for-authenticated-walkthrough",
        },
        "Workload checkpoint differs from the approved named checkout",
    )
    ca_sha = release.string(
        workload["receiptSha256"].get("laptopCA"), release.SHA256, "approved laptop CA digest"
    )
    receipt, receipt_sha = private_record(args.policy_receipt, "stored policy read receipt")
    selection_identity = base_identity | {
        "deploymentLockSha256": lock_sha,
        "workloadCheckpointSha256": workload_sha,
        "policyReadReceiptSha256": receipt_sha,
    }
    approval_fields = {
        "owner",
        "controlPlaneApplicationUID",
        "ciSubject",
        "ciClientId",
        "serviceIssuer",
        "serviceId",
    }
    release.mapping(approval, set(selection_identity) | approval_fields, "private Run approval")
    substrate.require_fields(
        approval, selection_identity, "Run approval differs from the bound target or evidence"
    )
    release.string(approval["owner"], ROLE_NAME, "Run approval owner")
    app_uid = release.string(
        approval["controlPlaneApplicationUID"], release.CLUSTER_UID, "Control Plane Application UID"
    )
    for field in ("ciSubject", "ciClientId", "serviceId"):
        release.string(approval[field], ROLE_NAME, f"approved {field}")
    release.string(
        approval["serviceIssuer"],
        re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:[!-~]{1,253}"),
        "approved Service issuer",
    )

    baseline = release.load_lock(baseline_path)
    lock = release.load_lock(lock_path)
    if lock_path.read_bytes() != lock_raw:
        raise ValueError("Deployment Lock changed while being read")
    if (
        lock.image,
        lock.source_revision,
        lock.console,
        lock.infrastructure,
        lock.chart_path,
        lock.chart_version,
    ) != (
        baseline.image,
        baseline.source_revision,
        baseline.console,
        baseline.infrastructure,
        baseline.chart_path,
        baseline.chart_version,
    ):
        raise ValueError("Run selection changes more than the named Runtime Input Package")
    if lock.contracts_version != "registry" or lock.entry_contracts_versions != ("0.13.0",):
        raise ValueError("Named Run selection must use the reviewed registry contracts version")
    entry, policy_raw, registry = reviewed_package(lock, args.k8s_root)
    policy = document(policy_raw)
    report.load_schemas(args.contracts_root).validate(report.POLICY, policy)
    if lock_sha != baseline_sha:
        base_entry, base_policy_raw, base_registry = reviewed_package(baseline, args.k8s_root)
        if (
            entry != base_entry
            or lock.deployment_revision == baseline.deployment_revision
            or lock.registry_config_map == baseline.registry_config_map
            or any(
                value != base_registry[key]
                for key, value in registry.items()
                if not key.startswith("policies--")
            )
        ):
            raise ValueError(
                "The second checkout pass requires its own reviewed package and unchanged profile"
            )
        chart = lock.chart_path
        if release.git(
            args.k8s_root, "rev-parse", f"{lock.deployment_revision}:{chart}"
        ) != release.git(args.k8s_root, "rev-parse", f"{baseline.deployment_revision}:{chart}"):
            raise ValueError("The second policy selection changed the reviewed Control Plane chart")
        threshold_pass(policy, document(base_policy_raw))

    policy_ref = {
        "id": policy["metadata"]["name"],
        "version": policy["metadata"]["version"],
        "sha256": hashlib.sha256(policy_raw).hexdigest(),
    }
    if policy_ref["id"] != "checkout-api" or policy["spec"]["mode"] != "observe":
        raise ValueError("Reviewed policy differs from the named checkout observation")
    if private_bytes(args.policy_bytes, len(policy_raw), "stored policy bytes") != policy_raw:
        raise ValueError("Stored policy bytes differ from the reviewed package")
    substrate.require_fields(
        receipt,
        base_identity
        | {
            "packageRevision": lock.deployment_revision,
            "policySha256": policy_ref["sha256"],
            "bucket": "perfeng-artifacts",
            "key": f"policies/{policy_ref['id']}/{policy_ref['version']}/performance-policy.json",
            "contentRange": f"bytes 0-{len(policy_raw) - 1}/{len(policy_raw)}",
            "endpoint": "http://seaweedfs.perf-platform.svc.cluster.local:8333",
            "outcome": "verified",
            "datastore": workload["datastores"]["seaweedfs"],
        },
        "Storage owner's policy read evidence differs from the approved target or policy",
    )
    release.string(receipt.get("owner"), ROLE_NAME, "storage owner")

    read_env = release.revision_reader(release.ROOT, gitops.REPOSITORY_URL, revision)
    prefix = "gitops/environments/checkout-439"
    candidate = yaml.safe_load(read_env(f"{prefix}/sample-sut-application.yaml"))
    candidate_revision = release.string(
        candidate["spec"]["source"]["targetRevision"], release.REVISION, "candidate revision"
    )
    application = yaml.safe_load(read_env(f"{prefix}/control-plane-application.yaml"))
    chart, package = application["spec"]["sources"]
    chart.update(targetRevision=lock.deployment_revision)
    package.update(targetRevision=lock.deployment_revision, path=lock.package_path)
    chart["helm"]["valuesObject"].update(
        runtimeConfigMap=lock.runtime_config_map,
        registryConfigMap=lock.registry_config_map,
    )
    request = {
        "testSuite": "checkout-api",
        "catalogue": entry["catalogue"],
        "profile": "smoke",
        "candidate": {"gitSha": candidate_revision, "image": CANDIDATE_IMAGE},
        "environment": {key: entry["environment"][key] for key in ("id", "version", "sha256")},
        "policy": policy_ref,
    }
    return Selection(
        binding,
        selection_identity
        | {
            "approvalSha256": approval_sha,
            "packageRevision": lock.deployment_revision,
            "ciIssuer": connectivity.ISSUER,
            **{
                field: approval[field]
                for field in ("ciSubject", "ciClientId", "serviceIssuer", "serviceId")
            },
        },
        request,
        entry,
        policy,
        registry,
        application,
        app_uid,
        ca_sha,
    )


def verify_active(kube: substrate.LiveReads, selection: Selection) -> None:
    app = verify_application(
        kube, selection.application, selection.application_uid, "perfeng-checkout-439-root"
    )
    chart = selection.application["spec"]["sources"][0]["helm"]["valuesObject"]
    name = chart["registryConfigMap"]
    config = kube.obj(
        f"/api/v1/namespaces/perf-platform/configmaps/{name}",
        "active checkout registry",
        "ConfigMap",
    )
    message = "Active registry ConfigMap differs from the selected package"
    metadata = metadata_of(config, name, "perf-platform", message)
    substrate.require_fields(
        metadata.get("annotations"),
        {
            "argocd.argoproj.io/tracking-id": f"{app}:/ConfigMap:perf-platform/{name}",
        },
        message,
    )
    substrate.require_fields(config, {"immutable": True, "data": selection.registry}, message)
    serving = kube.obj(
        "/apis/apps/v1/namespaces/perf-platform/deployments/control-plane",
        "active Control Plane Deployment",
        "Deployment",
        "apps/v1",
    )
    message = "Active Control Plane has not rolled out the selected registry and named admission"
    metadata = metadata_of(serving, "control-plane", "perf-platform", message)
    substrate.require_fields(
        metadata.get("annotations"),
        {
            "argocd.argoproj.io/tracking-id": f"{app}:apps/Deployment:perf-platform/control-plane",
        },
        message,
    )
    generation = metadata.get("generation")
    if type(generation) is not int or generation < 1:
        raise ValueError(message)
    substrate.require_fields(
        serving.get("status"),
        {
            "observedGeneration": generation,
            **dict.fromkeys(
                ("replicas", "availableReplicas", "updatedReplicas", "readyReplicas"),
                1,
            ),
        },
        message,
    )
    template = serving["spec"]["template"]["spec"]
    [container] = template["containers"]
    volumes = {volume["name"]: volume for volume in template["volumes"]}
    if (
        container["image"] != chart["image"]
        or volumes.get("registry", {}).get("configMap", {}).get("name") != name
        or volumes.get("named-checkout", {}).get("secret", {}).get("secretName")
        != chart["namedCheckoutSecret"]
    ):
        raise ValueError(message)


ACTIVE = {
    "CREATED",
    "VALIDATING",
    "PROVISIONING",
    "WARMING_UP",
    "RUNNING",
    "COLLECTING",
    "ANALYZING",
    "REPORTING",
    "CANCELLING",
}
TERMINAL = {"COMPLETED", "INVALID", "ABORTED", "INFRASTRUCTURE_FAILURE", "TEST_FAILURE"}
CI_BEARER = re.compile(rb"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
CONSOLE_SESSION = re.compile(rb"[A-Za-z0-9_-]{43}")
REQUEST_KEY = re.compile(r"checkout-[a-f0-9]{32}")


@contextmanager
def locked_attempt(path: Path, *, create: bool):
    path = path.absolute()
    parent = path.parent
    if (
        path != path.resolve()
        or any(
            (ancestor / ".git").is_file() or (ancestor / ".git/HEAD").is_file()
            for ancestor in (path, *path.parents)
        )
        or parent.stat().st_uid != os.getuid()
        or parent.stat().st_mode & 0o077
    ):
        raise ValueError("Use an owner-only Run handoff outside Git")
    if create:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            raise ValueError("Run attempt already exists. Resume the original attempt") from None
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    if path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise ValueError("Run attempt directory must be owner-only")
    with locked_handoff(path):
        yield path


def instant(value: object) -> datetime:
    try:
        if not isinstance(value, str):
            raise ValueError
        timepoint = datetime.fromisoformat(value)
        if timepoint.tzinfo is None:
            raise ValueError
        return timepoint
    except (TypeError, ValueError):
        raise ValueError("Missing or invalid Run timestamp") from None


def retain(path: Path, content: bytes) -> None:
    if path.exists() or path.is_symlink():
        if private_bytes(path, len(content), path.name) != content:
            raise ValueError(f"Authenticated evidence differs from retained {path.name}")
        return
    write_bytes(path, content, label="Run evidence")


def submit(
    args: argparse.Namespace, selected: Selection, ca: bytes, kube: substrate.LiveReads
) -> dict:
    token = private_bytes(args.ci_bearer_file, 16384, "CI bearer").removesuffix(b"\n")
    if not CI_BEARER.fullmatch(token):
        raise ValueError("Expected the dedicated CI bearer file")
    claims_part = token.split(b".")[1]
    try:
        claims = document(base64.urlsafe_b64decode(claims_part + b"=" * (-len(claims_part) % 4)))
        substrate.require_fields(
            claims,
            {
                "iss": selected.identity["ciIssuer"],
                "sub": selected.identity["ciSubject"],
                "azp": selected.identity["ciClientId"],
            },
            "Unexpected CI identity",
        )
    except (ValueError, RecursionError):
        raise ValueError(
            "Dedicated CI bearer claims differ from the approved issuer, subject or client"
        ) from None
    # The Control Plane authenticates the signature and admits this exact request.
    verify_active(kube, selected)
    substrate.verify_live_identity(kube, selected.binding)
    with locked_attempt(args.attempt, create=True) as attempt:
        body = encoded(selected.request)
        pending = {
            "schemaVersion": 1,
            "selection": selected.identity,
            "request": selected.request,
            "requestSha256": hashlib.sha256(body).hexdigest(),
            "idempotencyKey": "checkout-" + uuid.uuid4().hex,
            "startedAt": datetime.now(UTC).isoformat(),
        }
        write_record(attempt / "attempt.json", pending, label="Run attempt")
        try:
            accepted, location = https.submit(ca, token, pending["idempotencyKey"], body)
            run_id = release.string(accepted.get("id"), report.RUN_ID, "acknowledged Run ID")
            if (
                accepted.get("request") != selected.request
                or accepted.get("state") != "CREATED"
                or type(accepted.get("revision")) is not int
                or accepted["revision"] < 1
                or location != [f"/v1/runs/{run_id}"]
            ):
                raise ValueError("Invalid CI submission acknowledgement")
            instant(accepted.get("createdAt"))
            write_record(
                attempt / "acknowledgement.json",
                {
                    "runId": run_id,
                    "createdAt": accepted["createdAt"],
                    "revision": accepted["revision"],
                },
                label="Run acknowledgement",
            )
        except ValueError as error:
            raise ValueError(
                f"{error}. Attempt remains uncertain. Resolve the original submission before resuming"
            ) from None
    return {"status": "acknowledged", "runId": run_id, "policy": selected.request["policy"]}


def identify_attempt(
    attempt: Path, selected: Selection, original_receipt: Path | None
) -> tuple[dict, dict | None]:
    receipt, pending_sha = private_record(attempt / "attempt.json", "Run attempt")
    expected = {
        "schemaVersion": 1,
        "selection": selected.identity,
        "request": selected.request,
        "requestSha256": hashlib.sha256(encoded(selected.request)).hexdigest(),
    }
    substrate.require_fields(
        receipt, expected, "Original attempt differs from the selected target, package or policy"
    )
    release.string(receipt.get("idempotencyKey"), REQUEST_KEY, "original idempotency key")
    instant(receipt.get("startedAt"))
    acknowledgement = attempt / "acknowledgement.json"
    original = attempt / "original-attempt.json"
    if acknowledgement.exists() or acknowledgement.is_symlink():
        if original_receipt is not None:
            raise ValueError("An acknowledged Run cannot be replaced by an owner receipt")
        acknowledged, _ = private_record(acknowledgement, "Run acknowledgement")
        release.mapping(acknowledged, {"runId", "revision", "createdAt"}, "Run acknowledgement")
        return acknowledged, None
    path = original if original.exists() or original.is_symlink() else original_receipt
    if path is None:
        raise ValueError("Uncertain submission requires the independent original-attempt receipt")
    proof, _ = private_record(path, "original-attempt receipt")
    selection = selected.identity
    expected_proof = {
        "schemaVersion": 1,
        "attemptSha256": pending_sha,
        "requestSha256": receipt["requestSha256"],
        "idempotencyKey": receipt["idempotencyKey"],
        **{
            key: selection[key]
            for key in ("ciIssuer", "ciSubject", "ciClientId", "serviceIssuer", "serviceId")
        },
    }
    release.mapping(
        proof,
        set(expected_proof) | {"runId", "createdAt", "source", "owner"},
        "original-attempt receipt",
    )
    substrate.require_fields(
        proof, expected_proof, "Independent owner correlation differs from the original CI attempt"
    )
    release.string(proof.get("owner"), ROLE_NAME, "original-attempt evidence owner")
    release.string(
        proof.get("source"), re.compile(r"[ -~]{1,256}"), "original-attempt evidence source"
    )
    if not proof["source"].strip():
        raise ValueError("Original-attempt receipt must identify its independent source")
    if original_receipt is not None and path == original:
        supplied, _ = private_record(original_receipt, "original-attempt receipt")
        if supplied != proof:
            raise ValueError("Original-attempt receipt differs from the retained receipt")
    return {"runId": proof["runId"], "createdAt": proof["createdAt"], "revision": 1}, proof


def observe(console: https.Console, path: str, acknowledgement: dict) -> dict:
    deadline = time.monotonic() + 180
    revision = acknowledgement["revision"]
    if type(revision) is not int or revision < 1:
        raise ValueError("Invalid original Run revision")
    while True:
        current = console.read(path)
        state = current.get("state")
        observed_revision = current.get("revision")
        if (
            current.get("id") != acknowledgement["runId"]
            or instant(current.get("createdAt")) != instant(acknowledgement["createdAt"])
            or state not in ACTIVE | TERMINAL
            or type(observed_revision) is not int
            or observed_revision < revision
        ):
            raise ValueError("Authenticated Run identity, creation time, state or revision differs")
        if state in TERMINAL:
            return current
        if time.monotonic() >= deadline:
            raise ValueError("Run is still active. Resume the original attempt")
        revision = observed_revision
        time.sleep(2)


def resume(args: argparse.Namespace, selected: Selection, ca: bytes) -> dict:
    session = private_bytes(args.console_session_file, 128, "Console session").removesuffix(b"\n")
    if not CONSOLE_SESSION.fullmatch(session):
        raise ValueError("Expected only the approved Console session cookie value")
    with locked_attempt(args.attempt, create=False) as attempt:
        acknowledgement, original = identify_attempt(
            attempt, selected, args.original_attempt_receipt
        )
        run_id = release.string(acknowledgement.get("runId"), report.RUN_ID, "original Run ID")
        console = https.Console(ca, session)
        path = f"/console/api/runs/{run_id}"
        run = observe(console, path, acknowledgement)
        if original is not None:
            retain(attempt / "original-attempt.json", encoded(original))
        retain(attempt / "run.json", encoded(run))
        if run["state"] != "COMPLETED":
            raise ValueError(f"Run ended in {run['state']}; no checkout verdict")
        artifacts = console.read(path + "/artifacts")
        claim, candidate = report.registrations(run_id, artifacts)
        retain(attempt / "artifacts.json", encoded(artifacts))
        content = console.original(f"{path}/artifacts/{claim['id']}/original-report", claim)
        decision = report.verify(
            content,
            claim,
            candidate,
            selected.request,
            selected.entry,
            selected.policy,
            report.load_schemas(args.contracts_root),
        )
        retain(attempt / "original-report.json", content)
        result = {
            "status": "verified",
            "runId": run_id,
            "policy": selected.request["policy"],
            "report": {
                "id": claim["id"],
                "sizeBytes": claim["sizeBytes"],
                "sha256": claim["sha256"],
            },
            **decision,
        }
        retain(attempt / "decision.json", encoded(result))
        return result


def operate(args: argparse.Namespace) -> dict:
    selected = select(args)
    common = (args.attempt, args.kubeconfig, args.laptop_ca)
    credentials = (args.ci_bearer_file, args.console_session_file, args.original_attempt_receipt)
    if args.action == "preview":
        if args.execute or any(common + credentials):
            raise ValueError("Preview uses only local approved selection inputs")
        return {
            "status": "preview",
            "policy": selected.request["policy"],
            "packageRevision": selected.identity["packageRevision"],
        }
    if not args.execute or not all(common):
        raise ValueError(
            "Live commands require explicit execution, attempt, dedicated kubeconfig and approved CA"
        )
    if args.action == "submit" and (
        not args.ci_bearer_file or args.console_session_file or args.original_attempt_receipt
    ):
        raise ValueError("Submission requires only the dedicated CI credential")
    if args.action == "resume" and (not args.console_session_file or args.ci_bearer_file):
        raise ValueError("Resume requires only an approved Console session for scoped reads")
    https.check_client()
    ca = connectivity.laptop_ca(args.laptop_ca, selected.ca_digest)
    kube = substrate.LiveReads(args.kubeconfig, selected.binding)
    substrate.verify_live_identity(kube, selected.binding)
    if args.action == "submit":
        return submit(args, selected, ca, kube)
    return resume(args, selected, ca)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["preview", "submit", "resume"])
    parser.add_argument("--revision", required=True)
    for option in (
        "checkout-binding",
        "workload-checkpoint",
        "lock",
        "approval",
        "k8s-root",
        "contracts-root",
        "policy-bytes",
        "policy-receipt",
    ):
        parser.add_argument("--" + option, required=True, type=Path)
    for option in ("attempt", "kubeconfig", "laptop-ca", "ci-bearer-file", "console-session-file"):
        parser.add_argument("--" + option, type=Path)
    parser.add_argument(
        "--original-attempt-receipt", type=lambda value: Path(value) if value else None
    )
    parser.add_argument("--execute", action="store_true")
    try:
        print(json.dumps(operate(parser.parse_args()), sort_keys=True))
    except ValueError as error:
        print(f"Named checkout Run stopped: {error}", file=sys.stderr)
        return 1
    except (
        OSError,
        KeyError,
        TypeError,
        RecursionError,
        AttributeError,
        StopIteration,
        yaml.YAMLError,
    ):
        print(
            "Named checkout Run stopped: cannot verify the selected inputs or evidence",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
