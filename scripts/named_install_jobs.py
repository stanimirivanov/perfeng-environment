"""Compare native preparation Jobs and their terminal Pods with the reviewed render."""

import re
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlencode

import yaml

from . import gitops
from .control_plane_release import CLUSTER_NAME, CLUSTER_UID, IMAGE_DIGEST, ROOT, mapping, string
from .named_install_foundations import metadata_of, owned_by
from .named_install_handoff import STEPS, Attempt, digest, encoded
from .named_install_substrate import LiveReads, require_fields

NAMESPACES = ("perf-platform", "perf-generators")
ATTEMPT_ANNOTATION = "perfeng.io/preparation-attempt"
PURPOSE = "checkout-first-install"
POD_NAME = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")
PREFIX = "perfeng-checkout-439-"
POD_SPEC_DEFAULTS = {
    "dnsPolicy": "ClusterFirst",
    "schedulerName": "default-scheduler",
    "terminationGracePeriodSeconds": 30,
    "serviceAccountName": "default",
    "serviceAccount": "default",
    "securityContext": {},
    "enableServiceLinks": True,
    "priority": 0,
    "preemptionPolicy": "PreemptLowerPriority",
}
DEFAULT_TOLERATIONS = [
    {"key": key, "operator": "Exists", "effect": "NoExecute", "tolerationSeconds": 300}
    for key in ("node.kubernetes.io/not-ready", "node.kubernetes.io/unreachable")
]
MARKERS = {
    "bucket": "Artifact bucket exists and is accessible",
    "database-roles": "Control Plane database roles and logins verified with TLS.",
    "schema-qualification": "Named checkout schema-qualification verified with TLS.",
    "runtime-grants": "Named checkout runtime-grants verified with TLS.",
}


@lru_cache(maxsize=8)
def rendered(step: str, revision: str) -> bytes:
    return gitops.render_checkout_preparation(
        step, ROOT, named_checkout=True, revision=revision
    ).encode()


def reviewed_job(step: str, revision: str, path: Path | None = None) -> dict:
    raw = rendered(step, revision)
    if path is not None:
        try:
            if not path.is_file():
                raise OSError
            with path.open("rb") as file:
                if file.read(len(raw) + 1) != raw:
                    raise ValueError(f"The {step} Job file differs from the exact reviewed render")
        except OSError:
            raise ValueError(f"Cannot read the reviewed {step} Job file") from None
    return yaml.safe_load(raw)


def approved_runtime_images(value: object, revision: str) -> dict[str, set[str]]:
    """Allow an OCI platform digest only where the registry owner proved its pinned parent."""
    if not isinstance(value, dict):
        raise ValueError("Invalid approved platform image digests")
    if not value:
        return {}
    pinned = {
        container["image"].rsplit("@", 1)[1]
        for step in STEPS
        for container in reviewed_job(step, revision)["spec"]["template"]["spec"]["containers"]
    }
    if value.keys() - pinned:
        raise ValueError("Runtime image evidence names a digest outside the reviewed Jobs")
    result = {}
    for parent, alternatives in value.items():
        if not isinstance(alternatives, list) or not 1 <= len(alternatives) <= 2:
            raise ValueError("Record one or two independently verified platform image digests")
        digests = {
            string(item, IMAGE_DIGEST, "approved runtime image digest") for item in alternatives
        }
        if len(digests) != len(alternatives) or parent in digests:
            raise ValueError("Runtime image evidence must identify distinct platform digests")
        result[parent] = digests
    return result


def attempt_manifest(step: str, revision: str, attempt_id: str, path: Path | None = None) -> dict:
    job = reviewed_job(step, revision, path)
    metadata = job["metadata"]
    metadata["name"] = metadata.pop("generateName") + attempt_id.replace("-", "")[:20]
    metadata["annotations"][ATTEMPT_ANNOTATION] = attempt_id
    return job


def verify_config_map(kube: LiveReads, revision: str) -> dict[str, str]:
    [expected] = yaml.safe_load_all(rendered("configmaps", revision))
    metadata = expected["metadata"]
    name = metadata["name"]
    platform = f"/api/v1/namespaces/{metadata['namespace']}"
    value = kube.obj(f"{platform}/configmaps/{name}", "reviewed preparation ConfigMap", "ConfigMap")
    message = "Preparation ConfigMap differs from the reviewed immutable inputs"
    live = metadata_of(value, name, metadata["namespace"], message)
    require_fields(live, {key: metadata[key] for key in ("labels", "annotations")}, message)
    require_fields(value, {"immutable": True, "data": expected["data"]}, message)
    if value.get("binaryData"):
        raise ValueError(message)
    return {
        "configMapUID": string(live.get("uid"), CLUSTER_UID, "preparation ConfigMap UID"),
        "configMapSha256": digest(expected),
    }


def job_collection(namespace: str) -> str:
    return f"/apis/batch/v1/namespaces/{namespace}/jobs"


def inventory(kube: LiveReads) -> dict[str, dict]:
    """Read both bounded namespace inventories so an unexpected Job blocks progression."""
    jobs = {}
    for namespace in NAMESPACES:
        value = kube.obj(
            f"{job_collection(namespace)}?limit=100",
            f"{namespace} preparation Job inventory",
            "JobList",
            "batch/v1",
        )
        items = value.get("items")
        metadata = value.get("metadata", {})
        if not isinstance(items, list) or len(items) > 100 or metadata.get("continue"):
            raise ValueError(f"{namespace} preparation Job inventory is missing or incomplete")
        for item in items:
            meta = item.get("metadata", {})
            name = string(meta.get("name"), CLUSTER_NAME, "observed Job name")
            if (
                not name.startswith(PREFIX)
                and meta.get("labels", {}).get("perfeng.io/purpose") != PURPOSE
                and ATTEMPT_ANNOTATION not in meta.get("annotations", {})
            ):
                continue
            if name in jobs or meta.get("namespace") != namespace:
                raise ValueError("Named preparation Job inventory is ambiguous")
            jobs[name] = item
    return jobs


def require_job_absent(kube: LiveReads, namespace: str, name: str) -> None:
    query = urlencode({"fieldSelector": f"metadata.name={name}", "limit": 2})
    value = kube.obj(
        f"{job_collection(namespace)}?{query}",
        "original preparation Job name",
        "JobList",
        "batch/v1",
    )
    if value.get("items") != [] or value.get("metadata", {}).get("continue"):
        raise ValueError("Current absence of the original preparation Job is not established")


def remove_defaults(actual: dict, expected: dict, defaults: dict) -> None:
    for key, value in defaults.items():
        if (
            key not in expected
            and key in actual
            and type(actual[key]) is type(value)
            and actual[key] == value
        ):
            actual.pop(key)


def normalize_pod_spec(actual: dict, expected: dict, *, created_pod: bool = False) -> dict:
    """Remove only known Kubernetes defaults and reviewed controller-generated fields."""
    actual = deepcopy(actual)
    remove_defaults(actual, expected, POD_SPEC_DEFAULTS)
    if (
        "serviceAccountName" in expected
        and actual.get("serviceAccount") == expected["serviceAccountName"]
    ):
        actual.pop("serviceAccount")
    if created_pod:
        node = actual.get("nodeName")
        if isinstance(node, str) and node.startswith(PREFIX):
            actual.pop("nodeName")
        if actual.get("tolerations") == expected.get("tolerations", []) + DEFAULT_TOLERATIONS:
            if "tolerations" in expected:
                actual["tolerations"] = expected["tolerations"]
            else:
                actual.pop("tolerations")
    for live, reviewed in zip(actual.get("containers", []), expected["containers"], strict=False):
        remove_defaults(
            live,
            reviewed,
            {
                "imagePullPolicy": "IfNotPresent",
                "terminationMessagePath": "/dev/termination-log",
                "terminationMessagePolicy": "File",
            },
        )
    for live, reviewed in zip(actual.get("volumes", []), expected.get("volumes", []), strict=False):
        for source in ("configMap", "secret"):
            if source in live and source in reviewed:
                remove_defaults(live[source], reviewed[source], {"defaultMode": 420})
    return actual


def identified_job(actual: dict, expected: dict, known_uid: str | None = None) -> str:
    metadata = expected["metadata"]
    message = f"The retained {metadata['name']} Job differs from the approved attempt"
    require_fields(actual, {"apiVersion": "batch/v1", "kind": "Job"}, message)
    live_meta = metadata_of(actual, metadata["name"], metadata["namespace"], message)
    require_fields(live_meta, {"labels": metadata["labels"]}, message)
    require_fields(live_meta.get("annotations"), metadata["annotations"], message)
    uid = string(live_meta.get("uid"), CLUSTER_UID, "observed preparation Job UID")
    if known_uid is not None and uid != known_uid:
        raise ValueError(f"The recorded {metadata['name']} Job UID changed")
    if live_meta.get("ownerReferences"):
        raise ValueError(message)
    expected_spec = expected["spec"]
    live_spec = deepcopy(actual.get("spec", {}))
    if live_spec.pop("selector", None) != {
        "matchLabels": {"batch.kubernetes.io/controller-uid": uid}
    }:
        raise ValueError(message)
    remove_defaults(
        live_spec,
        expected_spec,
        {
            "parallelism": 1,
            "completions": 1,
            "completionMode": "NonIndexed",
            "suspend": False,
            "manualSelector": False,
            "podReplacementPolicy": "TerminatingOrFailed",
        },
    )
    live_template = live_spec.get("template", {})
    template_meta = live_template.get("metadata", {})
    if not isinstance(template_meta, dict):
        raise ValueError(message)
    labels = template_meta.get("labels", {})
    require_fields(labels, {"batch.kubernetes.io/controller-uid": uid}, message)
    reviewed_template = expected_spec["template"]
    generated = {
        "batch.kubernetes.io/controller-uid": uid,
        "batch.kubernetes.io/job-name": metadata["name"],
        "controller-uid": uid,
        "job-name": metadata["name"],
    }
    remove_defaults(labels, reviewed_template.get("metadata", {}).get("labels", {}), generated)
    remove_defaults(
        template_meta,
        reviewed_template.get("metadata", {}),
        {"creationTimestamp": None, "labels": {}},
    )
    if not template_meta:
        live_template.pop("metadata", None)
    live_template["spec"] = normalize_pod_spec(
        live_template.get("spec", {}), reviewed_template["spec"]
    )
    if encoded(live_spec) != encoded(expected_spec):
        raise ValueError(message)
    return uid


def terminal_status(job: dict, step: str) -> bool:
    status = job.get("status", {})
    conditions = status.get("conditions", [])
    complete = [entry.get("status") for entry in conditions if entry.get("type") == "Complete"]
    failed = [
        entry.get("status")
        for entry in conditions
        if entry.get("type") in {"Failed", "FailureTarget"}
    ]
    if "True" in failed or status.get("failed", 0) != 0:
        raise ValueError(f"The {step} Job failed and requires owner review")
    if complete == ["True"] and status.get("succeeded") == 1 and status.get("active", 0) == 0:
        return True
    if complete or status.get("succeeded", 0) not in (0, 1):
        raise ValueError(f"The {step} Job has an ambiguous terminal result")
    return False


def expected_markers(step: str, container: dict) -> tuple[str, ...]:
    if step == "execution-registry":
        return (container["args"][-1].split("@", 1)[1],)
    if step == "keycloak-database":
        return tuple(
            f"Keycloak database owner and application login verified with {tls}."
            for tls in ("TLSv1.2", "TLSv1.3")
        )
    return (MARKERS[step],)


def result_marker(step: str, container: dict, logs: bytes) -> str:
    markers = expected_markers(step, container)
    if step == "execution-registry":
        [marker] = markers
        if logs.strip() == marker.encode():
            return marker
    else:
        for marker in markers:
            if logs.rstrip().endswith(b"\n" + marker.encode()) or logs.strip() == marker.encode():
                return marker
    raise ValueError(f"The {step} Job did not report the expected reviewed result")


def already_reviewed(attempt: Attempt, revision: str) -> dict:
    expected = attempt_manifest(attempt.step, revision, attempt.id)
    if expected["metadata"]["name"] != attempt.name or digest(expected) != attempt.manifest:
        raise ValueError(f"Recorded {attempt.step} Job no longer matches the reviewed render")
    return expected


def approved_image(container: dict, observed: object, runtime_images: dict[str, set[str]]) -> bool:
    pinned = container["image"].rsplit("@", 1)[1]
    return isinstance(observed, str) and (
        observed == pinned or observed in runtime_images.get(pinned, ())
    )


def verify_recorded_result(
    attempt: Attempt, data: dict, revision: str, runtime_images: dict[str, set[str]]
) -> None:
    expected = already_reviewed(attempt, revision)
    containers = {
        container["name"]: container
        for container in expected["spec"]["template"]["spec"]["containers"]
    }
    step = attempt.step
    images = mapping(data["images"], set(containers), f"recorded {step} images")
    if any(
        not approved_image(container, images[name], runtime_images)
        for name, container in containers.items()
    ):
        raise ValueError(f"The recorded {step} images differ from the approved digests")
    message = f"The recorded {step} result differs from the reviewed result"
    if step == "migration":
        if data["result"] != {"migration": "complete"}:
            raise ValueError(message)
        return
    results = mapping(data["result"], set(containers), f"recorded {step} result")
    if any(
        results[name] not in expected_markers(step, container)
        for name, container in containers.items()
    ):
        raise ValueError(message)


def verify_job(
    kube: LiveReads,
    attempt: Attempt,
    revision: str,
    listed: dict,
    runtime_images: dict[str, set[str]],
) -> dict | None:
    expected = already_reviewed(attempt, revision)
    namespace = expected["metadata"]["namespace"]
    uid = identified_job(listed, expected, attempt.uid)
    actual = kube.obj(
        f"{job_collection(namespace)}/{attempt.name}",
        f"recorded {attempt.step} Job",
        "Job",
        "batch/v1",
    )
    identified_job(actual, expected, uid)
    if not terminal_status(actual, attempt.step):
        return None

    core = f"/api/v1/namespaces/{namespace}"
    query = urlencode({"labelSelector": f"batch.kubernetes.io/controller-uid={uid}"})
    pods = kube.obj(f"{core}/pods?{query}", f"{attempt.step} Job Pods", "PodList")
    items = pods.get("items")
    message = f"The {attempt.step} Job Pod has ambiguous ownership, execution or image identity"
    if not isinstance(items, list) or len(items) != 1 or pods.get("metadata", {}).get("continue"):
        raise ValueError(message)
    [pod] = items
    require_fields(pod, {"apiVersion": "v1", "kind": "Pod"}, message)
    pod_name = string(pod.get("metadata", {}).get("name"), POD_NAME, "preparation Job Pod name")
    metadata = metadata_of(pod, pod_name, namespace, message)
    owned_by(
        metadata,
        {"apiVersion": "batch/v1", "kind": "Job", "name": attempt.name, "uid": uid},
        message,
    )
    template = expected["spec"]["template"]
    require_fields(
        metadata.get("labels"),
        template.get("metadata", {}).get("labels", {})
        | {
            "batch.kubernetes.io/controller-uid": uid,
            "batch.kubernetes.io/job-name": attempt.name,
        },
        message,
    )
    actual_spec = normalize_pod_spec(pod.get("spec", {}), template["spec"], created_pod=True)
    if encoded(actual_spec) != encoded(template["spec"]):
        raise ValueError(message)
    pod_status = pod.get("status", {})
    require_fields(pod_status, {"phase": "Succeeded"}, message)
    containers = template["spec"]["containers"]
    statuses = pod_status.get("containerStatuses")
    if not isinstance(statuses, list) or len(statuses) != len(containers):
        raise ValueError(message)
    images = {}
    results = {}
    for container in containers:
        name = container["name"]
        matching = [status for status in statuses if status.get("name") == name]
        if len(matching) != 1:
            raise ValueError(message)
        [status] = matching
        require_fields(status, {"restartCount": 0}, message)
        require_fields(status.get("state", {}).get("terminated"), {"exitCode": 0}, message)
        image_id = status.get("imageID")
        observed_digest = (
            image_id.removeprefix("containerd://").rsplit("@", 1)[-1]
            if isinstance(image_id, str)
            else None
        )
        if not approved_image(container, observed_digest, runtime_images):
            raise ValueError(message)
        images[name] = observed_digest
        if attempt.step != "migration":
            query = urlencode({"container": name, "tailLines": 20, "limitBytes": 4096})
            logs = kube.get(f"{core}/pods/{pod_name}/log?{query}", f"{attempt.step} {name} result")
            if len(logs) > 4096:
                raise ValueError(f"The {attempt.step} Job result exceeds the bounded log read")
            results[name] = result_marker(attempt.step, container, logs)
    return attempt.identity() | {
        "jobUID": uid,
        "podUID": string(metadata.get("uid"), CLUSTER_UID, "observed preparation Job Pod UID"),
        "images": images,
        "result": results or {"migration": "complete"},
    }
