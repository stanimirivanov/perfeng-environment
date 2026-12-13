"""Offline render contracts for the reviewed named checkout selection."""

import json
import shutil
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml

from scripts import gitops

ROOT = Path(__file__).resolve().parents[1]
GRAPH = Path("gitops/environments/checkout-439")
LOCK = Path("deployments/checkout-439.json")
NATIVE_REVISION = "d61a0724bbd682a790c49a80ed1392821ecdca6a"
REVIEWED_REVISION = "a" * 40
OTHER_REVISION = "b" * 40


class NamedCheckoutTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        shutil.copytree(ROOT / GRAPH, self.root / GRAPH)
        for path in (
            LOCK,
            Path("deployments/checkout-439-infrastructure.json"),
            Path("targets/checkout-439.json"),
        ):
            (self.root / path).parent.mkdir(exist_ok=True)
            shutil.copyfile(ROOT / path, self.root / path)
        shutil.copytree(ROOT / "gitops/release-workflows", self.root / "gitops/release-workflows")
        self.reviewed = {
            path.relative_to(self.root).as_posix(): path.read_bytes()
            for path in self.root.rglob("*")
            if path.is_file()
        }
        self.native = {
            path: data
            for path, data in self.reviewed.items()
            if path.startswith(f"{GRAPH}/sources/")
        }
        reader = patch.object(gitops, "revision_reader", side_effect=self.read_revision)
        reader.start()
        self.addCleanup(reader.stop)

    def read_revision(self, _root: Path, _repository: str, revision: str) -> Callable[[str], bytes]:
        if revision == REVIEWED_REVISION:
            return self.reviewed.__getitem__
        if revision in (NATIVE_REVISION, OTHER_REVISION):
            return self.native.__getitem__
        raise ValueError(f"Unknown fixture revision {revision}")

    def render(self) -> dict[str, Any]:
        return gitops.checkout_root_application(self.root, REVIEWED_REVISION, named_checkout=True)

    def preparation(self, step: str) -> str:
        return gitops.render_checkout_preparation(
            step, self.root, named_checkout=True, revision=REVIEWED_REVISION
        )

    def test_reviewed_named_root_uses_manual_sync(self) -> None:
        root = self.render()
        self.assertEqual(root["metadata"]["name"], "perfeng-checkout-439-root")
        self.assertEqual(root["spec"]["source"]["targetRevision"], REVIEWED_REVISION)
        self.assertEqual(
            root["spec"]["syncPolicy"]["automated"],
            {"enabled": False, "prune": False, "selfHeal": False},
        )

    def test_keycloak_job_uses_separate_credentials_and_matches_reviewed_ingress(self) -> None:
        job = yaml.safe_load(self.preparation("keycloak-database"))
        metadata = job["metadata"]
        self.assertEqual(metadata["namespace"], "perf-platform")
        self.assertEqual(metadata["generateName"], "perfeng-checkout-439-keycloak-database-")
        template = job["spec"]["template"]
        self.assertEqual(
            template["metadata"]["labels"]["perfeng.io/checkout-439-db-client"], "true"
        )
        pod = template["spec"]
        self.assertIs(pod["automountServiceAccountToken"], False)
        [container] = pod["containers"]
        variables = {entry["name"]: entry for entry in container["env"]}
        self.assertEqual(
            variables["PGPASSWORD"]["valueFrom"]["secretKeyRef"],
            {"name": "perfeng-postgres-auth", "key": "password"},
        )
        self.assertEqual(
            variables["KEYCLOAK_PASSWORD"]["valueFrom"]["secretKeyRef"],
            {"name": "perfeng-checkout-439-keycloak-db", "key": "password"},
        )
        self.assertEqual(variables["PGDATABASE"]["value"], "perfeng")
        self.assertEqual(variables["PGSSLMODE"]["value"], "verify-full")
        self.assertEqual(variables["PGHOST"]["value"], "postgres.perf-platform.svc.cluster.local")
        self.assertEqual(variables["PGSSLROOTCERT"]["value"], "/etc/perfeng/postgres-trust/ca.pem")
        self.assertIn(
            {
                "name": "postgres-trust",
                "mountPath": "/etc/perfeng/postgres-trust",
                "readOnly": True,
            },
            container["volumeMounts"],
        )
        self.assertIn(
            {
                "name": "postgres-trust",
                "configMap": {
                    "name": "perfeng-checkout-439-postgres-ca",
                    "items": [{"key": "ca.pem", "path": "ca.pem"}],
                },
            },
            pod["volumes"],
        )

    def test_exact_migrator_and_checked_ledger_replace_the_legacy_inputs(self) -> None:
        job = yaml.safe_load(self.preparation("migration"))
        pod = job["spec"]["template"]["spec"]
        [container] = pod["containers"]
        self.assertEqual(
            container["image"],
            "ghcr.io/stanimirivanov/perfeng-control-plane@sha256:"
            "2eecee71078c1071eefcc48288f242701062dff5ed2c06b2d94548348c8a7bc7",
        )
        self.assertEqual(pod["imagePullSecrets"], [{"name": "perfeng-control-plane-registry"}])
        variables = {entry["name"]: entry for entry in container["env"]}
        self.assertEqual(
            variables["PERFENG_DATABASE_URL"]["value"],
            "postgresql://perfeng_migration@postgres.perf-platform.svc.cluster.local:5432/perfeng"
            "?sslmode=verify-full&sslrootcert=/etc/perfeng/postgres-trust/ca.pem"
            "&connect_timeout=10",
        )
        self.assertEqual(
            variables["PGPASSWORD"]["valueFrom"]["secretKeyRef"],
            {"name": "perfeng-control-plane-database", "key": "migration-password"},
        )
        [configmap] = yaml.safe_load_all(self.preparation("configmaps"))
        self.assertIs(configmap["immutable"], True)
        self.assertNotIn("database-roles.sh", configmap["data"])
        sql = configmap["data"]["schema-qualification.sql"]
        self.assertIn("SELECT count(*) FROM actual)=30", sql)
        self.assertIn("0030_named_checkout_admission.sql", sql)
        self.assertIn(
            "perfeng_control.bind_named_checkout", configmap["data"]["runtime-grants.sql"]
        )
        legacy = gitops.render_checkout_preparation("migration", self.root)
        self.assertIn("migration-url", legacy)
        self.assertNotIn("perfeng.io/checkout-439-db-client", legacy)

    def test_preparation_refuses_lock_changes_even_with_a_matching_revision(self) -> None:
        changed = self.reviewed[LOCK.as_posix()] + b"\n"
        (self.root / LOCK).write_bytes(changed)
        self.reviewed[LOCK.as_posix()] = changed
        with self.assertRaisesRegex(ValueError, "exact reviewed Deployment Lock SHA-256"):
            self.preparation("migration")

    def test_preparation_refuses_inputs_from_a_different_revision(self) -> None:
        path = self.root / GRAPH / "preparation/keycloak-database.sh"
        path.write_text("echo unexpected\n")
        with self.assertRaisesRegex(ValueError, "preparation differs from the reviewed commit"):
            self.preparation("keycloak-database")

    def test_book_commands_render_only_the_database_pods_with_postgres_ingress(self) -> None:
        _, policy = yaml.safe_load_all(
            (self.root / GRAPH / "sources/postgres/access.yaml").read_text()
        )
        job_selectors = [
            source["podSelector"]["matchLabels"]
            for rule in policy["spec"]["ingress"]
            for source in rule["from"]
            if "perfeng.io/checkout-439-db-client" in source["podSelector"]["matchLabels"]
        ]
        [job_selector] = job_selectors
        database_steps = (
            "keycloak-database",
            "database-roles",
            "migration",
            "schema-qualification",
            "runtime-grants",
        )
        for step in (*database_steps, "bucket", "execution-registry"):
            with self.subTest(step=step):
                output = StringIO()
                argv = [
                    "scripts/gitops.py",
                    "render-checkout-preparation",
                    "--named-checkout",
                    "--revision",
                    REVIEWED_REVISION,
                    "--step",
                    step,
                ]
                with (
                    patch.object(sys, "argv", argv),
                    patch.object(gitops.cluster, "ROOT", self.root),
                ):
                    with redirect_stdout(output):
                        self.assertEqual(gitops.main(), 0)
                job = yaml.safe_load(output.getvalue())
                template = job["spec"]["template"]
                pod_labels = template.get("metadata", {}).get("labels", {})
                self.assertEqual(job_selector.items() <= pod_labels.items(), step in database_steps)
                self.assertNotIn("sslmode=disable", output.getvalue())
                self.assertNotIn("migration-url", output.getvalue())

    def test_preparation_cli_refuses_unbound_or_mutating_named_renders(self) -> None:
        for flags in ([], ["--execute", "--revision", REVIEWED_REVISION], ["--revision", "main"]):
            with self.subTest(flags=flags):
                output = StringIO()
                argv = [
                    "scripts/gitops.py",
                    "render-checkout-preparation",
                    "--named-checkout",
                    "--step",
                    "keycloak-database",
                    *flags,
                ]
                with (
                    patch.object(sys, "argv", argv),
                    patch.object(gitops.cluster, "ROOT", self.root),
                ):
                    with redirect_stdout(output):
                        self.assertEqual(gitops.main(), 1)
                self.assertIn("Local GitOps error", output.getvalue())
                self.assertNotIn("kind: Job", output.getvalue())

    def test_changed_lock_bytes_refuse_the_reviewed_root(self) -> None:
        (self.root / LOCK).write_bytes(self.reviewed[LOCK.as_posix()] + b"\n")

        with self.assertRaisesRegex(
            ValueError, "lock differs from the reviewed Environment commit"
        ):
            self.render()

    def test_native_source_change_refuses_the_reviewed_root(self) -> None:
        path = GRAPH / "sources/console/console.yaml"
        (self.root / path).write_bytes(self.native[path.as_posix()] + b"\n")

        with self.assertRaisesRegex(ValueError, "console source differs from its pinned revision"):
            self.render()

    def test_reviewed_child_cannot_enable_automatic_sync(self) -> None:
        path = GRAPH / "seaweedfs-application.yaml"
        application = yaml.safe_load((self.root / path).read_text())
        application["spec"]["syncPolicy"]["automated"]["enabled"] = True
        changed = yaml.safe_dump(application)
        (self.root / path).write_text(changed)
        self.reviewed[path.as_posix()] = changed.encode()

        with self.assertRaisesRegex(ValueError, "Invalid named checkout Application seaweedfs"):
            self.render()

    def test_native_source_cannot_select_another_commit_with_matching_bytes(self) -> None:
        path = GRAPH / "console-application.yaml"
        changed = (self.root / path).read_text().replace(NATIVE_REVISION, OTHER_REVISION)
        (self.root / path).write_text(changed)
        self.reviewed[path.as_posix()] = changed.encode()

        with self.assertRaisesRegex(ValueError, "Invalid named checkout native source console"):
            self.render()

    def test_postgres_requires_both_exact_sources(self) -> None:
        path = self.root / GRAPH / "postgres-application.yaml"
        application = yaml.safe_load(path.read_text())
        sources = application["spec"]["sources"]
        for changed in ({}, [sources[0]], [sources[0], None]):
            with self.subTest(sources=changed):
                application["spec"]["sources"] = changed
                path.write_text(yaml.safe_dump(application))
                with self.assertRaisesRegex(
                    ValueError, "Invalid named checkout PostgreSQL TLS source"
                ):
                    self.render()

    def test_console_requires_a_deployment_with_the_reviewed_container(self) -> None:
        path = GRAPH / "sources/console/console.yaml"
        deployment = next(yaml.safe_load_all((self.root / path).read_text()))
        for containers in (None, {}, [None], []):
            with self.subTest(containers=containers):
                deployment["spec"]["template"]["spec"]["containers"] = containers
                changed = yaml.safe_dump(deployment)
                (self.root / path).write_text(changed)
                self.native[path.as_posix()] = changed.encode()
                with self.assertRaisesRegex(
                    ValueError, "Invalid named checkout Console Deployment"
                ):
                    self.render()

        changed = "kind: Service\n"
        (self.root / path).write_text(changed)
        self.native[path.as_posix()] = changed.encode()
        with self.assertRaisesRegex(ValueError, "Invalid named checkout Console Deployment"):
            self.render()

    def test_console_requires_file_mounts_and_removal_of_the_pull_secret(self) -> None:
        path = GRAPH / "console-application.yaml"
        application = yaml.safe_load((self.root / path).read_text())
        source = application["spec"]["source"]
        patches = source.pop("kustomize")["patches"]
        patch = patches[0]["patch"]
        mounts_only = [op for op in json.loads(patch) if op["path"].endswith("/volumeMounts")]
        for change in (
            None,
            json.dumps(mounts_only),
            patch.replace("true", "false"),
            patch.replace("true", "1"),
        ):
            with self.subTest(patch=change):
                if change is not None:
                    source["kustomize"] = {"patches": [{**patches[0], "patch": change}]}
                changed = yaml.safe_dump(application)
                (self.root / path).write_text(changed)
                self.reviewed[path.as_posix()] = changed.encode()
                with self.assertRaisesRegex(ValueError, "Invalid named checkout Console Pod patch"):
                    self.render()
