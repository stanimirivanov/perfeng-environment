"""Validate the immutable local control-plane deployment selection."""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

import yaml

if __package__:
    from .workspace import canonical_origin, unique_object
else:
    from workspace import canonical_origin, unique_object

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LOCK = ROOT / "deployments" / "local-control-plane.json"
DEFAULT_K8S_ROOT = ROOT.parent / "perfeng-k8s"
DEFAULT_CONTROL_PLANE_ROOT = ROOT.parent / "perfeng-control-plane"
DEFAULT_INFRASTRUCTURE_ROOT = ROOT.parent / "k8s-infrastructure"
DEFAULT_CONSOLE_ROOT = ROOT.parent / "perfeng-console"
CHECKOUT_LOCK = "deployments/local-checkout-control-plane.json"
CHECKOUT_BUNDLE = "bundles/local-kind-checkout/1.0.0"
CHECKOUT_DESCRIPTOR = "identities/checkout-environment.json"
INFRASTRUCTURE_REPOSITORY = "https://github.com/stanimirivanov/k8s-infrastructure"
INFRASTRUCTURE_CONFIGURATION = "clusters/local-kind/iac-pilot/main.tf"
NAMED_CHECKOUT_PROFILE = "kind-perfeng-checkout"
NAMED_CHECKOUT_CONFIGURATION = f"clusters/local-kind/{NAMED_CHECKOUT_PROFILE}/main.tf"
CONSOLE_REPOSITORY = "https://github.com/stanimirivanov/perfeng-console.git"
CONSOLE_IMAGE = re.compile(r"ghcr\.io/stanimirivanov/perfeng-console@sha256:[0-9a-f]{64}")
IMAGE_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
CONSOLE_PUBLICATION = re.compile(
    r"https://github\.com/stanimirivanov/perfeng-console/actions/runs/[1-9][0-9]*/attempts/[1-9][0-9]*"
)
CONTROL_PLANE_REPOSITORY = "https://github.com/stanimirivanov/perfeng-control-plane.git"
DEPLOYMENT_REPOSITORY = "https://github.com/stanimirivanov/perfeng-k8s.git"
CONTROL_PLANE_IMAGE = re.compile(
    r"ghcr\.io/stanimirivanov/perfeng-control-plane@sha256:[0-9a-f]{64}"
)
REVISION = re.compile(r"[0-9a-f]{40}")
SHA256 = re.compile(r"[0-9a-f]{64}")
CLUSTER_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
CLUSTER_UID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
REPOSITORY_PATH = re.compile(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*")
RUNTIME_CONFIG_MAP = re.compile(r"perfeng-control-plane-runtime-[0-9a-f]{12}")
REGISTRY_CONFIG_MAP = re.compile(r"perfeng-runtime-registry-[0-9a-f]{12}")
CONTROL_PLANE_HTTP_PORT = 8080


@dataclass(frozen=True)
class ConsoleSelection:
    """Published Console image and release identity verified by Environment."""

    source_revision: str
    image: str
    config_digest: str
    publication_run: str


@dataclass(frozen=True)
class InfrastructureSelection:
    """Reviewed provider revision for a disposable named checkout."""

    source_revision: str
    profile: str


@dataclass(frozen=True)
class DeploymentLock:
    """Immutable identities selected for one local control-plane deployment."""

    image: str
    source_revision: str
    deployment_revision: str
    chart_path: str
    chart_version: str
    bundle_path: str
    bundle_version: str
    contracts_version: str
    runtime_config_map: str
    registry_config_map: str
    entry_contracts_versions: tuple[str, ...] = ()
    package_path: str = ""
    package_provenance_revision: str = ""
    console: ConsoleSelection | None = None
    infrastructure: InfrastructureSelection | None = None


@dataclass(frozen=True)
class CheckoutBinding:
    """The owner-reviewed target and immutable checkout deployment identity."""

    cluster_name: str
    cluster_uid: str
    api_server: str

    @property
    def context(self) -> str:
        return f"kind-{self.cluster_name}"


def mapping(value: Any, fields: set[str], location: str) -> Mapping[str, Any]:
    """Return an exact string-keyed object or reject it."""
    if (
        not isinstance(value, Mapping)
        or any(not isinstance(key, str) for key in value)
        or set(value) != fields
    ):
        raise ValueError(f"Invalid {location} fields")
    return value


def string(value: Any, pattern: re.Pattern[str], location: str) -> str:
    """Return a string matching the complete required syntax."""
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ValueError(f"Invalid {location}")
    return value


def validate_checkout_binding(
    value: Any, revision: str, lock_sha256: str, fingerprint: str
) -> CheckoutBinding:
    """Refuse a malformed or mismatched private checkout binding offline."""
    binding = mapping(
        value,
        {
            "schemaVersion",
            "environmentRevision",
            "deploymentLockSha256",
            "profileFingerprint",
            "clusterName",
            "clusterUID",
            "apiServer",
        },
        "checkout binding",
    )
    if type(binding["schemaVersion"]) is not int or binding["schemaVersion"] != 1:
        raise ValueError("Unsupported checkout binding version")
    if (
        string(binding["environmentRevision"], REVISION, "binding revision") != revision
        or string(binding["deploymentLockSha256"], SHA256, "binding lock digest") != lock_sha256
        or string(binding["profileFingerprint"], SHA256, "binding profile fingerprint")
        != fingerprint
    ):
        raise ValueError("Checkout binding differs from the reviewed revision, lock or profile")
    name = string(binding["clusterName"], CLUSTER_NAME, "binding cluster name")
    uid = string(binding["clusterUID"], CLUSTER_UID, "binding cluster UID")
    endpoint = binding["apiServer"]
    if not isinstance(endpoint, str):
        raise ValueError("Invalid checkout binding API endpoint")
    try:
        url = urlsplit(endpoint)
        host = ipaddress.ip_address(url.hostname or "")
        port = url.port
    except ValueError:
        raise ValueError("Invalid checkout binding API endpoint") from None
    authority = f"[{host}]" if host.version == 6 else str(host)
    if not host.is_loopback or not port or endpoint != f"https://{authority}:{port}":
        raise ValueError("Checkout binding requires an explicit HTTPS loopback API endpoint")
    return CheckoutBinding(name, uid, endpoint)


def portable_path(value: Any, location: str) -> str:
    """Return a normalized, non-traversing repository-relative path."""
    if not isinstance(value, str):
        raise ValueError(f"Invalid {location}")
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or ".." in path.parts
        or str(path) != value
        or REPOSITORY_PATH.fullmatch(value) is None
    ):
        raise ValueError(f"Invalid {location}")
    return value


def named_checkout_inputs(
    root: Mapping[str, Any],
) -> tuple[ConsoleSelection, InfrastructureSelection]:
    """Read exact named-user release fields without exposing runtime inputs."""
    console = mapping(
        root["console"],
        {"sourceRepository", "sourceRevision", "image", "configDigest", "publicationRun"},
        "Console selection",
    )
    infrastructure = mapping(
        root["infrastructure"],
        {"sourceRepository", "sourceRevision", "profile"},
        "Infrastructure selection",
    )
    if console["sourceRepository"] != CONSOLE_REPOSITORY:
        raise ValueError("Invalid Console source repository")
    if infrastructure["sourceRepository"] != INFRASTRUCTURE_REPOSITORY + ".git":
        raise ValueError("Invalid Infrastructure source repository")
    if infrastructure["profile"] != NAMED_CHECKOUT_PROFILE:
        raise ValueError("Named checkout requires the reviewed Infrastructure profile")
    return (
        ConsoleSelection(
            source_revision=string(console["sourceRevision"], REVISION, "Console source revision"),
            image=string(console["image"], CONSOLE_IMAGE, "Console image"),
            config_digest=string(console["configDigest"], IMAGE_DIGEST, "Console config digest"),
            publication_run=string(
                console["publicationRun"], CONSOLE_PUBLICATION, "Console publication run"
            ),
        ),
        InfrastructureSelection(
            source_revision=string(
                infrastructure["sourceRevision"], REVISION, "Infrastructure source revision"
            ),
            profile=NAMED_CHECKOUT_PROFILE,
        ),
    )


def load_lock(path: Path = DEFAULT_LOCK) -> DeploymentLock:
    """Load and strictly validate the deployment-lock document."""
    return parse_lock(path.resolve(strict=True).read_bytes())


def parse_lock(content: bytes) -> DeploymentLock:
    """Strictly validate one snapshot of a deployment-lock document."""
    value = json.loads(content.decode("utf-8"), object_pairs_hook=unique_object)
    if (
        not isinstance(value, Mapping)
        or type(value.get("schemaVersion")) is not int
        or value["schemaVersion"] not in (1, 2)
    ):
        raise ValueError("Unsupported deployment lock version")
    fields = {"schemaVersion", "controlPlane", "deployment"}
    named_checkout = value["schemaVersion"] == 2
    if named_checkout:
        fields |= {"console", "infrastructure"}
    root = mapping(value, fields, "lock")
    console, infrastructure = named_checkout_inputs(root) if named_checkout else (None, None)

    control_plane = mapping(
        root["controlPlane"],
        {"sourceRepository", "sourceRevision", "image"},
        "control-plane",
    )
    if control_plane["sourceRepository"] != CONTROL_PLANE_REPOSITORY:
        raise ValueError("Invalid control-plane source repository")
    source_revision = string(control_plane["sourceRevision"], REVISION, "source revision")
    image = string(control_plane["image"], CONTROL_PLANE_IMAGE, "control-plane image")

    deployment = mapping(
        root["deployment"],
        {"repository", "revision", "chart", "runtimeBundle", "runtimePackage", "runtimeResources"},
        "deployment",
    )
    if deployment["repository"] != DEPLOYMENT_REPOSITORY:
        raise ValueError("Invalid deployment repository")
    deployment_revision = string(deployment["revision"], REVISION, "deployment revision")
    chart = mapping(deployment["chart"], {"path", "version"}, "chart")
    bundle_fields = {"path", "version", "contractsVersion"}
    if (
        isinstance(deployment["runtimeBundle"], Mapping)
        and "entryContractsVersions" in deployment["runtimeBundle"]
    ):
        bundle_fields.add("entryContractsVersions")
    bundle = mapping(
        deployment["runtimeBundle"],
        bundle_fields,
        "runtime bundle",
    )
    chart_path = portable_path(chart["path"], "chart path")
    chart_version = string(chart["version"], VERSION, "chart version")
    bundle_path = portable_path(bundle["path"], "runtime-bundle path")
    bundle_version = string(bundle["version"], VERSION, "runtime-bundle version")
    contracts_version = bundle["contractsVersion"]
    versions: tuple[str, ...] = ()
    if contracts_version == "registry":
        selected = bundle.get("entryContractsVersions")
        if not isinstance(selected, list) or not selected:
            raise ValueError("Registry mode requires explicit entry contracts versions")
        versions = tuple(string(item, VERSION, "entry contracts version") for item in selected)
        if versions != tuple(sorted(set(versions))):
            raise ValueError("Entry contracts versions must be sorted and unique")
    else:
        contracts_version = string(contracts_version, VERSION, "contracts version")
        if "entryContractsVersions" in bundle:
            raise ValueError("Uniform mode cannot select entry contracts versions")
    if PurePosixPath(bundle_path).name != bundle_version:
        raise ValueError("Runtime-bundle path and version differ")
    package = mapping(
        deployment["runtimePackage"],
        {"path", "version", "provenanceRevision"},
        "runtime package",
    )
    package_path = portable_path(package["path"], "runtime-package path")
    package_version = string(package["version"], VERSION, "runtime-package version")
    package_provenance_revision = string(
        package["provenanceRevision"], REVISION, "runtime-package provenance revision"
    )
    if package_version != bundle_version or package_path != (
        f"packages/runtime-inputs/{PurePosixPath(bundle_path).parent.name}-{package_version}"
    ):
        raise ValueError("Runtime package and bundle versions differ")
    resources = mapping(
        deployment["runtimeResources"],
        {"runtimeConfigMap", "registryConfigMap"},
        "runtime resources",
    )
    runtime_config_map = string(
        resources["runtimeConfigMap"], RUNTIME_CONFIG_MAP, "runtime ConfigMap"
    )
    registry_config_map = string(
        resources["registryConfigMap"], REGISTRY_CONFIG_MAP, "registry ConfigMap"
    )

    return DeploymentLock(
        image=image,
        source_revision=source_revision,
        deployment_revision=deployment_revision,
        chart_path=chart_path,
        chart_version=chart_version,
        bundle_path=bundle_path,
        bundle_version=bundle_version,
        contracts_version=contracts_version,
        runtime_config_map=runtime_config_map,
        registry_config_map=registry_config_map,
        entry_contracts_versions=versions,
        package_path=package_path,
        package_provenance_revision=package_provenance_revision,
        console=console,
        infrastructure=infrastructure,
    )


def git(root: Path, *arguments: str) -> bytes:
    """Run a bounded, read-only Git query without exposing command output on failure."""
    try:
        completed = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(root), *arguments],
            capture_output=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("Git could not inspect the deployment source") from error
    if completed.returncode:
        raise ValueError("Git could not inspect the pinned deployment revision")
    return completed.stdout


def revision_reader(root: Path, repository: str, revision: str) -> Callable[[str], bytes]:
    """Return a reader for tracked files at one verified repository revision."""
    if root.is_symlink() or root.is_junction():
        raise ValueError("Deployment source must be an ordinary repository directory")
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Deployment source must be an ordinary repository directory")
    origin = git(root, "remote", "get-url", "origin").decode("utf-8").strip()
    if canonical_origin(origin) != canonical_origin(repository):
        raise ValueError("Deployment source has the wrong Git origin")
    if git(root, "cat-file", "-t", revision).decode("ascii").strip() != "commit":
        raise ValueError("Deployment revision is not a commit")

    def read(path: str) -> bytes:
        portable_path(path, "deployment source path")
        return git(root, "show", f"{revision}:{path}")

    return read


def validate_deployment_source(lock: DeploymentLock, read: Callable[[str], bytes]) -> None:
    """Validate chart and runtime-bundle identities at the pinned Git commit."""
    chart = yaml.safe_load(read(f"{lock.chart_path}/Chart.yaml"))
    if not isinstance(chart, Mapping) or chart.get("name") != "perfeng-control-plane":
        raise ValueError("Pinned chart has the wrong identity")
    if chart.get("version") != lock.chart_version:
        raise ValueError("Pinned chart version differs from the deployment lock")
    values = yaml.safe_load(read(f"{lock.chart_path}/values.yaml"))
    if not isinstance(values, Mapping) or values.get("httpPort") != CONTROL_PLANE_HTTP_PORT:
        raise ValueError("Pinned chart HTTP port differs from the environment contract")

    manifest_path = f"{lock.bundle_path}/registry.json"
    manifest = json.loads(read(manifest_path), object_pairs_hook=unique_object)
    if not isinstance(manifest, Mapping) or manifest.get("schemaVersion") != 1:
        raise ValueError("Pinned runtime bundle has an invalid registry manifest")
    entries = manifest.get("entries")
    if not isinstance(entries, list) or not entries:
        raise ValueError("Pinned runtime bundle has no registry entries")

    required = {"registry.json", "jobs/analysis.yaml", "jobs/reporting.yaml"}
    versions = set(lock.entry_contracts_versions or (lock.contracts_version,))
    observed = set()
    for entry in entries:
        if (
            not isinstance(entry, Mapping)
            or not isinstance(entry.get("contractsVersion"), str)
            or entry.get("contractsVersion") not in versions
        ):
            raise ValueError("Runtime entry differs from the locked contracts version")
        observed.add(entry["contractsVersion"])
        for field in ("policy", "executionTemplate"):
            if field in entry:
                required.add(portable_path(entry[field], f"runtime entry {field}"))
        if "benchmark" in entry:
            benchmark = entry["benchmark"]
            if not isinstance(benchmark, Mapping):
                raise ValueError("Invalid runtime benchmark selection")
            required.add(portable_path(benchmark.get("environmentFile"), "benchmark environment"))
    if observed != versions:
        raise ValueError("Runtime entry contracts versions differ from the explicit selection")
    for relative in required:
        read(f"{lock.bundle_path}/{relative}")


def checkout_profile(
    lock: DeploymentLock, k8s_root: Path, infrastructure_root: Path
) -> tuple[dict[str, Any], str]:
    """Read the selected checkout profile and compare it to its reviewed Infrastructure bytes."""
    infrastructure = lock.infrastructure
    version = lock.bundle_version if infrastructure else "1.0.0"
    bundle = f"bundles/local-kind-checkout/{version}" if infrastructure else CHECKOUT_BUNDLE
    configuration = NAMED_CHECKOUT_CONFIGURATION if infrastructure else INFRASTRUCTURE_CONFIGURATION
    if (
        lock.bundle_path != bundle
        or lock.entry_contracts_versions != ("0.13.0",)
        or lock.contracts_version != "registry"
    ):
        raise ValueError("Checkout requires the reviewed checkout-only runtime bundle")
    read = revision_reader(k8s_root, DEPLOYMENT_REPOSITORY, lock.deployment_revision)
    prefix = f"{lock.bundle_path}/"
    manifest = json.loads(read(prefix + "registry.json"), object_pairs_hook=unique_object)
    entries = manifest["entries"]
    if len(entries) != 1 or entries[0]["testId"] != "checkout-api" or "benchmark" in entries[0]:
        raise ValueError("Checkout registry must select only checkout-api")
    if infrastructure and entries[0].get("principals") != [
        "local-operator",
        "perfeng:named-checkout",
    ]:
        raise ValueError("Named checkout registry principals differ from the qualified selection")
    raw_descriptor = read(prefix + CHECKOUT_DESCRIPTOR)
    descriptor = json.loads(raw_descriptor, object_pairs_hook=unique_object)
    profile = descriptor["cluster"]
    fingerprint = hashlib.sha256(
        json.dumps(profile, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    selected = {
        "id": "local-kind-checkout-linux",
        # The named Linux profile keeps its own version across runtime package revisions.
        "version": "1.1.0" if infrastructure else "1.0.0",
        "sha256": hashlib.sha256(raw_descriptor).hexdigest(),
        "fingerprint": fingerprint,
    }
    if (
        entries[0]["environment"] != selected
        or descriptor["id"] != selected["id"]
        or descriptor["version"] != selected["version"]
        or descriptor["platform"] != "linux-amd64"
        or descriptor["source"]["repository"] != INFRASTRUCTURE_REPOSITORY
        or profile["configuration"] != configuration
        or (infrastructure and profile.get("profile") != infrastructure.profile)
    ):
        raise ValueError("Checkout registry differs from the reviewed Linux kind profile")
    infrastructure_revision = string(
        descriptor["source"]["gitSha"], REVISION, "checkout Infrastructure revision"
    )
    if infrastructure and infrastructure_revision != infrastructure.source_revision:
        raise ValueError("Infrastructure revision differs from the named checkout Deployment Lock")
    read_infra = revision_reader(
        infrastructure_root, INFRASTRUCTURE_REPOSITORY, infrastructure_revision
    )
    if hashlib.sha256(read_infra(configuration)).hexdigest() != profile["sha256"]:
        raise ValueError("Checkout profile differs from the reviewed Infrastructure configuration")
    read_provenance = revision_reader(
        k8s_root, DEPLOYMENT_REPOSITORY, lock.package_provenance_revision
    )
    provenance_path = prefix + "provenance.json"
    provenance_bytes = read(provenance_path)
    provenance = json.loads(provenance_bytes, object_pairs_hook=unique_object)
    if infrastructure and (
        read_provenance(provenance_path) != provenance_bytes
        or provenance.get("controlPlaneValidator")
        != {
            "repository": CONTROL_PLANE_REPOSITORY.removesuffix(".git"),
            "gitSha": lock.source_revision,
        }
        or not provenance.get("files")
    ):
        raise ValueError("Named checkout bundle provenance differs from the approved release")
    for path, digest in provenance["files"].items():
        if hashlib.sha256(read_provenance(prefix + path)).hexdigest() != digest:
            raise ValueError("Checkout bundle provenance differs from the reviewed source")
        if hashlib.sha256(read(prefix + path)).hexdigest() != digest:
            raise ValueError("Checkout bundle bytes differ from the recorded provenance")
    return descriptor, fingerprint


def validate(
    lock_path: Path = DEFAULT_LOCK,
    k8s_root: Path = DEFAULT_K8S_ROOT,
    control_plane_root: Path = DEFAULT_CONTROL_PLANE_ROOT,
    *,
    infrastructure_root: Path = DEFAULT_INFRASTRUCTURE_ROOT,
    console_root: Path = DEFAULT_CONSOLE_ROOT,
) -> DeploymentLock:
    """Validate the lock, chart, bundle and package at one deployment commit."""
    lock = load_lock(lock_path)
    source = revision_reader(
        control_plane_root,
        CONTROL_PLANE_REPOSITORY,
        lock.source_revision,
    )
    source("Dockerfile")
    source("cmd/control-plane/main.go")
    if lock.contracts_version == "registry":
        if b'RegistryContractsVersion = "registry"' not in source(
            "internal/app/artifact_config.go"
        ):
            raise ValueError(
                "Selected control-plane source does not support registry contracts mode"
            )
    read = revision_reader(k8s_root, DEPLOYMENT_REPOSITORY, lock.deployment_revision)
    validate_deployment_source(lock, read)
    if lock.package_path:
        if __package__:
            from . import control_plane_runtime
        else:
            import control_plane_runtime

        control_plane_runtime.validate_package_source(lock, read)
    if lock.console:
        checkout_profile(lock, k8s_root, infrastructure_root)
        console_source = revision_reader(
            console_root, CONSOLE_REPOSITORY, lock.console.source_revision
        )
        console_source("Dockerfile")
        console_source("docs/development/named-console-image.md")
    return lock


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["validate"])
    parser.add_argument("--lock", type=Path, default=DEFAULT_LOCK)
    parser.add_argument("--k8s-root", type=Path, default=DEFAULT_K8S_ROOT)
    parser.add_argument("--control-plane-root", type=Path, default=DEFAULT_CONTROL_PLANE_ROOT)
    parser.add_argument("--infrastructure-root", type=Path, default=DEFAULT_INFRASTRUCTURE_ROOT)
    parser.add_argument("--console-root", type=Path, default=DEFAULT_CONSOLE_ROOT)
    args = parser.parse_args()
    try:
        lock = validate(
            args.lock,
            args.k8s_root,
            args.control_plane_root,
            infrastructure_root=args.infrastructure_root,
            console_root=args.console_root,
        )
        if lock.console:
            print("Validated the named checkout Deployment Lock and pinned release sources.")
        else:
            print("Validated immutable control-plane image, chart, bundle and runtime package.")
    except (
        UnicodeError,
        ValueError,
        OSError,
        TypeError,
        json.JSONDecodeError,
        yaml.YAMLError,
    ) as error:
        print(f"Control-plane release error: {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
