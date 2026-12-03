"""Bind named substrate observations to the approved private owner evidence."""

import base64
import hashlib
import http.client
import json
import re
import socket
import ssl
import tempfile
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import yaml

from . import gitops, gitops_status
from .control_plane_health import (
    KUBECONFIG_MAX_BYTES,
    parse_checkout_kubeconfig,
    selected_kubeconfig_entry,
)
from .control_plane_release import (
    CLUSTER_NAME,
    CLUSTER_UID,
    ROOT,
    SHA256,
    CheckoutBinding,
    mapping,
    string,
    validate_checkout_binding,
)
from .workspace import unique_object

REGISTRATION = "perfeng/checkout-439"
RECEIPTS = {
    "infrastructureQualification": "substrate-qualification.json",
    "infrastructureArgoBootstrap": "bootstrapped.json",
    "argoSourceAccess": "argo-source-access.json",
}
CONTAINER_ID = re.compile(r"containerd://[0-9a-f]{64}")
DAEMON_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9:._-]{0,255}")
MAX_RECORD_BYTES = 65536
MAX_API_RESPONSE_BYTES = 1024 * 1024
API_REQUEST_SECONDS = 5
API_VERIFICATION_SECONDS = 60
ARGO_NAMESPACE = "/api/v1/namespaces/argocd"
ARGO_WORKLOADS = "/apis/apps/v1/namespaces/argocd"
ARGO_OWNER = {"infra.k8s-infrastructure.io/owner": "registered-kind-argocd"}
REPO_SERVER = "argocd-repo-server"


@dataclass(frozen=True)
class DeploymentPodIdentity:
    deployment_uid: str
    deployment_generation: int
    pod_uid: str
    container_id: str


@dataclass(frozen=True)
class Approval:
    binding: CheckoutBinding
    revision: str
    lock_sha: str
    binding_sha: str
    receipt_digests: dict[str, str]
    profile: dict[str, Any]
    repo_server: DeploymentPodIdentity
    daemon_id: str
    private_gateway_address: str | None

    def checkpoint(self) -> dict[str, Any]:
        return {
            "schemaVersion": 1,
            "stage": "substrate",
            "status": "completed",
            "environmentRevision": self.revision,
            "deploymentLockSha256": self.lock_sha,
            "checkoutBindingSha256": self.binding_sha,
            "clusterUID": self.binding.cluster_uid,
            "lastVerifiedStep": "argo-source-access",
            "expectedResult": "substrate-ready-for-root-activation",
            "receiptSha256": self.receipt_digests,
        }


def record(path: Path, label: str) -> tuple[dict[str, Any], str]:
    """Read exact private evidence bytes without including them in failures."""
    try:
        if not path.is_file():
            raise ValueError
        with path.open("rb") as file:
            raw = file.read(MAX_RECORD_BYTES + 1)
        if len(raw) > MAX_RECORD_BYTES:
            raise ValueError
        value = json.loads(raw, object_pairs_hook=unique_object)
        if not isinstance(value, dict):
            raise ValueError
    except (OSError, ValueError, RecursionError):
        raise ValueError(f"Missing or invalid {label}") from None
    return value, hashlib.sha256(raw).hexdigest()


def require_fields(value: Any, expected: dict, message: str) -> None:
    if not isinstance(value, dict) or any(
        type(value.get(key)) is not type(field) or value[key] != field
        for key, field in expected.items()
    ):
        raise ValueError(message)


def source_pairs(root: dict) -> set[tuple[str, str]]:
    """Read each Git repository and exact revision from the already-verified graph."""
    graph = ROOT / gitops.NAMED_CHECKOUT_DIRECTORY
    specs = [root["spec"]]
    for path in gitops.load_yaml(graph / "kustomization.yaml")["resources"]:
        for resource in yaml.safe_load_all((graph / path).read_bytes()):
            if resource["kind"] == "Application":
                specs.append(resource["spec"])
    return {
        (source["repoURL"], source["targetRevision"])
        for spec in specs
        for source in (spec["sources"] if "sources" in spec else [spec["source"]])
    }


def check_qualification(qualification: dict, binding: CheckoutBinding, profile: dict) -> None:
    selected = profile["cluster"]["profile"]
    provider = profile["source"]["gitSha"]
    target = json.loads((ROOT / gitops.NAMED_CHECKOUT_TARGET).read_bytes())
    require_fields(
        qualification,
        {
            "target": {
                "registration": REGISTRATION,
                "clusterName": binding.cluster_name,
                "kubeSystemUid": binding.cluster_uid,
            },
            "profile": selected,
            "providerRevision": provider,
            "context": binding.context,
            "consumer": "perfeng-checkout",
            "httpsPort": target["httpsPort"],
            "outcome": "qualified",
        },
        "Infrastructure qualification differs from the approved registered target and profile",
    )
    capabilities = mapping(
        qualification.get("capabilities"), {"network", "storage"}, "Infrastructure qualifications"
    )
    require_fields(
        capabilities["network"],
        {
            "clusterDNS": True,
            "crossNamespacePolicy": True,
            "qualificationGatewayRemoved": True,
        },
        "Infrastructure network evidence does not establish DNS and network qualification",
    )
    require_fields(
        capabilities["storage"],
        {
            "storageClass": "standard",
            "claimPhase": "Bound",
            "persistentReadWrite": True,
            "serviceDNS": True,
        },
        "Infrastructure storage evidence does not establish DNS and storage qualification",
    )


def check_source_access(
    value: dict, identity: dict, expected: set[tuple[str, str]]
) -> DeploymentPodIdentity:
    mapping(
        value, set(identity) | {"repoServer", "sources", "outcome"}, "Argo CD source access receipt"
    )
    require_fields(
        value,
        identity | {"outcome": "verified"},
        "Argo CD source access was not verified for this binding",
    )
    sources = value["sources"]
    if not isinstance(sources, list) or len(sources) != len(expected):
        raise ValueError("Argo CD source access does not cover the exact pinned sources")
    observed = set()
    for source in sources:
        source = mapping(source, {"repoURL", "revision"}, "Argo CD source access entry")
        if not isinstance(source["repoURL"], str) or not isinstance(source["revision"], str):
            raise ValueError("Invalid Argo CD source access entry")
        observed.add((source["repoURL"], source["revision"]))
    if observed != expected:
        raise ValueError("Argo CD source access does not cover the exact pinned sources")
    server = mapping(
        value["repoServer"],
        {"deploymentUID", "deploymentGeneration", "podUID", "containerID"},
        "Argo CD repo-server identity",
    )
    generation = server["deploymentGeneration"]
    if type(generation) is not int or generation < 1:
        raise ValueError("Invalid Argo CD repo-server Deployment generation")
    return DeploymentPodIdentity(
        string(server["deploymentUID"], CLUSTER_UID, "Argo CD repo-server Deployment UID"),
        generation,
        string(server["podUID"], CLUSTER_UID, "Argo CD repo-server Pod UID"),
        string(server["containerID"], CONTAINER_ID, "Argo CD repo-server container identity"),
    )


def bootstrap_daemon(
    bootstrap: dict, binding: CheckoutBinding, revision: str, profile: str, provider_revision: str
) -> str:
    """Return the daemon identity from an approved receipt for this target."""
    require_fields(
        bootstrap,
        {
            "schemaVersion": 1,
            "target": REGISTRATION,
            "profile": profile,
            "environmentRevision": revision,
            "providerRevision": provider_revision,
            "kubeSystemUid": binding.cluster_uid,
            "controllerRollouts": 7,
            "emptyServerSideDiff": True,
        },
        "Infrastructure Argo CD bootstrap differs from the approved target or did not complete",
    )
    string(bootstrap.get("manifestSha256"), SHA256, "Infrastructure Argo CD manifest SHA-256")
    return string(bootstrap.get("daemonId"), DAEMON_ID, "approved Docker daemon ID")


def approved_inputs(
    binding_path: Path, evidence: Path, root: dict, profile: dict, fingerprint: str, lock_sha: str
) -> Approval:
    revision = root["spec"]["source"]["targetRevision"]
    raw_binding, binding_sha = record(binding_path, "approved checkout binding")
    digests = mapping(
        raw_binding.pop("receiptSha256", None), set(RECEIPTS), "approved receipt digests"
    )
    binding = validate_checkout_binding(raw_binding, revision, lock_sha, fingerprint)
    if binding.cluster_name != gitops.NAMED_CHECKOUT_PROJECT:
        raise ValueError("Checkout binding targets a different registered cluster name")

    def approved_receipt(kind: str) -> dict:
        name = RECEIPTS[kind]
        document, digest = record(evidence / name, name)
        if digest != string(digests[kind], SHA256, f"approved {name} SHA-256"):
            raise ValueError(f"{name} bytes differ from the approved receipt digest")
        return document

    qualification = approved_receipt("infrastructureQualification")
    check_qualification(qualification, binding, profile)
    listener = qualification["capabilities"]["network"].get("listener")
    private_address = listener.get("privateAddress") if isinstance(listener, dict) else None
    daemon = bootstrap_daemon(
        approved_receipt("infrastructureArgoBootstrap"),
        binding,
        revision,
        profile["cluster"]["profile"],
        profile["source"]["gitSha"],
    )
    source_identity = {
        "schemaVersion": 1,
        "target": REGISTRATION,
        "environmentRevision": revision,
        "deploymentLockSha256": lock_sha,
        "profileFingerprint": fingerprint,
        "clusterUID": binding.cluster_uid,
    }
    server = check_source_access(
        approved_receipt("argoSourceAccess"), source_identity, source_pairs(root)
    )
    return Approval(
        binding,
        revision,
        lock_sha,
        binding_sha,
        dict(digests),
        profile["cluster"],
        server,
        daemon,
        private_address if isinstance(private_address, str) else None,
    )


def authority_bytes(authority: str) -> bytes:
    return base64.b64decode("".join(authority.split()), validate=True)


def selected_credentials(
    path: Path, binding: CheckoutBinding
) -> tuple[ssl.SSLContext, dict[str, str], bytes]:
    """Load only the explicit context and its static, TLS-verified credentials."""
    try:
        if not path.is_file() or path.absolute() != path.resolve(strict=True):
            raise ValueError
        with path.open("rb") as file:
            raw = file.read(KUBECONFIG_MAX_BYTES + 1)
        if len(raw) > KUBECONFIG_MAX_BYTES:
            raise ValueError
        config = parse_checkout_kubeconfig(raw, "Invalid dedicated checkout kubeconfig")
        context = selected_kubeconfig_entry(config, "context", binding.context)
        cluster = selected_kubeconfig_entry(config, "cluster", context["cluster"])
        user = selected_kubeconfig_entry(config, "user", context["user"])
    except (OSError, KeyError, TypeError, ValueError):
        raise ValueError(
            "Cannot select the approved context in the dedicated checkout kubeconfig"
        ) from None
    if cluster.get("server") != binding.api_server:
        raise ValueError("The selected checkout context has a different API endpoint")
    authority = cluster.get("certificate-authority-data")
    if set(cluster) != {"server", "certificate-authority-data"} or not isinstance(authority, str):
        raise ValueError("The dedicated checkout kubeconfig must embed the API server CA")
    if set(user) not in ({"token"}, {"client-certificate-data", "client-key-data"}) or not all(
        isinstance(value, str) and value for value in user.values()
    ):
        raise ValueError("The dedicated checkout kubeconfig requires embedded static credentials")

    trust = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        ca = authority_bytes(authority)
        trust.load_verify_locations(
            cadata=ca.decode("ascii") if b"-----BEGIN CERTIFICATE-----" in ca else ca
        )
    except (ValueError, ssl.SSLError):
        raise ValueError("Invalid embedded checkout API server CA") from None

    token = user.get("token")
    if token is not None:
        if not re.fullmatch(r"[!-~]+", token):
            raise ValueError("Invalid embedded checkout bearer token")
        return trust, {"Authorization": f"Bearer {token}"}, ca

    # SSLContext loads the certificate and key from private files and keeps them in memory.
    try:
        with tempfile.NamedTemporaryFile() as certificate, tempfile.NamedTemporaryFile() as key:
            for file, field in ((certificate, "client-certificate-data"), (key, "client-key-data")):
                file.write(base64.b64decode("".join(user[field].split()), validate=True))
                file.flush()
            trust.load_cert_chain(certificate.name, key.name, password=b"")
    except (OSError, ValueError):
        raise ValueError("Invalid embedded checkout client certificate or key") from None
    return trust, {}, ca


class LiveReads:
    """Use one TLS-verified snapshot of the approved context for API observations."""

    def __init__(self, path: Path, binding: CheckoutBinding):
        self.trust, self.headers, self.authority = selected_credentials(path, binding)
        endpoint = urlsplit(binding.api_server)
        self.host = endpoint.hostname
        self.port = endpoint.port
        self.deadline = time.monotonic() + API_VERIFICATION_SECONDS

    def get(self, path: str, label: str) -> bytes:
        return self._request("GET", path, label, expected_status=200)

    def create_job(self, namespace: str, manifest: bytes) -> bytes:
        """Send one native Job create using the same bound TLS context as preflight."""
        if namespace not in {"perf-platform", "perf-generators"}:
            raise ValueError("Preparation Job namespace is outside the named install")
        return self._request(
            "POST",
            f"/apis/batch/v1/namespaces/{namespace}/jobs",
            "the reviewed preparation Job create response",
            expected_status=201,
            body=manifest,
        )

    def _request(
        self,
        method: str,
        path: str,
        label: str,
        *,
        expected_status: int,
        body: bytes | None = None,
    ) -> bytes:
        deadline = min(self.deadline, time.monotonic() + API_REQUEST_SECONDS)

        def remaining() -> float:
            seconds = deadline - time.monotonic()
            if seconds <= 0:
                raise TimeoutError
            return seconds

        message = f"Cannot read {label} from the approved Kubernetes API"
        assert self.host is not None and self.port is not None
        try:
            # Connect directly to the bound loopback endpoint. HTTPSConnection never follows
            # redirects, and the same deadline covers connection, handshake and HTTP reads.
            with socket.create_connection((self.host, self.port), timeout=remaining()) as peer:
                peer.settimeout(remaining())
                with self.trust.wrap_socket(peer, server_hostname=self.host) as channel:
                    connection = http.client.HTTPSConnection(
                        self.host, self.port, context=self.trust
                    )
                    connection.sock = channel

                    def interrupt() -> None:
                        # Interrupt a slow response without changing SSLSocket's TLS state.
                        with suppress(OSError):
                            socket.socket.shutdown(channel, socket.SHUT_RDWR)

                    timer = threading.Timer(remaining(), interrupt)
                    timer.start()
                    try:
                        headers = self.headers
                        if body is not None:
                            headers = headers | {"Content-Type": "application/json"}
                        connection.request(method, path, body=body, headers=headers)
                        with connection.getresponse() as response:
                            if response.status != expected_status:
                                raise ValueError(message)
                            raw = response.read(MAX_API_RESPONSE_BYTES + 1)
                            remaining()
                            if len(raw) > MAX_API_RESPONSE_BYTES:
                                raise ValueError(
                                    f"Kubernetes response for {label} exceeds the size limit"
                                )
                            if response.length not in (None, 0):
                                raise ValueError(message)
                    finally:
                        timer.cancel()
                        timer.join()
                        connection.close()
        except (OSError, http.client.HTTPException) as error:
            if isinstance(error, TimeoutError) or time.monotonic() >= deadline:
                raise ValueError(f"Timed out reading {label}") from None
            raise ValueError(message) from None
        return raw

    def obj(self, path: str, label: str, kind: str, version: str = "v1") -> dict:
        raw = self.get(path, label)
        try:
            value = json.loads(raw, object_pairs_hook=unique_object)
        except (ValueError, RecursionError):
            raise ValueError(f"Invalid Kubernetes response for {label}") from None
        require_fields(
            value, {"kind": kind, "apiVersion": version}, f"Invalid Kubernetes response for {label}"
        )
        return value


def ready(status: dict) -> bool:
    return [
        condition.get("status")
        for condition in status.get("conditions", [])
        if condition.get("type") == "Ready"
    ] == ["True"]


def verify_nodes(kube: LiveReads, approval: Approval) -> None:
    nodes = kube.obj("/api/v1/nodes", "reviewed node inventory", "NodeList").get("items")
    expected_nodes = dict(
        zip(("control-plane", "worker", "worker2"), approval.profile["nodes"], strict=True)
    )
    message = "Live nodes differ from the reviewed three-node inventory or are not Ready"
    if not isinstance(nodes, list) or len(nodes) != len(expected_nodes):
        raise ValueError(message)
    kubelet = approval.profile["nodeImage"].split(":", 1)[1].split("@", 1)[0]
    prefix = f"{approval.binding.cluster_name}-"
    try:
        for node in nodes:
            metadata = node["metadata"]
            name = metadata["name"]
            if not name.startswith(prefix):
                raise ValueError(message)
            expected = expected_nodes.pop(name[len(prefix) :])
            labels = metadata["labels"]
            require_fields(labels, expected["labels"], message)
            status = node["status"]
            require_fields(
                status["nodeInfo"],
                {
                    "architecture": "amd64",
                    "operatingSystem": "linux",
                    "kubeletVersion": kubelet,
                },
                message,
            )
            control_plane = "node-role.kubernetes.io/control-plane" in labels
            if (
                control_plane != (expected["role"] == "control-plane")
                or not ready(status)
                or metadata.get("deletionTimestamp")
            ):
                raise ValueError(message)
    except (AttributeError, KeyError, TypeError):
        raise ValueError(message) from None


def verify_argo(kube: LiveReads) -> dict:
    namespace = kube.obj(ARGO_NAMESPACE, "Argo CD namespace", "Namespace").get("metadata", {})
    require_fields(namespace, {"name": "argocd"}, "Observed the wrong Argo CD namespace")
    require_fields(
        namespace.get("labels"),
        ARGO_OWNER | {"app.kubernetes.io/managed-by": "k8s-infrastructure"},
        "Argo CD namespace is not owned by the registered Infrastructure baseline",
    )
    if namespace.get("deletionTimestamp"):
        raise ValueError("Argo CD namespace is terminating")

    workloads = [("Deployment", "deployments", name) for name in gitops_status.DEPLOYMENTS]
    workloads.extend(("StatefulSet", "statefulsets", name) for name in gitops_status.STATEFULSETS)
    repo_server = {}
    for kind, plural, name in workloads:
        label = f"Argo CD {kind} {name}"
        live = kube.obj(f"{ARGO_WORKLOADS}/{plural}/{name}", label, kind, "apps/v1")
        metadata = live.get("metadata", {})
        message = f"{label} is not ready under the registered Infrastructure baseline"
        require_fields(metadata, {"namespace": "argocd", "name": name}, message)
        require_fields(metadata.get("labels"), ARGO_OWNER, message)
        generation = metadata.get("generation")
        replicas = live.get("spec", {}).get("replicas")
        if (
            type(generation) is not int
            or generation < 1
            or type(replicas) is not int
            or replicas < 1
            or metadata.get("deletionTimestamp")
        ):
            raise ValueError(message)
        status = live.get("status", {})
        require_fields(
            status,
            {
                "observedGeneration": generation,
                "replicas": replicas,
                "readyReplicas": replicas,
                "updatedReplicas": replicas,
            },
            message,
        )
        if kind == "Deployment":
            require_fields(status, {"availableReplicas": replicas}, message)
        elif not status.get("currentRevision") or status.get("currentRevision") != status.get(
            "updateRevision"
        ):
            raise ValueError(message)
        if name == REPO_SERVER:
            if replicas != 1:
                raise ValueError(
                    "Argo CD source access requires the reviewed single repo-server replica"
                )
            repo_server = metadata
    return repo_server


def controller(metadata: dict, kind: str, mismatch: str) -> dict:
    owners = [
        owner for owner in metadata.get("ownerReferences", []) if owner.get("controller") is True
    ]
    if len(owners) != 1:
        raise ValueError(mismatch)
    require_fields(
        owners[0],
        {"apiVersion": "apps/v1", "kind": kind},
        mismatch,
    )
    return owners[0]


def verify_deployment_pod(
    kube: LiveReads,
    metadata: dict,
    evidence: DeploymentPodIdentity,
    *,
    namespace: str,
    name: str,
    labels: dict[str, str],
    mismatch: str,
) -> None:
    """Verify that the single Ready, owned container is the approved instance."""
    require_fields(
        metadata,
        {"uid": evidence.deployment_uid, "generation": evidence.deployment_generation},
        mismatch,
    )
    query = urlencode(
        {"labelSelector": ",".join(f"{key}={value}" for key, value in labels.items())}
    )
    pods = kube.obj(f"/api/v1/namespaces/{namespace}/pods?{query}", f"{name} Pods", "PodList").get(
        "items"
    )
    if not isinstance(pods, list) or len(pods) != 1:
        raise ValueError(f"{name} Pod inventory is missing or ambiguous")
    pod = pods[0]
    pod_meta = pod.get("metadata", {})
    require_fields(pod_meta, {"namespace": namespace, "uid": evidence.pod_uid}, mismatch)
    require_fields(pod_meta.get("labels"), labels, mismatch)
    status = pod.get("status", {})
    if pod_meta.get("deletionTimestamp") or status.get("phase") != "Running" or not ready(status):
        raise ValueError(f"{name} Pod is not Ready")
    statuses = [item for item in status.get("containerStatuses", []) if item.get("name") == name]
    if len(statuses) != 1:
        raise ValueError(f"{name} container inventory is missing or ambiguous")
    require_fields(statuses[0], {"ready": True, "containerID": evidence.container_id}, mismatch)

    owner = controller(pod_meta, "ReplicaSet", mismatch)
    replica_name = string(owner.get("name"), CLUSTER_NAME, f"{name} ReplicaSet name")
    replica_uid = string(owner.get("uid"), CLUSTER_UID, f"{name} ReplicaSet UID")
    replica = kube.obj(
        f"/apis/apps/v1/namespaces/{namespace}/replicasets/{replica_name}",
        f"{name} ReplicaSet",
        "ReplicaSet",
        "apps/v1",
    )
    replica_meta = replica.get("metadata", {})
    require_fields(
        replica_meta, {"name": replica_name, "namespace": namespace, "uid": replica_uid}, mismatch
    )
    if replica_meta.get("deletionTimestamp"):
        raise ValueError(mismatch)
    require_fields(
        controller(replica_meta, "Deployment", mismatch),
        {"name": name, "uid": evidence.deployment_uid},
        mismatch,
    )


def verify_live_identity(kube: LiveReads, binding: CheckoutBinding) -> None:
    system = kube.obj("/api/v1/namespaces/kube-system", "kube-system identity", "Namespace")
    metadata = system.get("metadata", {})
    require_fields(
        metadata,
        {"name": "kube-system", "uid": binding.cluster_uid},
        "Observed kube-system UID differs from the approved checkout binding",
    )
    if metadata.get("deletionTimestamp"):
        raise ValueError("The approved kube-system namespace is terminating")


def verify_live(path: Path, approval: Approval) -> None:
    """Confirm current target, topology, Argo CD readiness and receipt applicability."""
    verify_observations(LiveReads(path, approval.binding), approval)


def verify_observations(kube: LiveReads, approval: Approval) -> None:
    """Recheck substrate with the dedicated API connection inputs used by the stage."""
    verify_live_identity(kube, approval.binding)
    if kube.get("/readyz", "Kubernetes API readiness").strip() != b"ok":
        raise ValueError("The checkout Kubernetes API is not Ready")
    verify_nodes(kube, approval)
    try:
        repo_server = verify_argo(kube)
    except (AttributeError, KeyError, TypeError):
        raise ValueError("Argo CD readiness response is missing or ambiguous") from None
    try:
        verify_deployment_pod(
            kube,
            repo_server,
            approval.repo_server,
            namespace="argocd",
            name=REPO_SERVER,
            labels={"app.kubernetes.io/name": REPO_SERVER},
            mismatch="Argo CD source access receipt does not match the live repo-server identity",
        )
    except (AttributeError, KeyError, TypeError):
        raise ValueError("Argo CD repo-server identity response is missing or ambiguous") from None
    verify_live_identity(kube, approval.binding)
