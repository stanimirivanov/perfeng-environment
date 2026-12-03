"""Send one reviewed native Job create to the approved named checkout."""

import json
import os
import secrets
import socket
import subprocess
import sys
from contextlib import redirect_stdout, suppress
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread, Timer
from urllib.parse import urlsplit

from . import cluster
from .control_plane_health import parse_checkout_kubeconfig, selected_kubeconfig_entry
from .control_plane_release import CheckoutBinding
from .named_install_substrate import LiveReads, authority_bytes, require_fields
from .workspace import unique_object

MAX_JOB_BYTES = 65536
CREATE_REFUSAL = (
    "Cannot confirm the reviewed Job create; preserve the pending attempt for owner review"
)


def verify_create_target(kube: LiveReads, binding: CheckoutBinding, approved_daemon: str) -> None:
    """Match the active local daemon and kind trust to the approved API snapshot."""
    with cluster.command_deadline(15), redirect_stdout(sys.stderr):
        cluster.verify_local_docker()
        daemon = cluster.run(["docker", "info", "--format", "{{.ID}}"]).strip()
        if daemon != approved_daemon:
            raise ValueError(
                "The active local Docker daemon differs from the approved Docker daemon"
            )
        raw = cluster.run(["kind", "get", "kubeconfig", "--name", binding.cluster_name])
    message = "The named kind cluster differs from the approved API endpoint or CA"
    try:
        config = parse_checkout_kubeconfig(raw, message)
        context = selected_kubeconfig_entry(config, "context", binding.context)
        selected = selected_kubeconfig_entry(config, "cluster", context["cluster"])
        if (
            set(selected) != {"server", "certificate-authority-data"}
            or selected["server"] != binding.api_server
            or authority_bytes(selected["certificate-authority-data"]) != kube.authority
        ):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError(message) from None


def create_job(kube: LiveReads, manifest: bytes, *, kubectl: str | os.PathLike[str]) -> dict:
    """Use native kubectl without exposing the target credential or retrying the create."""
    if not manifest or len(manifest) > MAX_JOB_BYTES:
        raise ValueError("Invalid reviewed preparation Job size")
    try:
        job = json.loads(manifest, object_pairs_hook=unique_object)
        metadata = job["metadata"]
        namespace, name = metadata["namespace"], metadata["name"]
        if (
            namespace not in {"perf-platform", "perf-generators"}
            or not isinstance(name, str)
            or not name
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError, RecursionError):
        raise ValueError("Invalid reviewed preparation Job identity") from None
    require_fields(
        job, {"apiVersion": "batch/v1", "kind": "Job"}, "Invalid reviewed preparation Job"
    )

    # kubectl's REST transport can follow redirects and retry. Give it only this
    # temporary local route; the broker forwards the exact approved body once
    # using the verifier's pinned, redirect-free TLS transport.
    route = f"/{secrets.token_urlsafe(24)}/apis/batch/v1/namespaces/{namespace}/jobs"
    sent = False
    response: bytes | None = None

    class Submission(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def handle_one_request(self):
            def interrupt() -> None:
                with suppress(OSError):
                    self.connection.shutdown(socket.SHUT_RDWR)

            timer = Timer(12, interrupt)
            timer.start()
            try:
                with suppress(OSError):
                    super().handle_one_request()
            finally:
                timer.cancel()
                timer.join()

        def body_matches(self) -> bool:
            if self.headers.get("Transfer-Encoding") != "chunked":
                return (
                    self.headers.get("Transfer-Encoding") is None
                    and self.headers.get("Content-Length") == str(len(manifest))
                    and self.rfile.read(len(manifest)) == manifest
                )

            # kubectl streams stdin with HTTP chunk framing. Compare each chunk
            # in place and never buffer more than the reviewed manifest.
            if self.headers.get("Content-Length") is not None:
                return False
            offset = 0
            while True:
                header = self.rfile.readline(20)
                if not header.endswith(b"\r\n"):
                    return False
                try:
                    size = int(header[:-2], 16)
                except ValueError:
                    return False
                if size == 0:
                    return offset == len(manifest) and self.rfile.read(2) == b"\r\n"
                if not 0 < size <= len(manifest) - offset:
                    return False
                end = offset + size
                if self.rfile.read(size) != manifest[offset:end] or self.rfile.read(2) != b"\r\n":
                    return False
                offset = end

        def do_POST(self):
            nonlocal sent, response
            if urlsplit(self.path).path != route or sent or not self.body_matches():
                self.send_error(409)
                return
            sent = True
            try:
                response = kube.create_job(namespace, manifest)
            except ValueError:
                self.send_error(502)
                return
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    try:
        with HTTPServer(("127.0.0.1", 0), Submission) as server:
            thread = Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
            )
            thread.start()
            try:
                subprocess.run(
                    [
                        os.fspath(kubectl),
                        "--kubeconfig=/dev/null",
                        f"--server=http://127.0.0.1:{server.server_port}",
                        "--request-timeout=10s",
                        "create",
                        "--raw",
                        route,
                        "-f",
                        "-",
                    ],
                    input=manifest,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=True,
                    timeout=13,
                    env={"PATH": os.environ.get("PATH", os.defpath), "KUBECTL_KUBERC": "false"},
                )
            finally:
                server.shutdown()
                thread.join()
        if response is None:
            raise ValueError
        created = json.loads(response, object_pairs_hook=unique_object)
        require_fields(created, {"apiVersion": "batch/v1", "kind": "Job"}, CREATE_REFUSAL)
        require_fields(
            created.get("metadata"), {"namespace": namespace, "name": name}, CREATE_REFUSAL
        )
        return created
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        raise ValueError(CREATE_REFUSAL) from None
