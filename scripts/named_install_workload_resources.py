"""Observe the pinned named workloads and their Gateway API resources."""

import ipaddress
import json
import subprocess
import tempfile
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlencode

import yaml

from . import gitops
from .control_plane_release import CLUSTER_UID, ROOT, git, revision_reader, string
from .named_install_foundations import metadata_of, owned_by, verify_application, verify_endpoints
from .named_install_jobs import POD_NAME, remove_defaults
from .named_install_substrate import CONTAINER_ID, Approval, LiveReads, ready, require_fields
from .workspace import unique_object

GRAPH = gitops.NAMED_CHECKOUT_DIRECTORY
WORKLOADS = ("keycloak", "control-plane", "sample-sut", "console")
PLATFORM = "perf-platform"
PREFIX = "perfeng-checkout-439"
GATEWAY_GROUP = "gateway.networking.k8s.io"
GATEWAY_VERSION = f"{GATEWAY_GROUP}/v1"
GATEWAY_CONTROLLER = "io.cilium/gateway-controller"
LISTENER = "checkout-https"
TRACKING = "argocd.argoproj.io/tracking-id"


def helm_resources(source: dict, root: Path, namespace: str) -> list[dict]:
    chart = source["path"]
    revision = source["targetRevision"]
    read = revision_reader(root, source["repoURL"], revision)
    paths = git(root, "ls-tree", "-r", "--name-only", revision, "--", chart).decode().splitlines()
    helm = source["helm"]
    with tempfile.TemporaryDirectory(prefix="named-workload-chart-") as directory:
        for path in paths:
            raw = read(path)
            destination = Path(directory) / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(raw)
        try:
            rendered = subprocess.run(
                [
                    "helm",
                    "template",
                    helm["releaseName"],
                    str(Path(directory) / chart),
                    "--namespace",
                    namespace,
                    "-f",
                    "-",
                ],
                input=json.dumps(helm.get("valuesObject", {})),
                text=True,
                capture_output=True,
                check=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            raise ValueError(
                f"Cannot render the pinned {helm['releaseName']} workload with Helm"
            ) from None
    return list(yaml.safe_load_all(rendered.stdout))


def selected_resources(
    revision: str, k8s_root: Path
) -> tuple[dict[str, dict], dict[str, tuple[dict, dict]], list[dict]]:
    """Read workloads from the same Git objects Argo CD is configured to sync."""
    read = revision_reader(ROOT, gitops.REPOSITORY_URL, revision)
    applications = {
        name: yaml.safe_load(read(f"{GRAPH}/{name}-application.yaml"))
        for name in (*WORKLOADS, "https")
    }
    workloads = {}
    gateway = []
    for name, app in applications.items():
        spec = app["spec"]
        source = spec["sources"][0] if "sources" in spec else spec["source"]
        if "helm" in source:
            root = k8s_root if name == "control-plane" else ROOT
            objects = helm_resources(source, root, spec["destination"]["namespace"])
        else:
            native = revision_reader(ROOT, source["repoURL"], source["targetRevision"])
            filename = gitops.NAMED_CHECKOUT_NATIVE[name]
            objects = list(yaml.safe_load_all(native(f"{source['path']}/{filename}")))
        if name == "https":
            gateway = objects
            continue
        [deployment] = [obj for obj in objects if obj["kind"] == "Deployment"]
        [service] = [obj for obj in objects if obj["kind"] == "Service"]
        if name == "console":
            [operation] = json.loads(
                source["kustomize"]["patches"][0]["patch"], object_pairs_hook=unique_object
            )
            deployment["spec"]["template"]["spec"]["containers"][0]["volumeMounts"] = operation[
                "value"
            ]
        workloads[name] = (deployment, service)
    return applications, workloads, gateway


def tracked(value: dict, app: str, expected: dict) -> dict:
    name = expected["metadata"]["name"]
    namespace = expected["metadata"]["namespace"]
    message = (
        f"Current {expected['kind']} {namespace}/{name} differs from the selected workload owner"
    )
    metadata = metadata_of(value, name, namespace, message)
    group = expected["apiVersion"].rpartition("/")[0]
    require_fields(
        metadata.get("annotations"),
        {TRACKING: f"{app}:{group}/{expected['kind']}:{namespace}/{name}"},
        message,
    )
    if metadata.get("ownerReferences", []) != []:
        raise ValueError(message)
    return metadata


def named_generation(metadata: dict, label: str) -> int:
    generation = metadata.get("generation")
    if type(generation) is not int or generation < 1:
        raise ValueError(f"{label} lacks a current generation")
    return generation


def contains(actual: object, expected: object) -> bool:
    """Compare selected fields while permitting server-added defaults."""
    if type(actual) is not type(expected):
        return False
    if isinstance(actual, dict) and isinstance(expected, dict):
        return all(
            key in actual and contains(actual[key], value) for key, value in expected.items()
        )
    if isinstance(actual, list) and isinstance(expected, list):
        return len(actual) >= len(expected) and all(
            contains(lhs, rhs) for lhs, rhs in zip(actual, expected, strict=False)
        )
    return actual == expected


def pod_template(actual: dict, expected: dict, message: str, *, created_pod: bool = False) -> None:
    if (
        not contains(actual, expected)
        or len(actual.get("containers", [])) != 1
        or actual.get("initContainers")
        or actual.get("ephemeralContainers")
    ):
        raise ValueError(message)
    [live] = actual["containers"]
    [reviewed] = expected["containers"]
    for field in ("env", "envFrom", "ports"):
        if len(live.get(field, [])) != len(reviewed.get(field, [])):
            raise ValueError(message)
    for field in ("args", "command", "volumeDevices"):
        if live.get(field, []) != reviewed.get(field, []):
            raise ValueError(message)
    volumes = actual.get("volumes", [])[len(expected.get("volumes", [])) :]
    mounts = live.get("volumeMounts", [])[len(reviewed.get("volumeMounts", [])) :]
    if not volumes and not mounts:
        return
    # The API server adds a projected service account volume only to the created Pod.
    if not created_pod or expected.get("automountServiceAccountToken") is not True:
        raise ValueError(message)
    if len(volumes) != 1 or len(mounts) != 1:
        raise ValueError(message)
    [volume], [mount] = volumes, mounts
    name = volume.get("name", "")
    if not name.startswith("kube-api-access-") or set(volume) != {"name", "projected"}:
        raise ValueError(message)
    if mount != {
        "name": name,
        "mountPath": "/var/run/secrets/kubernetes.io/serviceaccount",
        "readOnly": True,
    }:
        raise ValueError(message)


def verify_deployment(
    kube: LiveReads, app: str, reviewed: dict, runtime_digests: set[str]
) -> tuple[dict, dict]:
    name = reviewed["metadata"]["name"]
    namespace = reviewed["metadata"]["namespace"]
    apps = f"/apis/apps/v1/namespaces/{namespace}"
    label = f"{namespace}/{name} Deployment"
    deployment = kube.obj(f"{apps}/deployments/{name}", label, "Deployment", "apps/v1")
    metadata = tracked(deployment, app, reviewed)
    uid = string(metadata.get("uid"), CLUSTER_UID, f"{label} UID")
    generation = named_generation(metadata, label)
    message = f"{label} is not Ready at the selected revision"
    status = deployment.get("status", {})
    require_fields(
        status,
        {
            "observedGeneration": generation,
            **dict.fromkeys(
                ("replicas", "availableReplicas", "readyReplicas", "updatedReplicas"), 1
            ),
        },
        message,
    )
    if status.get("unavailableReplicas", 0) != 0:
        raise ValueError(message)
    spec = deployment["spec"]
    desired = reviewed["spec"]
    require_fields(spec, {"replicas": 1, "selector": desired["selector"]}, message)
    expected = desired["template"]["spec"]
    pod_template(spec["template"]["spec"], expected, message)
    labels = desired["selector"]["matchLabels"]
    query = urlencode(
        {"labelSelector": ",".join(f"{key}={value}" for key, value in sorted(labels.items()))}
    )
    pods = kube.obj(f"/api/v1/namespaces/{namespace}/pods?{query}", f"{label} Pods", "PodList")
    items = pods.get("items")
    if not isinstance(items, list) or len(items) != 1:
        raise ValueError(f"{label} must have exactly one current Pod")
    [pod] = items
    pod_name = string(pod.get("metadata", {}).get("name"), POD_NAME, f"{label} Pod name")
    pod_meta = metadata_of(pod, pod_name, namespace, message)
    require_fields(pod_meta.get("labels"), labels, message)
    owners = [
        owner for owner in pod_meta.get("ownerReferences", []) if owner.get("controller") is True
    ]
    if len(owners) != 1:
        raise ValueError(message)
    [owner] = owners
    replica = string(owner.get("name"), POD_NAME, f"{label} ReplicaSet name")
    rs = kube.obj(f"{apps}/replicasets/{replica}", f"{label} ReplicaSet", "ReplicaSet", "apps/v1")
    rs_metadata = metadata_of(rs, replica, namespace, message)
    rs_uid = string(rs_metadata.get("uid"), CLUSTER_UID, f"{label} ReplicaSet UID")
    owned_by(
        pod_meta,
        {"apiVersion": "apps/v1", "kind": "ReplicaSet", "name": replica, "uid": rs_uid},
        message,
    )
    owned_by(
        rs_metadata,
        {"apiVersion": "apps/v1", "kind": "Deployment", "name": name, "uid": uid},
        message,
    )
    require_fields(rs.get("spec"), {"replicas": 1}, message)
    pod_template(rs["spec"]["template"]["spec"], expected, message)
    pod_template(pod["spec"], expected, message, created_pod=True)
    pod_status = pod.get("status", {})
    require_fields(pod_status, {"phase": "Running"}, message)
    statuses = pod_status.get("containerStatuses", [])
    if not ready(pod_status) or len(statuses) != 1:
        raise ValueError(message)
    [container] = expected["containers"]
    [container_status] = statuses
    require_fields(container_status, {"name": container["name"], "ready": True}, message)
    if not isinstance(container_status.get("state", {}).get("running"), dict):
        raise ValueError(message)
    image = container_status.get("imageID")
    selected = container["image"].rsplit("@", 1)[1]
    if not isinstance(image, str) or image.rsplit("@", 1)[-1] not in {selected, *runtime_digests}:
        raise ValueError(f"{label} container is not running its approved image digest")
    return pod, {
        "deploymentUID": uid,
        "podName": pod_name,
        "podUID": string(pod_meta.get("uid"), CLUSTER_UID, f"{label} Pod UID"),
        "containerID": string(
            container_status.get("containerID"), CONTAINER_ID, f"{label} container ID"
        ),
    }


def verify_service(kube: LiveReads, app: str, reviewed: dict, deployment: dict, pod: dict) -> None:
    name = reviewed["metadata"]["name"]
    namespace = reviewed["metadata"]["namespace"]
    service = kube.obj(
        f"/api/v1/namespaces/{namespace}/services/{name}", f"{name} named Service", "Service"
    )
    metadata = tracked(service, app, reviewed)
    message = f"{namespace}/{name} Service differs from the reviewed Service"
    expected = reviewed["spec"]
    spec = service.get("spec", {})
    require_fields(spec, {"type": "ClusterIP", "selector": expected["selector"]}, message)
    ports = spec.get("ports", [])
    if len(ports) != 1 or not contains(ports, expected["ports"]):
        raise ValueError(message)
    [port] = ports
    target = port["targetPort"]
    if isinstance(target, str):
        [container] = deployment["spec"]["template"]["spec"]["containers"]
        [target] = [
            item["containerPort"] for item in container["ports"] if item.get("name") == target
        ]
    uid = string(metadata.get("uid"), CLUSTER_UID, f"{name} Service UID")
    verify_endpoints(kube, name, uid, pod, namespace=namespace, port=(port["name"], target))


def verify_workload(
    kube: LiveReads, app: str, deployment: dict, service: dict, images: set[str]
) -> dict:
    pod, identity = verify_deployment(kube, app, deployment, images)
    verify_service(kube, app, service, deployment, pod)
    return identity


def verify_applications(kube: LiveReads, expected: dict, uids: dict) -> dict:
    return {
        name: verify_application(kube, expected[name], uids[name], f"{PREFIX}-root")
        for name in expected
    }


def latest_conditions(status: dict, generation: int, names: tuple[str, ...], message: str) -> None:
    for name in names:
        matching = [
            condition for condition in status.get("conditions", []) if condition.get("type") == name
        ]
        if len(matching) != 1:
            raise ValueError(message)
        require_fields(matching[0], {"status": "True", "observedGeneration": generation}, message)


def target_ref(reference: dict) -> dict:
    return {"group": GATEWAY_GROUP, "kind": "Gateway", "namespace": PLATFORM} | reference


def equivalent_gateway_spec(kind: str, actual: dict, desired: dict) -> bool:
    actual = deepcopy(actual)
    if kind == "Gateway":
        [listener] = actual["listeners"]
        expected = desired["listeners"][0]
        for ref, selection in zip(
            listener["tls"]["certificateRefs"], expected["tls"]["certificateRefs"], strict=False
        ):
            remove_defaults(ref, selection, {"group": ""})
        for item, selection in zip(
            listener["allowedRoutes"]["kinds"], expected["allowedRoutes"]["kinds"], strict=False
        ):
            remove_defaults(item, selection, {"group": GATEWAY_GROUP})
    if kind == "HTTPRoute":
        for ref, selection in zip(actual["parentRefs"], desired["parentRefs"], strict=False):
            remove_defaults(ref, selection, {"group": GATEWAY_GROUP, "kind": "Gateway"})
        for rule, selection in zip(actual["rules"], desired["rules"], strict=False):
            remove_defaults(
                rule, selection, {"matches": [{"path": {"type": "PathPrefix", "value": "/"}}]}
            )
            for ref, expected in zip(rule["backendRefs"], selection["backendRefs"], strict=False):
                remove_defaults(ref, expected, {"group": "", "kind": "Service", "weight": 1})
    return actual == desired


def approved_worker_address(approved: Approval) -> str:
    message = "Workload readiness requires the private Gateway worker address from Infrastructure qualification"
    if approved.private_gateway_address is None:
        raise ValueError(message)
    try:
        private = ipaddress.IPv4Address(approved.private_gateway_address)
    except ipaddress.AddressValueError:
        raise ValueError(message) from None
    if (
        not private.is_private
        or private.is_loopback
        or private.is_link_local
        or private.is_unspecified
    ):
        raise ValueError(message)
    return str(private)


def worker_address(kube: LiveReads, approved: Approval) -> str:
    private = approved_worker_address(approved)
    node_name = f"{approved.binding.cluster_name}-worker2"
    worker = kube.obj(f"/api/v1/nodes/{node_name}", "qualified Gateway worker", "Node")
    message = "The qualified Gateway worker address changed. Refresh Infrastructure qualification"
    metadata = metadata_of(worker, node_name, None, message)
    require_fields(metadata.get("labels"), {"workload": "sut"}, message)
    status = worker.get("status", {})
    matches = [
        item.get("address")
        for item in status.get("addresses", [])
        if item.get("type") == "InternalIP"
    ]
    if not ready(status) or matches != [private]:
        raise ValueError(message)
    return private


def verify_gateway(
    kube: LiveReads, approved: Approval, app: str, reviewed: list[dict]
) -> tuple[dict, dict]:
    private = worker_address(kube, approved)
    identities = {}
    for expected in reviewed:
        name = expected["metadata"]["name"]
        kind = expected["kind"]
        label = f"named {kind} {name}"
        plural = "backendtlspolicies" if kind == "BackendTLSPolicy" else f"{kind.lower()}s"
        path = f"/apis/{GATEWAY_VERSION}/namespaces/{PLATFORM}/{plural}/{name}"
        value = kube.obj(path, label, kind, GATEWAY_VERSION)
        metadata = tracked(value, app, expected)
        generation = named_generation(metadata, label)
        message = f"{label} differs from the approved specification or is not ready"
        if not equivalent_gateway_spec(kind, value["spec"], expected["spec"]):
            raise ValueError(message)
        status = value.get("status", {})
        if kind == "Gateway":
            latest_conditions(status, generation, ("Accepted", "Programmed"), message)
            listeners = status.get("listeners", [])
            if len(listeners) != 1 or {"type": "IPAddress", "value": private} not in status.get(
                "addresses", []
            ):
                raise ValueError(message)
            [listener] = listeners
            require_fields(listener, {"name": LISTENER, "attachedRoutes": 3}, message)
            latest_conditions(
                listener, generation, ("Accepted", "ResolvedRefs", "Programmed"), message
            )
        else:
            target = {"name": PREFIX}
            if kind == "HTTPRoute":
                target["sectionName"] = LISTENER
                field, reference = "parents", "parentRef"
            else:
                field, reference = "ancestors", "ancestorRef"
            owners = status.get(field, [])
            if (
                len(owners) != 1
                or owners[0].get("controllerName") != GATEWAY_CONTROLLER
                or target_ref(owners[0].get(reference, {})) != target_ref(target)
            ):
                raise ValueError(message)
            latest_conditions(owners[0], generation, ("Accepted", "ResolvedRefs"), message)
        identities[(kind, name)] = {
            "uid": string(metadata.get("uid"), CLUSTER_UID, f"{label} UID"),
            "generation": generation,
        }
    gateway = identities.pop(("Gateway", PREFIX)) | {"privateAddress": private}
    routes = {
        name: identities[("HTTPRoute", f"{PREFIX}-{name}")] for name in ("issuer", "api", "console")
    }
    routes["consoleBackendTLS"] = identities[("BackendTLSPolicy", f"{PREFIX}-console")]
    return gateway, routes
