"""Validate scoped owner evidence for PostgreSQL and the selected checkout policy."""

import hashlib
import ssl
from pathlib import Path
from urllib.parse import urlencode

from . import gitops
from .control_plane_release import CLUSTER_UID, SHA256, mapping, revision_reader, string
from .named_install_foundations import CORE, metadata_of
from .named_install_substrate import LiveReads, record, require_fields

POSTGRES_CA = "perfeng-checkout-439-postgres-ca"
PG_ENDPOINT = f"{gitops.POSTGRES_HOST}:5432"
POLICY_KEY = "policies/checkout-api/1.0.0/performance-policy.json"
POLICY_SHA256 = "e64925fbc0c95880be672687c123a182917d129bc472edff07cac3e1f699abf1"
POLICY_SIZE = 498
PACKAGE_REVISION = "8678185529e58226663d6d253b19c9423fed6e4e"
PACKAGE_PATH = "bundles/local-kind-checkout/1.1.0/policies/checkout-smoke.json"
PACKAGE_REPOSITORY = "https://github.com/stanimirivanov/perfeng-k8s.git"


def live_ca(kube: LiveReads, approved: str) -> dict[str, str]:
    value = kube.obj(f"{CORE}/configmaps/{POSTGRES_CA}", "PostgreSQL trust ConfigMap", "ConfigMap")
    message = "Live PostgreSQL trust differs from the approved CA"
    metadata = metadata_of(value, POSTGRES_CA, "perf-platform", message)
    data = mapping(value.get("data"), {"ca.pem"}, "PostgreSQL trust ConfigMap data")
    ca = data["ca.pem"]
    if not isinstance(ca, str) or hashlib.sha256(ca.encode()).hexdigest() != approved:
        raise ValueError(message)
    try:
        trust = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        trust.load_verify_locations(cadata=ca)
    except (ValueError, ssl.SSLError):
        raise ValueError(
            "The approved PostgreSQL trust input does not contain a valid CA"
        ) from None
    return {
        "caUID": string(metadata.get("uid"), CLUSTER_UID, "PostgreSQL CA ConfigMap UID"),
        "caSha256": approved,
    }


def owner_record(
    path: Path | None, label: str, expected: dict, extra: set[str]
) -> tuple[dict, str]:
    if path is None or path.is_symlink() or path.absolute() != path.resolve():
        raise ValueError(f"Select the approved private {label}")
    value, digest = record(path, label)
    mapping(value, set(expected) | extra, label)
    require_fields(
        value, expected, f"The {label} does not match the approved inputs and current identity"
    )
    return value, digest


def postgres_tls(
    path: Path | None,
    identity: dict,
    owner: str,
    observed: dict,
    ca: dict,
    *,
    journal_head: str | None = None,
) -> str:
    fields = (
        identity
        | ca
        | {
            "owner": owner,
            "endpoint": PG_ENDPOINT,
            "database": "perfeng",
            "sslMode": "verify-full",
            "outcome": "verified",
            "datastore": observed,
        }
    )
    if journal_head is not None:
        fields["journalSha256"] = journal_head
    value, receipt_digest = owner_record(
        path, "PostgreSQL TLS evidence", fields, {"protocol", "serverCertificateSha256"}
    )
    if value["protocol"] not in ("TLSv1.2", "TLSv1.3"):
        raise ValueError("The PostgreSQL TLS evidence does not establish TLS 1.2 or newer")
    string(value["serverCertificateSha256"], SHA256, "PostgreSQL serving certificate SHA-256")
    return receipt_digest


def schema_absence(
    path: Path | None, identity: dict, owner: str, journal_head: str, tls_digest: str, job_uid: str
) -> str:
    _, receipt_digest = owner_record(
        path,
        "first-install schema-absence evidence",
        identity
        | {
            "owner": owner,
            "journalSha256": journal_head,
            "postgresTLSReceiptSha256": tls_digest,
            "databaseRolesJobUID": job_uid,
            "endpoint": PG_ENDPOINT,
            "database": "perfeng",
            "user": "postgres",
            "outcome": "schema-absent",
        },
        set(),
    )
    return receipt_digest


def migration_quiescent(kube: LiveReads) -> None:
    deployment = urlencode({"fieldSelector": "metadata.name=control-plane", "limit": 1})
    pods = urlencode({"labelSelector": "app.kubernetes.io/name=perfeng-control-plane", "limit": 1})
    checks = (
        (
            f"/apis/apps/v1/namespaces/perf-platform/deployments?{deployment}",
            "DeploymentList",
            "apps/v1",
        ),
        (f"{CORE}/pods?{pods}", "PodList", "v1"),
    )
    for path, kind, version in checks:
        value = kube.obj(path, f"Control Plane quiescence ({kind})", kind, version)
        if value.get("items") != [] or value.get("metadata", {}).get("continue"):
            raise ValueError("Control Plane must be quiescent before the first migration")


def selected_policy(
    path: Path | None,
    receipt: Path | None,
    package: Path,
    identity: dict,
    owner: str,
    storage: dict,
) -> tuple[str, str]:
    if path is None or not path.is_file() or path.is_symlink() or path.absolute() != path.resolve():
        raise ValueError("Select the exact private checkout policy bytes read from SeaweedFS")
    reviewed = revision_reader(package, PACKAGE_REPOSITORY, PACKAGE_REVISION)(PACKAGE_PATH)
    if len(reviewed) != POLICY_SIZE or hashlib.sha256(reviewed).hexdigest() != POLICY_SHA256:
        raise ValueError("The pinned checkout policy selection differs from the reviewed policy")
    try:
        with path.open("rb") as file:
            observed = file.read(POLICY_SIZE + 1)
    except OSError:
        raise ValueError("Cannot read the retained private checkout policy bytes") from None
    if observed != reviewed:
        raise ValueError("Observed checkout policy bytes differ from the reviewed selection")
    _, receipt_sha = owner_record(
        receipt,
        "checkout policy read evidence",
        identity
        | {
            "owner": owner,
            "datastore": storage,
            "endpoint": "http://seaweedfs.perf-platform.svc.cluster.local:8333",
            "bucket": "perfeng-artifacts",
            "key": POLICY_KEY,
            "packageRevision": PACKAGE_REVISION,
            "contentRange": "bytes 0-497/498",
            "policySha256": POLICY_SHA256,
            "outcome": "verified",
        },
        set(),
    )
    return POLICY_SHA256, receipt_sha
