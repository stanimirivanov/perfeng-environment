"""Verify the GitOps-managed local control-plane workload."""

import argparse
import hashlib
import importlib
import json
from pathlib import Path
from typing import Any

import yaml

if __package__:
    from . import (
        benchmark_authority,
        cluster,
        control_plane_migration,
        control_plane_runtime,
        execution_registry,
        postgres,
    )
    from .control_plane_registry import SECRET as IMAGE_PULL_SECRET
    from .control_plane_release import (
        CHECKOUT_384_INFRASTRUCTURE_PIN,
        CHECKOUT_384_LOCK,
        CHECKOUT_384_TARGET,
        CHECKOUT_LOCK,
        DEFAULT_CONTROL_PLANE_ROOT,
        DEFAULT_INFRASTRUCTURE_ROOT,
        DEFAULT_K8S_ROOT,
        CheckoutBinding,
        DeploymentLock,
        checkout_profile,
        validate_checkout_binding,
    )
    from .control_plane_release import validate as validate_release
    from .workspace import unique_object
else:
    import benchmark_authority
    import cluster
    import control_plane_migration
    import control_plane_runtime
    import execution_registry
    import postgres
    from control_plane_registry import SECRET as IMAGE_PULL_SECRET
    from control_plane_release import (
        CHECKOUT_384_INFRASTRUCTURE_PIN,
        CHECKOUT_384_LOCK,
        CHECKOUT_384_TARGET,
        CHECKOUT_LOCK,
        DEFAULT_CONTROL_PLANE_ROOT,
        DEFAULT_INFRASTRUCTURE_ROOT,
        DEFAULT_K8S_ROOT,
        CheckoutBinding,
        DeploymentLock,
        checkout_profile,
        validate_checkout_binding,
    )
    from control_plane_release import validate as validate_release
    from workspace import unique_object

RELEASE = "control-plane"
EXECUTION_NAMESPACE = "perf-generators"
SELECTOR = "app.kubernetes.io/name=perfeng-control-plane,app.kubernetes.io/instance=control-plane"
KUBECONFIG_MAX_BYTES = 64 * 1024


def registry_items(
    release: DeploymentLock, k8s_root: Path = DEFAULT_K8S_ROOT
) -> list[dict[str, str]]:
    """Map immutable ConfigMap keys back to their reviewed mount paths."""
    return [
        {"key": path.replace("/", "--"), "path": path}
        for path in control_plane_runtime.registry_paths(release, k8s_root)
    ]


def validate_deployment(
    value: dict[str, Any], release: DeploymentLock, k8s_root: Path = DEFAULT_K8S_ROOT
) -> None:
    """Require the live Deployment to use the selected image and runtime resources."""
    metadata = value.get("metadata", {})
    spec = value.get("spec", {})
    template = spec.get("template", {}).get("spec", {})
    containers = template.get("containers", [])
    if len(containers) != 1:
        raise ValueError("Control-plane Deployment must have exactly one container")
    container = containers[0]
    volumes = {item.get("name"): item for item in template.get("volumes", [])}
    if (
        metadata.get("name") != RELEASE
        or metadata.get("namespace") != postgres.NAMESPACE
        or spec.get("replicas") != 1
        or container.get("name") != "control-plane"
        or container.get("image") != release.image
        or container.get("envFrom")
        != [
            {"configMapRef": {"name": release.runtime_config_map}},
            {"secretRef": {"name": control_plane_runtime.RUNTIME_SECRET}},
        ]
        or template.get("imagePullSecrets") != [{"name": IMAGE_PULL_SECRET}]
        or template.get("nodeSelector") != {"workload": "control-plane"}
        or template.get("tolerations")
        != [
            {
                "key": "node-role.kubernetes.io/control-plane",
                "operator": "Exists",
                "effect": "NoSchedule",
            }
        ]
        or volumes.get("authentication", {}).get("secret", {}).get("secretName")
        != control_plane_runtime.AUTHENTICATION_SECRET
        or volumes.get("registry", {}).get("configMap", {}).get("name")
        != release.registry_config_map
        or volumes.get("registry", {}).get("configMap", {}).get("items")
        != registry_items(release, k8s_root)
    ):
        raise ValueError("Control-plane Deployment differs from the reviewed release")
    status = value.get("status", {})
    if (
        status.get("observedGeneration") != metadata.get("generation")
        or status.get("updatedReplicas") != 1
        or status.get("availableReplicas") != 1
        or status.get("unavailableReplicas", 0) != 0
    ):
        raise ValueError("Control-plane Deployment is not fully available")


def validate_service(value: dict[str, Any]) -> None:
    """Require the internal Service to expose only the named control-plane HTTP port."""
    if (
        value.get("metadata", {}).get("name") != RELEASE
        or value.get("metadata", {}).get("namespace") != postgres.NAMESPACE
        or value.get("spec", {}).get("type") != "ClusterIP"
        or value.get("spec", {}).get("selector")
        != {
            "app.kubernetes.io/name": "perfeng-control-plane",
            "app.kubernetes.io/instance": RELEASE,
        }
        or value.get("spec", {}).get("ports")
        != [{"name": "http", "port": 8080, "protocol": "TCP", "targetPort": "http"}]
    ):
        raise ValueError("Control-plane Service differs from the reviewed release")


def validate_pods(value: dict[str, Any], release: DeploymentLock) -> None:
    """Require one ready Pod running the exact image selected in the deployment lock."""
    items = value.get("items", [])
    if len(items) != 1:
        raise ValueError("Expected exactly one control-plane Pod")
    pod = items[0]
    containers = pod.get("spec", {}).get("containers", [])
    statuses = pod.get("status", {}).get("containerStatuses", [])
    ready = {
        condition.get("type"): condition.get("status")
        for condition in pod.get("status", {}).get("conditions", [])
    }
    if (
        pod.get("status", {}).get("phase") != "Running"
        or ready.get("Ready") != "True"
        or len(containers) != 1
        or containers[0].get("image") != release.image
        or len(statuses) != 1
        or statuses[0].get("ready") is not True
        or not str(statuses[0].get("imageID", "")).startswith(
            "ghcr.io/stanimirivanov/perfeng-control-plane@sha256:"
        )
    ):
        raise ValueError("Control-plane Pod is not ready with the selected image")


def validate_endpoint(path: str, response: str) -> None:
    """Validate one operational endpoint response without accepting an API fallback."""
    if path in {"livez", "readyz"}:
        if response != "ok\n":
            raise ValueError(f"Control-plane /{path} response is invalid")
    elif path == "metrics":
        if "perfeng_control_plane_ready 1\n" not in response:
            raise ValueError("Control-plane metrics do not report readiness")
    else:
        raise ValueError("Unknown control-plane operational endpoint")


def verify_resources(
    kube: list[str], release: DeploymentLock, k8s_root: Path = DEFAULT_K8S_ROOT
) -> None:
    """Verify resource identity, Pod readiness and operational responses."""
    cluster.run([*kube, "rollout", "status", f"deployment/{RELEASE}", "--timeout=300s"])
    deployment = json.loads(cluster.run([*kube, "get", "deployment", RELEASE, "-o", "json"]))
    service = json.loads(cluster.run([*kube, "get", "service", RELEASE, "-o", "json"]))
    pods = json.loads(cluster.run([*kube, "get", "pods", "-l", SELECTOR, "-o", "json"]))
    validate_deployment(deployment, release, k8s_root)
    validate_service(service)
    validate_pods(pods, release)
    proxy = f"/api/v1/namespaces/{postgres.NAMESPACE}/services/http:{RELEASE}:http/proxy"
    for path in ("livez", "readyz", "metrics"):
        validate_endpoint(path, cluster.run([*kube, "get", "--raw", f"{proxy}/{path}"]))


def verify(root: Path = cluster.ROOT) -> None:
    """Verify prerequisites and the GitOps-managed workload without consulting Helm history."""
    release = validate_release(
        root / "deployments/local-control-plane.json",
        root.parent / "perfeng-k8s",
        root.parent / "perfeng-control-plane",
    )
    control_plane_migration.execute("health", root)
    control_plane_runtime.execute("health", root)
    execution_registry.ensure_secret(
        root, execution_registry.selected_images(release), create=False
    )
    benchmark_authority.verify(root, release)
    verify_resources(postgres.kubectl(root), release)


def selected_kubeconfig_entry(config: dict[str, Any], key: str, name: str) -> dict[str, Any]:
    values = [item[key] for item in config.get(f"{key}s", []) if item["name"] == name]
    if len(values) != 1 or not isinstance(values[0], dict):
        raise ValueError(f"Checkout kubeconfig has an invalid selected {key}")
    return values[0]


def parse_checkout_kubeconfig(raw: str | bytes, message: str) -> dict[str, Any]:
    try:
        config = yaml.safe_load(raw)
    except (
        yaml.YAMLError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OverflowError,
        RecursionError,
    ):
        # YAML diagnostics and scalar conversion errors can expose credential values.
        raise ValueError(message) from None
    if not isinstance(config, dict):
        raise ValueError(message)
    return config


def checkout_kubectl(kubeconfig: Path, binding: CheckoutBinding) -> list[str]:
    """Use the scoped context only after matching it against the named kind cluster."""
    path = kubeconfig.absolute()
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("Checkout requires a dedicated, regular kubeconfig")
    with path.open("rb") as file:
        raw = file.read(KUBECONFIG_MAX_BYTES + 1)
    if len(raw) > KUBECONFIG_MAX_BYTES:
        raise ValueError(f"Checkout kubeconfig exceeds the {KUBECONFIG_MAX_BYTES}-byte limit")
    config = parse_checkout_kubeconfig(raw, "Invalid dedicated checkout kubeconfig")
    context = selected_kubeconfig_entry(config, "context", binding.context)
    selected = selected_kubeconfig_entry(config, "cluster", context["cluster"])
    user = selected_kubeconfig_entry(config, "user", context["user"])
    cluster.verify_local_docker()
    kind_config = parse_checkout_kubeconfig(
        cluster.run(["kind", "get", "kubeconfig", "--name", binding.cluster_name]),
        "Invalid kubeconfig returned for the named kind cluster",
    )
    kind_context = selected_kubeconfig_entry(kind_config, "context", binding.context)
    trusted = selected_kubeconfig_entry(kind_config, "cluster", kind_context["cluster"])
    if (
        selected.get("server") != binding.api_server
        or not selected.get("certificate-authority-data")
        or set(selected) != {"server", "certificate-authority-data"}
        or selected != trusted
        or not user
        or {"auth-provider", "exec", "as", "as-uid", "as-groups", "as-user-extra"} & user.keys()
    ):
        raise ValueError("Checkout kubeconfig differs from the approved kind API or scoped context")
    return [
        "kubectl",
        "--kubeconfig",
        str(path),
        "--context",
        binding.context,
        "--request-timeout=30s",
    ]


def verify_checkout_substrate(
    kube: list[str], binding: CheckoutBinding, profile: dict[str, Any]
) -> None:
    """Observe the UID, API readiness and reviewed Linux topology through the bound target."""
    system = json.loads(cluster.run([*kube, "get", "namespace", "kube-system", "-o", "json"]))
    metadata = system["metadata"]
    if metadata.get("name") != "kube-system" or metadata.get("uid") != binding.cluster_uid:
        raise ValueError("Observed kube-system UID differs from the private checkout binding")
    if cluster.run([*kube, "get", "--raw", "/readyz"]).strip() != "ok":
        raise ValueError("Checkout Kubernetes API is not ready")
    observed = json.loads(cluster.run([*kube, "get", "nodes", "-o", "json"]))["items"]
    expected_nodes = {entry["labels"]["workload"]: entry for entry in profile["nodes"]}
    kind_nodes = cluster.run(["kind", "get", "nodes", "--name", binding.cluster_name]).splitlines()
    node_names = {item["metadata"]["name"] for item in observed}
    if len(observed) != len(expected_nodes) or sorted(node_names) != sorted(kind_nodes):
        raise ValueError("Checkout target node inventory differs from the reviewed kind profile")
    image = profile["nodeImage"]
    expected_image_id = cluster.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image]
    ).strip()
    if not expected_image_id.startswith("sha256:"):
        raise ValueError("Reviewed kind node image digest is unavailable locally")
    for node in observed:
        labels = node["metadata"]["labels"]
        workload = labels.get("workload", "")
        expected = expected_nodes.pop(workload, None)
        if expected is None:
            raise ValueError("Unexpected workload label in the checkout kind profile")
        status = node["status"]
        control_plane = "node-role.kubernetes.io/control-plane" in labels
        if (
            any(labels.get(key) != value for key, value in expected["labels"].items())
            or control_plane != (expected["role"] == "control-plane")
            or status["nodeInfo"]["operatingSystem"] != "linux"
            or status["nodeInfo"]["architecture"] != "amd64"
            or not any(
                item["type"] == "Ready" and item["status"] == "True"
                for item in status["conditions"]
            )
        ):
            raise ValueError("Checkout node does not satisfy the reviewed Linux kind profile")
        actual = cluster.run(
            [
                "docker",
                "container",
                "inspect",
                "--format",
                "{{.Image}}",
                node["metadata"]["name"],
            ]
        ).strip()
        if actual != expected_image_id:
            raise ValueError("Checkout node image differs from the reviewed digest")


def verify_checkout_gitops(
    kube: list[str],
    expected: dict[str, dict[str, Any]],
    *,
    root_name: str,
    workload_namespaces: tuple[str, ...],
    synced: bool,
) -> None:
    """Confirm Infrastructure-owned Argo CD and Environment-owned Application identity."""
    argocd = [*kube, "--namespace", "argocd"]
    namespace = json.loads(cluster.run([*kube, "get", "namespace", "argocd", "-o", "json"]))
    if namespace["metadata"]["labels"].get("app.kubernetes.io/managed-by") != "k8s-infrastructure":
        raise ValueError("Checkout target is missing the Infrastructure-owned Argo CD namespace")
    for resource in (
        "deployment/argocd-repo-server",
        "deployment/argocd-server",
        "statefulset/argocd-application-controller",
    ):
        workload = json.loads(cluster.run([*argocd, "get", resource, "-o", "json"]))
        status = workload["status"]
        if status.get("observedGeneration") != workload["metadata"].get("generation") or status.get(
            "readyReplicas", 0
        ) < workload["spec"].get("replicas", 1):
            raise ValueError("Infrastructure-owned Argo CD is not ready")
    apps = json.loads(cluster.run([*argocd, "get", "applications.argoproj.io", "-o", "json"]))[
        "items"
    ]
    observed = set()
    for app in apps:
        metadata = app["metadata"]
        name = metadata["name"]
        selection = expected.get(name)
        if (
            selection is None
            or metadata.get("namespace") != "argocd"
            or app.get("spec") != selection["spec"]
            or any(
                metadata.get("labels", {}).get(key) != value
                for key, value in selection["metadata"]["labels"].items()
            )
        ):
            raise ValueError(
                "Checkout target contains an unrelated or differently selected Application"
            )
        if synced:
            status = app["status"]
            sync = status["sync"]
            sources = selection["spec"].get("sources")
            revisions_match = (
                sync.get("revisions") == [source["targetRevision"] for source in sources]
                if sources
                else sync.get("revision") == selection["spec"]["source"]["targetRevision"]
            )
            if not revisions_match or sync.get("status") != "Synced":
                raise ValueError(
                    "An approved checkout Application has not synced its reviewed revision"
                )
            if (
                selection["spec"]["project"] != "default"
                and status.get("health", {}).get("status") != "Healthy"
            ):
                raise ValueError("An approved checkout workload Application is not healthy")
        observed.add(name)
    if synced and observed != expected.keys():
        raise ValueError("The checkout GitOps graph is incomplete")
    if not synced and root_name not in observed:
        for name in workload_namespaces:
            try:
                output = cluster.run(
                    [*kube, "get", "namespace", name, "--ignore-not-found", "-o", "json"]
                )
            except (OSError, ValueError):
                raise ValueError(f"Cannot verify absence of checkout namespace {name}") from None
            if output:
                raise ValueError(f"Checkout namespace {name} already exists without the owned root")


def verify_checkout_inputs(kube: list[str], release: DeploymentLock, k8s_root: Path) -> None:
    """Read both immutable live ConfigMaps and compare the selected bytes."""
    for name, data in (
        (release.runtime_config_map, control_plane_runtime.runtime_configuration(release)),
        (release.registry_config_map, control_plane_runtime.registry_files(release, k8s_root)),
    ):
        value = json.loads(cluster.run([*kube, "get", "configmap", name, "-o", "json"]))
        metadata = value["metadata"]
        if (
            metadata.get("name") != name
            or metadata.get("namespace") != postgres.NAMESPACE
            or metadata.get("labels", {}).get("app.kubernetes.io/managed-by") != postgres.OWNER
            or metadata.get("annotations", {}).get("perfeng.io/deployment-revision")
            != release.package_provenance_revision
            or value.get("immutable") is not True
            or value.get("data") != data
        ):
            raise ValueError("Live ConfigMap differs from the immutable checkout package")


def verify_checkout(
    args: argparse.Namespace, root: Path = cluster.ROOT, *, checkout_384: bool = False
) -> None:
    """Preview the exact checkout selection before any optional, bounded live observation."""
    if checkout_384 and (args.execute or args.kubeconfig or args.stage):
        raise ValueError("The checkout-384 preview is offline only")
    gitops = (
        importlib.import_module(".gitops", __package__)
        if __package__
        else importlib.import_module("gitops")
    )

    if (
        not args.revision
        or (args.execute and (not args.kubeconfig or not args.stage))
        or (not args.execute and (args.kubeconfig or args.stage))
    ):
        raise ValueError(
            "Checkout preview needs --revision and live observation needs --kubeconfig and --stage"
        )
    root_application = gitops.checkout_root_application(
        root, args.revision, checkout_384=checkout_384
    )
    lock_path = root / (CHECKOUT_384_LOCK if checkout_384 else CHECKOUT_LOCK)
    release = validate_release(lock_path, args.k8s_root, args.control_plane_root)
    descriptor, fingerprint = checkout_profile(
        release, args.k8s_root, args.infrastructure_root, checkout_384=checkout_384
    )
    with args.checkout_binding.open("rb") as file:
        raw_binding = file.read(4097)
    if len(raw_binding) > 4096:
        raise ValueError("Checkout binding exceeds the 4096-byte limit")
    binding = validate_checkout_binding(
        json.loads(raw_binding, object_pairs_hook=unique_object),
        args.revision,
        hashlib.sha256(lock_path.read_bytes()).hexdigest(),
        fingerprint,
    )
    if checkout_384:
        pin = json.loads(
            (root / CHECKOUT_384_INFRASTRUCTURE_PIN).read_bytes(), object_pairs_hook=unique_object
        )
        target = json.loads(
            (root / CHECKOUT_384_TARGET).read_bytes(), object_pairs_hook=unique_object
        )
        infrastructure = descriptor["source"]
        if pin != {
            "schemaVersion": 1,
            "source": {
                "repository": infrastructure["repository"] + ".git",
                "revision": infrastructure["gitSha"],
            },
        }:
            raise ValueError("Checkout-384 Infrastructure pin differs from the verified profile")
        if (
            target
            != {
                "profile": "kind-perfeng-checkout",
                "clusterName": "perfeng-checkout-384",
                "disposable": True,
                "providerPin": CHECKOUT_384_INFRASTRUCTURE_PIN,
                "httpsPort": 18458,
            }
            or binding.cluster_name != target["clusterName"]
        ):
            raise ValueError("Checkout-384 binding must select the reviewed disposable target")
    if not args.execute:
        print(
            "Checkout preview verified the reviewed Environment commit, deployment lock, Linux profile and private binding."
        )
        return
    synced = args.stage == "synced"
    children = gitops.validate_checkout_configuration(root)
    expected = {app["metadata"]["name"]: app for app in [root_application, *children.values()]}
    with cluster.command_deadline(360):
        kube = checkout_kubectl(args.kubeconfig, binding)
        verify_checkout_substrate(kube, binding, descriptor["cluster"])
        verify_checkout_gitops(
            kube,
            expected,
            root_name=gitops.CHECKOUT_ROOT,
            workload_namespaces=gitops.CHECKOUT_NAMESPACES,
            synced=synced,
        )
        if synced:
            platform = [*kube, "--namespace", postgres.NAMESPACE]
            verify_checkout_inputs(platform, release, args.k8s_root)
            verify_resources(platform, release, args.k8s_root)
    print(f"Checkout {args.stage} observation passed.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument(
        "--checkout-384", action="store_true", help="Verify only the checkout-384 offline preview"
    )
    parser.add_argument("--checkout-binding", type=Path)
    parser.add_argument("--revision")
    parser.add_argument("--k8s-root", type=Path, default=DEFAULT_K8S_ROOT)
    parser.add_argument("--control-plane-root", type=Path, default=DEFAULT_CONTROL_PLANE_ROOT)
    parser.add_argument("--infrastructure-root", type=Path, default=DEFAULT_INFRASTRUCTURE_ROOT)
    parser.add_argument("--kubeconfig", type=Path)
    parser.add_argument("--stage", choices=["substrate", "synced"])
    args = parser.parse_args()
    try:
        if args.checkout_384 and not args.checkout_binding:
            raise ValueError("--checkout-384 requires --checkout-binding")
        if args.checkout_binding:
            verify_checkout(args, checkout_384=args.checkout_384)
        elif args.revision or args.kubeconfig or args.stage:
            raise ValueError("Checkout options require --checkout-binding")
        elif args.execute:
            verify()
            print("Local GitOps-managed control-plane workload is healthy.", flush=True)
        else:
            print("Preview: verify control-plane prerequisites, resources and endpoints.")
            print("Preview only. Add --execute to access the local cluster.")
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        UnicodeError,
        yaml.YAMLError,
        json.JSONDecodeError,
    ) as error:
        print(f"Control-plane health error: {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
