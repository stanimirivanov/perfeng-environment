"""Verify the foundation operator's local target and staged private inputs."""

import base64
import hashlib
import http.client
import json
import os
import re
import selectors
import signal
import ssl
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Any
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

import yaml
from cryptography import x509
from cryptography.hazmat.primitives import serialization

from scripts import cluster, storage_access
from scripts.cloudnativepg_checkout import HOST, TRUST
from scripts.cloudnativepg_sync_manifests import (
    APP,
    APPROVAL,
    ARGO_API_VERSION,
    ARGO_NS,
    PLATFORM_NS,
    REVISION,
    ROOT,
    RUN_ANNOTATION,
    RUN_ID,
    RUN_INFO,
    application_spec,
    deployment_lock,
    render,
)
from scripts.contracts_inspect import json_data

DIGEST = re.compile(r"[0-9a-f]{64}")
NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
UID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
KEYCLOAK = "perfeng-cloudnativepg-keycloak"
ISSUER_HOST = f"{KEYCLOAK}.{PLATFORM_NS}.svc.cluster.local"
ISSUER = f"https://{ISSUER_HOST}:8443/realms/perfeng"
DATABASE_CLUSTER = "perfeng-checkout-db"
PROVISIONER = "perfeng-checkout-provisioning"
CHECKS = {"bucket", "policy", "imagePull"}
APPROVAL_FIELDS = {
    "schemaVersion",
    "runId",
    "mode",
    "revision",
    "deploymentLockSha256",
    "providerProfileSha256",
    "registration",
    "clusterName",
    "context",
    "apiEndpoint",
    "clusterUid",
    "applicationUid",
    "argoEndpoint",
    "caSha256",
    "issuerCaSha256",
    "priorRunId",
    "successfulRunId",
    "databaseReviewSha256",
    "checks",
}
ENVIRONMENT = {
    key: value
    for key, value in os.environ.items()
    if key not in {"KUBECONFIG", "KUBERNETES_MASTER"} and not key.startswith(("GIT_", "HELM_KUBE"))
}


def require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def matches(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def private_bytes(path: Path, limit: int = 1024 * 1024, *, anchored: bool = False) -> bytes:
    """Read only a bounded ordinary file held privately by the operator."""
    if not anchored:
        require(path.absolute().resolve() == path.absolute(), "Redirected private input refused")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(
            stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077,
            "Private checkout inputs must be regular files owned and readable only by the operator",
        )
        result = stream.read(limit + 1)
    require(0 < len(result) <= limit, "Private checkout input is empty or oversized")
    return result


def https_origin(value: object, *, loopback: bool = False) -> bool:
    if not isinstance(value, str) or re.search(r"[\x00-\x20]", value):
        return False
    parsed = urlsplit(value)
    return (
        parsed.scheme == "https"
        and parsed.hostname is not None
        and (not loopback or parsed.hostname in {"localhost", "127.0.0.1", "::1"})
        and parsed.username is None
        and parsed.password is None
        and parsed.path == ""
        and not parsed.query
        and not parsed.fragment
        and (parsed.port is None or parsed.port > 0)
    )


def approval(path: Path) -> dict[str, Any]:
    """Validate the operator-approved, single-use, exact checkout binding."""
    raw = private_bytes(path)
    try:
        value = json_data(raw)
        valid = (
            isinstance(value, dict)
            and value.keys() == APPROVAL_FIELDS
            and type(value["schemaVersion"]) is int
            and value["schemaVersion"] == 1
            and value["mode"] in ("first-install", "repeat")
            and matches(RUN_ID, value["runId"])
            and matches(REVISION, value["revision"])
            and all(
                matches(DIGEST, value[key])
                for key in (
                    "deploymentLockSha256",
                    "providerProfileSha256",
                    "caSha256",
                    "issuerCaSha256",
                )
            )
            and matches(UID, value["clusterUid"])
            and matches(UID, value["applicationUid"])
            and matches(NAME, value["clusterName"])
            and value["clusterName"].startswith("perfeng-checkout-")
            and value["clusterName"] != "perfeng-checkout-439"
            and value["context"] == f"kind-{value['clusterName']}"
            and isinstance(value["registration"], str)
            and value["registration"].startswith("perfeng/")
            and matches(NAME, value["registration"].removeprefix("perfeng/"))
            and value["registration"] != "perfeng/checkout-439"
            and https_origin(value["apiEndpoint"], loopback=True)
            and https_origin(value["argoEndpoint"])
            and all(
                value[key] is None or matches(RUN_ID, value[key]) and value[key] != value["runId"]
                for key in ("priorRunId", "successfulRunId")
            )
            and (
                value["successfulRunId"] is None
                if value["mode"] == "first-install"
                else value["successfulRunId"] is not None and value["priorRunId"] is not None
            )
            and (
                value["databaseReviewSha256"] is None
                if value["priorRunId"] is None
                else matches(DIGEST, value["databaseReviewSha256"])
            )
            and isinstance(value["checks"], dict)
            and value["checks"].keys() == CHECKS
            and all(
                isinstance(job, dict)
                and job.keys() == {"name", "uid"}
                and matches(NAME, job["name"])
                and matches(UID, job["uid"])
                for job in value["checks"].values()
            )
            and len({job["name"] for job in value["checks"].values()}) == len(CHECKS)
        )
    except (ValueError, KeyError, TypeError):
        valid = False
    require(valid, "Invalid private checkout approval")
    return value


def run(
    command: list[str], *, label: str, data: bytes | None = None, limit: int = 1024 * 1024
) -> bytes:
    """Run a bounded local command without disclosing external data."""
    deadline = time.monotonic() + 30
    output = bytearray()
    try:
        with (
            subprocess.Popen(
                command,
                cwd=ROOT,
                env={**ENVIRONMENT, "KIND_EXPERIMENTAL_PROVIDER": "docker"},
                stdin=subprocess.PIPE if data is not None else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as process,
            selectors.DefaultSelector() as pipes,
        ):
            try:
                assert process.stdout is not None
                os.set_blocking(process.stdout.fileno(), False)
                pipes.register(process.stdout, selectors.EVENT_READ)
                pending = memoryview(data or b"")
                if process.stdin is not None:
                    if pending:
                        os.set_blocking(process.stdin.fileno(), False)
                        pipes.register(process.stdin, selectors.EVENT_WRITE)
                    else:
                        process.stdin.close()
                while pipes.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError
                    for key, event in pipes.select(remaining):
                        if event == selectors.EVENT_READ:
                            chunk = os.read(key.fd, min(65536, limit + 1 - len(output)))
                            if not chunk:
                                pipes.unregister(key.fd)
                                continue
                            output.extend(chunk)
                            require(len(output) <= limit, f"{label} returned oversized output")
                        else:
                            try:
                                pending = pending[os.write(key.fd, pending) :]
                            except BrokenPipeError:
                                pending = pending[len(pending) :]
                            if not pending:
                                pipes.unregister(key.fd)
                                assert process.stdin is not None
                                process.stdin.close()
                checked = process.wait(timeout=max(0, deadline - time.monotonic()))
                require(checked == 0, f"{label} failed (exit {checked}); command output withheld")
            finally:
                if process.poll() is None:
                    process.kill()
    except (OSError, subprocess.SubprocessError):
        raise ValueError(f"{label} failed or timed out; command output withheld") from None
    return bytes(output)


def resource(value: dict[str, Any], kind: str, name: str, namespace: str = "") -> dict[str, Any]:
    metadata = value.get("metadata")
    if not isinstance(metadata, dict):
        raise ValueError(f"Unexpected live resource metadata for {kind} {name}")
    require(
        value.get("kind") == kind
        and metadata.get("name") == name
        and metadata.get("namespace", "") == namespace
        and matches(UID, metadata.get("uid"))
        and "deletionTimestamp" not in metadata,
        f"Unexpected live resource identity for {kind} {name}",
    )
    return metadata


@dataclass(frozen=True)
class Target:
    binding: dict[str, Any]
    kubeconfig: Path

    def kubectl(self, namespace: str, *args: str, data: bytes | None = None) -> bytes:
        options = ["--namespace", namespace] if namespace else []
        return run(
            [
                "kubectl",
                "--kubeconfig",
                str(self.kubeconfig),
                "--context",
                self.binding["context"],
                "--request-timeout=15s",
                *options,
                *args,
            ],
            label="Bound Kubernetes request",
            data=data,
        )

    def get(
        self, namespace: str, kind: str, name: str, *, optional: bool = False
    ) -> dict[str, Any]:
        args = ["--ignore-not-found"] if optional else []
        output = self.kubectl(namespace, "get", kind, name, "-o", "json", *args)
        if not output and optional:
            return {}
        value = json_data(output)
        require(isinstance(value, dict) and value, f"Unexpected live result for {kind} {name}")
        return value

    def application(self) -> dict[str, Any]:
        app = self.get(ARGO_NS, "application", APP)
        self.check_application(app)
        return app

    def check_application(self, app: dict[str, Any]) -> None:
        metadata = resource(app, "Application", APP, ARGO_NS)
        labels = metadata.get("labels")
        require(
            app.get("apiVersion") == ARGO_API_VERSION
            and metadata["uid"] == self.binding["applicationUid"]
            and not metadata.get("ownerReferences")
            and isinstance(labels, dict)
            and labels.get("app.kubernetes.io/managed-by") == "perfeng-environment"
            and app.get("spec") == application_spec(self.binding["revision"]),
            "Live Application differs from the approved identity or ordered sources",
        )

    def verify(self, provider_binding: Path) -> None:
        """Prove the selected Git, profile, Docker, kind and Kubernetes incarnation."""
        selected, digest = deployment_lock()
        require(
            digest == self.binding["deploymentLockSha256"],
            "Deployment Lock differs from the approved bytes",
        )
        require(
            run(["git", "rev-parse", "HEAD"], label="Environment Git revision").strip()
            == self.binding["revision"].encode("ascii")
            and not run(
                ["git", "status", "--porcelain", "--untracked-files=normal"],
                label="Environment Git status",
            ),
            "Use the clean Environment checkout of the exact approved revision",
        )
        raw = private_bytes(provider_binding)
        require(
            hashlib.sha256(raw).hexdigest() == self.binding["providerProfileSha256"],
            "Infrastructure profile fingerprint differs from the approved binding",
        )
        document = json_data(raw)
        infrastructure = selected["infrastructure"]
        declaration = (ROOT / "targets/cloudnativepg-checkout.json").read_bytes()
        provider_pin = (
            ROOT / "deployments/cloudnativepg-checkout-infrastructure.json"
        ).read_bytes()
        target_decl = json_data(declaration)
        pin = json_data(provider_pin)
        require(
            target_decl
            == {
                "profile": infrastructure["profile"],
                "clusterName": self.binding["clusterName"],
                "disposable": True,
                "providerPin": "deployments/cloudnativepg-checkout-infrastructure.json",
                "httpsPort": target_decl.get("httpsPort"),
                "databaseCapability": True,
            }
            and type(target_decl.get("httpsPort")) is int
            and 1024 <= target_decl["httpsPort"] <= 65535
            and pin["source"]
            == {
                "repository": infrastructure["sourceRepository"],
                "revision": infrastructure["sourceRevision"],
            },
            "The reviewed declaration does not select the dedicated database capability",
        )
        require(
            isinstance(document, dict)
            and document.get("schemaVersion") == 1
            and document.get("intent") == "create"
            and document.get("target") == self.binding["registration"]
            and document.get("profile") == infrastructure["profile"]
            and document.get("declarationSha256") == hashlib.sha256(declaration).hexdigest()
            and document.get("providerPinSha256") == hashlib.sha256(provider_pin).hexdigest()
            and document.get("providerRevision") == infrastructure["sourceRevision"],
            "Infrastructure binding differs from the approved candidate profile",
        )
        with cluster.command_deadline(20):
            cluster.verify_local_docker()
        config = yaml.safe_load(private_bytes(self.kubeconfig))
        selected_config = yaml.safe_load(
            run(
                ["kind", "get", "kubeconfig", "--name", self.binding["clusterName"]],
                label="kind target",
            )
        )
        require(
            isinstance(config, dict)
            and config == selected_config
            and config.get("current-context") == self.binding["context"]
            and len(config.get("clusters", [])) == 1
            and config["clusters"][0]["cluster"]["server"] == self.binding["apiEndpoint"],
            "Dedicated kubeconfig or API endpoint differs from the approved kind target",
        )
        system = self.get("", "namespace", "kube-system")
        require(
            resource(system, "Namespace", "kube-system")["uid"] == self.binding["clusterUid"],
            "kube-system UID differs from the approved target",
        )
        storage_class = self.get("", "storageclass", selected["database"]["storageClass"])
        require(
            storage_class.get("reclaimPolicy") == "Retain"
            and storage_class.get("volumeBindingMode") == "WaitForFirstConsumer",
            "The reviewed retained provider storage is unavailable",
        )

    def verify_admission(self) -> None:
        """Require both installed fail-closed admission checks before staging approval."""
        for expected in render(self.binding["revision"]):
            if expected["kind"] not in (
                "ValidatingAdmissionPolicy",
                "ValidatingAdmissionPolicyBinding",
            ):
                continue
            name = expected["metadata"]["name"]
            actual = self.get("", expected["kind"], name)
            require(
                actual.get("spec") == expected["spec"]
                and not actual.get("status", {}).get("typeChecking", {}).get("expressionWarnings"),
                "Installed checkout admission differs from the reviewed policy",
            )

    def secret(self, name: str, keys: tuple[str, ...]) -> dict[str, bytes]:
        value = self.get(PLATFORM_NS, "secret", name)
        resource(value, "Secret", name, PLATFORM_NS)
        try:
            data = {key: base64.b64decode(value["data"][key], validate=True) for key in keys}
        except (ValueError, KeyError, TypeError):
            data = {}
        require(len(data) == len(keys) and all(data.values()), f"Missing required inputs in {name}")
        return data

    def public_ca(self, name: str, expected: str) -> bytes:
        value = self.get(PLATFORM_NS, "configmap", name)
        resource(value, "ConfigMap", name, PLATFORM_NS)
        data = value.get("data", {}).get("ca.pem", "").encode("utf-8")
        require(hashlib.sha256(data).hexdigest() == expected, f"Public trust differs for {name}")
        return data

    def external_prerequisites(self) -> None:
        """Verify owner-provided checks and the exact database and workload inputs."""
        seaweed = self.get(PLATFORM_NS, "statefulset", "seaweedfs")
        resource(seaweed, "StatefulSet", "seaweedfs", PLATFORM_NS)
        require(
            seaweed.get("spec", {}).get("replicas")
            == seaweed.get("status", {}).get("readyReplicas")
            == 1
            and seaweed["metadata"]["generation"] == seaweed["status"].get("observedGeneration"),
            "The existing SeaweedFS StatefulSet is not ready",
        )
        for check in sorted(CHECKS):
            expected = self.binding["checks"][check]
            job = self.get(PLATFORM_NS, "job", expected["name"])
            observed = resource(job, "Job", expected["name"], PLATFORM_NS)
            require(
                observed["uid"] == expected["uid"] and complete(job),
                f"Missing successful owner prerequisite check for {check}",
            )
        pg_ca = self.public_ca("perfeng-cloudnativepg-postgres-ca", self.binding["caSha256"])
        issuer_ca = self.public_ca(
            "perfeng-cloudnativepg-issuer-ca", self.binding["issuerCaSha256"]
        )
        require(
            self.secret("perfeng-checkout-db-server-ca", ("ca.crt",))["ca.crt"] == pg_ca,
            "CloudNativePG server and workload CA bytes differ",
        )
        verify_certificate(
            self.secret("perfeng-checkout-db-tls", ("tls.crt", "tls.key")), pg_ca, HOST
        )
        verify_certificate(
            self.secret("perfeng-cloudnativepg-issuer-tls", ("tls.crt", "tls.key")),
            issuer_ca,
            ISSUER_HOST,
        )
        probe = self.secret("perfeng-checkout-db-probe", ("username", "password"))
        bootstrap = self.secret("perfeng-checkout-db-bootstrap", ("username", "password"))
        require(
            probe["username"] == b"perfeng_checkout_probe"
            and bootstrap["username"] == b"perfeng_checkout_provisioner",
            "Staged database login differs from the reviewed identity",
        )
        keycloak = self.secret("perfeng-cloudnativepg-keycloak-db", ("password",))
        self.secret("perfeng-cloudnativepg-keycloak-bootstrap", ("username", "password"))
        realm = self.secret("perfeng-cloudnativepg-keycloak-realm", ("checkout-realm.json",))
        require(
            json_data(realm["checkout-realm.json"]).get("realm") == "perfeng",
            "The staged Keycloak realm differs from the reviewed issuer",
        )
        self.secret("perfeng-control-plane-authentication", ("credentials.json",))
        identity = self.secret("perfeng-cloudnativepg-named-admission", ("config.json", "ca.pem"))
        identity_config = json_data(identity["config.json"])
        require(
            identity["ca.pem"] == issuer_ca
            and identity_config.get("issuer") == ISSUER
            and identity_config.get("jwksEndpoint") == f"{ISSUER}/protocol/openid-connect/certs"
            and identity_config.get("audience") == "perfeng-control-plane",
            "Control Plane identity configuration differs from the approved issuer and trust",
        )
        registry = self.get(PLATFORM_NS, "secret", "perfeng-control-plane-registry")
        resource(registry, "Secret", "perfeng-control-plane-registry", PLATFORM_NS)
        try:
            auths = json_data(
                base64.b64decode(registry["data"][".dockerconfigjson"], validate=True)
            )["auths"]
            ghcr = auths.get("ghcr.io") or auths.get("https://ghcr.io")
        except (ValueError, KeyError, TypeError):
            ghcr = None
        require(
            registry.get("type") == "kubernetes.io/dockerconfigjson"
            and isinstance(ghcr, dict)
            and (ghcr.get("auth") or ghcr.get("username") and ghcr.get("password")),
            "Missing selected Control Plane GHCR image-pull credential",
        )
        migration = self.secret("perfeng-checkout-migration", ("password",))
        runtime = self.secret("perfeng-checkout-runtime", ("password",))
        require(
            len(
                {
                    probe["password"],
                    bootstrap["password"],
                    keycloak["password"],
                    migration["password"],
                    runtime["password"],
                }
            )
            == 5,
            "The reviewed database logins require distinct credentials",
        )
        runtime_input = self.secret(
            "perfeng-control-plane-runtime",
            ("PERFENG_DATABASE_URL", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"),
        )
        verify_runtime_url(runtime_input["PERFENG_DATABASE_URL"], runtime["password"])
        uploader = storage_access.decode(
            self.get(PLATFORM_NS, "secret", storage_access.UPLOADER_SECRET),
            storage_access.UPLOADER_SECRET,
            {"access-key", "secret-key"},
        )
        require(
            runtime_input["AWS_ACCESS_KEY_ID"] == uploader["access-key"].encode("ascii")
            and runtime_input["AWS_SECRET_ACCESS_KEY"] == uploader["secret-key"].encode("ascii"),
            "Control Plane runtime does not use the reviewed scoped uploader",
        )
        if self.binding["mode"] == "first-install":
            provisioner = self.secret(PROVISIONER, ("password",))
            require(
                provisioner["password"] == bootstrap["password"],
                "Temporary provisioning credential differs from the staged bootstrap login",
            )
        else:
            require(
                not self.get(PLATFORM_NS, "secret", PROVISIONER, optional=True),
                "Repeat must omit the temporary provisioning Secret",
            )

    def handoff(self) -> dict[str, Any]:
        value = self.get(PLATFORM_NS, "secret", APPROVAL)
        metadata = resource(value, "Secret", APPROVAL, PLATFORM_NS)
        require(
            metadata.get("labels", {}).get("app.kubernetes.io/managed-by") == "perfeng-foundation"
            and not metadata.get("ownerReferences")
            and isinstance(metadata.get("resourceVersion"), str)
            and value.get("type") == "Opaque",
            "The private checkout handoff is not owned by Foundation",
        )
        return value

    def stage(self, handoff: dict[str, Any], binding: dict[str, Any]) -> None:
        metadata = handoff["metadata"]
        staged = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {
                key: metadata[key]
                for key in ("name", "namespace", "uid", "resourceVersion", "labels")
            },
            "type": "Opaque",
            "data": {
                key: base64.b64encode(value.encode("utf-8")).decode("ascii")
                for key, value in {
                    "mode": self.binding["mode"],
                    "run-id": self.binding["runId"],
                    "ca-sha256": self.binding["caSha256"],
                    "issuer-ca-sha256": self.binding["issuerCaSha256"],
                    "binding.json": json.dumps(binding, sort_keys=True),
                }.items()
            },
        }
        staged["metadata"]["annotations"] = {RUN_ANNOTATION: self.binding["runId"]}
        try:
            self.kubectl(PLATFORM_NS, "replace", "-f", "-", data=json.dumps(staged).encode("utf-8"))
        except ValueError:
            raise ValueError(
                "Handoff write is uncertain. Retain the pending run for review."
            ) from None


def complete(value: dict[str, Any]) -> bool:
    return any(
        item.get("type") == "Complete" and item.get("status") == "True"
        for item in value.get("status", {}).get("conditions", [])
    )


def verify_certificate(data: dict[str, bytes], ca: bytes, host: str) -> None:
    """Verify the exact serving DNS name, trust chain and matching private key."""
    try:
        require(
            re.fullmatch(
                rb"(?:\s*-----BEGIN CERTIFICATE-----\r?\n[A-Za-z0-9+/=\r\n]+"
                rb"-----END CERTIFICATE-----\s*)+",
                ca,
            ),
            "CA bundle must hold only public certificates",
        )
        leaf, *chain = x509.load_pem_x509_certificates(data["tls.crt"])
        names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        require(host in names.value.get_values_for_type(x509.DNSName), "Serving DNS SAN differs")
        private = serialization.load_pem_private_key(data["tls.key"], password=None)
        encoding = serialization.Encoding.DER
        public_format = serialization.PublicFormat.SubjectPublicKeyInfo
        require(
            leaf.public_key().public_bytes(encoding, public_format)
            == private.public_key().public_bytes(encoding, public_format),
            "Serving key does not match the reviewed certificate",
        )
        # OpenSSL applies the same server-chain checks as libpq without extra
        # certificate-profile requirements. Only public material goes on disk.
        with tempfile.TemporaryDirectory(prefix="perfeng-checkout-tls-") as directory:
            trust, cert, intermediates = (
                Path(directory) / filename for filename in ("ca.pem", "leaf.pem", "chain.pem")
            )
            trust.write_bytes(ca)
            cert.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
            options = []
            if chain:
                intermediates.write_bytes(
                    b"".join(item.public_bytes(serialization.Encoding.PEM) for item in chain)
                )
                options = ["-untrusted", str(intermediates)]
            run(
                [
                    "openssl",
                    "verify",
                    "-purpose",
                    "sslserver",
                    "-verify_hostname",
                    host,
                    "-CAfile",
                    str(trust),
                    *options,
                    str(cert),
                ],
                label="Staged serving TLS verification",
            )
    except (ValueError, x509.ExtensionNotFound, TypeError):
        raise ValueError(f"Staged serving TLS is invalid for {host}") from None


def verify_runtime_url(raw: bytes, password: bytes) -> None:
    try:
        value = urlsplit(raw.decode("utf-8"))
        parameters = parse_qs(value.query, strict_parsing=True)
        require(
            value.scheme in {"postgres", "postgresql"}
            and value.hostname == HOST
            and value.port == 5432
            and value.path == "/perfeng"
            and value.username == "perfeng_runtime"
            and unquote(value.password or "").encode("utf-8") == password
            and parameters.get("sslmode") == ["verify-full"]
            and parameters.get("sslrootcert") == [f"{TRUST}/ca.pem"]
            and parameters.keys() <= {"sslmode", "sslrootcert", "connect_timeout"}
            and parameters.get("connect_timeout", ["5"]) == ["5"]
            and not value.fragment,
            "Runtime connection differs from the approved database identity or trust",
        )
    except (UnicodeError, ValueError):
        raise ValueError(
            "Runtime connection differs from the approved database identity or trust"
        ) from None


def _argo_timeout(_signum: int, _frame: FrameType | None) -> None:
    raise TimeoutError


@dataclass(frozen=True)
class Argo:
    origin: str
    ca: Path
    token: str

    @classmethod
    def from_files(cls, origin: str, ca: Path, token: Path) -> "Argo":
        try:
            value = private_bytes(token, 8192).decode("ascii").strip()
        except UnicodeError:
            value = ""
        require(
            re.fullmatch(r"[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+", value),
            "Expected the private scoped Argo CD token",
        )
        return cls(origin, ca, value)

    def application(self) -> dict[str, Any]:
        return self.request("GET", "", None)

    def submit(self, run_id: str) -> dict[str, Any]:
        return self.request(
            "POST",
            "/sync",
            {
                "name": APP,
                "appNamespace": ARGO_NS,
                "project": APP,
                "strategy": {"hook": {}},
                "infos": [{"name": RUN_INFO, "value": run_id}],
            },
        )

    def request(self, method: str, suffix: str, body: dict[str, Any] | None) -> dict[str, Any]:
        origin = urlsplit(self.origin)
        host = origin.hostname
        if host is None:
            raise ValueError("Invalid approved Argo CD origin")
        # A peer can otherwise reset the socket timeout by slowly sending bytes.
        previous_alarm = signal.signal(signal.SIGALRM, _argo_timeout)
        try:
            signal.setitimer(signal.ITIMER_REAL, 15)
            trust = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            trust.minimum_version = ssl.TLSVersion.TLSv1_2
            trust.load_verify_locations(cadata=self.ca.read_text(encoding="ascii"))
            connection = http.client.HTTPSConnection(host, origin.port, timeout=15, context=trust)
            path = f"/api/v1/applications/{APP}{suffix}?" + urlencode(
                {"appNamespace": ARGO_NS, "project": APP}
            )
            try:
                connection.request(
                    method,
                    path,
                    body=json.dumps(body).encode("utf-8") if body is not None else None,
                    headers={
                        "Authorization": f"Bearer {self.token}",
                        "Content-Type": "application/json",
                    },
                )
                response = connection.getresponse()
                require(response.status == 200, "Scoped Argo CD request was not accepted")
                raw = response.read(1024 * 1024 + 1)
            finally:
                connection.close()
            require(len(raw) <= 1024 * 1024, "Argo CD response exceeded the size limit")
            payload = json_data(raw)
            require(isinstance(payload, dict), "Argo CD returned an unexpected response")
            # The Argo CD protobuf API omits empty Kubernetes TypeMeta fields.
            return {"apiVersion": ARGO_API_VERSION, "kind": "Application"} | payload
        except (ValueError, OSError, http.client.HTTPException):
            raise ValueError("Scoped Argo CD request failed; response details withheld") from None
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous_alarm)
