"""Verify HTTPS from the laptop and scope the separately obtained Console receipt."""

import hashlib
import json
import os
import re
import ssl
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from .control_plane_release import CLUSTER_UID, mapping, string
from .named_install_foundations import metadata_of
from .named_install_preparation_evidence import owner_record
from .named_install_substrate import LiveReads, require_fields
from .workspace import unique_object

ISSUER = "https://issuer.checkout-439.test:18459/realms/checkout-439"
URLS = {
    "issuer": f"{ISSUER}/.well-known/openid-configuration",
    "api": "https://api.checkout-439.test:18459/v1/runs/perf-20260101-000000-00000000",
    "console": "https://console.checkout-439.test:18459/console/api/session",
}
EXPECTED_STATUS = {"issuer": 200, "api": 401, "console": 200}
TRUST = "perfeng-checkout-439-console-trust"
CA_LIMIT = 65536
RESPONSE_LIMIT = 65536
PEM = re.compile(rb"-----BEGIN CERTIFICATE-----\r?\n.*?-----END CERTIFICATE-----", re.DOTALL)


def ca_digest(raw: bytes, label: str) -> str:
    if len(raw) > CA_LIMIT or not PEM.search(raw):
        raise ValueError(f"{label} lacks usable public CA material")
    try:
        trust = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        trust.load_verify_locations(cadata=raw.decode("ascii"))
    except (ValueError, ssl.SSLError):
        raise ValueError(f"{label} lacks usable public CA material") from None
    return hashlib.sha256(raw).hexdigest()


def laptop_ca(path: Path, approved: str) -> bytes:
    if not path.is_file() or path.is_symlink() or path.absolute() != path.resolve():
        raise ValueError("Select the approved laptop HTTPS CA bundle")
    try:
        with path.open("rb") as file:
            raw = file.read(CA_LIMIT + 1)
    except OSError:
        raise ValueError("Cannot read the approved laptop HTTPS CA bundle") from None
    if ca_digest(raw, "Laptop HTTPS CA bundle") != approved:
        raise ValueError("Laptop HTTPS CA bytes differ from the workload approval")
    return raw


def console_trust(kube: LiveReads) -> dict:
    value = kube.obj(
        f"/api/v1/namespaces/perf-platform/configmaps/{TRUST}",
        "Console public trust ConfigMap",
        "ConfigMap",
    )
    meta = metadata_of(
        value, TRUST, "perf-platform", "The Console public trust ConfigMap is missing"
    )
    data = mapping(
        value.get("data"), {"issuer-ca.pem", "control-plane-ca.pem"}, "Console public trust data"
    )
    return {
        "uid": string(meta.get("uid"), CLUSTER_UID, "Console public trust ConfigMap UID"),
        "issuerCASha256": ca_digest(data["issuer-ca.pem"].encode(), "Current Console issuer CA"),
        "apiCASha256": ca_digest(data["control-plane-ca.pem"].encode(), "Current Console API CA"),
    }


def laptop_probe(name: str, ca: Path, body: Path) -> dict:
    label = f"Laptop trusted HTTPS for {name}"
    url = URLS[name]
    endpoint = urlsplit(url)
    if endpoint.hostname is None or endpoint.port is None:
        raise ValueError(f"{label} lacks a named origin")
    try:
        lookup = subprocess.run(
            ["getent", "ahosts", endpoint.hostname], capture_output=True, check=True, timeout=4
        )
        addresses = {line.split()[0] for line in lookup.stdout.splitlines() if line.split()}
    except (OSError, subprocess.SubprocessError):
        raise ValueError(f"{label} could not resolve the approved hostname") from None
    if addresses != {b"127.0.0.1"}:
        raise ValueError(f"{label} did not resolve exclusively to the bound laptop Gateway")
    args = [
        "curl",
        "--disable",
        "--silent",
        "--show-error",
        "--globoff",
        "--proto",
        "=https",
        "--noproxy",
        "*",
        "--tlsv1.2",
        "--cacert",
        str(ca),
        "--capath",
        str(ca.parent / "empty"),
        "--resolve",
        f"{endpoint.hostname}:{endpoint.port}:127.0.0.1",
        "--connect-timeout",
        "4",
        "--max-time",
        "5",
        "--limit-rate",
        str(RESPONSE_LIMIT),
        "--max-filesize",
        str(RESPONSE_LIMIT),
        "--output",
        str(body),
        "--write-out",
        "%{http_code}\t%{remote_ip}\t%header{www-authenticate}\n%{certs}",
    ]
    if name == "console":
        args.extend(("--header", "X-Perfeng-CSRF: read"))
    env = os.environ.copy()
    for key in ("SSLKEYLOGFILE", "CURL_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR"):
        env.pop(key, None)
    try:
        result = subprocess.run(
            [*args, "--", url], env=env, capture_output=True, check=True, timeout=6
        )
        meta, _, chain = result.stdout.partition(b"\n")
        status, peer, challenge = meta.split(b"\t")
        [leaf, *_] = PEM.findall(chain)
        certificate = ssl.PEM_cert_to_DER_cert(leaf.decode("ascii"))
        with body.open("rb") as file:
            raw = file.read(RESPONSE_LIMIT + 1)
        if len(raw) > RESPONSE_LIMIT:
            raise ValueError
        payload = json.loads(raw, object_pairs_hook=unique_object)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        raise ValueError(
            f"{label} failed. Check split DNS, the selected Gateway and laptop CA"
        ) from None
    if status != str(EXPECTED_STATUS[name]).encode() or peer != b"127.0.0.1":
        raise ValueError(f"{label} returned an unexpected status or peer")
    expected = {
        "issuer": {"issuer": ISSUER},
        "api": {"code": "UNAUTHENTICATED"},
        "console": {"named": True},
    }
    require_fields(payload, expected[name], f"{label} returned an unexpected response")
    if name == "api" and challenge != b"Bearer":
        raise ValueError(f"{label} did not return the named API authentication challenge")
    return {
        "url": url,
        "status": EXPECTED_STATUS[name],
        "certificateSha256": hashlib.sha256(certificate).hexdigest(),
    }


def laptop_https(ca: bytes) -> dict:
    with tempfile.TemporaryDirectory(prefix="named-workload-https-") as directory:
        path = Path(directory)
        (path / "empty").mkdir()
        bundle = path / "ca.pem"
        bundle.write_bytes(ca)
        return {name: laptop_probe(name, bundle, path / f"{name}.json") for name in URLS}


def verify_console_receipt(
    path: Path,
    identity: dict,
    owner: str,
    console: dict,
    trust: dict,
    gateway: dict,
    routes: dict,
    laptop: dict,
) -> str:
    _, digest = owner_record(
        path,
        "Console connectivity evidence",
        identity
        | {
            "owner": owner,
            "outcome": "verified",
            "console": console,
            "trust": trust,
            "gateway": gateway,
            "checks": {
                name: laptop[name]
                | {"peerAddress": gateway["privateAddress"], "route": routes[name]}
                for name in ("issuer", "api")
            },
        },
        set(),
    )
    return digest
