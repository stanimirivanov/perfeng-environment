"""Use the fixed TLS-protected laptop Gateway for the named checkout journey."""

import base64
import hashlib
import os
import re
import subprocess
import tempfile
from pathlib import Path

from .kubernetes_benchmark_contract import document

PORT = 18459
CA_LIMIT = 65536
METADATA_LIMIT = 1 << 20
TRANSFER_ERRORS = {
    18: "response was truncated",
    28: "timed out",
    35: "TLS handshake failed",
    60: "TLS verification failed",
    63: "exceeds its size bound",
    77: "could not use the approved TLS CA",
}


def check_client() -> None:
    try:
        version = subprocess.run(
            ["curl", "--disable", "--version"],
            capture_output=True,
            check=True,
            timeout=4,
        )
        match = re.match(rb"curl ([0-9]+)\.([0-9]+)\.", version.stdout)
        if match is None or tuple(map(int, match.groups())) < (8, 4):
            raise ValueError
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ValueError(
            "Named Run HTTPS requires curl 8.4 or newer for bounded downloads"
        ) from None


def json_response(raw: bytes) -> dict:
    try:
        return document(raw)
    except (ValueError, RecursionError):
        raise ValueError("Named checkout API returned invalid JSON") from None


def exchange(
    host: str,
    path: str,
    ca: bytes,
    headers: list[str],
    *,
    request: bytes | None = None,
    limit: int = METADATA_LIMIT,
) -> tuple[bytes, dict[str, list[str]]]:
    """Bound each operation and send credential headers only through curl's stdin."""
    method = "POST" if request is not None else "GET"
    expected_status = "201" if request is not None else "200"
    label = "CI submission" if request is not None else "Console read"
    with tempfile.TemporaryDirectory(prefix="named-checkout-https-") as directory:
        temporary = Path(directory)
        (temporary / "ca.pem").write_bytes(ca)
        (temporary / "empty").mkdir()
        args = [
            "curl",
            "--disable",
            "--silent",
            "--globoff",
            "--http1.1",
            "--retry",
            "0",
            "--proto",
            "=https",
            "--noproxy",
            "*",
            "--tlsv1.2",
            "--cacert",
            str(temporary / "ca.pem"),
            "--capath",
            str(temporary / "empty"),
            "--resolve",
            f"{host}:{PORT}:127.0.0.1",
            "--connect-timeout",
            "4",
            "--max-time",
            "12",
            "--max-filesize",
            str(limit),
            "--header",
            "@-",
            "--request",
            method,
            "--output",
            str(temporary / "body"),
            "--dump-header",
            str(temporary / "headers"),
            "--write-out",
            "%{http_code}",
        ]
        if request is not None:
            (temporary / "request").write_bytes(request)
            args += ["--data-binary", "@" + str(temporary / "request")]
        args += [f"https://{host}:{PORT}{path}"]
        env = os.environ.copy()
        for key in ("SSLKEYLOGFILE", "CURL_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR"):
            env.pop(key, None)
        try:
            result = subprocess.run(
                args,
                env=env,
                input=("\n".join(headers) + "\n").encode(),
                capture_output=True,
                timeout=15,
            )
        except subprocess.TimeoutExpired:
            raise ValueError(f"{label} timed out") from None
        except OSError:
            raise ValueError(f"{label} could not start the HTTPS client") from None
        status = result.stdout.decode("ascii", errors="replace")
        if result.returncode:
            if result.returncode == 56 and status == expected_status:
                raise ValueError(f"{label} response was truncated")
            failure = TRANSFER_ERRORS.get(result.returncode, "did not receive a complete response")
            raise ValueError(f"{label} {failure}")
        if status != expected_status:
            rendered = status if re.fullmatch(r"[1-5][0-9]{2}", status) else "unknown"
            raise ValueError(f"{label} returned HTTP {rendered}")
        with (temporary / "body").open("rb") as stream:
            body = stream.read(limit + 1)
        if not body or len(body) > limit:
            raise ValueError(f"{label} body is empty or exceeds its size bound")
        with (temporary / "headers").open("rb") as stream:
            raw_headers = stream.read(32769)
        if len(raw_headers) > 32768:
            raise ValueError(f"{label} headers exceed their size bound")
        last = raw_headers.rstrip(b"\r\n").split(b"\r\n\r\n")[-1]
        response_headers: dict[str, list[str]] = {}
        for line in last.decode("iso-8859-1").splitlines()[1:]:
            name, separator, value = line.partition(":")
            if not separator:
                raise ValueError(f"{label} returned malformed headers")
            response_headers.setdefault(name.lower(), []).append(value.strip())
        return body, response_headers


def submit(ca: bytes, token: bytes, key: str, request: bytes) -> tuple[dict, list[str] | None]:
    raw, headers = exchange(
        "api.checkout-439.test",
        "/v1/runs",
        ca,
        [
            "Authorization: Bearer " + token.decode("ascii"),
            "Content-Type: application/json",
            "Accept: application/json",
            "Idempotency-Key: " + key,
        ],
        request=request,
    )
    if headers.get("content-type") != ["application/json"]:
        raise ValueError("Invalid CI submission acknowledgement")
    return json_response(raw), headers.get("location")


class Console:
    def __init__(self, ca: bytes, session: bytes):
        self.ca = ca
        self.headers = [
            "Cookie: __Host-perfeng-session=" + session.decode("ascii"),
            "X-Perfeng-CSRF: read",
        ]

    def read(self, path: str) -> dict:
        raw, headers = exchange("console.checkout-439.test", path, self.ca, self.headers)
        if headers.get("content-type") != ["application/json"]:
            raise ValueError("Console did not return a scoped JSON observation")
        observation = json_response(raw)
        if (
            set(observation) != {"value", "validForMs"}
            or type(observation["validForMs"]) is not int
            or observation["validForMs"] <= 0
            or not isinstance(observation["value"], dict)
        ):
            raise ValueError("Console returned a malformed scoped observation")
        return observation["value"]

    def original(self, path: str, claim: dict) -> bytes:
        raw, headers = exchange(
            "console.checkout-439.test",
            path,
            self.ca,
            self.headers,
            limit=claim["sizeBytes"],
        )
        digest = base64.b64encode(hashlib.sha256(raw).digest()).decode("ascii")
        if (
            headers.get("content-type") != ["application/octet-stream"]
            or headers.get("content-length") != [str(claim["sizeBytes"])]
            or headers.get("content-digest") != [f"sha-256=:{digest}:"]
            or headers.get("content-encoding")
            or headers.get("content-range")
        ):
            raise ValueError(
                "Original report response headers differ from the expected full object"
            )
        return raw
