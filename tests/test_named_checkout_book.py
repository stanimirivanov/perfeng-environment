"""Exercise the named checkout preparation guide at its command boundaries."""

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import yaml

from harness.command_routes import load_baseline
from tests.named_checkout_book import (
    DATABASE_STEPS,
    GUIDE,
    LOCK,
    ROOT,
    STEPS,
    book_blocks,
    git,
    make_review,
    run_bash,
)
from tests.named_checkout_kube_api import CONFIGMAPS, NAMESPACE, UID, kubeconfig, kubernetes_api

KUBECTL_SHA256 = "a2e984a18a0c063279d692533031c1eff93a262afcc0afdc517375432d060989"
JOB_DEADLINES = {180, 240}


def pinned_kubectl() -> Path:
    command = shutil.which("kubectl")
    requirement = "requires the checksum-verified kubectl v1.35.0 Linux AMD64 client"
    if not command:
        raise ValueError(f"{requirement}; kubectl is absent from PATH")
    path = Path(command).resolve()
    try:
        with path.open("rb") as client:
            digest = hashlib.file_digest(client, "sha256").hexdigest()
        if digest != KUBECTL_SHA256:
            raise ValueError(f"{requirement}; kubectl on PATH has a different checksum")
        subprocess.check_output([path, "version", "--client"], timeout=10)
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError(f"{requirement}; the selected kubectl could not run") from error
    return path


def gnu_timeout() -> Path:
    for name in ("timeout", "gtimeout", "gnutimeout"):
        command = shutil.which(name)
        if not command:
            continue
        path = Path(command).resolve()
        try:
            version = subprocess.check_output(
                [path, "--version"], env={**os.environ, "LC_ALL": "C"}, text=True, timeout=10
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if "GNU coreutils" in version:
            return path
    raise ValueError("requires GNU timeout on PATH as timeout, gtimeout or gnutimeout")


class NamedCheckoutBookTests(unittest.TestCase):
    @contextmanager
    def kubectl_fixture(self):
        try:
            kubectl, timeout = pinned_kubectl(), gnu_timeout()
        except ValueError as error:
            if os.environ.get("PERFENG_REQUIRE_NAMED_CHECKOUT_PREFLIGHT") == "1":
                self.fail(str(error))
            self.skipTest(str(error))
        with (
            tempfile.TemporaryDirectory() as temporary,
            kubernetes_api() as (endpoint, requests),
        ):
            private = Path(temporary)
            (private / "kubectl").symlink_to(kubectl)
            (private / "timeout").symlink_to(timeout)
            env = {
                "PATH": os.pathsep.join((str(private), os.environ.get("PATH", os.defpath))),
                "HOME": str(private),
                "CHECKOUT_KUBECONFIG": kubeconfig(private / "dedicated.json", endpoint),
                "CHECKOUT_CONTEXT": "reviewed",
                "CHECKOUT_API_ENDPOINT": endpoint,
                "CHECKOUT_CLUSTER_UID": UID,
                "KUBECONFIG": kubeconfig(private / "ambient.json", f"{endpoint}/ambient"),
                "KUBECACHEDIR": str(private / "cache"),
            }
            yield private, env, requests

    def test_book_shell_uses_the_fixture_executable(self):
        with tempfile.TemporaryDirectory() as temporary:
            program = Path(temporary) / "kubectl"
            program.write_text("#!/bin/sh\necho fixture-executable\n", encoding="utf-8")
            program.chmod(0o700)
            with patch.dict(os.environ, {"BASH_FUNC_kubectl%%": "() { echo inherited-function; }"}):
                result = run_bash("kubectl", ROOT, PATH=os.pathsep.join((temporary, os.defpath)))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "fixture-executable\n")

    def test_named_guide_fences_are_valid_bash(self):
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

    def test_named_guide_python_commands_reference_registered_routes(self):
        registered = load_baseline(ROOT)
        for block in book_blocks("bash"):
            for invocation in re.finditer(
                r"\buv run --locked --offline python\s+(?:-m\s+)?([^\s\\]+)", block
            ):
                target = invocation[1]
                if target == "-":
                    # The existing inline rendering check has no registered module.
                    self.assertIn("render-checkout-root", block)
                    continue
                path = target if target.endswith(".py") else target.replace(".", "/") + ".py"
                with self.subTest(path=path):
                    self.assertTrue((ROOT / path).is_file())
                    self.assertIn(f"script:{path}", registered)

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
        job_steps = STEPS[1:]
        header = "| Step | Namespace and prerequisite | Deadline | Evidence and recovery |"
        _, _, table = GUIDE.read_text(encoding="utf-8").partition(f"\n{header}\n")
        rows = table.partition("\n\n")[0].splitlines()[1:]
        self.assertEqual(len(rows), len(job_steps))
        for step, row in zip(job_steps, rows, strict=True):
            with self.subTest(step=step):
                [job] = review[step]
                self.assertEqual(job["kind"], "Job")
                name = "execution-registry-v1" if step == "execution-registry" else step
                self.assertEqual(job["metadata"]["generateName"], f"perfeng-checkout-439-{name}-")
                namespace = "perf-generators" if step == "execution-registry" else "perf-platform"
                self.assertEqual(job["metadata"]["namespace"], namespace)
                self.assertEqual(job["spec"]["backoffLimit"], 0)
                deadline = job["spec"]["activeDeadlineSeconds"]
                self.assertIn(deadline, JOB_DEADLINES)
                _, step_cell, namespace_cell, deadline_cell, _ = row.split("|", 4)
                self.assertEqual(step_cell.strip(), f"`{step}`")
                self.assertEqual(namespace_cell.partition(",")[0].strip(), f"`{namespace}`")
                self.assertEqual(deadline_cell.strip(), f"{deadline} s")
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

    def test_book_preflight_checks_the_dedicated_context_endpoint_and_uid(self):
        [preflight] = [block for block in book_blocks("bash") if "observed_uid=" in block]
        with self.kubectl_fixture() as (_, env, requests):
            endpoint = env["CHECKOUT_API_ENDPOINT"]
            accepted = run_bash(preflight, ROOT, **env)
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertIn("API endpoint and kube-system UID match", accepted.stdout)
            self.assertEqual([request.path for request in requests].count(NAMESPACE), 1)
            self.assertTrue(
                all(
                    request.path in {"/api", "/apis", "/api/v1", "/apis/batch/v1", NAMESPACE}
                    for request in requests
                )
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
            self.assertEqual([request.path for request in requests].count(NAMESPACE), 2)

    def test_book_creates_the_reviewed_immutable_configmap(self):
        [create] = [
            block
            for block in book_blocks("bash")
            if 'create -f "$CHECKOUT_REVIEW_DIR/configmaps.yaml"' in block
        ]
        with self.kubectl_fixture() as (private, env, requests):
            review_dir = private / "review"
            review_dir.mkdir()
            review = make_review(review_dir)
            [configmap] = review["configmaps"]
            result = run_bash(
                create,
                ROOT,
                CHECKOUT_REVIEW_DIR=str(review_dir),
                **env,
            )
            self.assertEqual(result.returncode, 0, f"{result.stderr}\nAPI requests: {requests}")
            self.assertIn(f"configmap/{configmap['metadata']['name']} created", result.stdout)
            [submitted] = [request for request in requests if request.method == "POST"]
            self.assertEqual(submitted.path, CONFIGMAPS)
            self.assertEqual(submitted.body, configmap)
            self.assertEqual(submitted.query.get("timeout"), ["10s"])
