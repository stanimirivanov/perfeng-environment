"""Exercise the named install checkpoint commands copied from the guide."""

import base64
import hashlib
import json
import os
import shutil
import ssl
import subprocess
import tempfile
import unittest
from collections.abc import Callable
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

from tests.named_checkout_book import LOCK, ROOT, book_blocks, git, run_bash
from tests.named_checkout_kube_api import NAMESPACE, UID, FixtureResponses, Request, kubernetes_api

REGISTRATION = "perfeng/checkout-439"
CLUSTER = "perfeng-checkout-439"
CONTEXT = f"kind-{CLUSTER}"
PROFILE = "kind-perfeng-checkout"
PROVIDER = "e0d3cfa938b0d408e149345185582f811c57ec90"
PACKAGING = "8678185529e58226663d6d253b19c9423fed6e4e"
PROVENANCE = "4bea55410b473524f842d55ba3944c484a935f39"
FINGERPRINT = "a5fb296614ad57a19598edbbae0c8754d69d1094ca89f1d1ffa46cf6d6ee585d"
LOCK_SHA = "3d794dfc4a23a64b03a3cb07b7de1025b70bafa70f53e62a56f2a7694c866a69"
REPO_SERVER_DEPLOYMENT_UID = "7915d032-4155-4db4-bf8a-12dd56f3b5f8"
REPO_SERVER = {
    "deploymentUID": REPO_SERVER_DEPLOYMENT_UID,
    "deploymentGeneration": 1,
    "podUID": "40dee58b-cfbd-4674-89bb-66db69754fa9",
    "containerID": f"containerd://{'a' * 64}",
}
RECEIPTS = {
    "infrastructureQualification": "substrate-qualification.json",
    "infrastructureArgoBootstrap": "bootstrapped.json",
    "argoSourceAccess": "argo-source-access.json",
}
NODES = "/api/v1/nodes"
ARGO_NAMESPACE = "/api/v1/namespaces/argocd"
ARGO_DEPLOYMENTS = "/apis/apps/v1/namespaces/argocd/deployments"
ARGO_STATEFULSET = "/apis/apps/v1/namespaces/argocd/statefulsets/argocd-application-controller"
ARGO_PODS = f"{ARGO_NAMESPACE}/pods"
REPO_PODS = (ARGO_PODS, "app.kubernetes.io/name=argocd-repo-server")
REPO_REPLICA_SET = "argocd-repo-server-1234567"
REPO_REPLICA_PATH = f"/apis/apps/v1/namespaces/argocd/replicasets/{REPO_REPLICA_SET}"
FIXTURE_TOKEN = "fixture-private-token"


def kube_object(kind: str, name: str, **fields) -> dict:
    return {"apiVersion": "v1", "kind": kind, "metadata": {"name": name}, **fields}


def substrate_responses() -> FixtureResponses:
    ready = [{"type": "Ready", "status": "True"}]
    nodes = []
    for suffix, role, workload in (
        ("control-plane", "control-plane", "control-plane"),
        ("worker", "worker", "performance-generator"),
        ("worker2", "worker", "sut"),
    ):
        labels = {
            "workload": workload,
            "k8s-infrastructure.io/consumer": "perfeng-checkout",
            "k8s-infrastructure.io/role": role,
        }
        if role == "control-plane":
            labels["node-role.kubernetes.io/control-plane"] = ""
        else:
            labels["perfeng.io/node-type"] = "generator" if suffix == "worker" else "sut"
        node = kube_object(
            "Node",
            f"{CLUSTER}-{suffix}",
            status={
                "conditions": ready,
                "addresses": [
                    {
                        "type": "InternalIP",
                        "address": {
                            "control-plane": "172.20.0.2",
                            "worker": "172.20.0.3",
                            "worker2": "172.20.0.4",
                        }[suffix],
                    },
                ],
                "nodeInfo": {
                    "operatingSystem": "linux",
                    "architecture": "amd64",
                    "kubeletVersion": "v1.35.0",
                },
            },
        )
        node["metadata"]["labels"] = labels
        nodes.append(node)

    argocd = kube_object("Namespace", "argocd")
    argocd["metadata"]["labels"] = {
        "app.kubernetes.io/name": "argocd",
        "app.kubernetes.io/managed-by": "k8s-infrastructure",
        "app.kubernetes.io/part-of": "kubernetes-substrate",
        "infra.k8s-infrastructure.io/owner": "registered-kind-argocd",
    }
    responses: FixtureResponses = {
        "/readyz": (200, "ok"),
        NODES: (200, {"apiVersion": "v1", "kind": "NodeList", "items": nodes}),
        ARGO_NAMESPACE: (200, argocd),
        **{f"{NODES}/{node['metadata']['name']}": (200, node) for node in nodes},
    }
    status = {
        "observedGeneration": 1,
        "replicas": 1,
        "updatedReplicas": 1,
        "readyReplicas": 1,
        "availableReplicas": 1,
    }
    for name in (
        "argocd-applicationset-controller",
        "argocd-dex-server",
        "argocd-notifications-controller",
        "argocd-redis",
        "argocd-repo-server",
        "argocd-server",
        "argocd-application-controller",
    ):
        deployment = name != "argocd-application-controller"
        path = f"{ARGO_DEPLOYMENTS}/{name}" if deployment else ARGO_STATEFULSET
        item = kube_object(
            "Deployment" if deployment else "StatefulSet",
            name,
            spec={"replicas": 1},
            status=status.copy(),
        )
        item["apiVersion"] = "apps/v1"
        item["metadata"].update(
            namespace="argocd", generation=1, labels=argocd["metadata"]["labels"]
        )
        if name == "argocd-repo-server":
            item["metadata"]["uid"] = REPO_SERVER["deploymentUID"]
        if not deployment:
            item["status"].update(currentRevision="current", updateRevision="current")
        responses[path] = (200, item)

    def owner(kind: str, name: str, uid: str) -> dict:
        return {"apiVersion": "apps/v1", "kind": kind, "name": name, "uid": uid, "controller": True}

    replica_uid = "361f332b-a7c9-430f-ad92-ac6c90da7224"
    replica = kube_object("ReplicaSet", REPO_REPLICA_SET)
    replica["apiVersion"] = "apps/v1"
    replica["metadata"].update(
        namespace="argocd",
        uid=replica_uid,
        ownerReferences=[owner("Deployment", "argocd-repo-server", REPO_SERVER_DEPLOYMENT_UID)],
    )
    pod = kube_object(
        "Pod",
        f"{REPO_REPLICA_SET}-fixture",
        status={
            "conditions": ready,
            "phase": "Running",
            "containerStatuses": [
                {
                    "name": "argocd-repo-server",
                    "ready": True,
                    "containerID": REPO_SERVER["containerID"],
                }
            ],
        },
    )
    pod["metadata"].update(
        namespace="argocd",
        uid=REPO_SERVER["podUID"],
        labels={"app.kubernetes.io/name": "argocd-repo-server"},
        ownerReferences=[owner("ReplicaSet", REPO_REPLICA_SET, replica_uid)],
    )
    responses[REPO_REPLICA_PATH] = (200, replica)
    unrelated = kube_object("Pod", "argocd-server-fixture")
    unrelated["metadata"]["labels"] = {"app.kubernetes.io/name": "argocd-server"}
    pod_list = {"apiVersion": "v1", "kind": "PodList", "items": [pod]}
    responses[REPO_PODS] = (200, pod_list)
    responses[ARGO_PODS] = (200, pod_list | {"items": [pod, unrelated]})
    return responses


def substrate_command(marker: str = "", *, preview: bool = False) -> str:
    [command] = [
        block
        for block in book_blocks("bash")
        if "-m scripts.named_install --stage substrate" in block
        and marker in block
        and ("--execute" not in block) == preview
    ]
    return command


def write_json(path: Path, value: dict) -> str:
    raw = json.dumps(value, sort_keys=True).encode("utf-8") + b"\n"
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def approved_inputs(private: Path, endpoint: str) -> dict[str, str]:
    revision = git(ROOT, "rev-parse", "HEAD")
    environment = "https://github.com/stanimirivanov/perfeng-environment.git"
    sources = [
        {"repoURL": environment, "revision": pin}
        for pin in (
            revision,
            "8a61a8e02733dc90214bc94eca9de36f7862a3ae",
            "d61a0724bbd682a790c49a80ed1392821ecdca6a",
        )
    ] + [{"repoURL": "https://github.com/stanimirivanov/perfeng-k8s.git", "revision": PACKAGING}]
    binding = {
        "schemaVersion": 1,
        "environmentRevision": revision,
        "deploymentLockSha256": LOCK_SHA,
        "profileFingerprint": FINGERPRINT,
        "clusterName": CLUSTER,
        "clusterUID": UID,
        "apiServer": endpoint,
    }
    evidence = private / "evidence"
    evidence.mkdir()
    qualification = {
        "target": {"registration": REGISTRATION, "clusterName": CLUSTER, "kubeSystemUid": UID},
        "profile": PROFILE,
        "providerRevision": PROVIDER,
        "context": CONTEXT,
        "consumer": "perfeng-checkout",
        "httpsPort": 18459,
        "outcome": "qualified",
        "capabilities": {
            "network": {
                "clusterDNS": True,
                "crossNamespacePolicy": True,
                "qualificationGatewayRemoved": True,
                "listener": {"privateAddress": "172.20.0.4"},
            },
            "storage": {
                "serviceDNS": True,
                "persistentReadWrite": True,
                "claimPhase": "Bound",
                "storageClass": "standard",
            },
        },
        "privateAccess": {"kubeconfigPath": "/private/fixture-private-path"},
    }
    bootstrapped = {
        "schemaVersion": 1,
        "target": REGISTRATION,
        "profile": PROFILE,
        "environmentRevision": revision,
        "providerRevision": PROVIDER,
        "daemonId": "fixture-private-daemon",
        "kubeSystemUid": UID,
        "manifestSha256": "9" * 64,
        "controllerRollouts": 7,
        "emptyServerSideDiff": True,
    }
    source_access = {
        "schemaVersion": 1,
        "target": REGISTRATION,
        "environmentRevision": revision,
        "deploymentLockSha256": LOCK_SHA,
        "profileFingerprint": FINGERPRINT,
        "clusterUID": UID,
        "repoServer": REPO_SERVER,
        "sources": sources,
        "outcome": "verified",
    }
    binding["receiptSha256"] = {
        kind: write_json(evidence / file, document)
        for (kind, file), document in zip(
            RECEIPTS.items(), (qualification, bootstrapped, source_access), strict=True
        )
    }
    binding_path = private / "binding.json"
    write_json(binding_path, binding)
    return {
        "ENV_REVISION": revision,
        "CHECKOUT_BINDING": str(binding_path),
        "CHECKOUT_SUBSTRATE_EVIDENCE": str(evidence),
    }


class NamedInstallBookTests(unittest.TestCase):
    @contextmanager
    def fixture(
        self,
        *,
        redirects: dict[str, str] | None = None,
        mutual_tls: bool = False,
        uncertain_create: bool = False,
        before_job_create: Callable[[dict], None] | None = None,
        before_get: Callable[[Request], None] | None = None,
    ):
        if not shutil.which("openssl"):
            reason = "named install requires OpenSSL for fixture-owned HTTPS"
            if os.environ.get("PERFENG_REQUIRE_NAMED_CHECKOUT_PREFLIGHT") == "1":
                self.fail(reason)
            self.skipTest(reason)
        sources = self.pinned_sources()
        with tempfile.TemporaryDirectory() as temporary:
            private = Path(temporary)
            cert, key = private / "cert.pem", private / "key.pem"
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-days",
                    "1",
                    "-subj",
                    "/CN=named-install-fixture",
                    "-addext",
                    "subjectAltName=IP:127.0.0.1",
                    "-out",
                    cert,
                    "-keyout",
                    key,
                ],
                capture_output=True,
                check=True,
                timeout=15,
            )
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(cert, key)
            ca = base64.b64encode(cert.read_bytes()).decode("ascii")
            user = {"token": FIXTURE_TOKEN}
            if mutual_tls:
                tls.load_verify_locations(cafile=cert)
                tls.verify_mode = ssl.CERT_REQUIRED
                user = {
                    "client-certificate-data": ca,
                    "client-key-data": base64.b64encode(key.read_bytes()).decode("ascii"),
                }
            responses = substrate_responses()
            with kubernetes_api(
                tls=tls,
                responses=responses,
                uncertain_create=uncertain_create,
                before_job_create=before_job_create,
                before_get=before_get,
                redirects=redirects,
                expected_bearer=None if mutual_tls else FIXTURE_TOKEN,
            ) as (endpoint, requests):
                kubeconfig = private / "dedicated.json"
                write_json(
                    kubeconfig,
                    {
                        "apiVersion": "v1",
                        "kind": "Config",
                        "current-context": "ambient",
                        "clusters": [
                            {
                                "name": CONTEXT,
                                "cluster": {"server": endpoint, "certificate-authority-data": ca},
                            }
                        ],
                        "contexts": [
                            {"name": CONTEXT, "context": {"cluster": CONTEXT, "user": "fixture"}}
                        ],
                        "users": [{"name": "fixture", "user": user}],
                    },
                )
                env = (
                    approved_inputs(private, endpoint)
                    | sources
                    | {
                        "CHECKOUT_KUBECONFIG": str(kubeconfig),
                        "CHECKOUT_FIRST_CHECKPOINT": str(private / "first.json"),
                    }
                )
                yield private, env, requests, responses

    def pinned_sources(self) -> dict[str, str]:
        roots = {
            "K8S_ROOT": ("perfeng-k8s", (PACKAGING, PROVENANCE)),
            "INFRASTRUCTURE_ROOT": ("k8s-infrastructure", (PROVIDER,)),
        }
        variables = {}
        for variable, (directory, revisions) in roots.items():
            root = os.environ.get(
                f"PERFENG_NAMED_CHECKOUT_{variable}", str(ROOT.parent / directory)
            )
            for revision in revisions:
                result = subprocess.run(
                    ["git", "-C", root, "cat-file", "-e", f"{revision}^{{commit}}"],
                    capture_output=True,
                    timeout=10,
                )
                if result.returncode:
                    reason = f"named install requires staged source {directory} at {revision}"
                    if os.environ.get("PERFENG_REQUIRE_NAMED_CHECKOUT_PREFLIGHT") == "1":
                        self.fail(reason)
                    self.skipTest(reason)
            variables[variable] = root
        return variables

    def test_preview_refuses_unapproved_environment_revision_before_reading_other_inputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            absent = str(Path(temporary) / "absent")
            result = run_bash(
                substrate_command(preview=True),
                ROOT,
                ENV_REVISION="a" * 40,
                CHECKOUT_BINDING=absent,
                CHECKOUT_SUBSTRATE_EVIDENCE=absent,
                K8S_ROOT=absent,
                INFRASTRUCTURE_ROOT=absent,
            )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("HEAD differs from the approved Environment revision", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_preview_validates_the_handoff_offline_without_creating_a_checkpoint(self):
        sources = self.pinned_sources()
        with tempfile.TemporaryDirectory() as temporary:
            private = Path(temporary)
            env = approved_inputs(private, "https://127.0.0.1:12345") | sources
            files = sorted(private.rglob("*.json"))
            before = {path: path.read_bytes() for path in files}
            result = run_bash(substrate_command(preview=True), ROOT, **env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                json.loads(result.stdout),
                {
                    "schemaVersion": 1,
                    "stage": "substrate",
                    "status": "preview",
                    "environmentRevision": env["ENV_REVISION"],
                    "deploymentLockSha256": LOCK_SHA,
                },
            )
            self.assertEqual(sorted(private.rglob("*.json")), files)
            self.assertEqual({path: path.read_bytes() for path in files}, before)

    def test_preview_inspects_the_pinned_git_commit_when_a_local_replacement_exists(self):
        sources = self.pinned_sources()
        with tempfile.TemporaryDirectory() as temporary:
            private = Path(temporary)
            original = Path(sources["K8S_ROOT"])
            checkout = private / "packaging"
            git(
                original,
                "clone",
                "--quiet",
                "--shared",
                "--no-checkout",
                str(original),
                str(checkout),
            )
            git(
                checkout,
                "remote",
                "set-url",
                "origin",
                git(original, "remote", "get-url", "origin"),
            )
            replacement = git(
                checkout,
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit-tree",
                git(checkout, "write-tree"),
                "-m",
                "Empty fixture replacement",
            )
            git(checkout, "replace", PACKAGING, replacement)
            env = approved_inputs(private, "https://127.0.0.1:12345") | sources
            env["K8S_ROOT"] = str(checkout)
            result = run_bash(substrate_command(preview=True), ROOT, **env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["status"], "preview")

    def test_book_refuses_wrong_api_endpoint_before_any_cluster_request(self):
        with self.fixture() as (_, env, requests, _):
            path = Path(env["CHECKOUT_KUBECONFIG"])
            kubeconfig = json.loads(path.read_bytes())
            kubeconfig["clusters"][0]["cluster"]["server"] += "/wrong"
            write_json(path, kubeconfig)
            result = run_bash(substrate_command("CHECKOUT_FIRST_CHECKPOINT"), ROOT, **env)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("different API endpoint", result.stderr)
            self.assertNotIn("fixture-private-token", result.stderr)
            self.assertFalse(Path(env["CHECKOUT_FIRST_CHECKPOINT"]).exists())
            self.assertEqual(requests, [])

    def test_book_refuses_redirects_without_a_followup_cluster_request(self):
        with self.fixture(redirects={NAMESPACE: "/unexpected-redirect-destination"}) as (
            _,
            env,
            requests,
            _,
        ):
            result = run_bash(substrate_command("CHECKOUT_FIRST_CHECKPOINT"), ROOT, **env)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Cannot read kube-system identity", result.stderr)
            self.assertNotIn("fixture-private-token", result.stderr)
            self.assertFalse(Path(env["CHECKOUT_FIRST_CHECKPOINT"]).exists())
            self.assertEqual([request.path for request in requests], [NAMESPACE])

    def test_book_refuses_an_oversized_kubernetes_response(self):
        with self.fixture() as (_, env, requests, responses):
            responses["/readyz"] = (200, "ok" + " " * (1024 * 1024))
            result = run_bash(substrate_command("CHECKOUT_FIRST_CHECKPOINT"), ROOT, **env)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(
                "Kubernetes response for Kubernetes API readiness exceeds the size limit",
                result.stderr,
            )
            self.assertFalse(Path(env["CHECKOUT_FIRST_CHECKPOINT"]).exists())
            self.assertEqual([request.path for request in requests], [NAMESPACE, "/readyz"])

    def test_book_accepts_the_embedded_client_certificate_and_key(self):
        with self.fixture(mutual_tls=True) as (_, env, requests, _):
            result = run_bash(substrate_command("CHECKOUT_FIRST_CHECKPOINT"), ROOT, **env)
            self.assertEqual(result.returncode, 0, result.stderr)
            checkpoint = json.loads(Path(env["CHECKOUT_FIRST_CHECKPOINT"]).read_bytes())
            self.assertEqual(checkpoint["status"], "completed")
            self.assertTrue(requests)

    def test_book_saves_the_first_completed_checkpoint_using_only_bounded_target_reads(self):
        with self.fixture() as (_, env, requests, _):
            result = run_bash(substrate_command("CHECKOUT_FIRST_CHECKPOINT"), ROOT, **env)
            self.assertEqual(result.returncode, 0, result.stderr)
            record_path = Path(env["CHECKOUT_FIRST_CHECKPOINT"])
            raw = record_path.read_bytes()
            self.assertEqual(record_path.stat().st_mode & 0o777, 0o600)
            checkpoint = json.loads(raw)
            self.assertEqual(checkpoint["schemaVersion"], 1)
            self.assertEqual(checkpoint["stage"], "substrate")
            self.assertEqual(checkpoint["status"], "completed")
            self.assertEqual(checkpoint["environmentRevision"], env["ENV_REVISION"])
            self.assertEqual(checkpoint["deploymentLockSha256"], LOCK_SHA)
            self.assertEqual(checkpoint["clusterUID"], UID)
            self.assertEqual(checkpoint["lastVerifiedStep"], "argo-source-access")
            self.assertEqual(checkpoint["expectedResult"], "substrate-ready-for-root-activation")
            binding = json.loads(Path(env["CHECKOUT_BINDING"]).read_bytes())
            self.assertEqual(checkpoint["receiptSha256"], binding["receiptSha256"])
            for value in (b"fixture-private", b"certificate-authority-data", b"containerd://"):
                self.assertNotIn(value, raw)
            self.assertEqual({request.method for request in requests}, {"GET"})
            self.assertEqual(requests[0].path, NAMESPACE)
            self.assertIn(NODES, [request.path for request in requests])
            [pod_request] = [request for request in requests if request.path == ARGO_PODS]
            self.assertEqual(pod_request.query, {"labelSelector": [REPO_PODS[1]]})
            self.assertIn(REPO_REPLICA_PATH, [request.path for request in requests])
            self.assertTrue(all("secret" not in request.path for request in requests))

    def test_book_resume_rechecks_live_substrate_and_preserves_the_prior_record(self):
        with self.fixture() as (private, env, requests, _):
            initial = run_bash(substrate_command("CHECKOUT_FIRST_CHECKPOINT"), ROOT, **env)
            self.assertEqual(initial.returncode, 0, initial.stderr)
            first = Path(env["CHECKOUT_FIRST_CHECKPOINT"])
            before = first.read_bytes()
            first_requests = list(requests)
            requests.clear()

            next_path = private / "next.json"
            env |= {
                "CHECKOUT_PRIOR_CHECKPOINT": str(first),
                "CHECKOUT_NEXT_CHECKPOINT": str(next_path),
            }
            resume = run_bash(substrate_command("--prior-checkpoint"), ROOT, **env)
            self.assertEqual(resume.returncode, 0, resume.stderr)
            self.assertEqual(first.read_bytes(), before)
            self.assertEqual(json.loads(next_path.read_bytes()), json.loads(before))
            self.assertEqual(requests, first_requests)

            requests.clear()
            preview = run_bash(substrate_command(preview=True), ROOT, **env)
            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertEqual(json.loads(preview.stdout)["status"], "preview")
            self.assertEqual(requests, [])

    def test_book_refuses_a_mismatched_prior_checkpoint_locally(self):
        with self.fixture() as (private, env, requests, _):
            first = run_bash(substrate_command("CHECKOUT_FIRST_CHECKPOINT"), ROOT, **env)
            self.assertEqual(first.returncode, 0, first.stderr)
            saved = Path(env["CHECKOUT_FIRST_CHECKPOINT"])
            prior = private / "unapproved.json"
            recorded = json.loads(saved.read_bytes())
            recorded["clusterUID"] = "de639471-69c2-425f-a676-dc45a637fdab"
            write_json(prior, recorded)
            prior_bytes = prior.read_bytes()
            next_path = private / "new.json"
            env |= {
                "CHECKOUT_PRIOR_CHECKPOINT": str(prior),
                "CHECKOUT_NEXT_CHECKPOINT": str(next_path),
            }
            requests.clear()
            for command in (
                substrate_command(preview=True),
                substrate_command("--prior-checkpoint"),
            ):
                result = run_bash(command, ROOT, **env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Prior Named Install Checkpoint differs", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(requests, [])
                self.assertEqual(prior.read_bytes(), prior_bytes)
                self.assertFalse(next_path.exists())

    def test_book_capture_refuses_to_replace_an_existing_record(self):
        with self.fixture() as (_, env, requests, _):
            path = Path(env["CHECKOUT_FIRST_CHECKPOINT"])
            retained = b"private existing evidence\n"
            path.write_bytes(retained)
            result = run_bash(substrate_command("CHECKOUT_FIRST_CHECKPOINT"), ROOT, **env)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(path.read_bytes(), retained)
            self.assertEqual(list(path.parent.glob(".substrate.*")), [])
            self.assertEqual({request.method for request in requests}, {"GET"})

    def test_book_refuses_unapproved_local_inputs_before_cluster_contact(self):
        cases = (
            ("binding", "Checkout binding differs from the reviewed revision, lock or profile"),
            ("missing", "Missing or invalid substrate-qualification.json"),
            (
                "altered",
                "substrate-qualification.json bytes differ from the approved receipt digest",
            ),
            (
                "storage",
                "Infrastructure storage evidence does not establish DNS and storage qualification",
            ),
            ("bootstrap", "Infrastructure Argo CD bootstrap differs from the approved target"),
            ("source", "Argo CD source access does not cover the exact pinned sources"),
            ("unverified_source", "Argo CD source access was not verified for this binding"),
        )
        with self.fixture() as (_, env, requests, _):
            evidence = Path(env["CHECKOUT_SUBSTRATE_EVIDENCE"])
            binding_path = Path(env["CHECKOUT_BINDING"])
            files = [binding_path, *(evidence / name for name in RECEIPTS.values())]
            originals = {path: path.read_bytes() for path in files}
            for case, message in cases:
                with self.subTest(case=case):
                    binding = json.loads(originals[binding_path])
                    qualification = evidence / RECEIPTS["infrastructureQualification"]
                    if case == "binding":
                        binding["profileFingerprint"] = "0" * 64
                    elif case == "missing":
                        qualification.unlink()
                    elif case == "altered":
                        qualification.write_bytes(originals[qualification] + b"\n")
                    elif case == "storage":
                        receipt = json.loads(originals[qualification])
                        receipt["capabilities"]["storage"]["persistentReadWrite"] = False
                        binding["receiptSha256"]["infrastructureQualification"] = write_json(
                            qualification, receipt
                        )
                    elif case == "bootstrap":
                        path = evidence / RECEIPTS["infrastructureArgoBootstrap"]
                        receipt = json.loads(originals[path])
                        receipt["kubeSystemUid"] = "de639471-69c2-425f-a676-dc45a637fdab"
                        binding["receiptSha256"]["infrastructureArgoBootstrap"] = write_json(
                            path, receipt
                        )
                    else:
                        path = evidence / RECEIPTS["argoSourceAccess"]
                        receipt = json.loads(originals[path])
                        if case == "source":
                            receipt["sources"][0]["revision"] = "0" * 40
                        else:
                            receipt["outcome"] = "failed"
                        binding["receiptSha256"]["argoSourceAccess"] = write_json(path, receipt)
                    write_json(binding_path, binding)

                    result = run_bash(substrate_command("CHECKOUT_FIRST_CHECKPOINT"), ROOT, **env)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(message, result.stderr)
                    self.assertNotIn("fixture-private", result.stderr)
                    self.assertFalse(Path(env["CHECKOUT_FIRST_CHECKPOINT"]).exists())
                    self.assertEqual(requests, [])
                    for path, raw in originals.items():
                        path.write_bytes(raw)

    def test_book_refuses_changed_lock_bytes_before_cluster_contact(self):
        with self.fixture() as (private, env, requests, _):
            checkout = private / "checkout"
            git(ROOT, "clone", "--quiet", "--shared", "--no-checkout", str(ROOT), str(checkout))
            git(checkout, "checkout", "--quiet", "--detach", env["ENV_REVISION"])
            with (checkout / LOCK).open("ab") as lock:
                lock.write(b"\n")
            result = run_bash(substrate_command("CHECKOUT_FIRST_CHECKPOINT"), checkout, **env)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("requires the exact reviewed Deployment Lock SHA-256", result.stderr)
            self.assertFalse(Path(env["CHECKOUT_FIRST_CHECKPOINT"]).exists())
            self.assertEqual(requests, [])

    def test_book_stops_at_the_first_unresolved_live_condition(self):
        cases = (
            ("uid", NAMESPACE, "Observed kube-system UID differs"),
            ("node", NODES, "nodes differ from the reviewed three-node inventory or are not Ready"),
            ("denied", ARGO_NAMESPACE, "Cannot read Argo CD namespace"),
            ("rollout", ARGO_STATEFULSET, "argocd-application-controller is not ready"),
            ("ambiguous", REPO_PODS, "repo-server Pod inventory is missing or ambiguous"),
            (
                "replacement",
                REPO_PODS,
                "source access receipt does not match the live repo-server identity",
            ),
        )
        with self.fixture() as (_, env, requests, responses):
            original = deepcopy(responses)
            for case, path, message in cases:
                with self.subTest(case=case):
                    if case == "uid":
                        namespace = kube_object("Namespace", "kube-system")
                        namespace["metadata"]["uid"] = "de639471-69c2-425f-a676-dc45a637fdab"
                        responses[path] = (200, namespace)
                    elif case == "node":
                        responses[path][1]["items"][0]["status"]["conditions"] = [
                            {"type": "Ready", "status": "False"}
                        ]
                    elif case == "denied":
                        responses[path] = (403, {"message": "fixture-private-denied-response"})
                    elif case == "rollout":
                        responses[path][1]["status"]["readyReplicas"] = 0
                    elif case == "ambiguous":
                        responses[path][1]["items"] *= 2
                    else:
                        responses[path][1]["items"][0]["metadata"]["uid"] = (
                            "de639471-69c2-425f-a676-dc45a637fdab"
                        )
                    refused = run_bash(substrate_command("CHECKOUT_FIRST_CHECKPOINT"), ROOT, **env)
                    self.assertNotEqual(refused.returncode, 0)
                    self.assertIn(message, refused.stderr)
                    self.assertNotIn("fixture-private", refused.stderr)
                    self.assertFalse(Path(env["CHECKOUT_FIRST_CHECKPOINT"]).exists())
                    self.assertEqual(
                        requests[-1].path, path[0] if isinstance(path, tuple) else path
                    )
                    self.assertEqual({request.method for request in requests}, {"GET"})
                    requests.clear()
                    responses.clear()
                    responses.update(deepcopy(original))
