"""Exercise the named Run and original-report commands copied from the book."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

import yaml

from tests import test_named_install_book as install_book
from tests.named_checkout_book import ROOT, book_blocks, run_bash
from tests.named_checkout_kube_api import CONFIGMAPS, UID
from tests.named_run_fixture import SESSION, TOKEN, gateway, json_bytes, sha
from tests.named_workload_fixture import tracking
from tests.test_named_preparation_book import application_status, uid

PACKAGE_REVISION = "8678185529e58226663d6d253b19c9423fed6e4e"
CONTRACT_REVISION = "badd9206a88a48042dda54a25c6e362088d23858"
LOCK = ROOT / "deployments/checkout-439.json"
APP = "perfeng-checkout-439-control-plane"
APP_PATH = f"/apis/argoproj.io/v1alpha1/namespaces/argocd/applications/{APP}"
APP_UID = uid(f"Application/{APP}")


def object_at(root: Path, path: str) -> bytes:
    return subprocess.check_output(["git", "-C", root, "show", path], timeout=15)


def write_private(path: Path, raw: bytes) -> str:
    path.write_bytes(raw)
    path.chmod(0o600)
    return sha(raw)


def activate(env, responses):
    lock = json.loads(Path(env["CHECKOUT_RUN_LOCK"]).read_bytes())
    selection = lock["deployment"]
    values = selection["runtimeResources"]
    revision = selection["revision"]
    app = yaml.safe_load(
        (ROOT / "gitops/environments/checkout-439/control-plane-application.yaml").read_bytes()
    )
    chart, package = app["spec"]["sources"]
    chart["targetRevision"] = revision
    chart["helm"]["valuesObject"].update(values)
    package.update(targetRevision=revision, path=selection["runtimePackage"]["path"])
    app["metadata"].update(
        uid=APP_UID,
        annotations=tracking(
            "perfeng-checkout-439-root", "argoproj.io", "Application", "argocd", APP
        ),
    )
    app["status"] = application_status(app["spec"])
    responses[APP_PATH] = (200, app)
    source = selection["runtimePackage"]["path"]
    registry_name = values["registryConfigMap"]
    data = {
        item["key"]: object_at(
            Path(env["K8S_ROOT"]), f"{revision}:{source}/files/{item['path']}"
        ).decode()
        for item in chart["helm"]["valuesObject"]["registryItems"]
    }
    responses[f"{CONFIGMAPS}/{registry_name}"] = (
        200,
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "immutable": True,
            "data": data,
            "metadata": {
                "name": registry_name,
                "namespace": "perf-platform",
                "annotations": tracking(APP, "", "ConfigMap", "perf-platform", registry_name),
            },
        },
    )

    responses["/apis/apps/v1/namespaces/perf-platform/deployments/control-plane"] = (
        200,
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {
                "name": "control-plane",
                "namespace": "perf-platform",
                "generation": 2,
                "annotations": tracking(
                    APP, "apps", "Deployment", "perf-platform", "control-plane"
                ),
            },
            "status": dict.fromkeys(
                ("replicas", "availableReplicas", "updatedReplicas", "readyReplicas"), 1
            )
            | {"observedGeneration": 2},
            "spec": {
                "template": {
                    "spec": {
                        "containers": [{"image": lock["controlPlane"]["image"]}],
                        "volumes": [
                            {"name": "registry", "configMap": {"name": registry_name}},
                            {
                                "name": "named-checkout",
                                "secret": {"secretName": "perfeng-checkout-439-named-admission"},
                            },
                        ],
                    }
                }
            },
        },
    )


def second_package(private: Path, source: Path) -> tuple[Path, Path]:
    """Build a fixture-only Git selection with unchanged jobs and a new p95 bound."""
    checkout = private / "synthetic-packaging"
    subprocess.run(["git", "init", "--quiet", checkout], check=True, timeout=15)
    subprocess.run(
        [
            "git",
            "-C",
            checkout,
            "fetch",
            "--quiet",
            "--depth=1",
            "--no-tags",
            source,
            PACKAGE_REVISION,
        ],
        check=True,
        timeout=20,
    )
    subprocess.run(
        ["git", "-C", checkout, "checkout", "--quiet", "--detach", "FETCH_HEAD"],
        check=True,
        timeout=20,
    )
    subprocess.run(
        [
            "git",
            "-C",
            checkout,
            "remote",
            "add",
            "origin",
            "https://github.com/stanimirivanov/perfeng-k8s.git",
        ],
        check=True,
        timeout=15,
    )
    lock = json.loads(LOCK.read_bytes())
    deployment = lock["deployment"]
    bundle = deployment["runtimeBundle"]
    package = deployment["runtimePackage"]
    bundle_dir = checkout / bundle["path"]
    package_dir = checkout / package["path"]
    bundle.update(path="bundles/local-kind-checkout/1.1.1", version="1.1.1")
    package.update(path="packages/runtime-inputs/local-kind-checkout-1.1.1", version="1.1.1")
    shutil.copytree(bundle_dir, checkout / bundle["path"])
    shutil.copytree(package_dir, checkout / package["path"])
    policy_path = "policies/checkout-smoke.json"
    policy = json.loads((bundle_dir / policy_path).read_bytes())
    policy["metadata"]["version"] = "1.0.1"
    policy["spec"]["rules"][0]["slo"]["max"] = 450
    body = json_bytes(policy)
    (checkout / bundle["path"] / policy_path).write_bytes(body)
    (checkout / package["path"] / "files" / policy_path).write_bytes(body)
    resources = deployment["runtimeResources"]
    registry_name = resources["registryConfigMap"]
    resources["registryConfigMap"] = "perfeng-runtime-registry-f17400000001"
    kustomization = checkout / package["path"] / "kustomization.yaml"
    kustomization.write_text(
        kustomization.read_text().replace(registry_name, resources["registryConfigMap"])
    )
    subprocess.run(
        ["git", "-C", checkout, "add", bundle["path"], package["path"]],
        check=True,
        timeout=15,
    )
    subprocess.run(
        [
            "git",
            "-C",
            checkout,
            "-c",
            "user.name=Offline fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--quiet",
            "-m",
            "Fixture-only checkout p95 policy",
        ],
        check=True,
        timeout=15,
    )
    deployment["revision"] = subprocess.check_output(
        ["git", "-C", checkout, "rev-parse", "HEAD"],
        text=True,
        timeout=15,
    ).strip()
    lock_path = private / "fixture-second-lock.json"
    write_private(lock_path, json_bytes(lock))
    return checkout, lock_path


def run_command(action, env):
    [command] = [
        block
        for block in book_blocks("bash")
        if f"-m scripts.named_checkout_run {action} " in block
    ]
    return run_bash(command, ROOT, **env)


class NamedRunBookTests(unittest.TestCase):
    @contextmanager
    def fixture(self):
        contracts = Path(
            os.environ.get(
                "PERFENG_NAMED_CHECKOUT_CONTRACTS_ROOT", ROOT.parent / "perfeng-contracts"
            )
        )
        has_contracts = (
            subprocess.run(
                ["git", "-C", contracts, "cat-file", "-e", f"{CONTRACT_REVISION}^{{commit}}"],
                capture_output=True,
                timeout=10,
            ).returncode
            == 0
        )
        if not has_contracts or shutil.which("curl") is None:
            reason = "named Run fixtures require curl and the reviewed Contracts 0.13.0 Git objects"
            if os.environ.get("PERFENG_REQUIRE_NAMED_CHECKOUT_PREFLIGHT") == "1":
                self.fail(reason)
            self.skipTest(reason)

        with (
            install_book.NamedInstallBookTests().fixture() as (private, env, requests, responses),
            gateway(private) as (
                ca,
                path,
                journey,
            ),
        ):
            binding_path = Path(env["CHECKOUT_BINDING"])
            binding_path.chmod(0o600)
            workload_file = private / "workload.json"
            workload = {
                "schemaVersion": 1,
                "stage": "workload",
                "status": "completed",
                "expectedResult": "ready-for-authenticated-walkthrough",
                "environmentRevision": env["ENV_REVISION"],
                "clusterUID": UID,
                "deploymentLockSha256": sha(LOCK.read_bytes()),
                "checkoutBindingSha256": sha(binding_path.read_bytes()),
                "receiptSha256": {"laptopCA": sha(ca.read_bytes())},
                "datastores": {
                    "seaweedfs": {
                        "podUID": uid("seaweedfs-0"),
                        "containerID": "containerd://fixture",
                        "proxyContainerID": "containerd://fixture-proxy",
                    }
                },
            }
            write_private(workload_file, json_bytes(workload))
            token_file, session_file = private / "ci", private / "session"
            write_private(token_file, TOKEN.encode() + b"\n")
            write_private(session_file, SESSION.encode() + b"\n")
            env |= {
                "PATH": path,
                "CONTRACTS_ROOT": str(contracts),
                "CHECKOUT_LAPTOP_CA": str(ca),
                "CHECKOUT_WORKLOAD_CHECKPOINT": str(workload_file),
                "CHECKOUT_CI_BEARER_FILE": str(token_file),
                "CHECKOUT_CONSOLE_SESSION_FILE": str(session_file),
                "CHECKOUT_ORIGINAL_ATTEMPT_RECEIPT": "",
            }
            selected = self.selection(private, env, LOCK, "baseline")
            activate(selected, responses)
            yield selected, journey, requests, responses

    def selection(self, private, env, lock_path, pass_name):
        selected = json.loads(lock_path.read_bytes())["deployment"]
        revision = selected["revision"]
        bundle = selected["runtimeBundle"]["path"]
        policy_raw = object_at(
            Path(env["K8S_ROOT"]), f"{revision}:{bundle}/policies/checkout-smoke.json"
        )
        policy = json.loads(policy_raw)
        policy_path = private / f"{pass_name}-policy.json"
        write_private(policy_path, policy_raw)
        workload_raw = Path(env["CHECKOUT_WORKLOAD_CHECKPOINT"]).read_bytes()
        workload = json.loads(workload_raw)
        identity = {
            field: workload[field]
            for field in (
                "schemaVersion",
                "environmentRevision",
                "checkoutBindingSha256",
                "clusterUID",
            )
        }
        receipt_path = private / f"{pass_name}-stored.json"
        receipt_sha = write_private(
            receipt_path,
            json_bytes(
                identity
                | {
                    "packageRevision": revision,
                    "policySha256": sha(policy_raw),
                    "key": f"policies/checkout-api/{policy['metadata']['version']}/performance-policy.json",
                    "contentRange": f"bytes 0-{len(policy_raw) - 1}/{len(policy_raw)}",
                    "outcome": "verified",
                    "owner": "storage-owner",
                    "bucket": "perfeng-artifacts",
                    "endpoint": "http://seaweedfs.perf-platform.svc.cluster.local:8333",
                    "datastore": workload["datastores"]["seaweedfs"],
                }
            ),
        )
        approval = private / f"{pass_name}-approval.json"
        write_private(
            approval,
            json_bytes(
                identity
                | {
                    "deploymentLockSha256": sha(lock_path.read_bytes()),
                    "workloadCheckpointSha256": sha(workload_raw),
                    "policyReadReceiptSha256": receipt_sha,
                    "owner": "operations-owner",
                    "controlPlaneApplicationUID": APP_UID,
                    "ciSubject": "approved-ci-subject",
                    "ciClientId": "approved-ci-client",
                    "serviceIssuer": "urn:fixture:services",
                    "serviceId": "checkout-service",
                }
            ),
        )
        return env | {
            "CHECKOUT_RUN_ATTEMPT": str(private / f"{pass_name}-attempt"),
            "CHECKOUT_RUN_LOCK": str(lock_path),
            "CHECKOUT_RUN_APPROVAL": str(approval),
            "CHECKOUT_POLICY_BYTES": str(policy_path),
            "CHECKOUT_POLICY_RECEIPT": str(receipt_path),
        }

    def assertStopped(self, result, reason):
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn(reason, result.stderr)
        self.assertNotIn(TOKEN, result.stderr)
        self.assertNotIn(SESSION, result.stderr)

    def success(self, action, env):
        result = run_command(action, env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(TOKEN, result.stdout)
        self.assertNotIn(SESSION, result.stdout)
        return json.loads(result.stdout)

    def test_preview_requires_private_run_approval(self):
        with tempfile.TemporaryDirectory() as temporary:
            missing = str(Path(temporary) / "missing.json")
            result = run_command(
                "preview",
                dict.fromkeys(
                    (
                        "ENV_REVISION",
                        "CHECKOUT_BINDING",
                        "CHECKOUT_WORKLOAD_CHECKPOINT",
                        "CHECKOUT_RUN_LOCK",
                        "CHECKOUT_RUN_APPROVAL",
                        "K8S_ROOT",
                        "CONTRACTS_ROOT",
                        "CHECKOUT_POLICY_BYTES",
                        "CHECKOUT_POLICY_RECEIPT",
                    ),
                    missing,
                ),
            )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Missing or invalid private Run approval", result.stderr)

    def test_submit_with_missing_run_approval_stops_before_creating_attempt(self):
        with tempfile.TemporaryDirectory() as temporary:
            missing = str(Path(temporary) / "missing")
            result = run_command(
                "submit",
                dict.fromkeys(
                    (
                        "ENV_REVISION",
                        "CHECKOUT_BINDING",
                        "CHECKOUT_WORKLOAD_CHECKPOINT",
                        "CHECKOUT_RUN_LOCK",
                        "CHECKOUT_RUN_APPROVAL",
                        "K8S_ROOT",
                        "CONTRACTS_ROOT",
                        "CHECKOUT_POLICY_BYTES",
                        "CHECKOUT_POLICY_RECEIPT",
                        "CHECKOUT_RUN_ATTEMPT",
                        "CHECKOUT_KUBECONFIG",
                        "CHECKOUT_LAPTOP_CA",
                        "CHECKOUT_CI_BEARER_FILE",
                    ),
                    missing,
                ),
            )
            self.assertFalse(Path(missing).exists())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Missing or invalid private Run approval", result.stderr)

    def test_book_reuses_original_run_after_missing_ack_and_denied_or_interrupted_report(self):
        with self.fixture() as (env, journey, _, _):
            journey.mode = "lost-ack"
            attempt = Path(env["CHECKOUT_RUN_ATTEMPT"])
            journey.pending = attempt / "attempt.json"
            result = run_command("submit", env)
            self.assertStopped(result, "Attempt remains uncertain")
            self.assertTrue(journey.pending.is_file())
            self.assertFalse((attempt / "acknowledgement.json").exists())
            self.assertEqual(len(journey.runs), 1)
            self.assertEqual(journey.calls, [("POST", "/v1/runs")])

            duplicate = run_command("submit", env)
            self.assertStopped(duplicate, "Run attempt already exists")
            result = run_command("resume", env)
            self.assertStopped(result, "requires the independent original-attempt receipt")
            self.assertEqual(journey.calls, [("POST", "/v1/runs")])

            run_id, (_, receipt, _) = next(iter(journey.runs.items()))
            receipt_file = attempt.parent / "owner-confirmation.json"
            write_private(receipt_file, json_bytes({**receipt, "ciClientId": "foreign-client"}))
            result = run_command(
                "resume", env | {"CHECKOUT_ORIGINAL_ATTEMPT_RECEIPT": str(receipt_file)}
            )
            self.assertStopped(result, "correlation differs")
            self.assertEqual(journey.calls, [("POST", "/v1/runs")])

            write_private(receipt_file, json_bytes(receipt))
            env |= {"CHECKOUT_ORIGINAL_ATTEMPT_RECEIPT": str(receipt_file)}
            journey.mode = "denied"
            result = run_command("resume", env)
            self.assertStopped(result, "Console read returned HTTP 404")
            preserved = {path.name: path.read_bytes() for path in attempt.iterdir()}
            self.assertEqual(
                set(preserved),
                {"attempt.json", "original-attempt.json", "run.json", "artifacts.json"},
            )
            for mode, reason in (
                ("interrupted", "Console read was interrupted"),
                ("changed-bytes", "Original report response headers differ"),
            ):
                journey.mode = mode
                self.assertStopped(run_command("resume", env), reason)
                self.assertEqual(
                    {path.name: path.read_bytes() for path in attempt.iterdir()}, preserved
                )
            journey.mode = ""
            approved = self.success("resume", env)
            self.assertEqual(approved["runId"], run_id)
            self.assertEqual(approved["verdict"], "MET")
            self.assertEqual(approved["p95Ms"], 500)
            self.assertEqual(approved["maxMs"], 500)
            original = attempt / "original-report.json"
            self.assertEqual(approved["report"]["sha256"], sha(original.read_bytes()))
            self.assertEqual(approved["report"]["sizeBytes"], original.stat().st_size)
            self.assertTrue(all(not path.stat().st_mode & 0o077 for path in attempt.iterdir()))
            self.assertEqual([method for method, _ in journey.calls].count("POST"), 1)

    def test_book_runs_both_reviewed_policies_and_refetches_first_original(self):
        with self.fixture() as (baseline, journey, kube_requests, responses):
            first = Path(baseline["CHECKOUT_RUN_ATTEMPT"])
            journey.pending = first / "attempt.json"
            preview = self.success("preview", baseline)
            self.assertEqual(preview["policy"]["version"], "1.0.0")
            self.assertEqual(journey.calls, [])
            self.assertEqual(kube_requests, [])
            self.assertEqual(self.success("submit", baseline)["status"], "acknowledged")
            original = self.success("resume", baseline)
            preserved = {path.name: path.read_bytes() for path in first.iterdir()}
            checkout, lock = second_package(first.parent, Path(baseline["K8S_ROOT"]))
            second = self.selection(
                first.parent, baseline | {"K8S_ROOT": str(checkout)}, lock, "second"
            )
            next_attempt = Path(second["CHECKOUT_RUN_ATTEMPT"])
            journey.pending = next_attempt / "attempt.json"
            self.assertEqual(self.success("preview", second)["policy"]["version"], "1.0.1")
            # The second lock cannot authorize a POST to a deployment still on the first pin.
            self.assertStopped(run_command("submit", second), "Application")
            self.assertFalse(next_attempt.exists())
            activate(second, responses)
            self.assertEqual(self.success("submit", second)["status"], "acknowledged")
            updated = self.success("resume", second)
            self.assertEqual(
                (updated["verdict"], updated["p95Ms"], updated["maxMs"]), ("EXCEEDED", 500, 450)
            )
            self.assertEqual(original["p95Ms"], updated["p95Ms"])
            self.assertNotEqual(original["runId"], updated["runId"])
            self.assertNotEqual(original["report"]["sha256"], updated["report"]["sha256"])
            self.assertNotEqual(original["policy"]["sha256"], updated["policy"]["sha256"])
            after = len(journey.calls)
            self.assertEqual(self.success("resume", baseline), original)
            self.assertEqual(len(journey.calls[after:]), 3)
            self.assertTrue(all(method == "GET" for method, _ in journey.calls[after:]))
            self.assertEqual({path.name: path.read_bytes() for path in first.iterdir()}, preserved)
            self.assertEqual([method for method, _ in journey.calls].count("POST"), 2)

    def test_book_refuses_invalid_original_reports_before_returning_a_verdict(self):
        with self.fixture() as (env, journey, _, _):
            root = Path(env["CHECKOUT_RUN_ATTEMPT"]).parent
            for defect, reason in (
                ("malformed-met", "SLO status contradicts"),
                ("foreign-candidate", "candidate registration"),
                ("incomplete-rules", "violates its pinned product schema"),
                ("changed-rule", "policy metric selector"),
                ("duplicate-rule", "every selected policy rule exactly once"),
                ("foreign-producer", "producer"),
                ("foreign-policy", "selected policy differs"),
            ):
                with self.subTest(defect=defect):
                    target = root / defect
                    journey.pending = target / "attempt.json"
                    journey.defect = defect
                    scoped = env | {"CHECKOUT_RUN_ATTEMPT": str(target)}
                    self.success("submit", scoped)
                    self.assertStopped(run_command("resume", scoped), reason)
                    self.assertFalse((target / "decision.json").exists())
                    self.assertFalse((target / "original-report.json").exists())

    def test_book_refuses_changed_lock_wrong_uid_and_failed_gateway_tls(self):
        with self.fixture() as (env, journey, requests, responses):
            attempt = Path(env["CHECKOUT_RUN_ATTEMPT"])
            journey.pending = attempt / "attempt.json"
            changed = attempt.parent / "changed.json"
            write_private(changed, LOCK.read_bytes() + b"\n")
            self.assertStopped(
                run_command("submit", env | {"CHECKOUT_RUN_LOCK": str(changed)}),
                "Deployment Lock bytes differ",
            )
            self.assertFalse(requests)
            namespace = "/api/v1/namespaces/kube-system"
            responses[namespace] = (
                200,
                {
                    "apiVersion": "v1",
                    "kind": "Namespace",
                    "metadata": {"name": "kube-system", "uid": APP_UID},
                },
            )
            self.assertStopped(run_command("submit", env), "Observed kube-system UID differs")
            del responses[namespace]
            self.assertFalse(attempt.exists())
            self.assertFalse(journey.calls)

            wrong_ca = attempt.parent / "cert.pem"
            workload_file = Path(env["CHECKOUT_WORKLOAD_CHECKPOINT"])
            workload = json.loads(workload_file.read_bytes())
            workload["receiptSha256"]["laptopCA"] = sha(wrong_ca.read_bytes())
            workload_sha = write_private(workload_file, json_bytes(workload))
            approval_file = Path(env["CHECKOUT_RUN_APPROVAL"])
            approval = json.loads(approval_file.read_bytes())
            write_private(
                approval_file, json_bytes({**approval, "workloadCheckpointSha256": workload_sha})
            )
            untrusted = env | {"CHECKOUT_LAPTOP_CA": str(wrong_ca)}
            self.assertStopped(run_command("submit", untrusted), "TLS verification failed")
            self.assertFalse(journey.calls)
            self.assertTrue(journey.pending.exists())
            self.assertFalse((attempt / "acknowledgement.json").exists())
