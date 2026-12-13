"""Supply the named workload resources and fixture-owned Gateway responses."""

import hashlib
import io
import json
import os
import shutil
import ssl
import subprocess
import tarfile
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

from tests.named_checkout_book import ROOT
from tests.test_named_preparation_book import APPS, GRAPH, application_status, resource, uid

GATEWAY = "perfeng-checkout-439"
GATEWAY_API = "/apis/gateway.networking.k8s.io/v1/namespaces/perf-platform"
CONTROLLER = "io.cilium/gateway-controller"
PRIVATE_ADDRESS = "172.20.0.4"
ISSUER = "https://issuer.checkout-439.test:18459/realms/checkout-439"
URLS = {
    "issuer": ISSUER + "/.well-known/openid-configuration",
    "api": "https://api.checkout-439.test:18459/v1/runs/perf-20260101-000000-00000000",
    "console": "https://console.checkout-439.test:18459/console/api/session",
}
TRUST = "/api/v1/namespaces/perf-platform/configmaps/perfeng-checkout-439-console-trust"


def controller(kind, name, resource_uid):
    return {
        "apiVersion": "apps/v1",
        "kind": kind,
        "name": name,
        "uid": resource_uid,
        "controller": True,
    }


def tracking(app, group, kind, namespace, name):
    return {"argocd.argoproj.io/tracking-id": f"{app}:{group}/{kind}:{namespace}/{name}"}


def workload_objects(private, env, app):
    spec = app["spec"]
    source = spec["sources"][0] if "sources" in spec else spec["source"]
    if "helm" not in source:
        path = ROOT / source["path"]
        if "kustomize" in source:
            overlay = private / "console-render"
            shutil.copytree(path, overlay)
            config_path = overlay / "kustomization.yaml"
            config = yaml.safe_load(config_path.read_bytes())
            config.update(source["kustomize"])
            config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
            rendered = subprocess.check_output(["kubectl", "kustomize", overlay], timeout=15)
            return list(yaml.safe_load_all(rendered))
        [manifest] = [item for item in path.glob("*.yaml") if item.name != "kustomization.yaml"]
        return list(yaml.safe_load_all(manifest.read_bytes()))

    checkout = Path(env["K8S_ROOT"]) if "perfeng-k8s" in source["repoURL"] else ROOT
    archive = subprocess.check_output(
        ["git", "-C", checkout, "archive", source["targetRevision"], source["path"]],
        timeout=15,
    )
    with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
        bundle.extractall(private, filter="data")
    helm = source["helm"]
    rendered = subprocess.run(
        [
            "helm",
            "template",
            helm["releaseName"],
            private / source["path"],
            "--namespace",
            spec["destination"]["namespace"],
            "-f",
            "-",
        ],
        input=json.dumps(helm.get("valuesObject", {})),
        text=True,
        capture_output=True,
        check=True,
        timeout=15,
    )
    return list(yaml.safe_load_all(rendered.stdout))


def conditions(*types):
    return [{"type": kind, "status": "True", "observedGeneration": 1} for kind in types]


def default_workload_template(spec):
    """Model the defaults serialized by the reviewed v1.35 API."""
    for key, value in {
        "dnsPolicy": "ClusterFirst",
        "restartPolicy": "Always",
        "schedulerName": "default-scheduler",
        "terminationGracePeriodSeconds": 30,
        "securityContext": {},
    }.items():
        spec.setdefault(key, value)
    [container] = spec["containers"]
    for key, value in {
        "imagePullPolicy": "IfNotPresent",
        "terminationMessagePath": "/dev/termination-log",
        "terminationMessagePolicy": "File",
    }.items():
        container.setdefault(key, value)
    for port in container["ports"]:
        port.setdefault("protocol", "TCP")
    for field in ("startupProbe", "readinessProbe", "livenessProbe"):
        if field in container:
            probe = container[field]
            for key, value in {
                "timeoutSeconds": 1,
                "periodSeconds": 10,
                "successThreshold": 1,
                "failureThreshold": 3,
            }.items():
                probe.setdefault(key, value)
            if "httpGet" in probe:
                probe["httpGet"].setdefault("scheme", "HTTP")
    for volume in spec.get("volumes", []):
        for kind in ("configMap", "secret", "projected"):
            if kind in volume:
                volume[kind].setdefault("defaultMode", 420)


def add_workloads(private, env, responses, app_uids, ca):
    console = None
    for workload, app_uid in app_uids.items():
        app = yaml.safe_load((GRAPH / f"{workload}-application.yaml").read_bytes())
        name = app["metadata"]["name"]
        app["metadata"].update(
            uid=app_uid,
            annotations=tracking(f"{GATEWAY}-root", "argoproj.io", "Application", "argocd", name),
        )
        app["status"] = application_status(app["spec"])
        responses[f"{APPS}/{name}"] = (200, app)
        if workload == "https":
            continue

        objects = workload_objects(private, env, app)
        [deployment] = [obj for obj in objects if obj["kind"] == "Deployment"]
        [service] = [obj for obj in objects if obj["kind"] == "Service"]
        namespace = deployment["metadata"]["namespace"]
        deployment_name = deployment["metadata"]["name"]
        service_name = service["metadata"]["name"]
        apps = f"/apis/apps/v1/namespaces/{namespace}"
        core = f"/api/v1/namespaces/{namespace}"
        pod_name = f"{deployment_name}-b416bdc-fcqk1"
        rs_name = f"{deployment_name}-b416bdc"
        deployment_uid = uid(f"Deployment/{deployment_name}")
        rs_uid = uid(f"ReplicaSet/{rs_name}")
        pod_uid = uid(f"Pod/{pod_name}")
        labels = deployment["spec"]["selector"]["matchLabels"]
        selector = ",".join(f"{key}={value}" for key, value in sorted(labels.items()))
        deployment["metadata"].update(
            uid=deployment_uid,
            generation=1,
            annotations=tracking(name, "apps", "Deployment", namespace, deployment_name),
        )
        deployment["status"] = {
            "observedGeneration": 1,
            **dict.fromkeys(
                ("replicas", "availableReplicas", "updatedReplicas", "readyReplicas"), 1
            ),
        }
        template = deployment["spec"]["template"]
        default_workload_template(template["spec"])
        replica_set = resource(
            "ReplicaSet",
            rs_name,
            "apps/v1",
            namespace,
            spec={"replicas": 1, "template": deepcopy(template)},
        )
        replica_set["metadata"].update(
            uid=rs_uid, ownerReferences=[controller("Deployment", deployment_name, deployment_uid)]
        )
        [container] = template["spec"]["containers"]
        cid = "containerd://" + "7" * 64
        pod = resource(
            "Pod",
            pod_name,
            namespace=namespace,
            spec=deepcopy(template["spec"]),
            status={
                "phase": "Running",
                "conditions": conditions("Ready"),
                "podIP": "10.1.1.2",
                "containerStatuses": [
                    {
                        "name": container["name"],
                        "ready": True,
                        "imageID": container["image"],
                        "containerID": cid,
                        "state": {"running": {}},
                    }
                ],
            },
        )
        pod["metadata"].update(
            uid=pod_uid, labels=labels, ownerReferences=[controller("ReplicaSet", rs_name, rs_uid)]
        )
        pod_spec = pod["spec"]
        account = pod_spec.setdefault("serviceAccountName", "default")
        pod_spec.update(
            serviceAccount=account,
            enableServiceLinks=True,
            priority=0,
            preemptionPolicy="PreemptLowerPriority",
            nodeName=f"{GATEWAY}-" + ("worker" if workload == "sample-sut" else "control-plane"),
        )
        pod_spec["tolerations"] = pod_spec.get("tolerations", []) + [
            {"key": key, "operator": "Exists", "effect": "NoExecute", "tolerationSeconds": 300}
            for key in ("node.kubernetes.io/not-ready", "node.kubernetes.io/unreachable")
        ]
        if container.get("resources"):
            pod_spec["tolerations"].append(
                {
                    "key": "node.kubernetes.io/memory-pressure",
                    "operator": "Exists",
                    "effect": "NoSchedule",
                }
            )
        if workload == "control-plane":
            volume_name = "kube-api-access-5f6gf"
            pod_spec["volumes"].append(
                {
                    "name": volume_name,
                    "projected": {
                        "defaultMode": 420,
                        "sources": [
                            {"serviceAccountToken": {"path": "token", "expirationSeconds": 3607}},
                            {
                                "configMap": {
                                    "name": "kube-root-ca.crt",
                                    "items": [{"key": "ca.crt", "path": "ca.crt"}],
                                }
                            },
                            {
                                "downwardAPI": {
                                    "items": [
                                        {
                                            "path": "namespace",
                                            "fieldRef": {
                                                "apiVersion": "v1",
                                                "fieldPath": "metadata.namespace",
                                            },
                                        }
                                    ]
                                }
                            },
                        ],
                    },
                }
            )
            pod_spec["containers"][0]["volumeMounts"].append(
                {
                    "name": volume_name,
                    "mountPath": "/var/run/secrets/kubernetes.io/serviceaccount",
                    "readOnly": True,
                }
            )
        service_uid = uid(f"Service/{service_name}")
        service["spec"].setdefault("type", "ClusterIP")
        service["metadata"].update(
            uid=service_uid, annotations=tracking(name, "", "Service", namespace, service_name)
        )
        port = service["spec"]["ports"][0]
        if isinstance(port["targetPort"], str):
            target = next(
                item["containerPort"]
                for item in container["ports"]
                if item["name"] == port["targetPort"]
            )
        else:
            target = port["targetPort"]
        slice_ = resource(
            "EndpointSlice",
            f"{service_name}-k54z8",
            "discovery.k8s.io/v1",
            namespace,
            ports=[{"name": port["name"], "port": target, "protocol": "TCP"}],
            endpoints=[
                {
                    "targetRef": {
                        "kind": "Pod",
                        "namespace": namespace,
                        "name": pod_name,
                        "uid": pod_uid,
                    },
                    "addresses": [pod["status"]["podIP"]],
                    "conditions": {"ready": True},
                }
            ],
        )
        slice_["metadata"].update(
            labels={"kubernetes.io/service-name": service_name},
            ownerReferences=[
                controller("Service", service_name, service_uid) | {"apiVersion": "v1"}
            ],
        )
        responses.update(
            {
                f"{apps}/deployments/{deployment_name}": (200, deployment),
                f"{apps}/replicasets/{rs_name}": (200, replica_set),
                (f"{core}/pods", selector): (
                    200,
                    {"apiVersion": "v1", "kind": "PodList", "items": [pod]},
                ),
                f"{core}/services/{service_name}": (200, service),
                (
                    f"/apis/discovery.k8s.io/v1/namespaces/{namespace}/endpointslices",
                    f"kubernetes.io/service-name={service_name}",
                ): (
                    200,
                    {
                        "apiVersion": "discovery.k8s.io/v1",
                        "kind": "EndpointSliceList",
                        "items": [slice_],
                    },
                ),
            }
        )
        if workload == "console":
            console = pod

    for obj in yaml.safe_load_all((GRAPH / "sources/https/gateway.yaml").read_bytes()):
        kind = obj["kind"]
        name = obj["metadata"]["name"]
        obj["metadata"].update(uid=uid(f"{kind}/{name}"), generation=1)
        obj["metadata"]["annotations"] = tracking(
            f"{GATEWAY}-https", "gateway.networking.k8s.io", kind, "perf-platform", name
        )
        gateway_ref = {"name": GATEWAY, "group": "gateway.networking.k8s.io", "kind": "Gateway"}
        if kind == "Gateway":
            [listener] = obj["spec"]["listeners"]
            listener["tls"]["certificateRefs"][0]["group"] = ""
            listener["allowedRoutes"]["kinds"][0]["group"] = "gateway.networking.k8s.io"
            obj["status"] = {
                "conditions": conditions("Accepted", "Programmed"),
                "addresses": [
                    {"type": "IPAddress", "value": address}
                    for address in ("172.20.0.3", PRIVATE_ADDRESS)
                ],
                "listeners": [
                    {
                        "name": "checkout-https",
                        "attachedRoutes": 3,
                        "conditions": conditions("Accepted", "ResolvedRefs", "Programmed"),
                    }
                ],
            }
        elif kind == "HTTPRoute":
            obj["spec"]["parentRefs"][0] |= {
                "group": "gateway.networking.k8s.io",
                "kind": "Gateway",
            }
            for rule in obj["spec"]["rules"]:
                rule.setdefault("matches", [{"path": {"type": "PathPrefix", "value": "/"}}])
                rule["backendRefs"][0] |= {"group": "", "kind": "Service", "weight": 1}
            obj["status"] = {
                "parents": [
                    {
                        "parentRef": gateway_ref | {"sectionName": "checkout-https"},
                        "controllerName": CONTROLLER,
                        "conditions": conditions("Accepted", "ResolvedRefs"),
                    }
                ]
            }
        else:
            obj["status"] = {
                "ancestors": [
                    {
                        "ancestorRef": gateway_ref | {"namespace": "perf-platform"},
                        "controllerName": CONTROLLER,
                        "conditions": conditions("Accepted", "ResolvedRefs"),
                    }
                ]
            }
        plural = "backendtlspolicies" if kind == "BackendTLSPolicy" else f"{kind.lower()}s"
        responses[f"{GATEWAY_API}/{plural}/{name}"] = (200, obj)

    responses[TRUST] = (
        200,
        resource(
            "ConfigMap",
            TRUST.rpartition("/")[2],
            data=dict.fromkeys(("issuer-ca.pem", "control-plane-ca.pem"), ca),
        ),
    )
    assert console is not None
    return console


@contextmanager
def laptop_gateway(
    private: Path, env: dict, on_get: Callable[[str], None]
) -> Iterator[tuple[str, str, list, int]]:
    cert, key = private / "gateway.pem", private / "gateway-key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=checkout-fixture",
            "-addext",
            "subjectAltName=DNS:*.checkout-439.test",
            "-out",
            cert,
            "-keyout",
            key,
        ],
        capture_output=True,
        check=True,
        timeout=15,
    )
    outcomes = {
        "issuer": (200, {"issuer": ISSUER}),
        "api": (401, {"code": "UNAUTHENTICATED"}),
        "console": (200, {"named": True}),
    }
    requests = []

    class Gateway(BaseHTTPRequestHandler):
        def do_GET(self):
            host = self.headers["Host"]
            name = host.split(".", 1)[0]
            requests.append((host, self.path, dict(self.headers)))
            expected = URLS.get(name) == f"https://{host}{self.path}"
            if name == "console":
                expected = expected and self.headers.get("X-Perfeng-CSRF") == "read"
            status, body = outcomes[name] if expected else (404, {})
            payload = json.dumps(body).encode()
            on_get(name)
            self.send_response(status)
            if status == 401:
                self.send_header("WWW-Authenticate", "Bearer")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            pass

    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        curl = Path(env["PATH"].split(os.pathsep)[0]) / "curl"
        real_curl = shutil.which("curl")
        curl.write_text(
            "#!/bin/sh\n"
            'test "$1" = --disable\n'
            "shift\n"
            f'exec "{real_curl}" --disable --connect-to "::127.0.0.1:{server.server_port}" "$@"\n',
            encoding="utf-8",
        )
        curl.chmod(0o700)
        resolver = curl.with_name("getent")
        resolver.write_text(
            "#!/bin/sh\n"
            '[ "$#" = 2 ] && [ "$1" = ahosts ] || exit 2\n'
            'case "$2" in\n'
            "  issuer.checkout-439.test|api.checkout-439.test|console.checkout-439.test)\n"
            '    printf "%s STREAM %s\\n" "${FIXTURE_DNS_ADDRESS:-127.0.0.1}" "$2" ;;\n'
            "  *) exit 2 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        resolver.chmod(0o700)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            ca = cert.read_text(encoding="ascii")
            yield (
                ca,
                hashlib.sha256(ssl.PEM_cert_to_DER_cert(ca)).hexdigest(),
                requests,
                server.server_port,
            )
        finally:
            server.shutdown()
            thread.join()


def owner_exec_fixture(private: Path, tools: Path, gateway_port: int) -> dict[str, str]:
    preload = private / "node-fixture.cjs"
    preload.write_text(
        """const fs = require('node:fs')
const dns = require('node:dns/promises')
const https = require('node:https')
const read = fs.readFileSync
const get = https.get
dns.lookup = async (host) => {
  if (!['issuer.checkout-439.test', 'api.checkout-439.test'].includes(host)) throw Error('fixture DNS')
  return [{address: process.env.FIXTURE_GATEWAY_PRIVATE, family: 4}]
}
fs.readFileSync = (path, ...args) =>
  ['/run/perfeng-secrets/issuer-ca.pem', '/run/perfeng-secrets/control-plane-ca.pem'].includes(path)
    ? read(path.includes('issuer') ? process.env.FIXTURE_ISSUER_CA : process.env.FIXTURE_GATEWAY_CA, ...args)
    : read(path, ...args)
https.get = (url, options, response) => {
  const destination = new URL(url)
  destination.port = process.env.FIXTURE_GATEWAY_PORT
  const lookup = (_host, _options, callback) => callback(null, '127.0.0.1', 4)
  return get(destination, {...options, lookup, headers: {host: url.host}}, incoming => {
    Object.defineProperty(incoming.socket, 'remoteAddress', {value: process.env.FIXTURE_GATEWAY_PRIVATE})
    response(incoming)
  })
}
""",
        encoding="utf-8",
    )
    kubectl = tools / "kubectl"
    kubectl.write_text(
        """#!/bin/sh
set -eu
if [ "$1" = kustomize ]; then exec "$FIXTURE_REAL_KUBECTL" "$@"; fi
test "$1" = --kubeconfig
cmp -s "$2" "$CHECKOUT_KUBECONFIG"
test "$3" = --context && test "$4" = kind-perfeng-checkout-439
test "$5" = --request-timeout=8s
shift 5
test "$*" = "-n perf-platform exec -i $FIXTURE_CONSOLE_POD -c console -- node - $FIXTURE_GATEWAY_PRIVATE"
touch "$FIXTURE_EXECUTED"
NODE_OPTIONS="--require=$FIXTURE_NODE_PRELOAD" exec node - "$FIXTURE_GATEWAY_PRIVATE"
""",
        encoding="utf-8",
    )
    kubectl.chmod(0o700)
    return {
        "FIXTURE_REAL_KUBECTL": str(shutil.which("kubectl") or ""),
        "FIXTURE_EXECUTED": str(private / "executed"),
        "FIXTURE_GATEWAY_CA": str(private / "gateway.pem"),
        "FIXTURE_ISSUER_CA": str(private / "gateway.pem"),
        "FIXTURE_GATEWAY_PRIVATE": PRIVATE_ADDRESS,
        "FIXTURE_GATEWAY_PORT": str(gateway_port),
        "FIXTURE_NODE_PRELOAD": str(preload),
    }
