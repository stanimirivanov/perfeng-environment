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

from scripts.control_plane_runtime import REGISTRY_CONFIG_PREFIX, content_addressed_name
from tests import test_named_install_book as install_book
from tests.named_checkout_book import ROOT, book_blocks, git, local_create_tools, run_bash
from tests.named_checkout_kube_api import CONFIGMAPS, UID
from tests.named_run_fixture import CI_CLAIMS, CI_ISSUER, SESSION, TOKEN, gateway, json_bytes, sha
from tests.named_workload_fixture import tracking
from tests.test_named_preparation_book import application_status, uid

PACKAGE_REVISION = "8678185529e58226663d6d253b19c9423fed6e4e"
CONTRACT_REVISION = "badd9206a88a48042dda54a25c6e362088d23858"
LOCK = ROOT / "deployments/checkout-439.json"
APP = "perfeng-checkout-439-control-plane"
APP_PATH = f"/apis/argoproj.io/v1alpha1/namespaces/argocd/applications/{APP}"
APP_UID = uid(f"Application/{APP}")
DEPLOYMENT_PATH = "/apis/apps/v1/namespaces/perf-platform/deployments/control-plane"
POD_INVENTORY = (
    "/api/v1/namespaces/perf-platform/pods",
    "app.kubernetes.io/instance=control-plane,app.kubernetes.io/name=perfeng-control-plane",
)
CONTROL_PLANE_OWNER = "control-plane-owner"


def object_at(root: Path, path: str) -> bytes:
    return subprocess.check_output(["git", "-C", root, "show", path], timeout=15)


def write_private(path: Path, raw: bytes) -> str:
    path.write_bytes(raw)
    path.chmod(0o600)
    return sha(raw)


def serving_identity(revision):
    return {
        "deploymentUID": uid("Deployment/control-plane"),
        "deploymentGeneration": 2 if revision == PACKAGE_REVISION else 3,
        "podUID": uid(f"Pod/control-plane/{revision}"),
        "containerID": "containerd://" + sha(revision.encode()),
    }


def controller_ref(kind, name, identity):
    return {
        "apiVersion": "apps/v1",
        "kind": kind,
        "name": name,
        "uid": identity,
        "controller": True,
    }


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
    runtime_env = object_at(Path(env["K8S_ROOT"]), f"{revision}:{source}/runtime.env").decode()
    runtime_name = values["runtimeConfigMap"]
    for name, config in (
        (registry_name, data),
        (runtime_name, dict(line.split("=", 1) for line in runtime_env.splitlines())),
    ):
        responses[f"{CONFIGMAPS}/{name}"] = (
            200,
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "immutable": True,
                "data": config,
                "metadata": {
                    "name": name,
                    "namespace": "perf-platform",
                    "annotations": tracking(APP, "", "ConfigMap", "perf-platform", name)
                    | {
                        "perfeng.io/deployment-revision": selection["runtimePackage"][
                            "provenanceRevision"
                        ]
                    },
                },
            },
        )

    serving = serving_identity(revision)
    responses[DEPLOYMENT_PATH] = (
        200,
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {
                "name": "control-plane",
                "namespace": "perf-platform",
                "uid": serving["deploymentUID"],
                "generation": serving["deploymentGeneration"],
                "annotations": tracking(
                    APP, "apps", "Deployment", "perf-platform", "control-plane"
                ),
            },
            "status": dict.fromkeys(
                ("replicas", "availableReplicas", "updatedReplicas", "readyReplicas"), 1
            )
            | {"observedGeneration": serving["deploymentGeneration"]},
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "image": lock["controlPlane"]["image"],
                                "envFrom": [
                                    {"configMapRef": {"name": runtime_name}},
                                    {"secretRef": {"name": "perfeng-control-plane-runtime"}},
                                ],
                            }
                        ],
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
    replica = f"control-plane-{revision[:8]}"
    replica_uid = uid(f"ReplicaSet/{replica}")
    responses[POD_INVENTORY] = (
        200,
        {
            "apiVersion": "v1",
            "kind": "PodList",
            "items": [
                {
                    "metadata": {
                        "uid": serving["podUID"],
                        "namespace": "perf-platform",
                        "labels": {
                            "app.kubernetes.io/instance": "control-plane",
                            "app.kubernetes.io/name": "perfeng-control-plane",
                        },
                        "ownerReferences": [controller_ref("ReplicaSet", replica, replica_uid)],
                    },
                    "status": {
                        "phase": "Running",
                        "conditions": [{"type": "Ready", "status": "True"}],
                        "containerStatuses": [
                            {
                                "name": "control-plane",
                                "ready": True,
                                "containerID": serving["containerID"],
                            }
                        ],
                    },
                }
            ],
        },
    )
    responses[f"/apis/apps/v1/namespaces/perf-platform/replicasets/{replica}"] = (
        200,
        {
            "apiVersion": "apps/v1",
            "kind": "ReplicaSet",
            "metadata": {
                "name": replica,
                "namespace": "perf-platform",
                "uid": replica_uid,
                "ownerReferences": [
                    controller_ref("Deployment", "control-plane", serving["deploymentUID"])
                ],
            },
        },
    )


def commit_fixture(checkout: Path, path: str, message: str) -> str:
    subprocess.run(["git", "-C", checkout, "add", path], check=True, timeout=15)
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
            message,
        ],
        env=os.environ
        | {
            "GIT_AUTHOR_DATE": "2026-01-02T03:04:05Z",
            "GIT_COMMITTER_DATE": "2026-01-02T03:04:05Z",
        },
        check=True,
        timeout=15,
    )
    return git(checkout, "rev-parse", "HEAD")


def second_package(private: Path, source: Path, *, defect="") -> tuple[Path, Path]:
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
    revised_bundle = checkout / bundle["path"]
    revised_package = checkout / package["path"]
    shutil.copytree(bundle_dir, revised_bundle)
    shutil.copytree(package_dir, revised_package)
    policy_path = "policies/checkout-smoke.json"
    policy = json.loads((bundle_dir / policy_path).read_bytes())
    policy["metadata"]["version"] = "1.0.1"
    policy["spec"]["rules"][0]["slo"]["max"] = 450
    body = json_bytes(policy)
    (revised_bundle / policy_path).write_bytes(body)
    provenance = revised_bundle / "provenance.json"
    provenance_doc = json.loads(provenance.read_bytes())
    provenance_doc["files"][policy_path] = sha(body)
    provenance.write_bytes(json_bytes(provenance_doc))
    package["provenanceRevision"] = commit_fixture(
        checkout, bundle["path"], "Stage secondary fixture bundle for qualification"
    )
    (revised_package / "files" / policy_path).write_bytes(body)
    if defect == "runtime":
        runtime = revised_package / "runtime.env"
        runtime.write_text(runtime.read_text() + "PERFENG_UNREVIEWED=1\n")
    kustomization = revised_package / "kustomization.yaml"
    definition = yaml.safe_load(kustomization.read_bytes())
    _, registry = definition["configMapGenerator"]
    registry_data = {}
    for entry in registry["files"]:
        key, path = entry.split("=", 1)
        registry_data[key] = (revised_package / path).read_text(encoding="utf-8")
    registry["name"] = content_addressed_name(REGISTRY_CONFIG_PREFIX, registry_data)
    if defect == "configmap":
        registry["name"] = "perfeng-runtime-registry-f17400000001"
    if defect == "provenance":
        package["provenanceRevision"] = PACKAGE_REVISION
    annotation = definition["generatorOptions"]["annotations"]
    annotation["perfeng.io/deployment-revision"] = package["provenanceRevision"]
    deployment["runtimeResources"]["registryConfigMap"] = registry["name"]
    kustomization.write_text(yaml.safe_dump(definition, sort_keys=False), encoding="utf-8")
    deployment["revision"] = commit_fixture(
        checkout, package["path"], "Publish secondary fixture runtime package"
    )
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


def fixture_policy_storage(private, path):
    tools = private / "store-tools"
    tools.mkdir()
    aws = tools / "aws"
    aws.write_text(
        """#!/usr/bin/env python3
import os
import sys
from pathlib import Path

args = sys.argv[1:]
def option(name):
    return args[args.index(name) + 1]

assert os.environ["AWS_MAX_ATTEMPTS"] == "1"
assert option("--endpoint-url") == "http://fixture.invalid"
assert option("--cli-connect-timeout") == "5"
assert option("--cli-read-timeout") == "10"
assert option("--bucket") == "perfeng-artifacts"
assert option("--key") == "policies/checkout-api/1.0.1/performance-policy.json"
stored = Path(os.environ["FIXTURE_POLICY_OBJECT"])
digest = os.environ["CHECKOUT_NEXT_POLICY_SHA256"]
if "put-object" in args:
    assert option("--profile") == "fixture-publisher"
    assert option("--if-none-match") == "*"
    assert option("--content-type") == "application/json"
    assert option("--metadata") == (
        f"policy-id=checkout-api,policy-version=1.0.1,sha256={digest},format=policy/v1"
    )
    try:
        with stored.open("xb") as file:
            file.write(Path(option("--body")).read_bytes())
    except FileExistsError:
        sys.exit(1)
elif "get-object" in args:
    assert option("--profile") == "fixture-reader"
    size = stored.stat().st_size
    assert option("--range") == f"bytes=0-{size}"
    Path(args[-1]).write_bytes(stored.read_bytes())
    reported_size = size + int(os.environ.get("FIXTURE_POLICY_RANGE_ERROR", "0"))
    print(f"bytes 0-{size - 1}/{reported_size}", "application/json", "checkout-api", "1.0.1",
          digest, "policy/v1", sep=chr(9))
else:
    sys.exit(2)
""",
        encoding="utf-8",
    )
    aws.chmod(0o700)
    return os.pathsep.join((str(tools), path))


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
            bootstrap = Path(env["CHECKOUT_SUBSTRATE_EVIDENCE"]) / "bootstrapped.json"
            bootstrap.chmod(0o600)
            env |= local_create_tools(private, Path(env["CHECKOUT_KUBECONFIG"]), path)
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
                "CHECKOUT_ARGO_BOOTSTRAP_RECEIPT": str(bootstrap),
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

    def selection(self, private, env, lock_path, pass_name, *, observed_policy=None):
        selected = json.loads(lock_path.read_bytes())["deployment"]
        revision = selected["revision"]
        bundle = selected["runtimeBundle"]["path"]
        policy_raw = object_at(
            Path(env["K8S_ROOT"]), f"{revision}:{bundle}/policies/checkout-smoke.json"
        )
        policy = json.loads(policy_raw)
        policy_path = observed_policy or private / f"{pass_name}-policy.json"
        if observed_policy is None:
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
        admission = private / f"{pass_name}-admission.json"
        actors = {
            "ciSubject": CI_CLAIMS["sub"],
            "ciClientId": CI_CLAIMS["azp"],
            "serviceIssuer": "urn:fixture:services",
            "serviceId": "checkout-service",
        }
        selection = identity | {
            "deploymentLockSha256": sha(lock_path.read_bytes()),
            "controlPlaneApplicationUID": APP_UID,
            **actors,
        }
        admission_sha = write_private(
            admission,
            json_bytes(
                selection
                | serving_identity(revision)
                | {
                    "packageRevision": revision,
                    "ciIssuer": CI_ISSUER,
                    "owner": CONTROL_PLANE_OWNER,
                    "configSha256": sha(f"fixture admission configuration {revision}".encode()),
                    "policy": {
                        "id": policy["metadata"]["name"],
                        "version": policy["metadata"]["version"],
                        "sha256": sha(policy_raw),
                    },
                }
            ),
        )
        write_private(
            approval,
            json_bytes(
                selection
                | {
                    "workloadCheckpointSha256": sha(workload_raw),
                    "policyReadReceiptSha256": receipt_sha,
                    "owner": "operations-owner",
                    "controlPlaneOwner": CONTROL_PLANE_OWNER,
                    "servingAdmissionReceiptSha256": admission_sha,
                }
            ),
        )
        return env | {
            "CHECKOUT_RUN_ATTEMPT": str(private / f"{pass_name}-attempt"),
            "CHECKOUT_RUN_LOCK": str(lock_path),
            "CHECKOUT_RUN_APPROVAL": str(approval),
            "CHECKOUT_SERVING_ADMISSION_RECEIPT": str(admission),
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

    def read_second_policy_from_fixture_store(self, private, env, checkout, lock):
        selection = json.loads(lock.read_bytes())["deployment"]
        revision = selection["revision"]
        bundle = selection["runtimeBundle"]["path"]
        policy = object_at(checkout, f"{revision}:{bundle}/policies/checkout-smoke.json")
        observed = private / "second-stored-policy.json"
        staged = private / "second-reviewed-policy.json"
        stored = private / "fixture-policy-object.json"
        scope = env | {
            "PATH": fixture_policy_storage(private, env["PATH"]),
            "K8S_ROOT": str(checkout),
            "CHECKOUT_NEXT_POLICY_REVISION": revision,
            "CHECKOUT_NEXT_POLICY_BUNDLE": bundle,
            "CHECKOUT_NEXT_POLICY_VERSION": "1.0.1",
            "CHECKOUT_NEXT_POLICY_SHA256": sha(policy),
            "CHECKOUT_NEXT_POLICY_SIZE": str(len(policy)),
            "CHECKOUT_NEXT_POLICY_SOURCE": str(staged),
            "CHECKOUT_NEXT_POLICY_PUBLISHER": "fixture-publisher",
            "CHECKOUT_NEXT_POLICY_READER": "fixture-reader",
            "CHECKOUT_REVIEW_DIR": str(private),
            "CHECKOUT_POLICY_BYTES": str(observed),
            "CHECKOUT_STORE_ENDPOINT": "http://fixture.invalid",
            "FIXTURE_POLICY_OBJECT": str(stored),
        }
        [stage, publish, read] = [
            block
            for block in book_blocks("bash")
            if any(
                marker in block
                for marker in (
                    'ln -T -- "$temporary/reviewed.json" "$CHECKOUT_NEXT_POLICY_SOURCE"',
                    '--profile "$CHECKOUT_NEXT_POLICY_PUBLISHER"',
                    '--profile "$CHECKOUT_NEXT_POLICY_READER"',
                )
            )
        ]
        for command in (stage, publish):
            result = run_bash(command, ROOT, **scope)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(run_bash(publish, ROOT, **scope).returncode, 0)
        self.assertEqual(stored.read_bytes(), policy)
        wrong_range = run_bash(read, ROOT, **(scope | {"FIXTURE_POLICY_RANGE_ERROR": "1"}))
        self.assertNotEqual(wrong_range.returncode, 0)
        self.assertFalse(observed.exists())
        result = run_bash(read, ROOT, **scope)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(observed.read_bytes(), policy)
        return observed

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

    def test_preview_refuses_oversized_or_special_deployment_lock(self):
        with tempfile.TemporaryDirectory() as temporary:
            private = Path(temporary)
            lock_path, approval = private / "lock.json", private / "approval.json"
            oversized = LOCK.read_bytes().ljust(1 << 20, b" ")
            write_private(lock_path, oversized)
            write_private(approval, json_bytes({"deploymentLockSha256": sha(oversized)}))
            special = private / "lock-pipe"
            os.mkfifo(special, 0o600)
            env = dict.fromkeys(
                (
                    "CHECKOUT_BINDING",
                    "CHECKOUT_WORKLOAD_CHECKPOINT",
                    "K8S_ROOT",
                    "CONTRACTS_ROOT",
                    "CHECKOUT_POLICY_BYTES",
                    "CHECKOUT_POLICY_RECEIPT",
                ),
                str(private / "unused"),
            ) | {
                "ENV_REVISION": git(ROOT, "rev-parse", "HEAD"),
                "CHECKOUT_RUN_APPROVAL": str(approval),
            }
            for path in (lock_path, special):
                with self.subTest(path=path.name):
                    result = run_command("preview", env | {"CHECKOUT_RUN_LOCK": str(path)})
                    self.assertStopped(result, "Missing or invalid Deployment Lock")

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

            receipt = journey.correlate_attempt(journey.pending.read_bytes())
            run_id = receipt["runId"]
            receipt_file = attempt.parent / "owner-confirmation.json"
            for field, foreign in (("ciClientId", "foreign-client"), ("owner", "foreign-owner")):
                write_private(receipt_file, json_bytes({**receipt, field: foreign}))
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
                {"attempt.json", "original-attempt.json", "run.json"},
            )
            for mode, reason in (
                ("interrupted", "Console read response was truncated"),
                ("oversized", "Console read exceeds its size bound"),
                ("changed-bytes", "Original report response headers differ"),
                ("incorrect-registration", "Report bytes differ from the authenticated"),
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

            stable = {path.name: path.read_bytes() for path in attempt.iterdir()}
            journey.mode = "new-ui"
            self.assertEqual(self.success("resume", env), approved)
            self.assertEqual({path.name: path.read_bytes() for path in attempt.iterdir()}, stable)

    def test_polling_reports_progress_without_contaminating_the_result(self):
        with self.fixture() as (env, journey, _, _):
            journey.pending = Path(env["CHECKOUT_RUN_ATTEMPT"]) / "attempt.json"
            self.success("submit", env)
            journey.mode = "active-once"
            result = run_command("resume", env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("REPORTING", result.stderr)
            self.assertEqual(json.loads(result.stdout)["status"], "verified")

    def test_submit_checks_approved_docker_and_kind_before_post(self):
        with self.fixture() as (env, journey, _, _):
            attempt = Path(env["CHECKOUT_RUN_ATTEMPT"])
            journey.pending = attempt / "attempt.json"
            wrong_kind = attempt.parent / "wrong-kind-endpoint.json"
            config = json.loads(Path(env["FIXTURE_KIND_KUBECONFIG"]).read_bytes())
            config["clusters"][0]["cluster"]["server"] = "https://127.0.0.1:42"
            write_private(wrong_kind, json_bytes(config))
            for overrides, refusal in (
                ({"FIXTURE_DOCKER_DAEMON": "different-daemon"}, "approved Docker daemon"),
                ({"FIXTURE_KIND_KUBECONFIG": str(wrong_kind)}, "approved API endpoint or CA"),
            ):
                with self.subTest(refusal=refusal):
                    self.assertStopped(run_command("submit", env | overrides), refusal)
                    self.assertFalse(attempt.exists())
                    self.assertEqual(journey.calls, [])

    def test_submit_refuses_a_serving_deployment_other_than_the_owners_observation(self):
        with self.fixture() as (env, journey, _, responses):
            attempt = Path(env["CHECKOUT_RUN_ATTEMPT"])
            journey.pending = attempt / "attempt.json"
            _, deployment = responses[DEPLOYMENT_PATH]
            deployment["metadata"]["generation"] += 1
            deployment["status"]["observedGeneration"] += 1
            self.assertStopped(run_command("submit", env), "serving admission observation")
            self.assertFalse(attempt.exists())
            self.assertEqual(journey.calls, [])
            deployment["metadata"]["generation"] -= 1
            deployment["status"]["observedGeneration"] -= 1

            _, pods = responses[POD_INVENTORY]
            pods["items"][0]["status"]["containerStatuses"][0]["containerID"] = (
                "containerd://" + "c" * 64
            )
            self.assertStopped(run_command("submit", env), "serving admission observation")
            self.assertFalse(attempt.exists())
            self.assertEqual(journey.calls, [])

    def test_submit_refuses_observation_of_a_foreign_service_tuple(self):
        with self.fixture() as (env, journey, kube_requests, _):
            attempt = Path(env["CHECKOUT_RUN_ATTEMPT"])
            journey.pending = attempt / "attempt.json"
            observation = Path(env["CHECKOUT_SERVING_ADMISSION_RECEIPT"])
            owner_report = json.loads(observation.read_bytes())
            digest = write_private(
                observation, json_bytes(owner_report | {"serviceId": "foreign-service"})
            )
            approval = Path(env["CHECKOUT_RUN_APPROVAL"])
            decision = json.loads(approval.read_bytes())
            write_private(
                approval, json_bytes(decision | {"servingAdmissionReceiptSha256": digest})
            )
            self.assertStopped(run_command("submit", env), "serving admission observation")
            self.assertFalse(attempt.exists())
            self.assertEqual(journey.calls, [])
            self.assertTrue(all("/secrets" not in request.path for request in kube_requests))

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
            observed = self.read_second_policy_from_fixture_store(
                first.parent, baseline, checkout, lock
            )
            second = self.selection(
                first.parent,
                baseline | {"K8S_ROOT": str(checkout)},
                lock,
                "second",
                observed_policy=observed,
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
            self.assertNotEqual(original["report"]["id"], updated["report"]["id"])
            self.assertNotEqual(original["report"]["sha256"], updated["report"]["sha256"])
            self.assertNotEqual(original["policy"]["sha256"], updated["policy"]["sha256"])
            after = len(journey.calls)
            self.assertEqual(self.success("resume", baseline), original)
            self.assertEqual(len(journey.calls[after:]), 3)
            self.assertTrue(all(method == "GET" for method, _ in journey.calls[after:]))
            self.assertEqual({path.name: path.read_bytes() for path in first.iterdir()}, preserved)
            self.assertEqual([method for method, _ in journey.calls].count("POST"), 2)

    def test_second_policy_refuses_package_with_unapproved_runtime_inputs(self):
        with self.fixture() as (baseline, journey, kube_requests, _):
            root = Path(baseline["CHECKOUT_RUN_ATTEMPT"]).parent
            for defect, refusal in (
                ("runtime", "differs from reviewed runtime policy"),
                ("configmap", "ConfigMap identity differs from reviewed bytes"),
                ("provenance", "Git could not inspect the pinned deployment revision"),
            ):
                with self.subTest(defect=defect):
                    folder = root / defect
                    folder.mkdir(mode=0o700)
                    checkout, lock = second_package(
                        folder, Path(baseline["K8S_ROOT"]), defect=defect
                    )
                    second = self.selection(
                        folder, baseline | {"K8S_ROOT": str(checkout)}, lock, "second"
                    )
                    self.assertStopped(run_command("preview", second), refusal)
            self.assertEqual(journey.calls, [])
            self.assertEqual(kube_requests, [])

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
