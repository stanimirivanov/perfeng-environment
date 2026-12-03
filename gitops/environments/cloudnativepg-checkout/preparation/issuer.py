"""Verify the exact live Keycloak issuer without sending credentials."""

import hashlib
import json
import re
import ssl
import sys
import urllib.request
from pathlib import Path

ISSUER = (
    "https://perfeng-cloudnativepg-keycloak.perf-platform.svc.cluster.local:8443/realms/perfeng"
)


class RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("Unexpected issuer redirect")


def verify() -> None:
    approval = Path("/approval")
    run_id = (approval / "run-id").read_text().strip()
    if (
        re.fullmatch(r"[a-zA-Z0-9-]{1,80}", run_id) is None
        or (approval / "mode").read_text().strip() not in ("first-install", "repeat")
        or not (approval / "binding.json").stat().st_size
    ):
        raise ValueError("Missing or invalid approval")
    print(f"Checkout run {run_id}.", flush=True)
    ca = Path("/issuer-trust/ca.pem")
    if (
        hashlib.sha256(ca.read_bytes()).hexdigest()
        != (approval / "issuer-ca-sha256").read_text().strip()
    ):
        raise ValueError("Unexpected issuer CA checksum")
    context = ssl.create_default_context(cafile=str(ca))
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        RefuseRedirects(),
        urllib.request.HTTPSHandler(context=context),
    )
    with opener.open(f"{ISSUER}/.well-known/openid-configuration", timeout=10) as response:
        payload = response.read(1024 * 1024 + 1)
        if response.status != 200 or len(payload) > 1024 * 1024:
            raise ValueError("Invalid issuer discovery response")
    document = json.loads(payload)
    if not isinstance(document, dict) or document.get("issuer") != ISSUER:
        raise ValueError("Unexpected issuer discovery identity")
    print("Checkout issuer verified.")


if __name__ == "__main__":
    try:
        verify()
    except (OSError, ValueError):
        sys.exit("[CHECKOUT_ISSUER] Verified issuer discovery refused.")
