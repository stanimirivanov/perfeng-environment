"""Exercise the named preparation handoff through the operator book."""

import hashlib
import json
import os
import shutil
import subprocess
import unittest
from contextlib import contextmanager
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import yaml

from tests import test_named_install_book as substrate_book
from tests.named_checkout_book import ROOT, STEPS, book_blocks, make_review, run_bash
from tests.named_checkout_kube_api import UID
from tests.test_named_install_book import LOCK_SHA, substrate_command, write_json

GRAPH = ROOT / "gitops/environments/checkout-439"
APPS = "/apis/argoproj.io/v1alpha1/namespaces/argocd/applications"
CORE = "/api/v1/namespaces/perf-platform"
SETS = "/apis/apps/v1/namespaces/perf-platform/statefulsets"
POSTGRES_CLAIM = f"{CORE}/persistentvolumeclaims/data-postgres-0"
APPROVAL_FIELDS = (
    "schemaVersion",
    "environmentRevision",
    "deploymentLockSha256",
    "checkoutBindingSha256",
    "substrateCheckpointSha256",
    "clusterUID",
    "preparationApprovalSha256",
)
PLATFORM_JOBS = "/apis/batch/v1/namespaces/perf-platform/jobs"
DB_ENDPOINT = "postgres.perf-platform.svc.cluster.local:5432"
POLICY_SHA256 = "e64925fbc0c95880be672687c123a182917d129bc472edff07cac3e1f699abf1"
POLICY_REVISION = "8678185529e58226663d6d253b19c9423fed6e4e"


def sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def approval_fields(output) -> dict:
    return {field: output[field] for field in APPROVAL_FIELDS}


def uid(name: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"named-preparation-fixture/{name}"))


def resource(kind, name, revision="v1", namespace="perf-platform", **fields):
    return {
        "apiVersion": revision,
        "kind": kind,
        "metadata": {"name": name, "namespace": namespace, "uid": uid(f"{kind}/{name}")},
        **fields,
    }


def foundations(env, responses):
    from scripts.gitops import checkout_root_application

    root = checkout_root_application(ROOT, env["ENV_REVISION"], named_checkout=True)
    root["status"] = {"sync": {"status": "Synced", "revision": env["ENV_REVISION"]}}
    root["metadata"]["uid"] = uid("Application/root")
    responses[f"{APPS}/perfeng-checkout-439-root"] = (200, root)
    approved = {}
    for name in ("postgres", "seaweedfs"):
        app = yaml.safe_load((GRAPH / f"{name}-application.yaml").read_bytes())
        app_name = app["metadata"]["name"]
        app["metadata"]["uid"] = uid(f"Application/{name}")
        app["metadata"]["annotations"] = {
            "argocd.argoproj.io/tracking-id": (
                f"perfeng-checkout-439-root:argoproj.io/Application:argocd/{app_name}"
            )
        }
        spec = app["spec"]
        sync = (
            {"revisions": [part["targetRevision"] for part in spec["sources"]]}
            if "sources" in spec
            else {"revision": spec["source"]["targetRevision"]}
        )
        app["status"] = {"sync": sync | {"status": "Synced"}, "health": {"status": "Healthy"}}
        responses[f"{APPS}/{app_name}"] = (200, app)
        labels = {"app.kubernetes.io/instance": name, "app.kubernetes.io/name": name}
        claim_name = f"data-{name}-0"
        volume_name = f"pv-{name}"
        workload = resource(
            "StatefulSet",
            name,
            "apps/v1",
            spec={
                "replicas": 1,
                "serviceName": name,
                "selector": {"matchLabels": labels},
                "persistentVolumeClaimRetentionPolicy": {
                    "whenDeleted": "Retain",
                    "whenScaled": "Retain",
                },
                "volumeClaimTemplates": [
                    {"metadata": {"name": "data"}, "spec": {"storageClassName": "standard"}}
                ],
            },
            status={
                "observedGeneration": 1,
                "replicas": 1,
                "currentReplicas": 1,
                "readyReplicas": 1,
                "updatedReplicas": 1,
                "currentRevision": f"{name}-revision",
                "updateRevision": f"{name}-revision",
            },
        )
        workload["metadata"].update(
            generation=1,
            annotations={
                "argocd.argoproj.io/tracking-id": f"{app_name}:apps/StatefulSet:perf-platform/{name}"
            },
        )
        responses[f"{SETS}/{name}"] = (200, workload)
        pod = resource(
            "Pod",
            f"{name}-0",
            spec={
                "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": claim_name}}]
            },
            status={
                "phase": "Running",
                "conditions": [{"type": "Ready", "status": "True"}],
                "podIP": "10.1.1.1",
                "containerStatuses": [
                    {"name": name, "ready": True, "containerID": f"containerd://{'3' * 64}"}
                ],
            },
        )
        if name == "seaweedfs":
            pod["status"]["containerStatuses"].append(
                {"name": "s3-proxy", "ready": True, "containerID": f"containerd://{'4' * 64}"}
            )
        pod["metadata"].update(
            labels=labels | {"controller-revision-hash": f"{name}-revision"},
            ownerReferences=[
                {
                    "apiVersion": "apps/v1",
                    "kind": "StatefulSet",
                    "name": name,
                    "controller": True,
                    "uid": workload["metadata"]["uid"],
                }
            ],
        )
        responses[f"{CORE}/pods/{name}-0"] = (200, pod)
        claim = resource(
            "PersistentVolumeClaim",
            claim_name,
            spec={"volumeName": volume_name, "storageClassName": "standard"},
            status={"phase": "Bound"},
        )
        claim["metadata"]["labels"] = labels
        responses[f"{CORE}/persistentvolumeclaims/{claim_name}"] = (200, claim)
        volume = resource(
            "PersistentVolume",
            volume_name,
            spec={
                "storageClassName": "standard",
                "claimRef": {
                    "apiVersion": "v1",
                    "kind": "PersistentVolumeClaim",
                    "name": claim_name,
                    "namespace": "perf-platform",
                    "uid": claim["metadata"]["uid"],
                },
            },
            status={"phase": "Bound"},
        )
        volume["metadata"].pop("namespace")
        responses[f"/api/v1/persistentvolumes/{volume_name}"] = (200, volume)
        service = resource(
            "Service",
            name,
            spec={
                "type": "ClusterIP",
                "clusterIP": "None",
                "selector": labels,
                "ports": [
                    {
                        "name": "postgres" if name == "postgres" else "s3",
                        "port": 5432 if name == "postgres" else 8333,
                        "targetPort": "postgres" if name == "postgres" else "s3",
                        "protocol": "TCP",
                    }
                ],
            },
        )
        service["metadata"]["annotations"] = {
            "argocd.argoproj.io/tracking-id": f"{app_name}:/Service:perf-platform/{name}"
        }
        responses[f"{CORE}/services/{name}"] = (200, service)
        slices = {"apiVersion": "discovery.k8s.io/v1", "kind": "EndpointSliceList", "items": []}
        endpoint = resource(
            "EndpointSlice",
            f"{name}-endpoints",
            "discovery.k8s.io/v1",
            addressType="IPv4",
            ports=[
                {
                    "name": "postgres" if name == "postgres" else "s3",
                    "port": 5432 if name == "postgres" else 8333,
                    "protocol": "TCP",
                }
            ],
            endpoints=[
                {
                    "addresses": ["10.1.1.1"],
                    "conditions": {"ready": True},
                    "targetRef": {"kind": "Pod", **pod["metadata"]},
                }
            ],
        )
        endpoint["metadata"].update(
            labels={"kubernetes.io/service-name": name},
            ownerReferences=[
                {
                    "apiVersion": "v1",
                    "kind": "Service",
                    "name": name,
                    "controller": True,
                    "uid": service["metadata"]["uid"],
                }
            ],
        )
        slices["items"].append(endpoint)
        url = "/apis/discovery.k8s.io/v1/namespaces/perf-platform/endpointslices"
        responses[url, f"kubernetes.io/service-name={name}"] = (200, slices)
        approved[name] = {
            "statefulSetUID": workload["metadata"]["uid"],
            "claimUID": claim["metadata"]["uid"],
            "volumeName": volume_name,
            "volumeUID": volume["metadata"]["uid"],
            "serviceUID": service["metadata"]["uid"],
        }
    return approved


def preparation_command(action: str, *, preview: bool = False) -> str:
    [command] = [
        block
        for block in book_blocks("bash")
        if "-m scripts.named_install --stage preparation" in block
        and f"--action {action}" in block
        and ("--execute" not in block) == preview
    ]
    return command


class NamedPreparationBookTests(unittest.TestCase):
    @contextmanager
    def fixture(self, **options):
        with substrate_book.NamedInstallBookTests().fixture(**options) as (
            private,
            env,
            requests,
            responses,
        ):
            first = run_bash(substrate_command("CHECKOUT_FIRST_CHECKPOINT"), ROOT, **env)
            self.assertEqual(first.returncode, 0, first.stderr)
            handoff = private / "preparation"
            handoff.mkdir(mode=0o700)
            (handoff / "journal").mkdir(mode=0o700)
            env |= {
                "CHECKOUT_HANDOFF": str(handoff),
                "CHECKOUT_INSTALLER": "first-installer",
                "CHECKOUT_PRIOR_CHECKPOINT": env["CHECKOUT_FIRST_CHECKPOINT"],
                "CHECKOUT_PREPARATION_CHECKPOINT": str(handoff / "complete.json"),
            }
            datastores = foundations(env, responses)

            ca_name = "perfeng-checkout-439-postgres-ca"
            ca = resource("ConfigMap", ca_name, data={"ca.pem": (private / "cert.pem").read_text()})
            responses[f"{CORE}/configmaps/{ca_name}"] = (200, ca)
            responses["/apis/apps/v1/namespaces/perf-platform/deployments"] = (
                200,
                {"apiVersion": "apps/v1", "kind": "DeploymentList", "items": []},
            )
            write_json(
                handoff / "preparation-approval.json",
                {
                    "schemaVersion": 1,
                    "environmentRevision": env["ENV_REVISION"],
                    "deploymentLockSha256": LOCK_SHA,
                    "checkoutBindingSha256": sha(env["CHECKOUT_BINDING"]),
                    "substrateCheckpointSha256": sha(env["CHECKOUT_PRIOR_CHECKPOINT"]),
                    "clusterUID": UID,
                    "installer": env["CHECKOUT_INSTALLER"],
                    "owners": {
                        "operations": "operations-owner",
                        "database": "database-owner",
                        "storage": "storage-owner",
                        "registry": "registry-owner",
                    },
                    "postgresCASha256": sha(private / "cert.pem"),
                    "runtimeImageDigests": {},
                    "datastores": datastores,
                    "applications": {
                        name: uid(f"Application/{name}")
                        for name in ("root", "postgres", "seaweedfs")
                    },
                },
            )
            requests.clear()
            yield private, env, requests, responses

    def test_preview_refuses_unapproved_substrate_before_cluster_contact(self):
        with self.fixture() as (_, env, requests, _):
            prior = Path(env["CHECKOUT_PRIOR_CHECKPOINT"])
            os.chmod(prior, 0o600)
            prior.write_text('{"stage":"substrate","status":"completed"}', encoding="utf-8")
            for preview in (True, False):
                result = run_bash(preparation_command("verify", preview=preview), ROOT, **env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Prior Named Install Checkpoint differs", result.stderr)
                self.assertEqual(requests, [])

    def test_verifies_current_foundations_and_reports_first_unstarted_step(self):
        with self.fixture() as (_, env, requests, _):
            preview = run_bash(preparation_command("verify", preview=True), ROOT, **env)
            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertEqual(json.loads(preview.stdout)["status"], "preview")
            self.assertEqual(requests, [])

            live = run_bash(preparation_command("verify"), ROOT, **env)
            self.assertEqual(live.returncode, 0, live.stderr)
            self.assertEqual(json.loads(live.stdout)["status"], "verified-progress")
            self.assertEqual(json.loads(live.stdout)["nextStep"], "bucket")
            self.assertEqual({request.method for request in requests}, {"GET"})

    def test_refuses_changed_or_denied_datastore_binding(self):
        with self.fixture() as (_, env, requests, responses):
            responses[POSTGRES_CLAIM][1]["metadata"]["uid"] = uid("replacement-claim")
            changed = run_bash(preparation_command("verify"), ROOT, **env)
            self.assertNotEqual(changed.returncode, 0)
            self.assertIn("approved postgres PVC", changed.stderr)
            self.assertEqual(requests[-1].path, POSTGRES_CLAIM)

            requests.clear()
            responses[POSTGRES_CLAIM] = (403, {"message": "fixture-private-denial"})
            denied = run_bash(preparation_command("verify"), ROOT, **env)
            self.assertNotEqual(denied.returncode, 0)
            self.assertIn("Cannot read postgres PVC", denied.stderr)
            self.assertNotIn("fixture-private-denial", denied.stderr)
            self.assertEqual(requests[-1].path, POSTGRES_CLAIM)
            self.assertEqual({request.method for request in requests}, {"GET"})

    def prepare_review(self, private, env, responses):
        if not shutil.which("kubectl"):
            message = "requires the pinned named checkout kubectl"
            if os.environ.get("PERFENG_REQUIRE_NAMED_CHECKOUT_PREFLIGHT") == "1":
                self.fail(message)
            self.skipTest(message)
        review_dir = private / "review"
        review_dir.mkdir()
        review = make_review(review_dir)
        [inputs] = review["configmaps"]
        inputs["metadata"]["uid"] = uid("ConfigMap/preparation")
        responses[f"{CORE}/configmaps/{inputs['metadata']['name']}"] = (200, inputs)
        env.update({"CHECKOUT_REVIEW_DIR": str(review_dir), "PREPARATION_STEP": "bucket"})
        return review

    def execute(self, action, env, *, preview=False):
        result = run_bash(preparation_command(action, preview=preview), ROOT, **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_submits_one_reviewed_job_and_resumes_with_gets_only(self):
        at_create = []

        def observe_pending(_):
            at_create.append(json.loads(intent_path.read_bytes()))

        with self.fixture(before_job_create=observe_pending) as (private, env, requests, responses):
            intent_path = Path(env["CHECKOUT_HANDOFF"]) / "journal" / "record-0001.json"
            review = self.prepare_review(private, env, responses)

            submitted = run_bash(preparation_command("submit"), ROOT, **env)
            self.assertEqual(submitted.returncode, 0, submitted.stderr)
            acknowledgement = json.loads(submitted.stdout)
            self.assertEqual(acknowledgement["status"], "submitted")
            [created] = [request for request in requests if request.method == "POST"]
            self.assertEqual(created.path, "/apis/batch/v1/namespaces/perf-platform/jobs")
            self.assertEqual(
                created.body["metadata"]["annotations"]["perfeng.io/preparation-attempt"],
                acknowledgement["attemptID"],
            )
            self.assertEqual(created.body["spec"], review["bucket"][0]["spec"])
            [prior_intent] = at_create
            self.assertEqual(prior_intent["action"], "attempt")
            self.assertEqual(prior_intent["data"]["attemptID"], acknowledgement["attemptID"])
            self.assertEqual(prior_intent["data"]["jobName"], acknowledgement["jobName"])

            requests.clear()
            observed = run_bash(preparation_command("verify"), ROOT, **env)
            self.assertEqual(observed.returncode, 0, observed.stderr)
            progress = json.loads(observed.stdout)
            self.assertEqual(progress["status"], "verified-progress")
            self.assertEqual(progress["nextStep"], "keycloak-database")
            [job] = progress["verifiedJobs"]
            self.assertEqual(job["jobUID"], acknowledgement["jobUID"])
            self.assertEqual({request.method for request in requests}, {"GET"})

    def test_job_accepted_with_acknowledgement_lost_requires_exact_owner_resolution(self):
        with self.fixture(uncertain_create=True) as (private, env, requests, responses):
            self.prepare_review(private, env, responses)
            first = run_bash(preparation_command("submit"), ROOT, **env)
            self.assertNotEqual(first.returncode, 0)
            self.assertIn("no verified create acknowledgement", first.stderr)
            [posted] = [request for request in requests if request.method == "POST"]
            pending = self.execute("verify", env, preview=True)
            attempt = pending["awaitingJob"]
            self.assertIsNone(attempt.pop("jobUID"))
            self.assertEqual(attempt["jobName"], posted.body["metadata"]["name"])
            self.assertEqual(
                attempt["attemptID"],
                posted.body["metadata"]["annotations"]["perfeng.io/preparation-attempt"],
            )
            journal = Path(env["CHECKOUT_HANDOFF"]) / "journal" / "record-0001.json"
            raw = journal.read_bytes()
            self.assertEqual(sha(journal), pending["journalSha256"])
            self.assertEqual(journal.stat().st_mode & 0o777, 0o600)

            requests.clear()
            for action in ("verify", "submit"):
                blocked = run_bash(preparation_command(action), ROOT, **env)
                self.assertNotEqual(blocked.returncode, 0)
                self.assertIn("requires the owner to resolve", blocked.stderr)
            actual_uid = str(uuid5(NAMESPACE_URL, f"{PLATFORM_JOBS}/{attempt['jobName']}"))
            owner_path = private / "decision.json"
            env["CHECKOUT_OWNER_DECISION"] = str(owner_path)
            receipt = (
                approval_fields(pending)
                | attempt
                | {
                    "owner": "storage-owner",
                    "journalSha256": pending["journalSha256"],
                    "decision": "confirm-job",
                    "jobUID": uid("wrong-job"),
                }
            )
            write_json(owner_path, receipt)
            wrong = run_bash(preparation_command("resolve"), ROOT, **env)
            self.assertNotEqual(wrong.returncode, 0)
            self.assertIn("Job UID changed", wrong.stderr)
            write_json(owner_path, receipt | {"jobUID": actual_uid})
            resolved = self.execute("resolve", env)
            self.assertEqual(resolved["resolution"], "confirmed-job")
            self.assertEqual(resolved["nextStep"], "keycloak-database")
            [job] = self.execute("verify", env)["verifiedJobs"]
            self.assertEqual(job["jobUID"], actual_uid)
            self.assertEqual({request.method for request in requests}, {"GET"})
            self.assertEqual(journal.read_bytes(), raw)

    def test_failed_pending_write_sends_zero_job_creates(self):
        with self.fixture() as (private, env, requests, responses):
            self.prepare_review(private, env, responses)
            journal = Path(env["CHECKOUT_HANDOFF"]) / "journal"
            journal.chmod(0o500)
            try:
                refused = run_bash(preparation_command("submit"), ROOT, **env)
            finally:
                journal.chmod(0o700)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("Cannot save private preparation record", refused.stderr)
            self.assertEqual({request.method for request in requests}, {"GET"})
            self.assertEqual(list(journal.iterdir()), [])

    def test_owner_confirms_no_effects_before_an_explicit_new_attempt(self):
        with self.fixture() as (private, env, requests, responses):
            self.prepare_review(private, env, responses)
            stopped_kubectl = private / "kubectl"
            stopped_kubectl.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            stopped_kubectl.chmod(0o700)
            first = run_bash(
                preparation_command("submit"),
                ROOT,
                **(env | {"PATH": os.pathsep.join((str(private), os.environ["PATH"]))}),
            )
            self.assertNotEqual(first.returncode, 0)
            self.assertIn("no verified create acknowledgement", first.stderr)
            self.assertEqual({request.method for request in requests}, {"GET"})
            pending = self.execute("verify", env, preview=True)
            attempt = pending["awaitingJob"]
            attempt.pop("jobUID")
            owner_path = private / "decision.json"
            env["CHECKOUT_OWNER_DECISION"] = str(owner_path)
            decision = (
                approval_fields(pending)
                | attempt
                | {
                    "owner": "storage-owner",
                    "journalSha256": pending["journalSha256"],
                    "decision": "no-job-no-effects",
                    "jobNeverCreated": True,
                    "noExternalEffects": False,
                }
            )
            write_json(owner_path, decision)
            inconclusive = run_bash(preparation_command("resolve"), ROOT, **env)
            self.assertNotEqual(inconclusive.returncode, 0)
            self.assertIn("preparation owner decision", inconclusive.stderr)
            write_json(owner_path, decision | {"noExternalEffects": True})
            resolution = self.execute("resolve", env)
            self.assertEqual(resolution["resolution"], "confirmed-no-job-no-effects")
            self.assertEqual(resolution["nextStep"], "bucket")
            retried = self.execute("submit", env)
            self.assertNotEqual(retried["attemptID"], attempt["attemptID"])
            [posted] = [request for request in requests if request.method == "POST"]
            self.assertEqual(posted.body["metadata"]["name"], retried["jobName"])

    def test_transfer_requires_reviewed_progress_and_switches_the_active_installer(self):
        with self.fixture() as (private, env, requests, responses):
            self.prepare_review(private, env, responses)
            self.execute("submit", env)
            progress = self.execute("verify", env)
            requests.clear()
            incoming = env | {"CHECKOUT_INSTALLER": "incoming-installer"}
            refused = run_bash(preparation_command("verify"), ROOT, **incoming)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("Only the active installer", refused.stderr)
            self.assertEqual(requests, [])

            receipt = private / "transfer.json"
            env["CHECKOUT_OWNER_DECISION"] = str(receipt)
            write_json(
                receipt,
                approval_fields(progress)
                | {
                    "owner": "operations-owner",
                    "journalSha256": progress["journalSha256"],
                    "decision": "transfer",
                    "activeInstaller": "first-installer",
                    "incomingInstaller": "incoming-installer",
                },
            )
            transferred = self.execute("transfer", env)
            self.assertEqual(transferred["activeInstaller"], incoming["CHECKOUT_INSTALLER"])
            stale = run_bash(preparation_command("verify"), ROOT, **env)
            self.assertNotEqual(stale.returncode, 0)
            self.assertIn("Only the active installer", stale.stderr)
            resumed = self.execute("verify", incoming)
            self.assertEqual(resumed["verifiedJobs"], progress["verifiedJobs"])
            self.assertEqual(resumed["nextStep"], "keycloak-database")
            self.assertEqual({request.method for request in requests}, {"GET"})

    def test_refuses_missing_or_replaced_recorded_job(self):
        with self.fixture() as (private, env, requests, responses):
            review = self.prepare_review(private, env, responses)
            job = self.execute("submit", env)
            path = f"{PLATFORM_JOBS}/{job['jobName']}"
            responses[path] = (404, {"message": "fixture missing"})
            missing = run_bash(preparation_command("verify"), ROOT, **env)
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn("Cannot read recorded bucket Job", missing.stderr)
            [posted] = [request for request in requests if request.method == "POST"]
            replacement = review["bucket"][0] | {
                "metadata": posted.body["metadata"] | {"uid": uid("replacement-job")}
            }
            responses[path] = (200, replacement)
            changed = run_bash(preparation_command("verify"), ROOT, **env)
            self.assertNotEqual(changed.returncode, 0)
            self.assertIn("Job UID changed", changed.stderr)

    def test_seven_verified_jobs_require_current_postgres_tls_and_exact_policy(self):
        with self.fixture() as (private, env, requests, responses):
            self.prepare_review(private, env, responses)
            progress = self.execute("verify", env)
            tls_path = private / "postgres-tls.json"
            env["CHECKOUT_POSTGRES_TLS"] = str(tls_path)
            receipt = approval_fields(progress) | {
                "owner": "database-owner",
                "endpoint": DB_ENDPOINT,
                "database": "perfeng",
                "outcome": "verified",
                "sslMode": "verify-full",
                "protocol": "TLSv1.3",
                "serverCertificateSha256": "b" * 64,
                "datastore": progress["datastores"]["postgres"],
                "caUID": uid("ConfigMap/perfeng-checkout-439-postgres-ca"),
                "caSha256": sha(private / "cert.pem"),
            }
            write_json(tls_path, receipt)
            policy_path = private / "observed-policy.json"
            policy = subprocess.check_output(
                [
                    "git",
                    "-C",
                    env["K8S_ROOT"],
                    "show",
                    f"{POLICY_REVISION}:bundles/local-kind-checkout/1.1.0/policies/checkout-smoke.json",
                ],
                timeout=10,
            )
            policy_path.write_bytes(policy)
            policy_receipt_path = private / "policy-receipt.json"
            write_json(
                policy_receipt_path,
                approval_fields(progress)
                | {
                    "owner": "storage-owner",
                    "outcome": "verified",
                    "datastore": progress["datastores"]["seaweedfs"],
                    "endpoint": "http://seaweedfs.perf-platform.svc.cluster.local:8333",
                    "bucket": "perfeng-artifacts",
                    "key": "policies/checkout-api/1.0.0/performance-policy.json",
                    "contentRange": "bytes 0-497/498",
                    "packageRevision": POLICY_REVISION,
                    "policySha256": POLICY_SHA256,
                },
            )
            env |= {
                "CHECKOUT_POLICY_BYTES": str(policy_path),
                "CHECKOUT_POLICY_RECEIPT": str(policy_receipt_path),
            }
            for step in STEPS[1:]:
                self.assertEqual(progress["nextStep"], step)
                env["PREPARATION_STEP"] = step
                if step == "migration":
                    requests_before = len(requests)
                    missing_query = run_bash(preparation_command("submit"), ROOT, **env)
                    self.assertNotEqual(missing_query.returncode, 0)
                    self.assertIn("first-install schema-absence evidence", missing_query.stderr)
                    self.assertEqual(
                        {entry.method for entry in requests[requests_before:]}, {"GET"}
                    )
                    absent_path = private / "schema-absence.json"
                    env["CHECKOUT_SCHEMA_ABSENCE"] = str(absent_path)
                    write_json(
                        absent_path,
                        approval_fields(progress)
                        | {
                            "owner": "database-owner",
                            "endpoint": DB_ENDPOINT,
                            "database": "perfeng",
                            "outcome": "schema-absent",
                            "user": "postgres",
                            "journalSha256": progress["journalSha256"],
                            "postgresTLSReceiptSha256": sha(tls_path),
                            "databaseRolesJobUID": progress["verifiedJobs"][-1]["jobUID"],
                        },
                    )
                self.execute("submit", env)
                if step == "migration":
                    absent_path.unlink()
                if step != "execution-registry":
                    progress = self.execute("verify", env)

            requested = [request for request in requests if request.method == "POST"]
            self.assertEqual(len(requested), 7)
            requests.clear()
            checkpoint = Path(env["CHECKOUT_PREPARATION_CHECKPOINT"])
            write_json(tls_path, receipt | {"caSha256": "0" * 64})
            bad_tls = run_bash(preparation_command("verify"), ROOT, **env)
            self.assertNotEqual(bad_tls.returncode, 0)
            self.assertIn("PostgreSQL TLS evidence does not match", bad_tls.stderr)
            self.assertFalse(checkpoint.exists())

            write_json(tls_path, receipt)
            policy_path.write_bytes(policy[:-1] + b"X")
            bad_policy = run_bash(preparation_command("verify"), ROOT, **env)
            self.assertNotEqual(bad_policy.returncode, 0)
            self.assertIn("checkout policy bytes differ", bad_policy.stderr)
            self.assertFalse(checkpoint.exists())

            policy_path.write_bytes(policy)
            final = self.execute("verify", env)
            self.assertEqual(final["status"], "completed")
            self.assertEqual(final["expectedResult"], "preparation-ready-for-workload-activation")
            self.assertEqual([job["step"] for job in final["verifiedJobs"]], list(STEPS[1:]))
            self.assertEqual(final["receiptSha256"]["postgresTLS"], sha(tls_path))
            self.assertEqual(final["checkoutPolicySha256"], POLICY_SHA256)
            self.assertEqual(final, json.loads(checkpoint.read_bytes()))
            self.assertEqual(checkpoint.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(b"fixture-private", checkpoint.read_bytes())
            self.assertEqual({request.method for request in requests}, {"GET"})
