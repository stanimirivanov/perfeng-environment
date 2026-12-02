"""Exercise the named checkout preparation guide at its command boundaries."""

import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from tests.named_checkout_book import (
    DATABASE_STEPS,
    LOCK,
    ROOT,
    STEPS,
    book_blocks,
    git,
    make_review,
    run_bash,
)

NAMESPACE = "/api/v1/namespaces/kube-system"
UID = "da03a7d6-086b-4b54-a823-2f1e67bf7ef0"


@contextmanager
def kubernetes_api():
    requests = []
    discovery = {
        "/api": {"kind": "APIVersions", "apiVersion": "v1", "versions": ["v1"]},
        "/apis": {"kind": "APIGroupList", "apiVersion": "v1", "groups": []},
        "/api/v1": {
            "kind": "APIResourceList",
            "apiVersion": "v1",
            "groupVersion": "v1",
            "resources": [
                {"name": "namespaces", "namespaced": False, "kind": "Namespace", "verbs": ["get"]}
            ],
        },
        NAMESPACE: {
            "kind": "Namespace",
            "apiVersion": "v1",
            "metadata": {"name": "kube-system", "uid": UID},
        },
    }

    class Kubernetes(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path).path
            requests.append(path)
            document = discovery.get(path)
            self.send_response(200 if document is not None else 404)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(document).encode("utf-8"))

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Kubernetes) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            thread.join(timeout=5)


def kubeconfig(path: Path, endpoint: str) -> str:
    # The current context selects a different API even in the dedicated file.
    path.write_text(
        json.dumps(
            {
                "apiVersion": "v1",
                "kind": "Config",
                "current-context": "other",
                "clusters": [
                    {"name": name, "cluster": {"server": server}}
                    for name, server in (("reviewed", endpoint), ("other", f"{endpoint}/other"))
                ],
                "contexts": [
                    {"name": name, "context": {"cluster": name, "user": "fixture"}}
                    for name in ("reviewed", "other")
                ],
                "users": [{"name": "fixture", "user": {}}],
            }
        ),
        encoding="utf-8",
    )
    return str(path)


class NamedCheckoutBookTests(unittest.TestCase):
    def test_preparation_fences_are_valid_bash(self):
        for block in book_blocks("bash"):
            with self.subTest(first_line=block.splitlines()[0]):
                result = subprocess.run(
                    ["bash", "--noprofile", "--norc", "-n"],
                    input=block,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_book_renderer_prepares_named_jobs_for_the_exact_revision(self):
        with tempfile.TemporaryDirectory() as temporary:
            review = make_review(Path(temporary))
        [configmap] = review["configmaps"]
        self.assertEqual(configmap["kind"], "ConfigMap")
        self.assertIs(configmap["immutable"], True)
        self.assertEqual(configmap["metadata"]["namespace"], "perf-platform")
        access = ROOT / "gitops/environments/checkout-439/sources/postgres/access.yaml"
        _, policy = yaml.safe_load_all(access.read_text(encoding="utf-8"))
        [selector] = [
            source["podSelector"]["matchLabels"]
            for rule in policy["spec"]["ingress"]
            for source in rule["from"]
            if "perfeng.io/checkout-439-db-client" in source["podSelector"]["matchLabels"]
        ]
        self.assertEqual(set(review), set(STEPS))
        for step in (stage for stage in STEPS if stage != "configmaps"):
            with self.subTest(step=step):
                [job] = review[step]
                self.assertEqual(job["kind"], "Job")
                name = "execution-registry-v1" if step == "execution-registry" else step
                self.assertEqual(job["metadata"]["generateName"], f"perfeng-checkout-439-{name}-")
                namespace = "perf-generators" if step == "execution-registry" else "perf-platform"
                self.assertEqual(job["metadata"]["namespace"], namespace)
                self.assertEqual(job["spec"]["backoffLimit"], 0)
                self.assertIn(job["spec"]["activeDeadlineSeconds"], {180, 240})
                pod = job["spec"]["template"]
                self.assertIs(pod["spec"]["automountServiceAccountToken"], False)
                labels = pod.get("metadata", {}).get("labels", {})
                self.assertEqual(selector.items() <= labels.items(), step in DATABASE_STEPS)

    def test_book_renderer_rejects_changed_lock_in_the_selected_commit(self):
        with tempfile.TemporaryDirectory() as temporary:
            private = Path(temporary)
            checkout = private / "environment"
            git(ROOT, "clone", "--shared", "--quiet", "--no-checkout", str(ROOT), str(checkout))
            git(checkout, "remote", "set-url", "origin", git(ROOT, "remote", "get-url", "origin"))
            git(checkout, "checkout", "--quiet", "--detach", git(ROOT, "rev-parse", "HEAD"))
            with (checkout / LOCK).open("ab") as lock:
                lock.write(b"\n")
            git(checkout, "add", "--", str(LOCK))
            changed = git(
                checkout,
                "-c",
                "user.name=Named checkout fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit-tree",
                git(checkout, "write-tree"),
                "-p",
                "HEAD",
                "-m",
                "Change lock bytes",
            )
            output = private / "review"
            output.mkdir()
            [renderer] = [
                block for block in book_blocks("bash") if "render-checkout-preparation" in block
            ]
            result = run_bash(
                renderer,
                checkout,
                ENV_REVISION=changed,
                CHECKOUT_REVIEW_DIR=str(output),
            )
            self.assertNotEqual(result.returncode, 0)
            rendered = "\n".join(path.read_text(encoding="utf-8") for path in output.iterdir())
            self.assertIn("requires the exact reviewed Deployment Lock SHA-256", rendered)
            self.assertNotIn("kind:", rendered)

    @unittest.skipUnless(shutil.which("kubectl"), "requires the staged kubectl client")
    def test_book_preflight_checks_the_dedicated_context_endpoint_and_uid(self):
        version = subprocess.check_output(
            ["kubectl", "version", "--client", "-o", "json"], text=True, timeout=10
        )
        self.assertEqual(json.loads(version)["clientVersion"]["gitVersion"], "v1.35.0")
        [preflight] = [block for block in book_blocks("bash") if "observed_uid=" in block]
        with tempfile.TemporaryDirectory() as temporary, kubernetes_api() as (endpoint, requests):
            private = Path(temporary)
            env = {
                "CHECKOUT_KUBECONFIG": kubeconfig(private / "dedicated.json", endpoint),
                "CHECKOUT_CONTEXT": "reviewed",
                "CHECKOUT_API_ENDPOINT": endpoint,
                "CHECKOUT_CLUSTER_UID": UID,
                "KUBECONFIG": kubeconfig(private / "ambient.json", f"{endpoint}/ambient"),
                "KUBECACHEDIR": str(private / "cache"),
            }
            accepted = run_bash(preflight, ROOT, **env)
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertIn("API endpoint and kube-system UID match", accepted.stdout)
            self.assertEqual(requests.count(NAMESPACE), 1)
            self.assertTrue(
                all(path in {"/api", "/apis", "/api/v1", NAMESPACE} for path in requests)
            )

            observed = list(requests)
            wrong_endpoint = run_bash(
                preflight, ROOT, **(env | {"CHECKOUT_API_ENDPOINT": f"{endpoint}/other"})
            )
            self.assertNotEqual(wrong_endpoint.returncode, 0)
            self.assertIn("different API endpoint", wrong_endpoint.stderr)
            self.assertEqual(requests, observed)

            wrong_uid = run_bash(preflight, ROOT, **(env | {"CHECKOUT_CLUSTER_UID": "unapproved"}))
            self.assertNotEqual(wrong_uid.returncode, 0)
            self.assertIn("different kube-system UID", wrong_uid.stderr)
            self.assertEqual(requests.count(NAMESPACE), 2)
