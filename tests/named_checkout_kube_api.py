"""Serve fixture-owned Kubernetes responses for the named checkout commands."""

import json
import ssl
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import NAMESPACE_URL, uuid5

NAMESPACE = "/api/v1/namespaces/kube-system"
CONFIGMAPS = "/api/v1/namespaces/perf-platform/configmaps"
UID = "da03a7d6-086b-4b54-a823-2f1e67bf7ef0"
FixtureResponses = dict[str | tuple[str, str], tuple[int, dict | str | None]]


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    query: dict[str, list[str]]
    body: dict[str, Any] | None = field(default=None, repr=False)


def openapi_document(group: str, kind: str, path: str) -> dict[str, Any]:
    # kubectl checks PATCH metadata for server-side field validation support.
    return {
        "openapi": "3.0.0",
        "info": {"title": "Named checkout fixture", "version": "v1"},
        "paths": {
            path: {
                "patch": {
                    "x-kubernetes-group-version-kind": {
                        "group": group,
                        "version": "v1",
                        "kind": kind,
                    },
                    "parameters": [{"in": "query", "name": "fieldValidation"}],
                },
            },
        },
    }


def resource_list(version: str, *resources: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": "APIResourceList",
        "apiVersion": "v1",
        "groupVersion": version,
        "resources": list(resources),
    }


def complete_job(
    submitted: dict[str, Any], jobs_path: str, reads: dict[tuple[str, str], dict[str, Any] | str]
) -> dict[str, Any]:
    name = f"{submitted['metadata']['generateName']}fixture"
    namespace = submitted["metadata"]["namespace"]
    uid = str(uuid5(NAMESPACE_URL, f"{jobs_path}/{name}"))
    selector = {"batch.kubernetes.io/controller-uid": uid}
    containers = submitted["spec"]["template"]["spec"]["containers"]
    job = {
        **submitted,
        "metadata": submitted["metadata"] | {"name": name, "uid": uid, "resourceVersion": "1"},
        "spec": submitted["spec"] | {"selector": {"matchLabels": selector}},
        "status": {"conditions": [{"type": "Complete", "status": "True"}]},
    }
    pod_name = f"{name}-pod"
    pods_path = f"/api/v1/namespaces/{namespace}/pods"
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": pod_name,
            "namespace": namespace,
            "uid": str(uuid5(NAMESPACE_URL, f"{pods_path}/{pod_name}")),
            "labels": selector | {"batch.kubernetes.io/job-name": name},
            "ownerReferences": [
                {"apiVersion": "batch/v1", "kind": "Job", "name": name, "uid": uid}
            ],
        },
        "spec": {"containers": containers},
        "status": {
            "phase": "Succeeded",
            "containerStatuses": [
                {"name": container["name"], "imageID": container["image"]}
                for container in containers
            ],
        },
    }
    reads[(f"{jobs_path}/{name}", "")] = job
    reads[(jobs_path, f"metadata.name={name}")] = {
        "apiVersion": "batch/v1",
        "kind": "JobList",
        "metadata": {"resourceVersion": "1"},
        "items": [job],
    }
    pod_list = {"apiVersion": "v1", "kind": "PodList", "items": [pod]}
    reads[(pods_path, f"batch.kubernetes.io/job-name={name}")] = pod_list
    reads[(pods_path, f"batch.kubernetes.io/controller-uid={uid}")] = pod_list
    for container in containers:
        container_name = container["name"]
        reads[(f"{pods_path}/{pod_name}/log", container_name)] = (
            f"fixture verified {container_name}\n"
        )
    return job


@contextmanager
def kubernetes_api(
    *,
    uncertain_create: bool = False,
    tls: ssl.SSLContext | None = None,
    responses: FixtureResponses | None = None,
    redirects: dict[str, str] | None = None,
    expected_bearer: str | None = None,
):
    requests: list[Request] = []
    reads: dict[tuple[str, str], dict[str, Any] | str] = {}
    batch_version = {"groupVersion": "batch/v1", "version": "v1"}
    discovery: dict[str, dict[str, Any]] = {
        "/api": {"kind": "APIVersions", "apiVersion": "v1", "versions": ["v1"]},
        "/apis": {
            "kind": "APIGroupList",
            "apiVersion": "v1",
            "groups": [
                {"name": "batch", "versions": [batch_version], "preferredVersion": batch_version},
            ],
        },
        "/api/v1": resource_list(
            "v1",
            {"name": "namespaces", "namespaced": False, "kind": "Namespace", "verbs": ["get"]},
            {"name": "configmaps", "namespaced": True, "kind": "ConfigMap", "verbs": ["create"]},
            {"name": "pods", "namespaced": True, "kind": "Pod", "verbs": ["get", "list"]},
        ),
        "/apis/batch/v1": resource_list(
            "batch/v1",
            {
                "name": "jobs",
                "namespaced": True,
                "kind": "Job",
                "verbs": ["create", "get", "list", "watch"],
            },
        ),
        NAMESPACE: {
            "kind": "Namespace",
            "apiVersion": "v1",
            "metadata": {"name": "kube-system", "uid": UID},
        },
        "/openapi/v3": {
            "paths": {
                group: {"serverRelativeURL": f"/openapi/v3/{group}"}
                for group in ("api/v1", "apis/batch/v1")
            },
        },
        "/openapi/v3/api/v1": openapi_document(
            "", "ConfigMap", "/api/v1/namespaces/{namespace}/configmaps"
        ),
        "/openapi/v3/apis/batch/v1": openapi_document(
            "batch", "Job", "/apis/batch/v1/namespaces/{namespace}/jobs"
        ),
    }
    jobs = {
        f"/apis/batch/v1/namespaces/{namespace}/jobs"
        for namespace in ("perf-platform", "perf-generators")
    }

    class Kubernetes(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            requests.append(Request("GET", url.path, query))
            if (
                expected_bearer is not None
                and self.headers.get("Authorization") != f"Bearer {expected_bearer}"
            ):
                self.write_json(401, None)
                return
            if redirects is not None and url.path in redirects:
                self.send_response(302)
                self.send_header("Location", redirects[url.path])
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            selector = next(
                (
                    query[key][0]
                    for key in ("fieldSelector", "labelSelector", "container")
                    if key in query
                ),
                "",
            )
            if responses is not None:
                response = responses.get((url.path, selector), responses.get(url.path))
                if response is not None:
                    status, value = response
                    if isinstance(value, str):
                        self.respond(status, value.encode("utf-8"), "text/plain")
                    else:
                        self.write_json(status, value)
                    return
            document: dict[str, Any] | str | None = discovery.get(url.path)
            if document is None:
                document = reads.get((url.path, selector))
            if isinstance(document, str):
                self.respond(200, document.encode("utf-8"), "text/plain")
            elif document is not None and query.get("watch") == ["true"]:
                [job] = document["items"]
                bookmark = {
                    "apiVersion": "batch/v1",
                    "kind": "Job",
                    "metadata": {
                        "annotations": {"k8s.io/initial-events-end": "true"},
                        "resourceVersion": job["metadata"]["resourceVersion"],
                    },
                }
                events = [
                    {"type": "ADDED", "object": job},
                    {"type": "BOOKMARK", "object": bookmark},
                ]
                payload = "".join(f"{json.dumps(event)}\n" for event in events)
                self.respond(200, payload.encode("utf-8"), "application/json")
            else:
                self.write_json(200 if document is not None else 404, document)

        def do_POST(self):
            url = urlsplit(self.path)
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(Request("POST", url.path, parse_qs(url.query), body))
            if url.path == CONFIGMAPS:
                self.write_json(201, body)
            elif url.path in jobs:
                job = complete_job(body, url.path, reads)
                if uncertain_create:
                    # The API retained the Job but did not confirm it to the caller.
                    self.write_json(
                        500,
                        {
                            "apiVersion": "v1",
                            "kind": "Status",
                            "status": "Failure",
                            "reason": "InternalError",
                            "message": "fixture could not confirm Job creation",
                            "code": 500,
                        },
                    )
                else:
                    self.write_json(201, job)
            else:
                self.write_json(404, None)

        def unexpected_write(self):
            url = urlsplit(self.path)
            requests.append(Request(self.command, url.path, parse_qs(url.query)))
            self.write_json(405, None)

        do_DELETE = do_PATCH = do_PUT = unexpected_write

        def write_json(self, status: int, document):
            self.respond(status, json.dumps(document).encode("utf-8"), "application/json")

        def respond(self, status: int, body: bytes, content_type: str):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Kubernetes) as server:
        if tls is not None:
            server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            endpoint = f"127.0.0.1:{server.server_port}"
            yield (f"https://{endpoint}" if tls else f"http://{endpoint}"), requests
        finally:
            server.shutdown()
            thread.join(timeout=5)


def kubeconfig(path: Path, endpoint: str) -> str:
    # The current context selects a different API even in the dedicated file.
    path.write_text(
        json.dumps(
            {
                "apiVersion": "v1",
                "kind": "Config",
                "current-context": "other",
                "clusters": [
                    {"name": name, "cluster": {"server": server}}
                    for name, server in (("reviewed", endpoint), ("other", f"{endpoint}/other"))
                ],
                "contexts": [
                    {"name": name, "context": {"cluster": name, "user": "fixture"}}
                    for name in ("reviewed", "other")
                ],
                "users": [{"name": "fixture", "user": {}}],
            }
        ),
        encoding="utf-8",
    )
    return str(path)
