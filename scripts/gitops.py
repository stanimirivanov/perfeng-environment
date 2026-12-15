"""Validate, bootstrap and inspect the local Argo CD GitOps control plane."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import subprocess
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

if __package__:
    from . import (
        benchmark_authority,
        cluster,
        control_plane_health,
        gitops_status,
        native_target_release,
        object_store,
        postgres,
        resource_metrics_health,
        resource_metrics_release,
    )
    from .control_plane_registry import valid_token
    from .control_plane_release import (
        CHECKOUT_LOCK,
        CONTROL_PLANE_HTTP_PORT,
        DEPLOYMENT_REPOSITORY,
        REVISION,
        DeploymentLock,
        load_lock,
        revision_reader,
        string,
    )
    from .workspace import unique_object
else:
    import benchmark_authority
    import cluster
    import control_plane_health
    import gitops_status
    import native_target_release
    import object_store
    import postgres
    import resource_metrics_health
    import resource_metrics_release
    from control_plane_registry import valid_token
    from control_plane_release import (
        CHECKOUT_LOCK,
        CONTROL_PLANE_HTTP_PORT,
        DEPLOYMENT_REPOSITORY,
        REVISION,
        DeploymentLock,
        load_lock,
        revision_reader,
        string,
    )
    from workspace import unique_object

NAMESPACE = "argocd"
OWNER = "perfeng-environment"
INFRASTRUCTURE_OWNER = "k8s-infrastructure"
ROOT_APPLICATION = "perfeng-local-root"
ACTIONS = ("validate", "bootstrap", "health")
SAMPLE_SUT_APPLICATION = "perfeng-local-sample-sut"
POSTGRES_APPLICATION = "perfeng-local-postgres"
SEAWEEDFS_APPLICATION = "perfeng-local-seaweedfs"
CONTROL_PLANE_APPLICATION = "perfeng-local-control-plane"
CONTROL_PLANE_NAMESPACE = "perf-platform"
REPOSITORY_CREDENTIALS = "perfeng-github-repository-credentials"
REPOSITORY_PREFIX = "https://github.com/stanimirivanov"
REPOSITORY_URL = REPOSITORY_PREFIX + "/perfeng-environment.git"
TOKEN_ENVIRONMENT_VARIABLE = "PERFENG_REPOSITORIES_CONTENTS_READ_TOKEN"
CONTROL_PLANE_REGISTRY_ITEMS = [
    {"key": "identities--environment.json", "path": "identities/environment.json"},
    {"key": "jobs--analysis.yaml", "path": "jobs/analysis.yaml"},
    {"key": "jobs--benchmark.json", "path": "jobs/benchmark.json"},
    {"key": "jobs--checkout.json", "path": "jobs/checkout.json"},
    {"key": "jobs--reporting.yaml", "path": "jobs/reporting.yaml"},
    {"key": "policies--checkout-smoke.json", "path": "policies/checkout-smoke.json"},
    {"key": "policies--pod-startup.json", "path": "policies/pod-startup.json"},
    {"key": "registry.json", "path": "registry.json"},
]
CHECKOUT_DIRECTORY = "gitops/environments/local-checkout"
CHECKOUT_PROJECT = "perfeng-local-checkout"
CHECKOUT_ROOT = f"{CHECKOUT_PROJECT}-root"
NAMED_CHECKOUT = "checkout-439"
NAMED_CHECKOUT_DIRECTORY = f"gitops/environments/{NAMED_CHECKOUT}"
NAMED_CHECKOUT_PROJECT = f"perfeng-{NAMED_CHECKOUT}"
NAMED_CHECKOUT_LOCK = f"deployments/{NAMED_CHECKOUT}.json"
NAMED_CHECKOUT_LOCK_SHA256 = "059625227ce8d5c8c7ef21108e7711f26298dc04e7ed649d39e59bfed7e1419b"
NAMED_CHECKOUT_INFRASTRUCTURE = f"deployments/{NAMED_CHECKOUT}-infrastructure.json"
NAMED_CHECKOUT_TARGET = f"targets/{NAMED_CHECKOUT}.json"
NAMED_CHECKOUT_NATIVE_REVISION = "d61a0724bbd682a790c49a80ed1392821ecdca6a"
NAMED_CHECKOUT_NATIVE = {
    "postgres": "access.yaml",
    "keycloak": "issuer.yaml",
    "https": "gateway.yaml",
    "console": "console.yaml",
}
CHECKOUT_FOUNDATION_REVISION = "8a61a8e02733dc90214bc94eca9de36f7862a3ae"
CHECKOUT_FOUNDATION = {
    "postgres": "perf-platform",
    "seaweedfs": "perf-platform",
    "sample-sut": "perf-sut",
}
CHECKOUT_NAMESPACES = ("perf-generators", "perf-platform", "perf-sut")
CHECKOUT_RESOURCES = (
    "namespaces.yaml",
    "project.yaml",
    *(f"{name}-application.yaml" for name in (*CHECKOUT_FOUNDATION, "control-plane")),
)
CHECKOUT_REGISTRY_PATHS = (
    "jobs/analysis.yaml",
    "jobs/checkout.json",
    "jobs/reporting.yaml",
    "policies/checkout-smoke.json",
    "registry.json",
)
CHECKOUT_RESOURCE_TYPES = {
    "": ("ConfigMap", "Service", "ServiceAccount"),
    "apps": ("Deployment", "StatefulSet"),
    "rbac.authorization.k8s.io": ("Role", "RoleBinding"),
}
CLUSTER_SERVER = "https://kubernetes.default.svc"


def kubectl(root: Path, *, namespace: str = NAMESPACE) -> list[str]:
    """Return the explicitly bound local-cluster command prefix."""
    return [
        "kubectl",
        "--kubeconfig",
        str(cluster.kubeconfig(root)),
        "--context",
        cluster.CONTEXT,
        "--namespace",
        namespace,
        "--request-timeout=30s",
    ]


def load_yaml(path: Path) -> dict[str, Any]:
    """Load one mapping from a reviewed YAML file."""
    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Invalid YAML document: {path.name}")
    return value


def validate_control_plane_application(
    application: dict[str, Any],
    release: DeploymentLock,
    *,
    checkout: bool = False,
    named_checkout: bool = False,
) -> None:
    """Require the control-plane child to match the reviewed deployment lock."""
    project = CHECKOUT_PROJECT if checkout else "perfeng-local"
    environment = "local-checkout" if checkout else "local"
    trust = {}
    if named_checkout:
        project, environment = NAMED_CHECKOUT_PROJECT, NAMED_CHECKOUT
        trust = {
            "namedCheckoutSecret": f"{project}-named-admission",
            "postgresTrustConfigMap": f"{project}-postgres-ca",
        }
    items = (
        [{"key": path.replace("/", "--"), "path": path} for path in CHECKOUT_REGISTRY_PATHS]
        if checkout or named_checkout
        else CONTROL_PLANE_REGISTRY_ITEMS
    )
    metadata = application.get("metadata", {})
    spec = application.get("spec", {})
    if (
        application.get("apiVersion") != "argoproj.io/v1alpha1"
        or application.get("kind") != "Application"
        or set(metadata) != {"name", "namespace", "labels"}
        or metadata.get("name") != f"{project}-control-plane"
        or metadata.get("namespace") != NAMESPACE
        or metadata.get("labels")
        != {
            "app.kubernetes.io/managed-by": OWNER,
            "perfeng.io/environment": environment,
            "perfeng.io/workload": "control-plane",
        }
        or set(spec) != {"project", "sources", "destination", "syncPolicy"}
        or spec.get("project") != project
        or spec.get("sources")
        != [
            {
                "repoURL": DEPLOYMENT_REPOSITORY,
                "targetRevision": release.deployment_revision,
                "path": release.chart_path,
                "helm": {
                    "releaseName": control_plane_health.RELEASE,
                    "valuesObject": {
                        "image": release.image,
                        "imagePullSecret": control_plane_health.IMAGE_PULL_SECRET,
                        "executionNamespace": control_plane_health.EXECUTION_NAMESPACE,
                        "httpPort": CONTROL_PLANE_HTTP_PORT,
                        "runtimeConfigMap": release.runtime_config_map,
                        "runtimeSecret": "perfeng-control-plane-runtime",
                        "authenticationSecret": "perfeng-control-plane-authentication",
                        "registryConfigMap": release.registry_config_map,
                        "registryItems": items,
                        **trust,
                    },
                },
            },
            {
                "repoURL": DEPLOYMENT_REPOSITORY,
                "targetRevision": release.deployment_revision,
                "path": release.package_path,
            },
        ]
        or spec.get("destination")
        != {
            "server": "https://kubernetes.default.svc",
            "namespace": CONTROL_PLANE_NAMESPACE,
        }
        or spec.get("syncPolicy", {}).get("automated")
        != {"enabled": False, "prune": False, "selfHeal": False}
        or set(spec.get("syncPolicy", {})) != {"automated", "syncOptions"}
        or spec.get("syncPolicy", {}).get("syncOptions") != ["CreateNamespace=false"]
    ):
        raise ValueError("Invalid local control-plane Application")


def validate_postgres_application(application: dict[str, Any]) -> None:
    """Require conservative adoption of the existing PostgreSQL release."""
    metadata = application.get("metadata", {})
    spec = application.get("spec", {})
    if (
        application.get("apiVersion") != "argoproj.io/v1alpha1"
        or application.get("kind") != "Application"
        or set(metadata) != {"name", "namespace", "labels"}
        or metadata.get("name") != POSTGRES_APPLICATION
        or metadata.get("namespace") != NAMESPACE
        or metadata.get("labels")
        != {
            "app.kubernetes.io/managed-by": OWNER,
            "perfeng.io/environment": "local",
            "perfeng.io/workload": "postgres",
        }
        or set(spec) != {"project", "source", "destination", "syncPolicy"}
        or spec.get("project") != "perfeng-local"
        or spec.get("source")
        != {
            "repoURL": REPOSITORY_URL,
            "targetRevision": "main",
            "path": "charts/postgres",
            "helm": {"releaseName": postgres.RELEASE},
        }
        or spec.get("destination")
        != {"server": "https://kubernetes.default.svc", "namespace": postgres.NAMESPACE}
        or spec.get("syncPolicy", {}).get("automated")
        != {"enabled": True, "prune": False, "selfHeal": True}
        or set(spec.get("syncPolicy", {})) != {"automated", "syncOptions"}
        or spec.get("syncPolicy", {}).get("syncOptions") != ["CreateNamespace=false"]
    ):
        raise ValueError("Invalid local PostgreSQL Application")


def validate_seaweedfs_application(application: dict[str, Any]) -> None:
    """Require reviewed self-healing ownership of the existing SeaweedFS release."""
    metadata = application.get("metadata", {})
    spec = application.get("spec", {})
    if (
        application.get("apiVersion") != "argoproj.io/v1alpha1"
        or application.get("kind") != "Application"
        or set(metadata) != {"name", "namespace", "labels"}
        or metadata.get("name") != SEAWEEDFS_APPLICATION
        or metadata.get("namespace") != NAMESPACE
        or metadata.get("labels")
        != {
            "app.kubernetes.io/managed-by": OWNER,
            "perfeng.io/environment": "local",
            "perfeng.io/workload": "seaweedfs",
        }
        or set(spec) != {"project", "source", "destination", "syncPolicy"}
        or spec.get("project") != "perfeng-local"
        or spec.get("source")
        != {
            "repoURL": REPOSITORY_URL,
            "targetRevision": "main",
            "path": "charts/seaweedfs",
            "helm": {"releaseName": "seaweedfs"},
        }
        or spec.get("destination")
        != {"server": "https://kubernetes.default.svc", "namespace": object_store.NAMESPACE}
        or spec.get("syncPolicy", {}).get("automated")
        != {"enabled": True, "prune": False, "selfHeal": True}
        or set(spec.get("syncPolicy", {})) != {"automated", "syncOptions"}
        or spec.get("syncPolicy", {}).get("syncOptions") != ["CreateNamespace=false"]
    ):
        raise ValueError("Invalid local SeaweedFS Application")


def validate_project_sources(
    project_spec: dict[str, Any], applications: list[dict[str, Any]]
) -> None:
    """Require least-privilege source access for the reviewed child Applications."""
    expected: set[str] = set()
    for application in applications:
        spec = application.get("spec")
        if not isinstance(spec, dict) or ("source" in spec) == ("sources" in spec):
            raise ValueError("Invalid local Application source repository")
        sources = [spec["source"]] if "source" in spec else spec["sources"]
        if not isinstance(sources, list) or not sources:
            raise ValueError("Invalid local Application source repository")
        for source in sources:
            repository = source.get("repoURL") if isinstance(source, dict) else None
            if not isinstance(repository, str):
                raise ValueError("Invalid local Application source repository")
            expected.add(repository)

    configured = project_spec.get("sourceRepos")
    if (
        not isinstance(configured, list)
        or not all(isinstance(repository, str) for repository in configured)
        or len(configured) != len(set(configured))
        or set(configured) != expected
    ):
        raise ValueError("Invalid local AppProject source repositories")


def validate_configuration(root: Path = cluster.ROOT) -> None:
    """Validate the consumer-owned local GitOps objects without external access."""
    application = load_yaml(root / "gitops/bootstrap/local-root-application.yaml")
    metadata = application.get("metadata", {})
    spec = application.get("spec", {})
    if (
        application.get("kind") != "Application"
        or metadata.get("name") != ROOT_APPLICATION
        or metadata.get("namespace") != NAMESPACE
        or metadata.get("labels", {}).get("app.kubernetes.io/managed-by") != OWNER
        or spec.get("source")
        != {
            "repoURL": REPOSITORY_URL,
            "targetRevision": "main",
            "path": "gitops/environments/local",
        }
        or spec.get("destination")
        != {"server": "https://kubernetes.default.svc", "namespace": NAMESPACE}
        or spec.get("syncPolicy", {}).get("automated")
        != {"enabled": True, "prune": False, "selfHeal": False}
    ):
        raise ValueError("Invalid local root Application")

    root_kustomization = load_yaml(root / "gitops/environments/local/kustomization.yaml")
    project = load_yaml(root / "gitops/environments/local/project.yaml")
    sample_sut = load_yaml(root / "gitops/environments/local/sample-sut-application.yaml")
    postgres_application = load_yaml(root / "gitops/environments/local/postgres-application.yaml")
    seaweedfs_application = load_yaml(root / "gitops/environments/local/seaweedfs-application.yaml")
    control_plane = load_yaml(root / "gitops/environments/local/control-plane-application.yaml")
    native_search = load_yaml(root / "gitops/environments/local/native-search-application.yaml")
    native_selection = native_target_release.load_selection(
        root / "deployments/local-native-target.json"
    )
    release = load_lock(root / "deployments/local-control-plane.json")
    project_spec = project.get("spec", {})
    validate_project_sources(
        project_spec,
        [sample_sut, postgres_application, seaweedfs_application, control_plane, native_search],
    )
    if (
        root_kustomization.get("resources")
        != [
            "namespaces.yaml",
            "project.yaml",
            "resource-metrics-project.yaml",
            "benchmark-authority-project.yaml",
            "sample-sut-application.yaml",
            "postgres-application.yaml",
            "seaweedfs-application.yaml",
            "control-plane-application.yaml",
            "native-search-application.yaml",
            "resource-metrics-application.yaml",
            "benchmark-authority-application.yaml",
        ]
        or project.get("kind") != "AppProject"
        or project.get("metadata", {}).get("name") != "perfeng-local"
        or project.get("metadata", {}).get("annotations", {}).get("argocd.argoproj.io/sync-wave")
        != "-1"
        or set(project_spec)
        != {
            "description",
            "sourceRepos",
            "destinations",
            "namespaceResourceWhitelist",
        }
        or project_spec.get("destinations")
        != [
            {"server": "https://kubernetes.default.svc", "namespace": namespace}
            for namespace in ("monitoring", "perf-generators", "perf-platform", "perf-sut")
        ]
        or project_spec.get("namespaceResourceWhitelist") != [{"group": "*", "kind": "*"}]
    ):
        raise ValueError("Invalid local root Kustomize configuration")
    sample_metadata = sample_sut.get("metadata", {})
    sample_spec = sample_sut.get("spec", {})
    if (
        sample_sut.get("apiVersion") != "argoproj.io/v1alpha1"
        or sample_sut.get("kind") != "Application"
        or set(sample_metadata) != {"name", "namespace", "labels"}
        or sample_metadata.get("name") != SAMPLE_SUT_APPLICATION
        or sample_metadata.get("namespace") != NAMESPACE
        or sample_metadata.get("labels")
        != {
            "app.kubernetes.io/managed-by": OWNER,
            "perfeng.io/environment": "local",
            "perfeng.io/workload": "sample-sut",
        }
        or set(sample_spec) != {"project", "source", "destination", "syncPolicy"}
        or sample_spec.get("project") != "perfeng-local"
        or sample_spec.get("source")
        != {
            "repoURL": REPOSITORY_URL,
            "targetRevision": "main",
            "path": "charts/sample-sut",
            "helm": {"releaseName": "sample-sut"},
        }
        or sample_spec.get("destination")
        != {"server": "https://kubernetes.default.svc", "namespace": "perf-sut"}
        or sample_spec.get("syncPolicy", {}).get("automated")
        != {"enabled": True, "prune": False, "selfHeal": True}
        or set(sample_spec.get("syncPolicy", {})) != {"automated", "syncOptions"}
        or sample_spec.get("syncPolicy", {}).get("syncOptions") != ["CreateNamespace=false"]
    ):
        raise ValueError("Invalid local sample SUT Application")
    validate_postgres_application(postgres_application)
    validate_seaweedfs_application(seaweedfs_application)
    validate_control_plane_application(control_plane, release)
    native_target_release.validate_application(native_search, native_selection)
    native_target_release.expected_files(root)
    resource_metrics_release.validate_configuration(root)
    benchmark_authority.validate_configuration(root)


def checkout_labels(workload: str | None = None) -> dict[str, str]:
    labels = {"app.kubernetes.io/managed-by": OWNER, "perfeng.io/environment": "local-checkout"}
    return labels if workload is None else {**labels, "perfeng.io/workload": workload}


def checkout_destination(namespace: str) -> dict[str, str]:
    return {"server": CLUSTER_SERVER, "namespace": namespace}


def checkout_sync_policy(*, self_heal: bool, enabled: bool = True) -> dict[str, Any]:
    return {
        "automated": {"enabled": enabled, "prune": False, "selfHeal": self_heal},
        "syncOptions": ["CreateNamespace=false"],
    }


def validate_checkout_configuration(root: Path) -> dict[str, dict[str, Any]]:
    """Validate the checkout-only graph and exact workload ownership offline."""
    directory = root / CHECKOUT_DIRECTORY
    kustomization = load_yaml(directory / "kustomization.yaml")
    if kustomization != {
        "apiVersion": "kustomize.config.k8s.io/v1beta1",
        "kind": "Kustomization",
        "resources": list(CHECKOUT_RESOURCES),
    }:
        raise ValueError("Invalid checkout Kustomize graph")

    sync_wave = {"argocd.argoproj.io/sync-wave": "-1"}
    namespaces = list(yaml.safe_load_all((directory / "namespaces.yaml").read_bytes()))
    if sorted(namespaces, key=lambda value: value["metadata"]["name"]) != [
        {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {"name": name, "labels": checkout_labels(), "annotations": sync_wave},
        }
        for name in CHECKOUT_NAMESPACES
    ]:
        raise ValueError("Invalid checkout namespaces")

    project = load_yaml(directory / "project.yaml")
    if project != {
        "apiVersion": "argoproj.io/v1alpha1",
        "kind": "AppProject",
        "metadata": {
            "name": CHECKOUT_PROJECT,
            "namespace": NAMESPACE,
            "annotations": sync_wave,
            "labels": checkout_labels(),
        },
        "spec": {
            "description": "Local Linux checkout-only workloads",
            "sourceRepos": [REPOSITORY_URL, DEPLOYMENT_REPOSITORY],
            "destinations": [checkout_destination(name) for name in CHECKOUT_NAMESPACES],
            "namespaceResourceWhitelist": [
                {"group": group, "kind": kind}
                for group, kinds in CHECKOUT_RESOURCE_TYPES.items()
                for kind in kinds
            ],
        },
    }:
        raise ValueError("Invalid checkout AppProject scope")

    children = {}
    for workload, namespace in CHECKOUT_FOUNDATION.items():
        application = load_yaml(directory / f"{workload}-application.yaml")
        if application != {
            "apiVersion": "argoproj.io/v1alpha1",
            "kind": "Application",
            "metadata": {
                "name": f"{CHECKOUT_PROJECT}-{workload}",
                "namespace": NAMESPACE,
                "labels": checkout_labels(workload),
            },
            "spec": {
                "project": CHECKOUT_PROJECT,
                "source": {
                    "repoURL": REPOSITORY_URL,
                    "targetRevision": CHECKOUT_FOUNDATION_REVISION,
                    "path": f"charts/{workload}",
                    "helm": {"releaseName": workload},
                },
                "destination": checkout_destination(namespace),
                "syncPolicy": checkout_sync_policy(self_heal=True),
            },
        }:
            raise ValueError(f"Invalid checkout {workload} Application")
        children[workload] = application

    control_plane = load_yaml(directory / "control-plane-application.yaml")
    validate_control_plane_application(
        control_plane, load_lock(root / CHECKOUT_LOCK), checkout=True
    )
    children["control-plane"] = control_plane
    return children


def validate_named_checkout_graph(root: Path) -> tuple[str, ...]:
    """Check the named checkout Application graph and list its reviewed inputs."""
    release = load_lock(root / NAMED_CHECKOUT_LOCK)
    if not release.console or not release.infrastructure:
        raise ValueError(
            "Named checkout requires Console and Infrastructure in the Deployment Lock"
        )
    directory = NAMED_CHECKOUT_DIRECTORY
    named = NAMED_CHECKOUT_PROJECT
    labels = {"app.kubernetes.io/managed-by": OWNER, "perfeng.io/environment": NAMED_CHECKOUT}
    target = json.loads((root / NAMED_CHECKOUT_TARGET).read_bytes())
    provider = json.loads((root / NAMED_CHECKOUT_INFRASTRUCTURE).read_bytes())
    if target != {
        "profile": release.infrastructure.profile,
        "clusterName": named,
        "disposable": True,
        "providerPin": NAMED_CHECKOUT_INFRASTRUCTURE,
        "httpsPort": 18459,
    } or provider != {
        "schemaVersion": 1,
        "source": {
            "repository": REPOSITORY_PREFIX + "/k8s-infrastructure.git",
            "revision": release.infrastructure.source_revision,
        },
    }:
        raise ValueError(
            "Named checkout target differs from the disposable Infrastructure selection"
        )

    resources = ["namespaces.yaml", "project.yaml"]
    paths = [NAMED_CHECKOUT_LOCK, NAMED_CHECKOUT_INFRASTRUCTURE, NAMED_CHECKOUT_TARGET]
    directory_path = root / directory
    namespaces = yaml.safe_load_all(
        (directory_path / "namespaces.yaml").read_text(encoding="utf-8")
    )
    wave = {"argocd.argoproj.io/sync-wave": "-1"}
    if sorted(namespaces, key=lambda namespace: namespace["metadata"]["name"]) != [
        {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {"name": name, "labels": labels, "annotations": wave},
        }
        for name in sorted(CHECKOUT_NAMESPACES)
    ]:
        raise ValueError("Invalid named checkout namespaces")
    resource_types = {
        **CHECKOUT_RESOURCE_TYPES,
        "networking.k8s.io": ("NetworkPolicy",),
        "cilium.io": ("CiliumNetworkPolicy",),
        "gateway.networking.k8s.io": ("Gateway", "HTTPRoute", "BackendTLSPolicy"),
    }
    if load_yaml(directory_path / "project.yaml") != {
        "apiVersion": "argoproj.io/v1alpha1",
        "kind": "AppProject",
        "metadata": {"name": named, "namespace": NAMESPACE, "labels": labels, "annotations": wave},
        "spec": {
            "description": "Disposable named-user checkout demo",
            "sourceRepos": [REPOSITORY_URL, DEPLOYMENT_REPOSITORY],
            "destinations": [checkout_destination(name) for name in CHECKOUT_NAMESPACES],
            "namespaceResourceWhitelist": [
                {"group": group, "kind": kind}
                for group, kinds in resource_types.items()
                for kind in kinds
            ],
        },
    }:
        raise ValueError("Invalid named checkout AppProject")

    roots = {"seaweedfs": "perf-platform", "sample-sut": "perf-sut"}
    destinations = {**roots, **dict.fromkeys(NAMED_CHECKOUT_NATIVE, "perf-platform")}
    console_patch = None
    for workload, namespace in destinations.items():
        filename = f"{workload}-application.yaml"
        resources.append(filename)
        application = load_yaml(directory_path / filename)
        spec = application.get("spec")
        if (
            application.get("apiVersion") != "argoproj.io/v1alpha1"
            or application.get("kind") != "Application"
            or application.get("metadata")
            != {
                "name": f"{named}-{workload}",
                "namespace": NAMESPACE,
                "labels": {**labels, "perfeng.io/workload": workload},
            }
            or not isinstance(spec, dict)
            or spec.get("project") != named
            or spec.get("destination") != checkout_destination(namespace)
            or spec.get("syncPolicy") != checkout_sync_policy(self_heal=False, enabled=False)
        ):
            raise ValueError(f"Invalid named checkout Application {workload}")
        if workload in roots:
            expected = {
                "repoURL": REPOSITORY_URL,
                "targetRevision": CHECKOUT_FOUNDATION_REVISION,
                "path": f"charts/{workload}",
                "helm": {"releaseName": workload},
            }
            if spec != {
                "project": named,
                "destination": spec["destination"],
                "syncPolicy": spec["syncPolicy"],
                "source": expected,
            }:
                raise ValueError(f"Invalid named checkout foundation source {workload}")
            continue
        source_key = "sources" if workload == "postgres" else "source"
        if set(spec) != {"project", "destination", "syncPolicy", source_key}:
            raise ValueError(f"Invalid named checkout Application fields for {workload}")
        source_path = f"{directory}/sources/{workload}"
        pin = {"repoURL": REPOSITORY_URL, "targetRevision": NAMED_CHECKOUT_NATIVE_REVISION}
        source = {**pin, "path": source_path}
        if workload == "postgres":
            if spec["sources"] != [
                {
                    **pin,
                    "path": "charts/postgres",
                    "helm": {
                        "releaseName": "postgres",
                        "valuesObject": {
                            "tls": {
                                "secretName": f"{named}-postgres-server-tls",
                                "accessConfigMap": f"{named}-postgres-access",
                            },
                        },
                    },
                },
                source,
            ]:
                raise ValueError("Invalid named checkout PostgreSQL TLS source")
        else:
            actual_source = spec["source"]
            if workload == "console" and isinstance(actual_source, dict):
                actual_source = actual_source.copy()
                console_patch = actual_source.pop("kustomize", None)
            if actual_source != source:
                raise ValueError(f"Invalid named checkout native source {workload}")
        source_file = NAMED_CHECKOUT_NATIVE[workload]
        kustomization: dict[str, Any] = {
            "apiVersion": "kustomize.config.k8s.io/v1beta1",
            "kind": "Kustomization",
            "resources": [source_file],
        }
        if workload != "console":
            kustomization["namespace"] = "perf-platform"
        if load_yaml(root / source_path / "kustomization.yaml") != kustomization:
            raise ValueError(f"Invalid named checkout native resource list for {workload}")
        read = revision_reader(root, REPOSITORY_URL, NAMED_CHECKOUT_NATIVE_REVISION)
        for path in (f"{source_path}/kustomization.yaml", f"{source_path}/{source_file}"):
            if read(path) != (root / path).read_bytes():
                raise ValueError(
                    f"Named checkout {workload} source differs from its pinned revision"
                )
            paths.append(path)

    console_yaml = (directory_path / "sources/console/console.yaml").read_text(encoding="utf-8")
    deployments = [
        doc
        for doc in yaml.safe_load_all(console_yaml)
        if isinstance(doc, dict) and doc.get("kind") == "Deployment"
    ]
    if len(deployments) != 1:
        raise ValueError("Invalid named checkout Console Deployment")
    try:
        containers = deployments[0]["spec"]["template"]["spec"]["containers"]
    except (KeyError, TypeError) as error:
        raise ValueError("Invalid named checkout Console Deployment pod spec") from error
    if (
        not isinstance(containers, list)
        or len(containers) != 1
        or not isinstance(containers[0], dict)
        or containers[0].get("name") != "console"
    ):
        raise ValueError("Invalid named checkout Console Deployment container")
    validate_named_console_pod_patch(console_patch, containers[0]["image"], release.console.image)
    resources.append("control-plane-application.yaml")
    validate_control_plane_application(
        load_yaml(directory_path / "control-plane-application.yaml"), release, named_checkout=True
    )
    graph = load_yaml(directory_path / "kustomization.yaml")
    if graph != {
        "apiVersion": "kustomize.config.k8s.io/v1beta1",
        "kind": "Kustomization",
        "resources": graph["resources"],
    } or sorted(graph["resources"]) != sorted(resources):
        raise ValueError("Invalid named checkout Kustomize graph")
    return (*paths, *(f"{directory}/{name}" for name in ("kustomization.yaml", *resources)))


def validate_named_console_pod_patch(kustomize: Any, base_image: str, selected_image: str) -> None:
    """Require file mounts and anonymous image pulls for the public Console."""
    message = "Invalid named checkout Console Pod patch"
    try:
        patch = kustomize["patches"][0]["patch"]
        if not isinstance(patch, str):
            raise TypeError
        operations = json.loads(patch, object_pairs_hook=unique_object)
    except (IndexError, KeyError, TypeError, ValueError) as error:
        raise ValueError(message) from error

    target = {
        "group": "apps",
        "version": "v1",
        "kind": "Deployment",
        "name": f"{NAMED_CHECKOUT_PROJECT}-console",
        "namespace": "perf-platform",
    }
    files = (
        "tls.crt",
        "tls.key",
        "login.pem",
        "delegate.pem",
        "issuer-ca.pem",
        "control-plane-ca.pem",
    )
    expected_operations = [
        {
            "op": "replace",
            "path": "/spec/template/spec/containers/0/volumeMounts",
            "value": [
                {
                    "name": "named-inputs",
                    "mountPath": f"/run/perfeng-secrets/{filename}",
                    "subPath": filename,
                    "readOnly": True,
                }
                for filename in files
            ],
        },
        {"op": "remove", "path": "/spec/template/spec/imagePullSecrets"},
    ]
    if base_image != selected_image:
        path = "/spec/template/spec/containers/0/image"
        expected_operations[:0] = [
            {"op": "test", "path": path, "value": base_image},
            {"op": "replace", "path": path, "value": selected_image},
        ]
    if kustomize != {"patches": [{"target": target, "patch": patch}]} or json.dumps(
        operations, sort_keys=True
    ) != json.dumps(expected_operations, sort_keys=True):
        raise ValueError(message)


def checkout_root_application(
    root: Path, revision: str, *, named_checkout: bool = False
) -> dict[str, Any]:
    """Render a root tied to the approved commit containing the reviewed checkout graph."""
    revision = string(revision, REVISION, "checkout Environment revision")
    directory = CHECKOUT_DIRECTORY
    root_name = CHECKOUT_ROOT
    labels = checkout_labels()
    if named_checkout:
        paths = validate_named_checkout_graph(root)
        directory = NAMED_CHECKOUT_DIRECTORY
        root_name = f"{NAMED_CHECKOUT_PROJECT}-root"
        labels["perfeng.io/environment"] = NAMED_CHECKOUT
    else:
        validate_checkout_configuration(root)
        paths = (
            CHECKOUT_LOCK,
            *(f"{directory}/{name}" for name in ("kustomization.yaml", *CHECKOUT_RESOURCES)),
        )
    read = revision_reader(root, REPOSITORY_URL, revision)
    for path in paths:
        if read(path) != (root / path).read_bytes():
            raise ValueError("Checkout graph or lock differs from the reviewed Environment commit")
    return {
        "apiVersion": "argoproj.io/v1alpha1",
        "kind": "Application",
        "metadata": {"name": root_name, "namespace": NAMESPACE, "labels": labels},
        "spec": {
            "project": "default",
            "source": {"repoURL": REPOSITORY_URL, "targetRevision": revision, "path": directory},
            "destination": checkout_destination(NAMESPACE),
            "syncPolicy": checkout_sync_policy(self_heal=False, enabled=not named_checkout),
        },
    }


def credential_document(token: str) -> dict[str, Any]:
    """Build immutable private-repository credentials for the GitHub owner prefix."""
    if not valid_token(token):
        raise ValueError("Invalid private-repository credential input")
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {
            "name": REPOSITORY_CREDENTIALS,
            "namespace": NAMESPACE,
            "labels": {
                "argocd.argoproj.io/secret-type": "repo-creds",
                "app.kubernetes.io/managed-by": OWNER,
                "perfeng.io/purpose": "private-repository-read",
            },
        },
        "immutable": True,
        "type": "Opaque",
        "stringData": {
            "type": "git",
            "url": REPOSITORY_PREFIX,
            "username": "token",
            "password": token,
        },
    }


def validate_stored_credentials(value: dict[str, Any]) -> None:
    """Reject an existing credential Secret that is not the exact owned shape."""
    expected = credential_document("x" * 20)
    try:
        data = {
            key: base64.b64decode(encoded, validate=True).decode("utf-8")
            for key, encoded in value["data"].items()
        }
        if (
            value["metadata"]["name"] != REPOSITORY_CREDENTIALS
            or value["metadata"]["namespace"] != NAMESPACE
            or value["metadata"]["labels"] != expected["metadata"]["labels"]
            or value["immutable"] is not True
            or value["type"] != "Opaque"
            or data.get("type") != "git"
            or data.get("url") != REPOSITORY_PREFIX
            or data.get("username") != "token"
            or set(data) != {"type", "url", "username", "password"}
            or not valid_token(data["password"])
        ):
            raise ValueError()
    except (KeyError, TypeError, ValueError, UnicodeError):
        raise ValueError(
            f"Invalid owned immutable Secret {REPOSITORY_CREDENTIALS}; "
            "replace it through explicit recovery"
        ) from None


def ensure_credentials(kube: list[str], *, create: bool) -> None:
    """Validate and reuse Git credentials, or create them from the environment."""
    current = cluster.run(
        [*kube, "get", "secret", REPOSITORY_CREDENTIALS, "--ignore-not-found", "-o", "json"]
    )
    if current.strip():
        validate_stored_credentials(json.loads(current))
        print("Reusing existing Argo CD repository credentials (not rotated).", flush=True)
        return
    if not create:
        raise ValueError("Argo CD repository credentials are missing; run bootstrap first")
    token = os.environ.get(TOKEN_ENVIRONMENT_VARIABLE)
    if token is None:
        raise ValueError(f"{TOKEN_ENVIRONMENT_VARIABLE} is required to read the private repository")
    print(f"Using {TOKEN_ENVIRONMENT_VARIABLE} from the environment.", flush=True)
    cluster.run(
        [*kube, "create", "-f", "-"],
        input_data=json.dumps(credential_document(token)).encode(),
    )


def verify_namespace(kube: list[str]) -> None:
    """Require the infrastructure-owned GitOps namespace before composition."""
    current = cluster.run(
        [*kube, "get", "namespace", NAMESPACE, "--ignore-not-found", "-o", "json"]
    )
    if not current.strip():
        raise ValueError("Argo CD namespace is missing; run infrastructure bootstrap first")
    labels = json.loads(current).get("metadata", {}).get("labels", {})
    if (
        labels.get("app.kubernetes.io/managed-by") != INFRASTRUCTURE_OWNER
        or labels.get("app.kubernetes.io/name") != NAMESPACE
        or labels.get("app.kubernetes.io/part-of") != "kubernetes-substrate"
    ):
        raise ValueError("Existing argocd namespace is not owned by k8s-infrastructure")


def ensure_root(kube: list[str], root: Path, *, apply: bool) -> None:
    """Ownership-check and optionally apply the local root Application."""
    current = cluster.run(
        [*kube, "get", "application", ROOT_APPLICATION, "--ignore-not-found", "-o", "json"]
    )
    if current.strip():
        labels = json.loads(current).get("metadata", {}).get("labels", {})
        if labels.get("app.kubernetes.io/managed-by") != OWNER:
            raise ValueError("Existing root Application is not owned by perfeng-environment")
    elif not apply:
        raise ValueError("Local root Application is missing; run bootstrap first")
    if apply:
        content = (root / "gitops/bootstrap/local-root-application.yaml").read_bytes()
        cluster.run([*kube, "apply", "-f", "-"], input_data=content)


def execute(action: str, root: Path = cluster.ROOT) -> None:
    """Bootstrap or health-check consumer-owned GitOps composition."""
    if action not in {"bootstrap", "health"}:
        raise ValueError("Unknown executable GitOps action")
    validate_configuration(root)
    cluster.verify_context(root)
    kube = kubectl(root)
    mutating = action == "bootstrap"
    verify_namespace(kube)
    ensure_credentials(kube, create=mutating)
    ensure_root(kube, root, apply=mutating)
    gitops_status.wait_for_application(kube, ROOT_APPLICATION, require_health=action != "bootstrap")
    gitops_status.wait_for_application(kube, SAMPLE_SUT_APPLICATION)
    gitops_status.wait_for_application(kube, POSTGRES_APPLICATION)
    gitops_status.wait_for_application(kube, SEAWEEDFS_APPLICATION)
    if action == "bootstrap":
        postgres.execute("health", root)
        print("Local Argo CD GitOps action completed: bootstrap", flush=True)
        return
    gitops_status.wait_for_application(kube, CONTROL_PLANE_APPLICATION)
    gitops_status.wait_for_application(kube, benchmark_authority.APPLICATION)
    gitops_status.wait_for_application(kube, native_target_release.APPLICATION)
    gitops_status.wait_for_application(kube, resource_metrics_release.APPLICATION)
    resource_metrics_health.verify(root)
    cluster.run(
        [
            *kubectl(root, namespace="perf-sut"),
            "rollout",
            "status",
            "deployment/sample-sut",
            "--timeout=180s",
        ]
    )
    postgres.execute("health", root)
    object_store.execute("health", uuid.uuid4().hex, root)
    control_plane_health.verify(root)
    print(f"Local Argo CD GitOps action completed: {action}", flush=True)


CHECKOUT_PREPARATION_JOBS = {
    "bucket": "prepare-bucket.yaml",
    "database-roles": "prepare-database-roles.yaml",
    "migration": "schema-migration-job-v1.yaml",
    "schema-qualification": "schema-qualification-job-v1.yaml",
    "runtime-grants": "runtime-grants-job-v1.yaml",
    "execution-registry": "prepare-execution-registry.yaml",
}
CHECKOUT_PREPARATION_CONFIGMAPS = {
    "perfeng-external-state-scripts-v1",
    "perfeng-schema-qualification-sql-v1",
    "perfeng-runtime-grants-sql-v1",
}
CHECKOUT_EXECUTION_REGISTRY_ARGS = {
    "k6": [
        "digest",
        "ghcr.io/stanimirivanov/perfeng-k6@sha256:"
        "f40f15780dd4eb8124a327c5d7a051848276494bec77f2c18590520be5c5c962",
    ],
    "analysis": [
        "digest",
        "ghcr.io/stanimirivanov/perfeng-analysis@sha256:"
        "450de3e28fe4b61627d49e053549c94e7f0a6bb4dc3df8d53bbabe5474f02ed9",
    ],
}
NAMED_PREPARATION_DIRECTORY = f"{NAMED_CHECKOUT_DIRECTORY}/preparation"
NAMED_PREPARATION_MAP = f"{NAMED_CHECKOUT_PROJECT}-preparation-v1"
NAMED_POSTGRES_STEPS = {
    "database-roles",
    "migration",
    "schema-qualification",
    "runtime-grants",
    "keycloak-database",
}
POSTGRES_HOST = "postgres.perf-platform.svc.cluster.local"
POSTGRES_TRUST_DIR = "/etc/perfeng/postgres-trust"
POSTGRES_CA = f"{POSTGRES_TRUST_DIR}/ca.pem"


def named_preparation_source(root: Path, revision: str | None) -> Callable[[str], bytes]:
    """Require the named deployment and load preparation sources from its reviewed commit."""
    revision = string(revision, REVISION, "named checkout Environment revision")
    checkout_root_application(root, revision, named_checkout=True)
    if hashlib.sha256((root / NAMED_CHECKOUT_LOCK).read_bytes()).hexdigest() != (
        NAMED_CHECKOUT_LOCK_SHA256
    ):
        raise ValueError("Named checkout requires the exact reviewed Deployment Lock SHA-256")
    read = revision_reader(root, REPOSITORY_URL, revision)

    def checked(path: str) -> bytes:
        content = read(path)
        if content != (root / path).read_bytes():
            raise ValueError(f"Named checkout preparation differs from the reviewed commit: {path}")
        return content

    return checked


def preparation_job(template: dict[str, Any], step: str) -> dict[str, Any]:
    """Extract the literal native Job from its reviewed WorkflowTemplate."""
    [entry] = template["spec"]["templates"]
    resource = entry["resource"]
    job = yaml.safe_load(resource["manifest"])
    namespace = "perf-generators" if step == "execution-registry" else "perf-platform"
    if (
        resource.get("action") != "create"
        or job.get("apiVersion") != "batch/v1"
        or job.get("kind") != "Job"
        or job["metadata"]["namespace"] != namespace
        or "{{" in yaml.safe_dump(job["spec"])
    ):
        raise ValueError("Checkout preparation requires a literal native Job spec")
    return job


def postgres_secret(variable: str, secret: str, key: str) -> dict[str, Any]:
    return {"name": variable, "valueFrom": {"secretKeyRef": {"name": secret, "key": key}}}


def named_postgres_job(
    job: dict[str, Any], step: str, read: Callable[[str], bytes], image: str
) -> None:
    """Bind the named database Jobs to fixed, certificate-verified connections."""
    template = job["spec"]["template"]
    template["metadata"] = {"labels": {"perfeng.io/checkout-439-db-client": "true"}}
    pod = template["spec"]
    [container] = pod["containers"]
    credentials = "perfeng-control-plane-database"
    values = {"PGAPPNAME": f"{NAMED_CHECKOUT_PROJECT}-{step}", "PGREQUIREAUTH": "scram-sha-256"}
    secrets = [postgres_secret("PGPASSWORD", credentials, "migration-password")]
    container["volumeMounts"] = [
        {"name": "postgres-trust", "mountPath": POSTGRES_TRUST_DIR, "readOnly": True}
    ]
    pod["volumes"] = [
        {
            "name": "postgres-trust",
            "configMap": {
                "name": f"{NAMED_CHECKOUT_PROJECT}-postgres-ca",
                "items": [{"key": "ca.pem", "path": "ca.pem"}],
            },
        }
    ]
    if step == "migration":
        container["image"] = image
        # pgx reads PGPASSWORD separately from the literal connection URI.
        values["PERFENG_DATABASE_URL"] = (
            f"postgresql://perfeng_migration@{POSTGRES_HOST}:5432/perfeng"
            f"?sslmode=verify-full&sslrootcert={POSTGRES_CA}&connect_timeout=10"
        )
    else:
        bootstrap = step in {"keycloak-database", "database-roles"}
        values.update(
            PGHOST=POSTGRES_HOST,
            PGPORT="5432",
            PGDATABASE="perfeng",
            PGUSER="postgres" if bootstrap else "perfeng_migration",
            PGSSLMODE="verify-full",
            PGSSLROOTCERT=POSTGRES_CA,
            PGGSSENCMODE="disable",
            PGSSLMINPROTOCOLVERSION="TLSv1.2",
            PGCONNECT_TIMEOUT="10",
        )
        container["command"] = ["/bin/sh", "-eu", "-c"]
        if bootstrap:
            secrets = [postgres_secret("PGPASSWORD", "perfeng-postgres-auth", "password")]
            if step == "keycloak-database":
                secrets.append(
                    postgres_secret(
                        "KEYCLOAK_PASSWORD", f"{NAMED_CHECKOUT_PROJECT}-keycloak-db", "password"
                    )
                )
            else:
                secrets.extend(
                    postgres_secret(f"{role.upper()}_PASSWORD", credentials, f"{role}-password")
                    for role in ("migration", "runtime")
                )
            container["args"] = [read(f"{NAMED_PREPARATION_DIRECTORY}/{step}.sh").decode("utf-8")]
            container["securityContext"] = {
                "allowPrivilegeEscalation": False,
                "readOnlyRootFilesystem": True,
                "capabilities": {"drop": ["ALL"]},
            }
            pod["securityContext"] = {
                "runAsNonRoot": True,
                "runAsUser": 999,
                "runAsGroup": 999,
                "seccompProfile": {"type": "RuntimeDefault"},
            }
        else:
            filename = f"{step}.sql"
            read(f"{NAMED_PREPARATION_DIRECTORY}/{filename}")
            pod["volumes"].append(preparation_input_volume("sql", filename))
            container["volumeMounts"].append({"name": "sql", "mountPath": "/sql", "readOnly": True})
            if step == "schema-qualification":
                values["PGOPTIONS"] = "-c default_transaction_read_only=on"
            container["args"] = [
                f'if [ -n "${{PGPASSWORD:-}}" ] && '
                f"psql -X -w -qAt -v ON_ERROR_STOP=1 -f /sql/{filename} >/dev/null 2>&1; then\n"
                f"    echo 'Named checkout {step} verified with TLS.'\n"
                "else\n"
                f"    echo '[{step.upper()}] Failed. Check TLS, migration ledger and ownership privately.' >&2\n"
                "    exit 1\n"
                "fi\n"
            ]
    container["env"] = [{"name": key, "value": value} for key, value in values.items()] + secrets


def preparation_input_volume(name: str, filename: str) -> dict[str, Any]:
    return {
        "name": name,
        "configMap": {
            "name": NAMED_PREPARATION_MAP,
            "items": [{"key": filename, "path": filename}],
        },
    }


def named_preparation_map(
    read: Callable[[str], bytes], revision: str | None, release: DeploymentLock
) -> str:
    data = {
        name: read(f"{NAMED_PREPARATION_DIRECTORY}/{name}").decode("utf-8")
        for name in ("schema-qualification.sql", "runtime-grants.sql")
    }
    data["bucket.sh"] = read("gitops/release-workflows/scripts/bucket.sh").decode("utf-8")
    return yaml.safe_dump(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": NAMED_PREPARATION_MAP,
                "namespace": "perf-platform",
                "labels": {
                    "app.kubernetes.io/managed-by": OWNER,
                    "perfeng.io/environment": NAMED_CHECKOUT,
                },
                "annotations": {
                    "perfeng.io/environment-revision": revision,
                    "perfeng.io/deployment-lock-sha256": NAMED_CHECKOUT_LOCK_SHA256,
                    "perfeng.io/source-revision": release.source_revision,
                    "perfeng.io/selected-image": release.image,
                },
            },
            "immutable": True,
            "data": data,
        },
        sort_keys=False,
    )


def render_checkout_preparation(
    step: str,
    root: Path = cluster.ROOT,
    *,
    named_checkout: bool = False,
    revision: str | None = None,
) -> str:
    """Render one reviewed native Job or its existing immutable input maps."""
    shared = "gitops/release-workflows"
    directory = root / shared
    read = named_preparation_source(root, revision) if named_checkout else None
    if not named_checkout and (revision is not None or step == "keycloak-database"):
        raise ValueError("A revision and the Keycloak database step require --named-checkout")
    if step == "configmaps":
        if read:
            return named_preparation_map(read, revision, load_lock(root / NAMED_CHECKOUT_LOCK))
        try:
            rendered = subprocess.run(
                ["kubectl", "kustomize", str(directory)],
                capture_output=True,
                encoding="utf-8",
                check=True,
                timeout=30,
            )
        except subprocess.TimeoutExpired:
            raise ValueError("Rendering reviewed preparation inputs exceeded 30 seconds") from None
        except subprocess.CalledProcessError as error:
            raise ValueError(
                f"kubectl kustomize failed while rendering preparation inputs (exit {error.returncode})"
            ) from None
        except UnicodeDecodeError:
            raise ValueError("kubectl kustomize returned invalid UTF-8") from None
        objects = [
            item
            for item in yaml.safe_load_all(rendered.stdout)
            if item.get("kind") == "ConfigMap"
            and item["metadata"]["name"] in CHECKOUT_PREPARATION_CONFIGMAPS
        ]
        if (
            len(objects) != len(CHECKOUT_PREPARATION_CONFIGMAPS)
            or {item["metadata"]["name"] for item in objects} != CHECKOUT_PREPARATION_CONFIGMAPS
            or any(
                item.get("immutable") is not True
                or item["metadata"]["namespace"] != "perf-platform"
                for item in objects
            )
        ):
            raise ValueError("Checkout preparation input maps differ from the reviewed selection")
        return yaml.safe_dump_all(objects, sort_keys=False)

    filename = CHECKOUT_PREPARATION_JOBS["database-roles" if step == "keycloak-database" else step]
    template = (
        yaml.safe_load(read(f"{shared}/{filename}")) if read else load_yaml(directory / filename)
    )
    job = preparation_job(template, step)
    if read and step in NAMED_POSTGRES_STEPS:
        named_postgres_job(job, step, read, load_lock(root / NAMED_CHECKOUT_LOCK).image)
    if read and step == "bucket":
        read(f"{shared}/scripts/bucket.sh")
        job["spec"]["template"]["spec"]["volumes"] = [
            preparation_input_volume("release-scripts", "bucket.sh")
        ]
    job_slug = step
    if step == "execution-registry":
        # Select the two reviewed checkout images from the shared registry check.
        pod = job["spec"]["template"]["spec"]
        pod["containers"] = [
            item for item in pod["containers"] if item["name"] in CHECKOUT_EXECUTION_REGISTRY_ARGS
        ]
        actual = [(item["name"], item.get("args")) for item in pod["containers"]]
        if actual != list(CHECKOUT_EXECUTION_REGISTRY_ARGS.items()):
            raise ValueError("Checkout registry check requires the selected k6 and Analysis images")
        job_slug = "execution-registry-v1"
    # The operator records the actual Job and Pod UIDs after each create.
    prefix = NAMED_CHECKOUT_PROJECT if named_checkout else "perfeng-checkout"
    job["metadata"] = {
        "generateName": f"{prefix}-{job_slug}-",
        "namespace": job["metadata"]["namespace"],
        "labels": {
            "app.kubernetes.io/managed-by": OWNER,
            "perfeng.io/purpose": "checkout-first-install",
        },
    }
    if named_checkout:
        job["metadata"]["labels"]["perfeng.io/environment"] = NAMED_CHECKOUT
        job["metadata"]["annotations"] = {
            "perfeng.io/environment-revision": revision,
            "perfeng.io/deployment-lock-sha256": NAMED_CHECKOUT_LOCK_SHA256,
        }
    return yaml.safe_dump(job, sort_keys=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=(*ACTIONS, "render-checkout-root", "render-checkout-preparation")
    )
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--revision")
    parser.add_argument(
        "--step", choices=("configmaps", *CHECKOUT_PREPARATION_JOBS, "keycloak-database")
    )
    parser.add_argument(
        "--named-checkout", action="store_true", help="Use the reviewed #439 checkout selection"
    )
    args = parser.parse_args()
    try:
        if args.named_checkout and args.action not in {
            "render-checkout-root",
            "render-checkout-preparation",
        }:
            raise ValueError("--named-checkout is for offline checkout rendering only")
        if args.action == "render-checkout-root":
            if args.execute or not args.revision or args.step:
                raise ValueError("Checkout root render requires --revision and is offline")
            print(
                yaml.safe_dump(
                    checkout_root_application(
                        cluster.ROOT, args.revision, named_checkout=args.named_checkout
                    ),
                    sort_keys=False,
                ),
                end="",
            )
        elif args.action == "render-checkout-preparation":
            if args.execute or not args.step or bool(args.revision) != args.named_checkout:
                raise ValueError("Specify --step and, for named preparation, --revision")
            print(
                render_checkout_preparation(
                    args.step,
                    cluster.ROOT,
                    named_checkout=args.named_checkout,
                    revision=args.revision,
                ),
                end="",
            )
        elif args.revision or args.step:
            raise ValueError("--revision and --step are for checkout rendering only")
        elif args.action == "validate":
            validate_configuration()
            print("Validated local GitOps Applications and composition.")
        elif args.execute:
            execute(args.action)
        else:
            print(f"Preview: {args.action} the local consumer GitOps composition.")
            if args.action == "bootstrap":
                print(f"Missing Git credentials use {TOKEN_ENVIRONMENT_VARIABLE}.")
            print("Preview only. Add --execute to access the network or local cluster.")
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        json.JSONDecodeError,
        yaml.YAMLError,
    ) as error:
        print(f"Local GitOps error: {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
