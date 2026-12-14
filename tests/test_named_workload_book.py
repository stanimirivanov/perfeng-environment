"""Verify the workload readiness commands copied from the named checkout guide."""

import json
import os
import shutil
import subprocess
import unittest
from contextlib import contextmanager
from pathlib import Path

from tests import test_named_preparation_book as preparation_book
from tests.named_checkout_book import ROOT, book_blocks, run_bash
from tests.named_workload_fixture import (
    GATEWAY,
    GATEWAY_API,
    PRIVATE_ADDRESS,
    TRUST,
    URLS,
    add_workloads,
    laptop_gateway,
    owner_exec_fixture,
)
from tests.test_named_install_book import write_json

APPLICATIONS = ("keycloak", "https", "control-plane", "sample-sut", "console")


def workload_command(*, preview=False):
    [command] = [
        block
        for block in book_blocks("bash")
        if "-m scripts.named_install --stage workload" in block
        and ("--execute" not in block) == preview
    ]
    return command


class NamedWorkloadBookTests(unittest.TestCase):
    @contextmanager
    def fixture(self):
        missing = [
            tool for tool in ("helm", "curl", "getent", "node") if shutil.which(tool) is None
        ]
        if missing:
            message = f"workload book fixtures require {', '.join(missing)}"
            if os.environ.get("PERFENG_REQUIRE_NAMED_CHECKOUT_PREFLIGHT") == "1":
                self.fail(message)
            self.skipTest(message)
        book = preparation_book.NamedPreparationBookTests()
        with book.fixture() as (private, env, requests, responses):
            book.prepare_review(private, env, responses)
            progress = book.execute("verify", env)
            tls_path = private / "postgres-tls.json"
            tls_receipt = preparation_book.approval_fields(progress) | {
                "owner": "database-owner",
                "endpoint": preparation_book.DB_ENDPOINT,
                "database": "perfeng",
                "outcome": "verified",
                "sslMode": "verify-full",
                "protocol": "TLSv1.3",
                "serverCertificateSha256": "b" * 64,
                "datastore": progress["datastores"]["postgres"],
                "caUID": preparation_book.uid("ConfigMap/perfeng-checkout-439-postgres-ca"),
                "caSha256": preparation_book.sha(private / "cert.pem"),
            }
            write_json(tls_path, tls_receipt)
            schema_path = private / "schema-absence.json"
            env |= {
                "CHECKOUT_POSTGRES_TLS": str(tls_path),
                "CHECKOUT_SCHEMA_ABSENCE": str(schema_path),
            }
            for step in preparation_book.STEPS[1:]:
                env["PREPARATION_STEP"] = step
                if step == "migration":
                    write_json(
                        schema_path,
                        preparation_book.approval_fields(progress)
                        | {
                            "owner": "database-owner",
                            "endpoint": preparation_book.DB_ENDPOINT,
                            "database": "perfeng",
                            "outcome": "schema-absent",
                            "user": "postgres",
                            "journalSha256": progress["journalSha256"],
                            "postgresTLSReceiptSha256": preparation_book.sha(tls_path),
                            "databaseRolesJobUID": progress["verifiedJobs"][-1]["jobUID"],
                        },
                    )
                book.execute("submit", env)
                progress = book.execute("verify", env | {"CHECKOUT_PREPARATION_CHECKPOINT": ""})

            policy_path = private / "policy.json"
            policy_path.write_bytes(
                subprocess.check_output(
                    [
                        "git",
                        "-C",
                        env["K8S_ROOT"],
                        "show",
                        f"{preparation_book.POLICY_REVISION}:bundles/local-kind-checkout/1.1.1/policies/checkout-smoke.json",
                    ],
                    timeout=10,
                )
            )
            policy_receipt_path = private / "policy-receipt.json"
            write_json(
                policy_receipt_path,
                preparation_book.approval_fields(progress)
                | {
                    "owner": "storage-owner",
                    "outcome": "verified",
                    "datastore": progress["datastores"]["seaweedfs"],
                    "endpoint": "http://seaweedfs.perf-platform.svc.cluster.local:8333",
                    "bucket": "perfeng-artifacts",
                    "key": "policies/checkout-api/1.0.0/performance-policy.json",
                    "contentRange": "bytes 0-497/498",
                    "packageRevision": preparation_book.POLICY_REVISION,
                    "policySha256": preparation_book.POLICY_SHA256,
                },
            )
            write_json(tls_path, tls_receipt | {"journalSha256": progress["journalSha256"]})
            checkpoint = book.execute(
                "verify",
                env
                | {
                    "CHECKOUT_POLICY_BYTES": str(policy_path),
                    "CHECKOUT_POLICY_RECEIPT": str(policy_receipt_path),
                },
            )
            approval_path = private / "workload-approval.json"
            approval = preparation_book.approval_fields(checkpoint) | {
                "preparationCheckpointSha256": preparation_book.sha(
                    env["CHECKOUT_PREPARATION_CHECKPOINT"]
                ),
                "owner": "console-owner",
                "applications": {
                    name: preparation_book.uid(f"Application/{name}") for name in APPLICATIONS
                },
                "laptopCASha256": preparation_book.sha(private / "cert.pem"),
                "runtimeImageDigests": {
                    name: [] for name in ("keycloak", "control-plane", "sample-sut", "console")
                },
            }
            write_json(approval_path, approval)
            env |= {
                "CHECKOUT_SUBSTRATE_CHECKPOINT": env["CHECKOUT_PRIOR_CHECKPOINT"],
                "CHECKOUT_WORKLOAD_APPROVAL": str(approval_path),
                "CHECKOUT_LAPTOP_CA": str(private / "cert.pem"),
                "CHECKOUT_CONSOLE_CONNECTIVITY": str(private / "console.json"),
                "CHECKOUT_WORKLOAD_CHECKPOINT": str(
                    Path(env["CHECKOUT_HANDOFF"]) / "workload.json"
                ),
            }
            requests.clear()
            yield env, requests, responses, approval

    def test_preview_requires_completed_preparation_record_before_api_access(self):
        with preparation_book.NamedPreparationBookTests().fixture() as (private, env, requests, _):
            output = run_bash(
                workload_command(preview=True),
                ROOT,
                **(
                    env
                    | {
                        "CHECKOUT_SUBSTRATE_CHECKPOINT": env["CHECKOUT_PRIOR_CHECKPOINT"],
                        "CHECKOUT_WORKLOAD_APPROVAL": str(private / "workload-approval.json"),
                    }
                ),
            )
            self.assertNotEqual(output.returncode, 0)
            self.assertIn("Missing or invalid completed preparation checkpoint", output.stderr)
            self.assertFalse(requests)

    def test_live_command_requires_completed_preparation_record_before_api_access(self):
        with preparation_book.NamedPreparationBookTests().fixture() as (private, env, requests, _):
            output = run_bash(
                workload_command(),
                ROOT,
                **(
                    env
                    | {
                        "CHECKOUT_SUBSTRATE_CHECKPOINT": env["CHECKOUT_PRIOR_CHECKPOINT"],
                        "CHECKOUT_WORKLOAD_APPROVAL": str(private / "workload-approval.json"),
                        "CHECKOUT_LAPTOP_CA": str(private / "cert.pem"),
                        "CHECKOUT_CONSOLE_CONNECTIVITY": str(private / "console.json"),
                        "CHECKOUT_WORKLOAD_CHECKPOINT": str(private / "workload.json"),
                    }
                ),
            )
            self.assertNotEqual(output.returncode, 0)
            self.assertIn("Missing or invalid completed preparation checkpoint", output.stderr)
            self.assertFalse(requests)

    def test_verifies_and_resumes_workload_readiness_on_the_approved_binding(self):
        with self.fixture() as (env, requests, responses, approval):
            prior = Path(env["CHECKOUT_PREPARATION_CHECKPOINT"])
            original = prior.read_bytes()
            preview = run_bash(workload_command(preview=True), ROOT, **env)
            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertIn('"status": "preview"', preview.stdout)
            self.assertFalse(requests)

            prior.write_bytes(original + b"\n")
            refused = run_bash(workload_command(), ROOT, **env)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("workload owner approval does not match", refused.stderr)
            self.assertFalse(requests)
            prior.write_bytes(original)

            private = Path(env["CHECKOUT_WORKLOAD_APPROVAL"]).parent
            [owner_command] = [
                block for block in book_blocks("bash") if "scripts.named_console_owner" in block
            ]
            route_path = f"{GATEWAY_API}/httproutes/{GATEWAY}-api"
            route_change = {}

            def on_gateway_get(name):
                if name == "api" and route_change:
                    responses[route_path][1]["metadata"]["uid"] = route_change.pop("uid")

            with laptop_gateway(private, env, on_gateway_get) as (ca, fingerprint, probes, port):
                env["CHECKOUT_LAPTOP_CA"] = str(private / "gateway.pem")
                ca_sha = preparation_book.sha(env["CHECKOUT_LAPTOP_CA"])
                approval.update(laptopCASha256=ca_sha)
                write_json(Path(env["CHECKOUT_WORKLOAD_APPROVAL"]), approval)
                pod = add_workloads(private, env, responses, approval["applications"], ca)
                self.assertNotIn("imagePullSecrets", pod["spec"])
                env |= owner_exec_fixture(private, private / "tools", port)
                env["FIXTURE_CONSOLE_POD"] = pod["metadata"]["name"]
                owner_executed = Path(env["FIXTURE_EXECUTED"])

                container = pod["spec"]["containers"][0]
                owner = pod["metadata"]["ownerReferences"][0]
                for label, obj, key, wrong in (
                    ("image", container, "image", "unexpected:latest"),
                    ("ReplicaSet", owner, "uid", preparation_book.uid("unexpected-replica")),
                ):
                    with self.subTest(unapproved_owner_target=label):
                        selected = obj[key]
                        obj[key] = wrong
                        refused = run_bash(owner_command, ROOT, **env)
                        self.assertNotEqual(refused.returncode, 0)
                        self.assertFalse(owner_executed.exists())
                        self.assertEqual(refused.stdout, "")
                        obj[key] = selected

                route = responses[route_path][1]
                route_uid = route["metadata"]["uid"]
                route_change["uid"] = preparation_book.uid("mid-probe-route-replacement")
                refused = run_bash(owner_command, ROOT, **env)
                self.assertNotEqual(refused.returncode, 0)
                self.assertTrue(owner_executed.exists())
                self.assertIn("changed during the owner probe", refused.stderr)
                self.assertEqual(refused.stdout, "")
                self.assertFalse(route_change)
                route["metadata"]["uid"] = route_uid

                captured = run_bash(owner_command, ROOT, **env)
                self.assertEqual(captured.returncode, 0, captured.stderr)
                receipt = json.loads(captured.stdout)
                self.assertEqual(receipt["console"]["podUID"], pod["metadata"]["uid"])
                self.assertEqual(receipt["checks"]["issuer"]["certificateSha256"], fingerprint)
                self.assertEqual(receipt["checks"]["api"]["status"], 401)
                self.assertEqual(receipt["checks"]["api"]["peerAddress"], PRIVATE_ADDRESS)
                self.assertEqual(
                    receipt["checks"]["api"]["backendServiceUID"],
                    preparation_book.uid("Service/control-plane"),
                )
                self.assertTrue(all("Authorization" not in headers for _, _, headers in probes))
                requests.clear()
                probes.clear()
                receipt_path = Path(env["CHECKOUT_CONSOLE_CONNECTIVITY"])
                output = Path(env["CHECKOUT_WORKLOAD_CHECKPOINT"])
                malformed = receipt | {"checks": {"issuer": receipt["checks"]["issuer"]}}
                for label, rejected, diagnostic in (
                    ("missing", None, "Missing or invalid Console connectivity evidence"),
                    ("malformed", malformed, "Invalid Console connectivity"),
                    ("owner mismatch", receipt | {"owner": "wrong-owner"}, "does not match"),
                    (
                        "binding mismatch",
                        receipt | {"workloadApprovalSha256": "0" * 64},
                        "does not match",
                    ),
                    (
                        "endpoint mismatch",
                        receipt
                        | {
                            "checks": receipt["checks"]
                            | {"api": receipt["checks"]["api"] | {"url": "https://other.invalid"}}
                        },
                        "does not match",
                    ),
                ):
                    with self.subTest(receipt=label):
                        if rejected is not None:
                            write_json(receipt_path, rejected)
                        refused = run_bash(workload_command(), ROOT, **env)
                        self.assertNotEqual(refused.returncode, 0)
                        self.assertIn(diagnostic, refused.stderr)
                        self.assertEqual(len(requests), 0)
                        self.assertFalse(probes)
                        self.assertFalse(output.exists())
                receipt_path.write_text(captured.stdout, encoding="utf-8")
                receipt_path.chmod(0o600)
                receipt_sha = preparation_book.sha(receipt_path)

                _, claim = responses[preparation_book.POSTGRES_CLAIM]
                approved_uid = claim["metadata"]["uid"]
                claim["metadata"]["uid"] = preparation_book.uid("replacement-claim")
                refused = run_bash(workload_command(), ROOT, **env)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("approved postgres PVC changed identity", refused.stderr)
                self.assertTrue(requests)
                self.assertEqual({request.method for request in requests}, {"GET"})
                self.assertEqual(prior.read_bytes(), original)
                output = Path(env["CHECKOUT_WORKLOAD_CHECKPOINT"])
                self.assertFalse(output.exists())
                claim["metadata"]["uid"] = approved_uid

                spec = pod["spec"]
                spec["hostNetwork"] = True
                refused = run_bash(workload_command(), ROOT, **env)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("Deployment is not Ready at the selected revision", refused.stderr)
                self.assertFalse(output.exists())
                spec.pop("hostNetwork")

                sources = spec["volumes"][0]["projected"]["sources"]
                sources.append({"secret": {"name": "unreviewed"}})
                refused = run_bash(workload_command(), ROOT, **env)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("Deployment is not Ready at the selected revision", refused.stderr)
                self.assertFalse(output.exists())
                sources.pop()

                owner_executed.unlink()
                completed = run_bash(workload_command(), ROOT, **env)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertFalse(owner_executed.exists())
                saved = json.loads(output.read_bytes())
                self.assertEqual(saved, json.loads(completed.stdout))
                self.assertEqual(saved["stage"], "workload")
                self.assertEqual(saved["status"], "completed")
                self.assertEqual(saved["expectedResult"], "ready-for-authenticated-walkthrough")
                self.assertEqual(saved["receiptSha256"]["consoleConnectivity"], receipt_sha)
                self.assertEqual(saved["console"]["podUID"], pod["metadata"]["uid"])
                self.assertEqual(saved["preparationCheckpointSha256"], preparation_book.sha(prior))
                self.assertEqual(output.stat().st_mode & 0o777, 0o600)
                self.assertEqual({name.split(".")[0] for name, _, _ in probes}, set(URLS))
                for _, _, headers in probes:
                    self.assertNotIn("Authorization", headers)
                    self.assertNotIn("Cookie", headers)
                self.assertEqual({request.method for request in requests}, {"GET"})
                self.assertNotIn(b"fixture-private", output.read_bytes())
                self.assertNotIn(b"BEGIN CERTIFICATE", output.read_bytes())

                resume = output.with_name("resumed.json")
                env["CHECKOUT_WORKLOAD_CHECKPOINT"] = str(resume)
                previous = output.read_bytes()
                before_dns_refusal = len(probes)
                refused = run_bash(
                    workload_command(), ROOT, **(env | {"FIXTURE_DNS_ADDRESS": "172.20.0.4"})
                )
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn(
                    "did not resolve exclusively to the bound laptop Gateway", refused.stderr
                )
                self.assertEqual(len(probes), before_dns_refusal)
                self.assertFalse(resume.exists())

                approval_file = Path(env["CHECKOUT_WORKLOAD_APPROVAL"])
                unrelated_ca = private / "cert.pem"
                unrelated_approval = write_json(
                    approval_file, approval | {"laptopCASha256": preparation_book.sha(unrelated_ca)}
                )
                write_json(receipt_path, receipt | {"workloadApprovalSha256": unrelated_approval})
                refused = run_bash(
                    workload_command(), ROOT, **(env | {"CHECKOUT_LAPTOP_CA": str(unrelated_ca)})
                )
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("Laptop trusted HTTPS for issuer failed", refused.stderr)
                self.assertFalse(resume.exists())
                write_json(approval_file, approval)
                write_json(receipt_path, receipt)

                route["status"]["parents"][0]["conditions"][0]["observedGeneration"] = 0
                refused = run_bash(workload_command(), ROOT, **env)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn(f"HTTPRoute {GATEWAY}-api differs", refused.stderr)
                self.assertFalse(resume.exists())
                route["status"]["parents"][0]["conditions"][0]["observedGeneration"] = 1

                service = responses["/api/v1/namespaces/perf-platform/services/control-plane"][1]
                _, backend_slices = responses[
                    (
                        "/apis/discovery.k8s.io/v1/namespaces/perf-platform/endpointslices",
                        "kubernetes.io/service-name=control-plane",
                    )
                ]
                backend_owner = backend_slices["items"][0]["metadata"]["ownerReferences"][0]
                service_uid = service["metadata"]["uid"]
                service["metadata"]["uid"] = backend_owner["uid"] = preparation_book.uid(
                    "replacement-api-backend-service"
                )
                refused = run_bash(workload_command(), ROOT, **env)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("Console connectivity evidence does not match", refused.stderr)
                self.assertFalse(resume.exists())
                service["metadata"]["uid"] = backend_owner["uid"] = service_uid

                console_pod_uid = preparation_book.uid("replacement-console")
                pod["metadata"]["uid"] = console_pod_uid
                _, slices = responses[
                    (
                        "/apis/discovery.k8s.io/v1/namespaces/perf-platform/endpointslices",
                        f"kubernetes.io/service-name={GATEWAY}-console",
                    )
                ]
                slices["items"][0]["endpoints"][0]["targetRef"]["uid"] = console_pod_uid
                refused = run_bash(workload_command(), ROOT, **env)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("Console connectivity evidence does not match", refused.stderr)
                self.assertFalse(resume.exists())

                changed_ca = ca + "\n"
                responses[TRUST][1]["data"]["issuer-ca.pem"] = changed_ca
                refused = run_bash(owner_command, ROOT, **env)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("mounted issuer CA differs", refused.stderr)
                self.assertEqual(refused.stdout, "")
                self.assertFalse(resume.exists())

                mounted_issuer = private / "mounted-issuer.pem"
                mounted_issuer.write_text(changed_ca, encoding="ascii")
                captured = run_bash(
                    owner_command, ROOT, **(env | {"FIXTURE_ISSUER_CA": str(mounted_issuer)})
                )
                self.assertEqual(captured.returncode, 0, captured.stderr)
                receipt_path.write_text(captured.stdout, encoding="utf-8")
                resumed = run_bash(workload_command(), ROOT, **env)
                self.assertEqual(resumed.returncode, 0, resumed.stderr)
                self.assertEqual(
                    json.loads(resume.read_bytes())["console"]["podUID"], console_pod_uid
                )
                self.assertEqual(output.read_bytes(), previous)
                self.assertEqual(prior.read_bytes(), original)
                self.assertEqual({request.method for request in requests}, {"GET"})
