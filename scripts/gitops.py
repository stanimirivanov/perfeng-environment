"""Validate, bootstrap and inspect the local Argo CD GitOps control plane."""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import uuid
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
        CHECKOUT_384_INFRASTRUCTURE_PIN,
        CHECKOUT_384_LOCK,
        CHECKOUT_384_TARGET,
        CHECKOUT_LOCK,
        CHECKOUT_REGISTRY_PATHS,
        CONTROL_PLANE_HTTP_PORT,
        DEPLOYMENT_REPOSITORY,
        REVISION,
        DeploymentLock,
        load_lock,
        revision_reader,
        string,
    )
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
        CHECKOUT_384_INFRASTRUCTURE_PIN,
        CHECKOUT_384_LOCK,
        CHECKOUT_384_TARGET,
        CHECKOUT_LOCK,
        CHECKOUT_REGISTRY_PATHS,
        CONTROL_PLANE_HTTP_PORT,
        DEPLOYMENT_REPOSITORY,
        REVISION,
        DeploymentLock,
        load_lock,
        revision_reader,
        string,
    )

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
CHECKOUT_384_ENVIRONMENT = "checkout-384"
CHECKOUT_384_DIRECTORY = "gitops/environments/checkout-384"
CHECKOUT_384_PROJECT = "perfeng-checkout-384"
CHECKOUT_FOUNDATION_REVISION = "8a61a8e02733dc90214bc94eca9de36f7862a3ae"
CHECKOUT_FOUNDATION = {
    "postgres": "perf-platform",
    "seaweedfs": "perf-platform",
    "sample-sut": "perf-sut",
}
CHECKOUT_384_FOUNDATION = {"seaweedfs": "perf-platform", "sample-sut": "perf-sut"}
CHECKOUT_384_TRUST_REVISION = "4a786360603099da7c3b5f3619a9e1fbc7446031"
CHECKOUT_384_TRUST = {
    "postgres": ("access.yaml", "kustomization.yaml"),
    "keycloak": ("issuer.yaml", "kustomization.yaml"),
    "https": ("gateway.yaml", "kustomization.yaml"),
}
CHECKOUT_NAMESPACES = ("perf-generators", "perf-platform", "perf-sut")
CHECKOUT_RESOURCES = (
    "namespaces.yaml",
    "project.yaml",
    *(f"{name}-application.yaml" for name in (*CHECKOUT_FOUNDATION, "control-plane")),
)
CHECKOUT_384_RESOURCES = (
    "namespaces.yaml",
    "project.yaml",
    *(
        f"{name}-application.yaml"
        for name in (*CHECKOUT_384_FOUNDATION, *CHECKOUT_384_TRUST, "control-plane")
    ),
)
CHECKOUT_RESOURCE_TYPES = {
    "": ("ConfigMap", "Service", "ServiceAccount"),
    "apps": ("Deployment", "StatefulSet"),
    "rbac.authorization.k8s.io": ("Role", "RoleBinding"),
}
CHECKOUT_384_RESOURCE_TYPES = {
    **CHECKOUT_RESOURCE_TYPES,
    "networking.k8s.io": ("NetworkPolicy",),
    "cilium.io": ("CiliumNetworkPolicy",),
    "gateway.networking.k8s.io": ("Gateway", "HTTPRoute"),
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
    checkout_384: bool = False,
) -> None:
    """Require the control-plane child to match the reviewed deployment lock."""
    project = CHECKOUT_PROJECT if checkout else "perfeng-local"
    environment = "local-checkout" if checkout else "local"
    trust_references = {}
    if checkout_384:
        project, environment = CHECKOUT_384_PROJECT, CHECKOUT_384_ENVIRONMENT
        trust_references = {
            "namedCheckoutSecret": "perfeng-checkout-384-named-admission",
            "postgresTrustConfigMap": "perfeng-checkout-384-postgres-ca",
        }
    items = (
        [{"key": path.replace("/", "--"), "path": path} for path in CHECKOUT_REGISTRY_PATHS]
        if checkout or checkout_384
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
                        **trust_references,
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


def checkout_labels(workload: str | None = None, *, checkout_384: bool = False) -> dict[str, str]:
    labels = {
        "app.kubernetes.io/managed-by": OWNER,
        "perfeng.io/environment": CHECKOUT_384_ENVIRONMENT if checkout_384 else "local-checkout",
    }
    return labels if workload is None else {**labels, "perfeng.io/workload": workload}


def checkout_destination(namespace: str) -> dict[str, str]:
    return {"server": CLUSTER_SERVER, "namespace": namespace}


def checkout_sync_policy(*, self_heal: bool, enabled: bool = True) -> dict[str, Any]:
    return {
        "automated": {"enabled": enabled, "prune": False, "selfHeal": self_heal},
        "syncOptions": ["CreateNamespace=false"],
    }


def checkout_384_trust_source(workload: str) -> dict[str, Any]:
    """Return the exact Argo source selection for a checkout-384 trust child."""
    revision = {"repoURL": REPOSITORY_URL, "targetRevision": CHECKOUT_384_TRUST_REVISION}
    native = {**revision, "path": f"{CHECKOUT_384_DIRECTORY}/sources/{workload}"}
    if workload != "postgres":
        return {"source": native}
    chart = {
        **revision,
        "path": "charts/postgres",
        "helm": {
            "releaseName": "postgres",
            "valuesObject": {
                "tls": {
                    "secretName": "perfeng-checkout-384-postgres-server-tls",
                    "accessConfigMap": "perfeng-checkout-384-postgres-access",
                },
            },
        },
    }
    return {"sources": [chart, native]}


def validate_checkout_configuration(
    root: Path, *, checkout_384: bool = False
) -> dict[str, dict[str, Any]]:
    """Validate the checkout-only graph and exact workload ownership offline."""
    directory = root / (CHECKOUT_384_DIRECTORY if checkout_384 else CHECKOUT_DIRECTORY)
    project_name = CHECKOUT_384_PROJECT if checkout_384 else CHECKOUT_PROJECT
    resources = CHECKOUT_384_RESOURCES if checkout_384 else CHECKOUT_RESOURCES
    label = checkout_labels(checkout_384=checkout_384)
    kustomization = load_yaml(directory / "kustomization.yaml")
    if kustomization != {
        "apiVersion": "kustomize.config.k8s.io/v1beta1",
        "kind": "Kustomization",
        "resources": list(resources),
    }:
        raise ValueError("Invalid checkout Kustomize graph")

    sync_wave = {"argocd.argoproj.io/sync-wave": "-1"}
    namespaces = list(yaml.safe_load_all((directory / "namespaces.yaml").read_bytes()))
    if sorted(namespaces, key=lambda value: value["metadata"]["name"]) != [
        {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {"name": name, "labels": label, "annotations": sync_wave},
        }
        for name in CHECKOUT_NAMESPACES
    ]:
        raise ValueError("Invalid checkout namespaces")

    project = load_yaml(directory / "project.yaml")
    resource_types = CHECKOUT_384_RESOURCE_TYPES if checkout_384 else CHECKOUT_RESOURCE_TYPES
    if project != {
        "apiVersion": "argoproj.io/v1alpha1",
        "kind": "AppProject",
        "metadata": {
            "name": project_name,
            "namespace": NAMESPACE,
            "annotations": sync_wave,
            "labels": label,
        },
        "spec": {
            "description": (
                "Disposable checkout-384 preview"
                if checkout_384
                else "Local Linux checkout-only workloads"
            ),
            "sourceRepos": [REPOSITORY_URL, DEPLOYMENT_REPOSITORY],
            "destinations": [checkout_destination(name) for name in CHECKOUT_NAMESPACES],
            "namespaceResourceWhitelist": [
                {"group": group, "kind": kind}
                for group, kinds in resource_types.items()
                for kind in kinds
            ],
        },
    }:
        raise ValueError("Invalid checkout AppProject scope")

    children = {}
    foundations = CHECKOUT_384_FOUNDATION if checkout_384 else CHECKOUT_FOUNDATION
    sources = {
        workload: (
            namespace,
            {
                "source": {
                    "repoURL": REPOSITORY_URL,
                    "targetRevision": CHECKOUT_FOUNDATION_REVISION,
                    "path": f"charts/{workload}",
                    "helm": {"releaseName": workload},
                },
            },
        )
        for workload, namespace in foundations.items()
    }
    if checkout_384:
        sources.update(
            {
                workload: (CONTROL_PLANE_NAMESPACE, checkout_384_trust_source(workload))
                for workload in CHECKOUT_384_TRUST
            }
        )
    for workload, (namespace, source) in sources.items():
        application = load_yaml(directory / f"{workload}-application.yaml")
        if application != {
            "apiVersion": "argoproj.io/v1alpha1",
            "kind": "Application",
            "metadata": {
                "name": f"{project_name}-{workload}",
                "namespace": NAMESPACE,
                "labels": checkout_labels(workload, checkout_384=checkout_384),
            },
            "spec": {
                "project": project_name,
                **source,
                "destination": checkout_destination(namespace),
                "syncPolicy": checkout_sync_policy(
                    self_heal=not checkout_384, enabled=not checkout_384
                ),
            },
        }:
            raise ValueError(f"Invalid checkout {workload} Application")
        children[workload] = application

    control_plane = load_yaml(directory / "control-plane-application.yaml")
    lock = root / (CHECKOUT_384_LOCK if checkout_384 else CHECKOUT_LOCK)
    validate_control_plane_application(
        control_plane, load_lock(lock), checkout=True, checkout_384=checkout_384
    )
    children["control-plane"] = control_plane
    return children


def checkout_root_application(
    root: Path, revision: str, *, checkout_384: bool = False
) -> dict[str, Any]:
    """Render a root tied to the approved commit containing the reviewed checkout graph."""
    revision = string(revision, REVISION, "checkout Environment revision")
    validate_checkout_configuration(root, checkout_384=checkout_384)
    directory = CHECKOUT_384_DIRECTORY if checkout_384 else CHECKOUT_DIRECTORY
    resources = CHECKOUT_384_RESOURCES if checkout_384 else CHECKOUT_RESOURCES
    pins = (
        (CHECKOUT_384_LOCK, CHECKOUT_384_INFRASTRUCTURE_PIN, CHECKOUT_384_TARGET)
        if checkout_384
        else (CHECKOUT_LOCK,)
    )
    read = revision_reader(root, REPOSITORY_URL, revision)
    for path in (
        *pins,
        *(f"{directory}/{name}" for name in ("kustomization.yaml", *resources)),
    ):
        if read(path) != (root / path).read_bytes():
            raise ValueError("Checkout graph or lock differs from the reviewed Environment commit")
    if checkout_384:
        read_trust = revision_reader(root, REPOSITORY_URL, CHECKOUT_384_TRUST_REVISION)
        trust_paths = (
            "charts/postgres/Chart.yaml",
            "charts/postgres/values.yaml",
            "charts/postgres/values.schema.json",
            "charts/postgres/templates/service.yaml",
            "charts/postgres/templates/statefulset.yaml",
            *(
                f"{directory}/sources/{workload}/{name}"
                for workload, files in CHECKOUT_384_TRUST.items()
                for name in files
            ),
        )
        for path in trust_paths:
            if read_trust(path) != (root / path).read_bytes():
                raise ValueError(f"Checkout trust source differs from the reviewed commit: {path}")
    return {
        "apiVersion": "argoproj.io/v1alpha1",
        "kind": "Application",
        "metadata": {
            "name": f"{CHECKOUT_384_PROJECT}-root" if checkout_384 else CHECKOUT_ROOT,
            "namespace": NAMESPACE,
            "labels": checkout_labels(checkout_384=checkout_384),
        },
        "spec": {
            "project": "default",
            "source": {
                "repoURL": REPOSITORY_URL,
                "targetRevision": revision,
                "path": directory,
            },
            "destination": checkout_destination(NAMESPACE),
            "syncPolicy": checkout_sync_policy(self_heal=False, enabled=not checkout_384),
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


def render_checkout_preparation(step: str, root: Path = cluster.ROOT) -> str:
    """Render one reviewed native Job or its existing immutable input maps."""
    directory = root / "gitops/release-workflows"
    if step == "configmaps":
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

    [template] = load_yaml(directory / CHECKOUT_PREPARATION_JOBS[step])["spec"]["templates"]
    resource = template["resource"]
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
    job["metadata"] = {
        "generateName": f"perfeng-checkout-{job_slug}-",
        "namespace": namespace,
        "labels": {
            "app.kubernetes.io/managed-by": OWNER,
            "perfeng.io/purpose": "checkout-first-install",
        },
    }
    return yaml.safe_dump(job, sort_keys=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=(*ACTIONS, "render-checkout-root", "render-checkout-preparation")
    )
    parser.add_argument("--execute", action="store_true")
    parser.add_argument(
        "--checkout-384", action="store_true", help="Render the checkout-384 offline preview"
    )
    parser.add_argument("--revision")
    parser.add_argument("--step", choices=("configmaps", *CHECKOUT_PREPARATION_JOBS))
    args = parser.parse_args()
    try:
        if args.checkout_384 and args.action != "render-checkout-root":
            raise ValueError("--checkout-384 requires render-checkout-root")
        if args.action == "render-checkout-root":
            if args.execute or not args.revision or args.step:
                raise ValueError("Checkout root render requires --revision and is offline")
            print(
                yaml.safe_dump(
                    checkout_root_application(
                        cluster.ROOT, args.revision, checkout_384=args.checkout_384
                    ),
                    sort_keys=False,
                ),
                end="",
            )
        elif args.action == "render-checkout-preparation":
            if args.execute or not args.step or args.revision:
                raise ValueError("Specify --step for offline preparation rendering")
            print(render_checkout_preparation(args.step), end="")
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
