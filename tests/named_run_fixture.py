"""Serve isolated HTTPS at the named CI and Console transport boundary."""

import base64
import hashlib
import json
import os
import shutil
import socket
import ssl
import subprocess
import threading
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

CI_ISSUER = "https://issuer.checkout-439.test:18459/realms/checkout-439"
CI_CLAIMS = {"iss": CI_ISSUER, "sub": "approved-ci-subject", "azp": "approved-ci-client"}
TOKEN = (
    "fixture."
    + base64.urlsafe_b64encode(json.dumps(CI_CLAIMS).encode()).decode().rstrip("=")
    + ".signature"
)
SESSION = "f" * 43
CREATED_AT = "2026-01-02T03:04:05Z"
PRODUCER = {
    "name": "perfeng-analysis",
    "version": "0.8.1",
    "image": "ghcr.io/stanimirivanov/perfeng-analysis@sha256:450de3e28fe4b61627d49e053549c94e7f0a6bb4dc3df8d53bbabe5474f02ed9",
}
METRIC = {"name": "api.http.duration", "statistic": "p95", "unit": "ms"}


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def json_bytes(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True).encode() + b"\n"


def artifact_id(run_id: str, kind: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"fixture://named-checkout/{run_id}/{kind}"))


def evidence(run_id: str, request: dict, defect: str) -> tuple[dict, bytes]:
    claim = {
        "id": artifact_id(run_id, "candidate"),
        "runId": run_id,
        "kind": "normalized",
        "sha256": sha(b"candidate bytes"),
        "sizeBytes": len(b"candidate bytes"),
        "mediaType": "application/json",
        "format": "normalized-result/v1",
    }
    candidate = {**claim, "uri": f"s3://perfeng-artifacts/runs/{run_id}/normalized-result.json"}
    second = request["policy"]["version"] != "1.0.0"
    evaluation = {
        "ruleId": "checkout-latency",
        "metric": METRIC,
        "quality": {"status": "PASS", "reasons": []},
        "slo": {
            "status": "FAIL" if second else "PASS",
            "value": 500,
            "reasons": ["Above maximum"] if second else [],
        },
        "regression": {"status": "NOT_EVALUATED", "reasons": ["No baseline"]},
    }
    report = {
        "schemaVersion": 1,
        "kind": "AnalysisResult",
        "contractsVersion": "0.13.0",
        "runId": run_id,
        "testId": "checkout-api",
        "createdAt": CREATED_AT,
        "candidateArtifact": candidate,
        "referenceArtifacts": [],
        "blocking": False,
        "producer": PRODUCER,
        "policy": {**request["policy"], "mode": "observe"},
        "evaluations": [evaluation],
    }
    if defect == "malformed-met":
        evaluation["slo"]["value"] = 501
    elif defect == "foreign-candidate":
        candidate["runId"] = "perf-20260102-030405-ffffffff"
    elif defect == "incomplete-rules":
        report["evaluations"] = []
    elif defect == "changed-rule":
        evaluation["metric"] = {**METRIC, "statistic": "p99"}
    elif defect == "duplicate-rule":
        report["evaluations"].append(
            {**evaluation, "slo": {"status": "PASS", "value": 499, "reasons": []}}
        )
    elif defect == "foreign-producer":
        report["producer"] = {**PRODUCER, "version": "0.8.2"}
    elif defect == "foreign-policy":
        report["policy"]["sha256"] = "a" * 64
    report_raw = json_bytes(report)
    artifacts = {
        "artifacts": [
            {
                **claim,
                "id": artifact_id(run_id, "original-report"),
                "sizeBytes": len(report_raw),
                "sha256": sha(report_raw),
                "format": "analysis-result/v1",
                "downloadable": True,
            },
            claim,
        ],
    }
    return artifacts, report_raw


class Journey:
    def __init__(self):
        self.calls = []
        self.pending: Path | None = None
        self.runs = {}
        self.admissions = {}
        self.mode = ""
        self.defect = ""

    def respond(self, handler):
        method, path, headers = handler.command, handler.path, handler.headers
        self.calls.append((method, path))
        if method == "POST":
            self.post(handler, path, headers)
            return
        if (
            headers.get("Host") != "console.checkout-439.test:18459"
            or headers.get("Cookie") != f"__Host-perfeng-session={SESSION}"
            or headers.get("X-Perfeng-CSRF") != "read"
            or headers.get("Authorization") is not None
        ):
            handler.send_error(403)
            return
        parts = path.split("/")
        if parts[:4] != ["", "console", "api", "runs"] or len(parts) < 5:
            handler.send_error(400)
            return
        run_id = parts[4]
        if run_id not in self.runs:
            handler.send_error(404)
            return
        request, defect = self.runs[run_id]
        if self.mode == "denied-run":
            handler.send_error(404)
        elif len(parts) == 5:
            active = self.mode == "active-once"
            if active:
                self.mode = ""
            self.reply(
                handler,
                200,
                json_bytes(
                    {
                        "validForMs": 10000,
                        "value": {
                            "id": run_id,
                            "createdAt": CREATED_AT,
                            "updatedAt": CREATED_AT,
                            "finishedAt": CREATED_AT,
                            "failureCode": None,
                            "revision": 7 if active else 8,
                            "state": "REPORTING" if active else "COMPLETED",
                            "transitions": {"COMPLETED": []} if self.mode != "new-ui" else {},
                            "uiHint": self.mode,
                        },
                    }
                ),
            )
        elif parts[5:] == ["artifacts"]:
            artifacts, _ = evidence(run_id, request, defect)
            if self.mode == "incorrect-registration":
                artifacts["artifacts"][0]["sha256"] = sha(b"uncorroborated")
            elif self.mode == "new-ui":
                artifacts["artifacts"].reverse()
            self.reply(handler, 200, json_bytes({"validForMs": 10000, "value": artifacts}))
        elif parts[5:] == ["artifacts", artifact_id(run_id, "original-report"), "original-report"]:
            if self.mode == "denied":
                handler.send_error(404)
                return
            _, raw = evidence(run_id, request, defect)
            original_digest = base64.b64encode(hashlib.sha256(raw).digest()).decode()
            if self.mode == "changed-bytes":
                raw = b"_" + raw[1:]
            elif self.mode == "oversized":
                raw += b"extra"
            self.reply(
                handler,
                200,
                raw,
                media_type="application/octet-stream",
                headers={"Content-Digest": f"sha-256=:{original_digest}:"},
                broken=self.mode == "interrupted",
            )
        else:
            handler.send_error(404)

    def post(self, handler, path, headers):
        if (
            path != "/v1/runs"
            or headers.get("Host") != "api.checkout-439.test:18459"
            or headers.get("Authorization") != "Bearer " + TOKEN
            or headers.get("Cookie") is not None
            or headers.get("Content-Type") != "application/json"
        ):
            handler.send_error(403)
            return
        raw = handler.rfile.read(int(headers["Content-Length"]))
        request = json.loads(raw)
        assert self.pending is not None, "submission must save the private attempt before POST"
        raw_attempt = self.pending.read_bytes()
        attempt = json.loads(raw_attempt)
        key = headers["Idempotency-Key"]
        if self.pending.stat().st_mode & 0o077 or (
            attempt["request"] != request
            or attempt["requestSha256"] != sha(raw)
            or attempt["idempotencyKey"] != key
        ):
            handler.send_error(400)
            return
        run_id = f"perf-20260102-030405-{len(self.runs) + 1:08x}"
        self.admissions[key] = {
            "requestSha256": sha(raw),
            "idempotencyKey": key,
            "ciIssuer": CI_CLAIMS["iss"],
            "ciSubject": CI_CLAIMS["sub"],
            "ciClientId": CI_CLAIMS["azp"],
            "serviceIssuer": "urn:fixture:services",
            "serviceId": "checkout-service",
            "runId": run_id,
            "createdAt": CREATED_AT,
        }
        self.runs[run_id] = (request, self.defect)
        if self.mode == "lost-ack":
            with suppress(OSError):
                handler.connection.shutdown(socket.SHUT_RDWR)
            return
        self.reply(
            handler,
            201,
            json_bytes(
                {
                    "id": run_id,
                    "request": request,
                    "state": "CREATED",
                    "revision": 1,
                    "createdAt": CREATED_AT,
                }
            ),
            headers={"Location": f"/v1/runs/{run_id}"},
        )

    def correlate_attempt(self, raw_attempt: bytes) -> dict:
        attempt = json.loads(raw_attempt)
        admitted = self.admissions[attempt["idempotencyKey"]]
        assert admitted["requestSha256"] == attempt["requestSha256"]
        return admitted | {
            "schemaVersion": 1,
            "attemptSha256": sha(raw_attempt),
            "source": "fixture admission audit",
            "owner": "control-plane-owner",
        }

    @staticmethod
    def reply(handler, status, raw, *, media_type="application/json", headers=None, broken=False):
        handler.send_response(status)
        handler.send_header("Content-Type", media_type)
        handler.send_header("Content-Length", str(len(raw)))
        for key, value in (headers or {}).items():
            handler.send_header(key, value)
        handler.end_headers()
        handler.wfile.write(raw[:15] if broken else raw)


@contextmanager
def gateway(private: Path):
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
            "/CN=named-run-fixture",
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
    journey = Journey()

    class Handler(BaseHTTPRequestHandler):
        def handle_one_request(self):
            with suppress(BrokenPipeError, ConnectionResetError):
                super().handle_one_request()

        def do_GET(self):
            journey.respond(self)

        def do_POST(self):
            journey.respond(self)

        def log_message(self, format, *args):
            pass

    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        tools = private / "gateway-tools"
        tools.mkdir()
        curl = tools / "curl"
        real_curl = shutil.which("curl")
        curl.write_text(
            "#!/bin/sh\n"
            'test "$1" = --disable || exit 2\n'
            "shift\n"
            f'exec "{real_curl}" --disable --connect-to "::127.0.0.1:{server.server_port}" "$@"\n',
            encoding="utf-8",
        )
        curl.chmod(0o700)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield cert, os.pathsep.join((str(tools), os.environ["PATH"])), journey
        finally:
            server.shutdown()
            thread.join()
