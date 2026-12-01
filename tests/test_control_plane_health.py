import hashlib
import io
import json
import tempfile
import unittest
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import call, patch

from scripts import control_plane_health as health
from scripts import gitops
from scripts.control_plane_release import CHECKOUT_LOCK, CheckoutBinding, DeploymentLock

RELEASE = DeploymentLock(
    "ghcr.io/stanimirivanov/perfeng-control-plane@sha256:" + "1" * 64,
    "a" * 40,
    "b" * 40,
    "charts/control-plane",
    "1.0.0",
    "bundle/1.0.0",
    "1.0.0",
    "0.13.0",
    "perfeng-control-plane-runtime-" + "1" * 12,
    "perfeng-runtime-registry-" + "2" * 12,
)
ITEMS = [
    {"key": "jobs--analysis.yaml", "path": "jobs/analysis.yaml"},
    {"key": "registry.json", "path": "registry.json"},
]


def live_resources() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    deployment: dict[str, Any] = {
        "metadata": {"name": "control-plane", "namespace": "perf-platform", "generation": 2},
        "spec": {
            "replicas": 1,
            "template": {
                "spec": {
                    "containers": [
                        {
                            "name": "control-plane",
                            "image": RELEASE.image,
                            "envFrom": [
                                {"configMapRef": {"name": RELEASE.runtime_config_map}},
                                {"secretRef": {"name": "perfeng-control-plane-runtime"}},
                            ],
                        }
                    ],
                    "imagePullSecrets": [{"name": "perfeng-control-plane-registry"}],
                    "nodeSelector": {"workload": "control-plane"},
                    "tolerations": [
                        {
                            "key": "node-role.kubernetes.io/control-plane",
                            "operator": "Exists",
                            "effect": "NoSchedule",
                        }
                    ],
                    "volumes": [
                        {
                            "name": "authentication",
                            "secret": {"secretName": "perfeng-control-plane-authentication"},
                        },
                        {
                            "name": "registry",
                            "configMap": {"name": RELEASE.registry_config_map, "items": ITEMS},
                        },
                    ],
                }
            },
        },
        "status": {"observedGeneration": 2, "updatedReplicas": 1, "availableReplicas": 1},
    }
    service: dict[str, Any] = {
        "metadata": {"name": "control-plane", "namespace": "perf-platform"},
        "spec": {
            "type": "ClusterIP",
            "selector": {
                "app.kubernetes.io/name": "perfeng-control-plane",
                "app.kubernetes.io/instance": "control-plane",
            },
            "ports": [{"name": "http", "port": 8080, "protocol": "TCP", "targetPort": "http"}],
        },
    }
    pods: dict[str, Any] = {
        "items": [
            {
                "spec": {"containers": [{"image": RELEASE.image}]},
                "status": {
                    "phase": "Running",
                    "conditions": [{"type": "Ready", "status": "True"}],
                    "containerStatuses": [
                        {
                            "ready": True,
                            "imageID": "ghcr.io/stanimirivanov/perfeng-control-plane@sha256:"
                            + "2" * 64,
                        }
                    ],
                },
            }
        ]
    }
    return deployment, service, pods


class ControlPlaneHealthTests(unittest.TestCase):
    def test_checkout_384_refuses_live_use_before_reading_any_binding(self) -> None:
        output = io.StringIO()
        with (
            patch(
                "sys.argv",
                [
                    "control_plane_health.py",
                    "--checkout-384",
                    "--execute",
                    "--revision",
                    "1" * 40,
                    "--checkout-binding",
                    "unread-binding.json",
                    "--kubeconfig",
                    "unread-kubeconfig",
                    "--stage",
                    "substrate",
                ],
            ),
            patch.object(health.cluster, "run") as run,
            redirect_stdout(output),
        ):
            self.assertEqual(health.main(), 1)
        self.assertIn("checkout-384 preview is offline only", output.getvalue())
        run.assert_not_called()

    def test_checkout_preview_checks_binding_without_using_cluster(self) -> None:
        root = Path(__file__).resolve().parents[1]
        revision = "1" * 40
        fingerprint = "2" * 64
        binding = {
            "schemaVersion": 1,
            "environmentRevision": revision,
            "deploymentLockSha256": hashlib.sha256((root / CHECKOUT_LOCK).read_bytes()).hexdigest(),
            "profileFingerprint": fingerprint,
            "clusterName": "perfeng-rehearsal",
            "clusterUID": "67d011ee-f931-427a-a568-27d65231992b",
            "apiServer": "https://127.0.0.1:48927",
        }
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(
                gitops, "revision_reader", return_value=lambda path: (root / path).read_bytes()
            ),
            patch.object(
                health, "validate_release", return_value=gitops.load_lock(root / CHECKOUT_LOCK)
            ),
            patch.object(health, "checkout_profile", return_value=({}, fingerprint)),
            patch.object(health.cluster, "run") as run,
            redirect_stdout(io.StringIO()),
        ):
            path = Path(directory) / "binding.json"
            with patch(
                "sys.argv",
                [
                    "control_plane_health.py",
                    "--revision",
                    revision,
                    "--checkout-binding",
                    str(path),
                ],
            ):
                path.write_text(json.dumps(binding))
                self.assertEqual(health.main(), 0)
                for field, value in {
                    "environmentRevision": "3" * 40,
                    "deploymentLockSha256": "3" * 64,
                    "profileFingerprint": "3" * 64,
                }.items():
                    with self.subTest(field=field):
                        path.write_text(json.dumps({**binding, field: value}))
                        self.assertEqual(health.main(), 1)
        run.assert_not_called()

    def test_checkout_refuses_a_recreated_cluster_before_observing_other_resources(self) -> None:
        binding = CheckoutBinding(
            "perfeng-rehearsal", "67d011ee-f931-427a-a568-27d65231992b", "https://127.0.0.1:48927"
        )
        with patch(
            "scripts.control_plane_health.cluster.run",
            return_value=json.dumps({"metadata": {"name": "kube-system", "uid": "recreated"}}),
        ) as run:
            with self.assertRaisesRegex(ValueError, "UID"):
                health.verify_checkout_substrate(
                    ["kubectl", "--context", binding.context], binding, {}
                )
        run.assert_called_once_with(
            [
                "kubectl",
                "--context",
                "kind-perfeng-rehearsal",
                "get",
                "namespace",
                "kube-system",
                "-o",
                "json",
            ]
        )

    def test_checkout_refuses_unbounded_or_malformed_kubeconfig_before_cluster_reads(self) -> None:
        binding = CheckoutBinding(
            "perfeng-rehearsal", "67d011ee-f931-427a-a568-27d65231992b", "https://127.0.0.1:48927"
        )
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(health.cluster, "verify_local_docker") as docker,
            patch.object(health.cluster, "run") as run,
        ):
            kubeconfig = Path(directory) / "checkout.kubeconfig"
            for content, message in (
                (b"#" * (64 * 1024 + 1), "kubeconfig exceeds the 65536-byte limit"),
                (b"users: [private-example-token\n", "Invalid dedicated checkout kubeconfig"),
                (b"users: !!int private-example-token\n", "Invalid dedicated checkout kubeconfig"),
            ):
                with self.subTest(message=message):
                    kubeconfig.write_bytes(content)
                    with self.assertRaisesRegex(ValueError, message) as raised:
                        health.checkout_kubectl(kubeconfig, binding)
                    self.assertNotIn("private-example-token", str(raised.exception))
                    self.assertIsNone(raised.exception.__cause__)
        docker.assert_not_called()
        run.assert_not_called()

    def test_checkout_admits_only_empty_workload_namespaces_or_an_owned_root(self) -> None:
        root_name = "perfeng-local-checkout-root"
        root = {
            "metadata": {
                "name": root_name,
                "namespace": "argocd",
                "labels": {"app.kubernetes.io/managed-by": "perfeng-environment"},
            },
            "spec": {"source": {"targetRevision": "1" * 40}},
        }
        namespaces = ("perf-generators", "perf-platform", "perf-sut")
        initial = [
            json.dumps(
                {"metadata": {"labels": {"app.kubernetes.io/managed-by": "k8s-infrastructure"}}}
            ),
            *[
                json.dumps(
                    {
                        "metadata": {"generation": 1},
                        "spec": {},
                        "status": {"observedGeneration": 1, "readyReplicas": 1},
                    }
                )
            ]
            * 3,
        ]
        namespace_reads = [
            call(["kubectl", "get", "namespace", name, "--ignore-not-found", "-o", "json"])
            for name in namespaces
        ]
        for apps, result, refusal, reads in (
            ([], ["", "", ""], None, namespace_reads),
            (
                [],
                ["", '{"metadata":{"name":"perf-platform"}}'],
                "already exists",
                namespace_reads[:2],
            ),
            ([], [ValueError("lookup failed")], "Cannot verify", namespace_reads[:1]),
            ([root], [], None, []),
            (
                [{"metadata": {**root["metadata"], "labels": {}}, "spec": root["spec"]}],
                [],
                "unrelated or differently selected",
                [],
            ),
        ):
            with (
                self.subTest(apps=apps, refusal=refusal),
                patch.object(
                    health.cluster,
                    "run",
                    side_effect=[*initial, json.dumps({"items": apps}), *result],
                ) as run,
            ):
                with (
                    nullcontext()
                    if refusal is None
                    else self.assertRaisesRegex(ValueError, refusal)
                ):
                    health.verify_checkout_gitops(
                        ["kubectl"],
                        {root_name: root},
                        root_name=root_name,
                        workload_namespaces=namespaces,
                        synced=False,
                    )
                self.assertEqual(run.call_args_list[5:], reads)

    @patch("scripts.control_plane_health.control_plane_runtime.registry_paths")
    def test_live_resources_require_exact_identity_and_readiness(self, paths) -> None:
        paths.return_value = ["jobs/analysis.yaml", "registry.json"]
        deployment, service, pods = live_resources()

        health.validate_deployment(deployment, RELEASE)
        health.validate_service(service)
        health.validate_pods(pods, RELEASE)
        responses = [
            "",
            json.dumps(deployment),
            json.dumps(service),
            json.dumps(pods),
            "ok\n",
            "ok\n",
            "perfeng_control_plane_ready 1\n",
        ]
        with patch("scripts.control_plane_health.cluster.run", side_effect=responses) as run:
            health.verify_resources(["kubectl"], RELEASE)
        self.assertNotIn("helm", " ".join(str(call) for call in run.call_args_list))

        deployment["spec"]["template"]["spec"]["containers"][0]["image"] = "tagged"
        with self.assertRaises(ValueError):
            health.validate_deployment(deployment, RELEASE)

    def test_operational_endpoints_have_bounded_acceptance(self) -> None:
        health.validate_endpoint("livez", "ok\n")
        health.validate_endpoint("readyz", "ok\n")
        health.validate_endpoint("metrics", "perfeng_control_plane_ready 1\n")
        with self.assertRaises(ValueError):
            health.validate_endpoint("readyz", '{"status":"ok"}')

    @patch("scripts.control_plane_health.verify_resources")
    @patch("scripts.control_plane_health.postgres.kubectl", return_value=["kubectl"])
    @patch("scripts.control_plane_health.control_plane_runtime.execute")
    @patch("scripts.control_plane_health.control_plane_migration.execute")
    @patch("scripts.control_plane_health.validate_release", return_value=RELEASE)
    def test_verification_uses_gitops_resources_without_helm_history(
        self,
        validate_release,
        migration_execute,
        runtime_execute,
        kubectl,
        verify_resources,
    ) -> None:
        root = Path("workspace/perfeng-environment")

        with (
            patch(
                "scripts.control_plane_health.execution_registry.selected_images",
                return_value=("image",),
            ),
            patch("scripts.control_plane_health.execution_registry.ensure_secret") as execution,
            patch("scripts.control_plane_health.benchmark_authority.verify") as authority,
        ):
            health.verify(root)
        execution.assert_called_once_with(root, ("image",), create=False)
        authority.assert_called_once_with(root, RELEASE)

        validate_release.assert_called_once_with(
            root / "deployments/local-control-plane.json",
            root.parent / "perfeng-k8s",
            root.parent / "perfeng-control-plane",
        )
        migration_execute.assert_called_once_with("health", root)
        runtime_execute.assert_called_once_with("health", root)
        kubectl.assert_called_once_with(root)
        verify_resources.assert_called_once_with(["kubectl"], RELEASE)


if __name__ == "__main__":
    unittest.main()
