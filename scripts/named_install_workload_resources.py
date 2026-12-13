"""Observe the pinned named workloads and their Gateway API resources."""

import ipaddress
import json
import re
import subprocess
import tempfile
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlencode

import yaml

from . import gitops
from .control_plane_release import CLUSTER_UID, ROOT, git, revision_reader, string
from .named_install_foundations import metadata_of, owned_by, verify_application, verify_endpoints
from .named_install_jobs import DEFAULT_TOLERATIONS, POD_NAME, remove_defaults
from .named_install_substrate import CONTAINER_ID, Approval, LiveReads, ready, require_fields

GRAPH = gitops.NAMED_CHECKOUT_DIRECTORY
WORKLOADS = ("keycloak", "control-plane", "sample-sut", "console")
PLATFORM = "perf-platform"
PREFIX = "perfeng-checkout-439"
GATEWAY_GROUP = "gateway.networking.k8s.io"
GATEWAY_VERSION = f"{GATEWAY_GROUP}/v1"
GATEWAY_CONTROLLER = "io.cilium/gateway-controller"
LISTENER = "checkout-https"
TRACKING = "argocd.argoproj.io/tracking-id"

type WorkloadSelection = tuple[dict[str, dict], dict[str, tuple[dict, dict]], list[dict]]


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
                encoding="utf-8",
                errors="strict",
                capture_output=True,
                check=True,
                timeout=15,
            )
        except (OSError, UnicodeError, subprocess.SubprocessError):
            raise ValueError(
                f"Cannot render the pinned {helm['releaseName']} workload with Helm"
            ) from None
    return list(yaml.safe_load_all(rendered.stdout))


def render_console(source: dict, manifest: bytes, kustomization: bytes) -> list[dict]:
    """Apply the reviewed Application patches to the pinned Console resources."""
    with tempfile.TemporaryDirectory(prefix="named-console-") as directory:
        root = Path(directory)
        (root / gitops.NAMED_CHECKOUT_NATIVE["console"]).write_bytes(manifest)
        config = yaml.safe_load(kustomization)
        config["patches"] = source["kustomize"]["patches"]
        (root / "kustomization.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
        try:
            rendered = subprocess.run(
                ["kubectl", "kustomize", directory],
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            )
        except (OSError, UnicodeError, subprocess.SubprocessError):
            raise ValueError("Cannot render the pinned Console workload with Kustomize") from None
    return list(yaml.safe_load_all(rendered.stdout))


def selected_resources(revision: str, k8s_root: Path) -> WorkloadSelection:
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
            manifest = native(f"{source['path']}/{filename}")
            if name == "console":
                objects = render_console(
                    source, manifest, native(f"{source['path']}/kustomization.yaml")
                )
            else:
                objects = list(yaml.safe_load_all(manifest))
        if name == "https":
            gateway = objects
            continue
        [deployment] = [obj for obj in objects if obj["kind"] == "Deployment"]
        [service] = [obj for obj in objects if obj["kind"] == "Service"]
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


POD_TEMPLATE_DEFAULTS = {
    "dnsPolicy": "ClusterFirst",
    "restartPolicy": "Always",
    "schedulerName": "default-scheduler",
    "terminationGracePeriodSeconds": 30,
    "securityContext": {},
}
ADMITTED_POD_DEFAULTS = {
    "enableServiceLinks": True,
    "priority": 0,
    "preemptionPolicy": "PreemptLowerPriority",
    "serviceAccountName": "default",
}
SERVICE_ACCOUNT_VOLUME_NAME = re.compile(r"kube-api-access-[a-z0-9]{5}")
SERVICE_ACCOUNT_PROJECTION = {
    "defaultMode": 420,
    "sources": [
        {"serviceAccountToken": {"path": "token", "expirationSeconds": 3607}},
        {"configMap": {"name": "kube-root-ca.crt", "items": [{"key": "ca.crt", "path": "ca.crt"}]}},
        {
            "downwardAPI": {
                "items": [
                    {
                        "path": "namespace",
                        "fieldRef": {"apiVersion": "v1", "fieldPath": "metadata.namespace"},
                    }
                ]
            }
        },
    ],
}
MEMORY_PRESSURE_TOLERATION = {
    "key": "node.kubernetes.io/memory-pressure",
    "effect": "NoSchedule",
    "operator": "Exists",
}


def remove_service_account_projection(actual: dict, expected: dict, message: str) -> None:
    volumes = actual.get("volumes", [])
    [live] = actual["containers"]
    [reviewed] = expected["containers"]
    mounts = live.get("volumeMounts", [])
    if (
        len(volumes) != len(expected.get("volumes", [])) + 1
        or len(mounts) != len(reviewed.get("volumeMounts", [])) + 1
    ):
        raise ValueError(message)
    volume = volumes[-1]
    name = string(volume.get("name"), SERVICE_ACCOUNT_VOLUME_NAME, "injected ServiceAccount volume")
    if volume != {"name": name, "projected": SERVICE_ACCOUNT_PROJECTION} or mounts[-1] != {
        "name": name,
        "mountPath": "/var/run/secrets/kubernetes.io/serviceaccount",
        "readOnly": True,
    }:
        raise ValueError(message)
    volumes.pop()
    mounts.pop()


def normalize_container_defaults(live: dict, reviewed: dict, *, created_pod: bool) -> None:
    remove_defaults(
        live,
        reviewed,
        {
            "imagePullPolicy": "IfNotPresent",
            "terminationMessagePath": "/dev/termination-log",
            "terminationMessagePolicy": "File",
            "resources": {},
        },
    )
    for port, expected_port in zip(live.get("ports", []), reviewed.get("ports", []), strict=False):
        remove_defaults(port, expected_port, {"protocol": "TCP"})
    for field in ("startupProbe", "readinessProbe", "livenessProbe"):
        if field in live and field in reviewed:
            remove_defaults(
                live[field],
                reviewed[field],
                {
                    "timeoutSeconds": 1,
                    "periodSeconds": 10,
                    "successThreshold": 1,
                    "failureThreshold": 3,
                },
            )
            if "httpGet" in live[field] and "httpGet" in reviewed[field]:
                remove_defaults(
                    live[field]["httpGet"], reviewed[field]["httpGet"], {"scheme": "HTTP"}
                )
    for ref, expected_ref in zip(live.get("env", []), reviewed.get("env", []), strict=False):
        field = ref.get("valueFrom", {}).get("fieldRef")
        expected_field = expected_ref.get("valueFrom", {}).get("fieldRef")
        if field is not None and expected_field is not None:
            remove_defaults(field, expected_field, {"apiVersion": "v1"})
    if created_pod and "resources" in live and "resources" in reviewed:
        resources, expected_resources = live["resources"], reviewed["resources"]
        if "requests" in resources:
            remove_defaults(
                resources["requests"],
                expected_resources.get("requests", {}),
                expected_resources.get("limits", {}),
            )
            remove_defaults(resources, expected_resources, {"requests": {}})


def pod_template(actual: dict, expected: dict, message: str, *, created_pod: bool = False) -> None:
    if len(actual.get("containers", [])) != 1:
        raise ValueError(message)
    actual = deepcopy(actual)
    [live] = actual["containers"]
    [reviewed] = expected["containers"]
    remove_defaults(actual, expected, POD_TEMPLATE_DEFAULTS)
    if actual.get("serviceAccount") == expected.get("serviceAccountName", "default"):
        actual.pop("serviceAccount")
    if created_pod:
        remove_defaults(actual, expected, ADMITTED_POD_DEFAULTS)
        selector = expected.get("nodeSelector", {}).get("workload")
        nodes = ("worker", "worker2") if selector == "sut" else ("control-plane",)
        if "nodeName" not in expected and actual.get("nodeName") in {
            f"{PREFIX}-{node}" for node in nodes
        }:
            actual.pop("nodeName")
        if expected.get("automountServiceAccountToken") is True:
            remove_service_account_projection(actual, expected, message)
        # Admission adds default eviction tolerations and can also add a QoS toleration.
        tolerations = actual.get("tolerations", [])
        selected = expected.get("tolerations", [])
        added = tolerations[len(selected) :]
        allowed = DEFAULT_TOLERATIONS
        if reviewed.get("resources", {}).keys() & {"requests", "limits"}:
            allowed = [*allowed, MEMORY_PRESSURE_TOLERATION]
        if len(added) == len({item.get("key") for item in added}) and all(
            item in allowed for item in added
        ):
            del tolerations[len(selected) :]
            remove_defaults(actual, expected, {"tolerations": []})
    normalize_container_defaults(live, reviewed, created_pod=created_pod)
    for volume, desired in zip(
        actual.get("volumes", []), expected.get("volumes", []), strict=False
    ):
        for source in ("configMap", "secret", "projected"):
            if source in volume and source in desired:
                remove_defaults(volume[source], desired[source], {"defaultMode": 420})
    if json.dumps(actual, sort_keys=True) != json.dumps(expected, sort_keys=True):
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
        "replicaSetUID": rs_uid,
        "podName": pod_name,
        "podUID": string(pod_meta.get("uid"), CLUSTER_UID, f"{label} Pod UID"),
        "containerID": string(
            container_status.get("containerID"), CONTAINER_ID, f"{label} container ID"
        ),
    }


def verify_service(kube: LiveReads, app: str, reviewed: dict, deployment: dict, pod: dict) -> str:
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
    if len(ports) != 1:
        raise ValueError(message)
    [port] = ports
    [expected_port] = expected["ports"]
    normalized = port.copy()
    remove_defaults(normalized, expected_port, {"protocol": "TCP"})
    if normalized != expected_port:
        raise ValueError(message)
    target = port["targetPort"]
    if isinstance(target, str):
        [container] = deployment["spec"]["template"]["spec"]["containers"]
        [target] = [
            item["containerPort"] for item in container["ports"] if item.get("name") == target
        ]
    uid = string(metadata.get("uid"), CLUSTER_UID, f"{name} Service UID")
    verify_endpoints(kube, name, uid, pod, namespace=namespace, port=(port["name"], target))
    return uid


def verify_workload(
    kube: LiveReads, app: str, deployment: dict, service: dict, images: set[str]
) -> dict:
    pod, identity = verify_deployment(kube, app, deployment, images)
    service_uid = verify_service(kube, app, service, deployment, pod)
    return identity | {"serviceUID": service_uid, "endpointAddress": pod["status"]["podIP"]}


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
