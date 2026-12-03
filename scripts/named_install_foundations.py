"""Verify the named foundation Applications and their retained datastores."""

from datetime import datetime
from urllib.parse import urlencode

import yaml

from . import gitops
from .control_plane_release import CLUSTER_NAME, CLUSTER_UID, ROOT, mapping, revision_reader, string
from .named_install_substrate import CONTAINER_ID, LiveReads, ready, require_fields

CORE = "/api/v1/namespaces/perf-platform"
APPLICATIONS = "/apis/argoproj.io/v1alpha1/namespaces/argocd/applications"
TRACKING = "argocd.argoproj.io/tracking-id"
DATASTORES = {"postgres": ("postgres", 5432), "seaweedfs": ("s3", 8333)}
RETAINED_FIELDS = {"statefulSetUID", "claimUID", "volumeName", "volumeUID", "serviceUID"}


def retained_datastores(value: object) -> dict[str, dict[str, str]]:
    """Validate the independently approved datastore identities before live reads."""
    records = mapping(value, set(DATASTORES), "approved datastore identities")
    return {
        name: {
            field: string(
                raw,
                CLUSTER_NAME if field == "volumeName" else CLUSTER_UID,
                f"approved {name} {field}",
            )
            for field, raw in mapping(records[name], RETAINED_FIELDS, f"approved {name}").items()
        }
        for name in DATASTORES
    }


def owned_by(metadata: dict, expected: dict, message: str) -> None:
    owners = [
        owner for owner in metadata.get("ownerReferences", []) if owner.get("controller") is True
    ]
    if len(owners) != 1:
        raise ValueError(message)
    require_fields(owners[0], expected, message)


def metadata_of(value: dict, name: str, namespace: str | None, message: str) -> dict:
    metadata = value.get("metadata", {})
    require_fields(metadata, {"name": name}, message)
    if metadata.get("namespace") != namespace or metadata.get("deletionTimestamp"):
        raise ValueError(message)
    return metadata


def verify_application(kube: LiveReads, expected: dict, uid: str, parent: str | None = None) -> str:
    name = expected["metadata"]["name"]
    label = f"Argo CD Application {name}"
    value = kube.obj(f"{APPLICATIONS}/{name}", label, "Application", "argoproj.io/v1alpha1")
    message = f"{label} differs from the approved source or owner"
    metadata = metadata_of(value, name, "argocd", message)
    require_fields(metadata, {"uid": uid}, message)
    require_fields(metadata.get("labels"), expected["metadata"]["labels"], message)
    if parent is not None:
        require_fields(
            metadata.get("annotations"),
            {TRACKING: f"{parent}:argoproj.io/Application:argocd/{name}"},
            message,
        )
    spec = expected["spec"]
    live = value.get("spec")
    if live != spec:
        raise ValueError(message)
    status = value.get("status", {})
    message = f"{label} is syncing, has unresolved conditions or has an incomplete operation"
    if value.get("operation") is not None or status.get("conditions", []) != []:
        raise ValueError(message)
    if (operation := status.get("operationState")) is not None:
        require_fields(operation, {"phase": "Succeeded"}, message)
        try:
            started = datetime.fromisoformat(operation["startedAt"])
            finished = datetime.fromisoformat(operation["finishedAt"])
            if started.tzinfo is None or finished.tzinfo is None or finished < started:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise ValueError(message) from None
        if not isinstance(operation.get("syncResult"), dict) or not operation["syncResult"]:
            raise ValueError(message)

    source_key = "sources" if "sources" in spec else "source"
    pins = (
        {"revisions": [part["targetRevision"] for part in spec["sources"]]}
        if source_key == "sources"
        else {"revision": spec["source"]["targetRevision"]}
    )
    sync = status.get("sync")
    message = f"{label} is not Synced against the pinned source and destination"
    require_fields(sync, {"status": "Synced"} | pins, message)
    if set(sync) != set(pins) | {"status", "comparedTo"}:
        raise ValueError(message)
    comparison = sync.get("comparedTo")
    if source_key == "sources" and isinstance(comparison, dict):
        # Argo serializes its unused single-source struct with an empty repoURL.
        if comparison.get("source") == {"repoURL": ""}:
            comparison = {key: value for key, value in comparison.items() if key != "source"}
    if comparison != {"destination": spec["destination"], source_key: spec[source_key]}:
        raise ValueError(message)
    if parent is not None:
        require_fields(status.get("health"), {"status": "Healthy"}, f"{label} is not Healthy")
    return name


def verify_endpoints(
    kube: LiveReads,
    name: str,
    service_uid: str,
    pod: dict,
    *,
    namespace: str = "perf-platform",
    port: tuple[str, int] | None = None,
) -> None:
    query = urlencode({"labelSelector": f"kubernetes.io/service-name={name}"})
    path = f"/apis/discovery.k8s.io/v1/namespaces/{namespace}/endpointslices?{query}"
    slices = kube.obj(path, f"{name} Service endpoints", "EndpointSliceList", "discovery.k8s.io/v1")
    message = f"{name} Service does not resolve uniquely to the ready Pod"
    items = slices.get("items")
    if not isinstance(items, list) or len(items) != 1:
        raise ValueError(message)
    endpoint_slice = items[0]
    metadata = endpoint_slice.get("metadata", {})
    require_fields(metadata, {"namespace": namespace}, message)
    if metadata.get("deletionTimestamp"):
        raise ValueError(message)
    port_name, port_number = port or DATASTORES[name]
    ports = endpoint_slice.get("ports")
    if not isinstance(ports, list) or len(ports) != 1:
        raise ValueError(message)
    require_fields(ports[0], {"name": port_name, "port": port_number, "protocol": "TCP"}, message)
    require_fields(metadata.get("labels"), {"kubernetes.io/service-name": name}, message)
    owned_by(
        metadata, {"apiVersion": "v1", "kind": "Service", "name": name, "uid": service_uid}, message
    )
    endpoints = endpoint_slice.get("endpoints")
    if not isinstance(endpoints, list) or len(endpoints) != 1:
        raise ValueError(message)
    [endpoint] = endpoints
    pod_meta = pod["metadata"]
    require_fields(
        endpoint.get("targetRef"),
        {"kind": "Pod", **{field: pod_meta[field] for field in ("namespace", "name", "uid")}},
        message,
    )
    require_fields(endpoint.get("conditions"), {"ready": True}, message)
    pod_ip = pod.get("status", {}).get("podIP")
    if not isinstance(pod_ip, str) or endpoint.get("addresses") != [pod_ip]:
        raise ValueError(message)


def verify_datastore(
    kube: LiveReads, name: str, app: str, approved: dict[str, str]
) -> dict[str, str]:
    namespace = "perf-platform"
    set_value = kube.obj(
        f"/apis/apps/v1/namespaces/{namespace}/statefulsets/{name}",
        f"{name} StatefulSet",
        "StatefulSet",
        "apps/v1",
    )
    message = f"The approved {name} StatefulSet changed ownership, identity or readiness"
    metadata = metadata_of(set_value, name, namespace, message)
    if metadata.get("ownerReferences", []) != []:
        raise ValueError(message)
    require_fields(metadata, {"uid": approved["statefulSetUID"]}, message)
    require_fields(
        metadata.get("annotations"),
        {TRACKING: f"{app}:apps/StatefulSet:{namespace}/{name}"},
        message,
    )
    generation = metadata.get("generation")
    if type(generation) is not int or generation < 1:
        raise ValueError(message)
    status = set_value.get("status", {})
    require_fields(
        status,
        {
            "observedGeneration": generation,
            **dict.fromkeys(("replicas", "currentReplicas", "readyReplicas", "updatedReplicas"), 1),
        },
        message,
    )
    revision = status.get("currentRevision")
    if not isinstance(revision, str) or not revision or status.get("updateRevision") != revision:
        raise ValueError(message)
    labels = {"app.kubernetes.io/instance": name, "app.kubernetes.io/name": name}
    spec = set_value.get("spec", {})
    require_fields(
        spec,
        {
            "replicas": 1,
            "serviceName": name,
            "selector": {"matchLabels": labels},
            "persistentVolumeClaimRetentionPolicy": {
                "whenDeleted": "Retain",
                "whenScaled": "Retain",
            },
        },
        message,
    )
    templates = spec.get("volumeClaimTemplates")
    if not isinstance(templates, list) or len(templates) != 1:
        raise ValueError(message)
    require_fields(templates[0].get("metadata"), {"name": "data"}, message)
    require_fields(templates[0].get("spec"), {"storageClassName": "standard"}, message)

    pod_name = f"{name}-0"
    claim_name = f"data-{pod_name}"
    pod = kube.obj(f"{CORE}/pods/{pod_name}", f"{name} datastore Pod", "Pod")
    message = f"{name} datastore Pod is not Ready with the approved StatefulSet and claim"
    pod_meta = metadata_of(pod, pod_name, namespace, message)
    require_fields(pod_meta.get("labels"), labels | {"controller-revision-hash": revision}, message)
    owned_by(
        pod_meta,
        {
            "apiVersion": "apps/v1",
            "kind": "StatefulSet",
            "name": name,
            "uid": approved["statefulSetUID"],
        },
        message,
    )
    require_fields(pod.get("status"), {"phase": "Running"}, message)
    data = [
        volume for volume in pod.get("spec", {}).get("volumes", []) if volume.get("name") == "data"
    ]
    if not ready(pod["status"]) or len(data) != 1:
        raise ValueError(message)
    require_fields(data[0].get("persistentVolumeClaim"), {"claimName": claim_name}, message)

    claim = kube.obj(
        f"{CORE}/persistentvolumeclaims/{claim_name}", f"{name} PVC", "PersistentVolumeClaim"
    )
    message = f"The approved {name} PVC changed identity or binding"
    claim_meta = metadata_of(claim, claim_name, namespace, message)
    if claim_meta.get("ownerReferences", []) != []:
        raise ValueError(message)
    require_fields(claim_meta, {"uid": approved["claimUID"]}, message)
    require_fields(claim_meta.get("labels"), labels, message)
    volume_name = approved["volumeName"]
    require_fields(
        claim.get("spec"), {"volumeName": volume_name, "storageClassName": "standard"}, message
    )
    require_fields(claim.get("status"), {"phase": "Bound"}, message)

    volume = kube.obj(f"/api/v1/persistentvolumes/{volume_name}", f"{name} PV", "PersistentVolume")
    message = f"The approved {name} PV changed identity or claim binding"
    volume_meta = metadata_of(volume, volume_name, None, message)
    if volume_meta.get("ownerReferences", []) != []:
        raise ValueError(message)
    require_fields(volume_meta, {"uid": approved["volumeUID"]}, message)
    require_fields(volume.get("status"), {"phase": "Bound"}, message)
    require_fields(volume.get("spec"), {"storageClassName": "standard"}, message)
    require_fields(
        volume["spec"].get("claimRef"),
        {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "name": claim_name,
            "namespace": namespace,
            "uid": approved["claimUID"],
        },
        message,
    )

    service = kube.obj(f"{CORE}/services/{name}", f"{name} Service", "Service")
    message = f"The approved {name} Service changed identity or routing"
    service_meta = metadata_of(service, name, namespace, message)
    require_fields(service_meta, {"uid": approved["serviceUID"]}, message)
    require_fields(
        service_meta.get("annotations"), {TRACKING: f"{app}:/Service:{namespace}/{name}"}, message
    )
    require_fields(
        service.get("spec"), {"type": "ClusterIP", "clusterIP": "None", "selector": labels}, message
    )
    ports = service["spec"].get("ports")
    if not isinstance(ports, list) or len(ports) != 1:
        raise ValueError(message)
    port_name, port = DATASTORES[name]
    require_fields(
        ports[0],
        {"name": port_name, "port": port, "targetPort": port_name, "protocol": "TCP"},
        message,
    )
    verify_endpoints(kube, name, approved["serviceUID"], pod)

    containers = [
        item for item in pod["status"].get("containerStatuses", []) if item.get("name") == name
    ]
    if len(containers) != 1 or containers[0].get("ready") is not True:
        raise ValueError(f"{name} datastore container is not Ready")
    result = approved | {
        "podUID": string(pod_meta.get("uid"), CLUSTER_UID, f"{name} Pod UID"),
        "containerID": string(
            containers[0].get("containerID"), CONTAINER_ID, f"{name} container ID"
        ),
    }
    if name == "seaweedfs":
        proxy = [
            item for item in pod["status"]["containerStatuses"] if item.get("name") == "s3-proxy"
        ]
        if len(proxy) != 1 or proxy[0].get("ready") is not True:
            raise ValueError("SeaweedFS S3 proxy container is not Ready")
        result["proxyContainerID"] = string(
            proxy[0].get("containerID"), CONTAINER_ID, "SeaweedFS S3 proxy container ID"
        )
    return result


def verify_foundations(
    kube: LiveReads,
    revision: str,
    approved: dict[str, dict[str, str]],
    applications: dict[str, str],
) -> dict[str, dict[str, str]]:
    root = verify_application(
        kube,
        gitops.checkout_root_application(ROOT, revision, named_checkout=True),
        applications["root"],
    )
    observed = {}
    read = revision_reader(ROOT, gitops.REPOSITORY_URL, revision)
    for name in DATASTORES:
        app = yaml.safe_load(read(f"{gitops.NAMED_CHECKOUT_DIRECTORY}/{name}-application.yaml"))
        app_name = verify_application(kube, app, applications[name], root)
        observed[name] = verify_datastore(kube, name, app_name, approved[name])
    return observed
