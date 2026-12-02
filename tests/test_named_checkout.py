"""Offline render contracts for the reviewed named checkout selection."""

import shutil
import tempfile
import unittest
from collections.abc import Callable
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

    def test_reviewed_named_root_uses_manual_sync(self) -> None:
        root = self.render()
        self.assertEqual(root["metadata"]["name"], "perfeng-checkout-439-root")
        self.assertEqual(root["spec"]["source"]["targetRevision"], REVIEWED_REVISION)
        self.assertEqual(
            root["spec"]["syncPolicy"]["automated"],
            {"enabled": False, "prune": False, "selfHeal": False},
        )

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

    def test_console_requires_the_reviewed_file_mount_patch(self) -> None:
        path = GRAPH / "console-application.yaml"
        application = yaml.safe_load((self.root / path).read_text())
        source = application["spec"]["source"]
        patches = source.pop("kustomize")["patches"]
        patch = patches[0]["patch"]
        for change in (None, patch.replace("true", "false"), patch.replace("true", "1")):
            with self.subTest(patch=change):
                if change is not None:
                    source["kustomize"] = {"patches": [{**patches[0], "patch": change}]}
                changed = yaml.safe_dump(application)
                (self.root / path).write_text(changed)
                self.reviewed[path.as_posix()] = changed.encode()
                with self.assertRaisesRegex(
                    ValueError, "Invalid named checkout Console file mount patch"
                ):
                    self.render()
