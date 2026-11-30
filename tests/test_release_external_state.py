"""Offline contract checks for the staged external-state preparation workflow."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from scripts import gitops

ROOT = Path(__file__).resolve().parents[1]
DIRECTORY = ROOT / "gitops/release-workflows"


class ReleaseExternalStateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow = yaml.safe_load((DIRECTORY / "release-external-state.yaml").read_text())
        cls.templates = {item["name"]: item for item in cls.workflow["spec"]["templates"]}
        cls.children = {
            name: yaml.safe_load((DIRECTORY / filename).read_text())
            for name, filename in (
                ("task-selection", "release-task-selection-v3.yaml"),
                ("bucket", "prepare-bucket.yaml"),
                ("database-roles", "prepare-database-roles.yaml"),
                ("execution-registry", "prepare-execution-registry.yaml"),
            )
        }
        cls.rbac = [
            obj
            for name in (
                "serviceaccount",
                "workflow-access",
                "cluster-identity",
                "platform-jobs",
                "generator-jobs",
            )
            for obj in yaml.safe_load_all(
                (DIRECTORY / "rbac/external-state" / f"{name}.yaml").read_text(encoding="utf-8")
            )
        ]

    def test_preflight_precedes_all_mutation_and_selection_is_bound(self) -> None:
        spec = self.workflow["spec"]
        self.assertEqual(spec["serviceAccountName"], "release-external-state")
        self.assertEqual(
            spec["synchronization"]["mutexes"], [{"name": "perfeng-local-external-state"}]
        )
        steps = [group[0] for group in self.templates["prepare"]["steps"]]
        self.assertEqual(
            [step["name"] for step in steps],
            ["preflight", "task-selection", "bucket", "database-roles", "execution-registry"],
        )
        self.assertEqual(
            steps[0]["templateRef"],
            {"name": "perfeng-release-preflight-v3", "template": "preflight"},
        )
        self.assertEqual(set(self.templates), {"prepare"})
        self.assertEqual(
            {item["name"] for item in self.templates["prepare"]["outputs"]["parameters"]},
            {"preflight-result", "bucket-job", "database-job", "registry-job"},
        )
        for step in steps[1:]:
            child = self.children[step["name"]]
            self.assertEqual(
                step["templateRef"],
                {"name": child["metadata"]["name"], "template": "run"},
            )
            self.assertEqual(child["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"], "-1")
        self.assertEqual(
            self.workflow["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"], "1"
        )
        script = str(DIRECTORY / "verifiers-v3/release_runtime_v3.py")
        lock_bytes = (ROOT / "deployments/local-control-plane.json").read_bytes()
        lock_digest = "sha256:" + hashlib.sha256(lock_bytes).hexdigest()
        selection_args = {
            item["name"]: item["value"] for item in steps[1]["arguments"]["parameters"]
        }
        self.assertEqual(selection_args["expected-environment"], "perfeng-local")
        self.assertEqual(
            selection_args["expected-lock-path"], "deployments/local-control-plane.json"
        )
        self.assertEqual(
            selection_args["expected-lock-digest"],
            lock_digest,
            "Promote the reviewed external-state task selection with the control-plane lock",
        )
        different_bytes = lock_bytes + b"\n"
        self.assertEqual(json.loads(lock_bytes), json.loads(different_bytes))
        for environment, digest, expected in (
            ("perfeng-local", lock_digest, 0),
            ("other", lock_digest, 1),
            ("perfeng-local", "sha256:" + "0" * 64, 1),
            ("perfeng-local", "sha256:" + hashlib.sha256(different_bytes).hexdigest(), 1),
        ):
            with self.subTest(environment=environment, digest=digest):
                result = subprocess.run(
                    [sys.executable, script, "selection"],
                    env={
                        **os.environ,
                        "PREFLIGHT_RESULT": json.dumps(
                            {
                                "environment": environment,
                                "lockDigests": {"deployments/local-control-plane.json": digest},
                            }
                        ),
                        "EXPECTED_ENVIRONMENT": selection_args["expected-environment"],
                        "EXPECTED_LOCK_PATH": selection_args["expected-lock-path"],
                        "EXPECTED_LOCK_DIGEST": selection_args["expected-lock-digest"],
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=30,
                )
                self.assertEqual(result.returncode, expected)

    def test_jobs_use_existing_secrets_and_retain_failure_evidence(self) -> None:
        jobs = {
            name: self.children[name]["spec"]["templates"][0]["resource"]
            for name in ("bucket", "database-roles", "execution-registry")
        }
        for resource in jobs.values():
            self.assertEqual(resource["action"], "create")
            self.assertEqual(resource["successCondition"], "status.succeeded > 0")
            self.assertEqual(resource["failureCondition"], "status.failed > 0")
            manifest = yaml.safe_load(resource["manifest"])
            self.assertEqual(manifest["kind"], "Job")
            self.assertEqual(manifest["spec"]["backoffLimit"], 0)
            self.assertNotIn("ttlSecondsAfterFinished", manifest["spec"])
            self.assertFalse(manifest["spec"]["template"]["spec"]["automountServiceAccountToken"])
            self.assertIn("generateName", manifest["metadata"])
            for container in manifest["spec"]["template"]["spec"]["containers"]:
                self.assertIn("@sha256:", container["image"])
                self.assertEqual(container["resources"]["limits"]["memory"], "256Mi")
        bucket = yaml.safe_load(jobs["bucket"]["manifest"])
        database = yaml.safe_load(jobs["database-roles"]["manifest"])
        registry = yaml.safe_load(jobs["execution-registry"]["manifest"])
        self.assertEqual(bucket["metadata"]["namespace"], "perf-platform")
        self.assertEqual(database["metadata"]["namespace"], "perf-platform")
        self.assertEqual(registry["metadata"]["namespace"], "perf-generators")
        self.assertIn("perfeng-s3-auth", jobs["bucket"]["manifest"])
        self.assertIn("perfeng-control-plane-database", jobs["database-roles"]["manifest"])
        self.assertIn("perfeng-execution-registry", jobs["execution-registry"]["manifest"])
        self.assertEqual(len(registry["spec"]["template"]["spec"]["containers"]), 3)
        self.assertNotIn("kind: Secret", (DIRECTORY / "release-external-state.yaml").read_text())

    def test_checkout_preparation_reuses_native_jobs_with_checkout_names(self) -> None:
        for step, filename in (
            ("bucket", "prepare-bucket.yaml"),
            ("database-roles", "prepare-database-roles.yaml"),
            ("migration", "schema-migration-job-v1.yaml"),
            ("schema-qualification", "schema-qualification-job-v1.yaml"),
            ("runtime-grants", "runtime-grants-job-v1.yaml"),
            ("execution-registry", "prepare-execution-registry.yaml"),
        ):
            with self.subTest(step=step):
                source = yaml.safe_load((DIRECTORY / filename).read_text(encoding="utf-8"))
                expected = yaml.safe_load(source["spec"]["templates"][0]["resource"]["manifest"])
                native = yaml.safe_load(gitops.render_checkout_preparation(step))
                self.assertEqual(native["apiVersion"], "batch/v1")
                self.assertEqual(native["kind"], "Job")
                name = (
                    "perfeng-checkout-execution-registry-v1-"
                    if step == "execution-registry"
                    else f"perfeng-checkout-{step}-"
                )
                self.assertEqual(native["metadata"]["generateName"], name)
                self.assertEqual(native["metadata"]["namespace"], expected["metadata"]["namespace"])
                self.assertNotIn("{{workflow", yaml.safe_dump(native))
                pod = expected["spec"]["template"]["spec"]
                if step == "execution-registry":
                    pod["containers"] = [
                        item for item in pod["containers"] if item["name"] in {"k6", "analysis"}
                    ]
                    self.assertEqual(
                        [item["name"] for item in pod["containers"]], ["k6", "analysis"]
                    )
                self.assertEqual(native["spec"], expected["spec"])
                self.assertNotIn("ttlSecondsAfterFinished", native["spec"])

    def test_checkout_registry_preparation_refuses_drift_in_selected_digest(self) -> None:
        filename = "prepare-execution-registry.yaml"
        template = (DIRECTORY / filename).read_text(encoding="utf-8")
        for selected_digest in (
            "f40f15780dd4eb8124a327c5d7a051848276494bec77f2c18590520be5c5c962",
            "450de3e28fe4b61627d49e053549c94e7f0a6bb4dc3df8d53bbabe5474f02ed9",
        ):
            with self.subTest(digest=selected_digest), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path = root / "gitops/release-workflows" / filename
                path.parent.mkdir(parents=True)
                path.write_text(template.replace(selected_digest, "1" * 64), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "selected k6 and Analysis images"):
                    gitops.render_checkout_preparation("execution-registry", root)

    def test_checkout_preparation_selects_only_existing_immutable_inputs(self) -> None:
        configmaps = [
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": name, "namespace": "perf-platform"},
                "immutable": True,
            }
            for name in (
                "perfeng-external-state-scripts-v1",
                "perfeng-schema-qualification-sql-v1",
                "perfeng-runtime-grants-sql-v1",
                "perfeng-release-verifiers-v3",
            )
        ]
        command = ["kubectl", "kustomize", str(DIRECTORY)]
        result = subprocess.CompletedProcess(command, 0, stdout=yaml.safe_dump_all(configmaps))
        with patch.object(gitops.subprocess, "run", return_value=result) as run:
            objects = list(yaml.safe_load_all(gitops.render_checkout_preparation("configmaps")))
        run.assert_called_once_with(
            command, capture_output=True, encoding="utf-8", check=True, timeout=30
        )
        names = {obj["metadata"]["name"] for obj in objects}
        self.assertEqual(len(objects), 3)
        self.assertEqual(
            names,
            {
                "perfeng-external-state-scripts-v1",
                "perfeng-schema-qualification-sql-v1",
                "perfeng-runtime-grants-sql-v1",
            },
        )
        for obj in objects:
            self.assertEqual(obj["kind"], "ConfigMap")
            self.assertEqual(obj["metadata"]["namespace"], "perf-platform")
            self.assertIs(obj["immutable"], True)

    def test_script_configmap_is_versioned_immutable_and_mounted(self) -> None:
        kustomization = yaml.safe_load((DIRECTORY / "kustomization.yaml").read_text())
        self.assertEqual(
            [item["name"] for item in kustomization["configMapGenerator"]],
            [
                "perfeng-external-state-scripts-v1",
                "perfeng-release-verifiers-v3",
            ],
        )
        generator = kustomization["configMapGenerator"][0]
        self.assertEqual(generator["namespace"], "perf-platform")
        self.assertTrue(generator["options"]["disableNameSuffixHash"])
        self.assertEqual(generator["options"]["annotations"]["argocd.argoproj.io/sync-wave"], "-2")
        self.assertIn("/immutable", kustomization["patches"][0]["patch"])
        for name in ("bucket", "database-roles"):
            script_file = name + ".sh"
            self.assertIn("scripts/" + script_file, generator["files"])
            script = (DIRECTORY / "scripts" / script_file).read_bytes()
            self.assertNotIn(b"\r", script)
            self.assertGreater(len(script), 100)
            resource = self.children[name]["spec"]["templates"][0]["resource"]
            job = yaml.safe_load(resource["manifest"])
            pod = job["spec"]["template"]["spec"]
            self.assertEqual(pod["volumes"][0]["configMap"]["name"], generator["name"])
            self.assertEqual(
                pod["containers"][0]["command"],
                ["/bin/sh", "-e", "/opt/perfeng-release/" + script_file],
            )
            self.assertEqual(
                pod["containers"][0]["volumeMounts"][0]["mountPath"], "/opt/perfeng-release"
            )
            self.assertNotIn("args", pod["containers"][0])

    def test_all_workflow_templates_are_linted_together(self) -> None:
        workflow_files = [
            "gitops/release-workflows/" + file.name
            for file in DIRECTORY.glob("*.yaml")
            if any(
                document.get("kind") == "WorkflowTemplate"
                for document in yaml.safe_load_all(file.read_text())
            )
        ]
        lint_lines = [
            line
            for line in (ROOT / "Makefile").read_text().splitlines()
            if line.startswith("\targo lint --offline")
        ]
        self.assertEqual(len(lint_lines), 1)
        self.assertTrue(workflow_files)
        self.assertEqual(
            lint_lines[0].strip(),
            "argo lint --offline --kinds=workflowtemplates gitops/release-workflows",
        )

    def test_rbac_is_namespaced_for_job_writes(self) -> None:
        self.assertEqual(
            [item["kind"] for item in self.rbac],
            [
                "ServiceAccount",
                "Role",
                "RoleBinding",
                "ClusterRole",
                "ClusterRoleBinding",
                "Role",
                "RoleBinding",
                "Role",
                "RoleBinding",
            ],
        )
        for role in (self.rbac[5], self.rbac[7]):
            self.assertIn(role["metadata"]["namespace"], {"perf-platform", "perf-generators"})
            self.assertEqual(
                role["rules"],
                [
                    {
                        "apiGroups": ["batch"],
                        "resources": ["jobs"],
                        "verbs": ["create", "get", "watch"],
                    }
                ],
            )
        self.assertEqual(self.rbac[3]["rules"][0]["resourceNames"], ["kube-system"])


if __name__ == "__main__":
    unittest.main()
