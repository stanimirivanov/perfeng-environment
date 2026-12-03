"""Admit the candidate checkout's provisioning and native migration handoffs."""

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

HOST = "perfeng-checkout-db-rw.perf-platform.svc.cluster.local"
TRUST = "/etc/perfeng/postgres-trust"


class PrepareStage(Protocol):
    def __call__(self, stage: str, *, inputs: dict[str, str]) -> None: ...


def provision_first_install(
    prepare: PrepareStage,
    *,
    keycloak: Mapping[str, str],
    control_roles: Mapping[str, str],
) -> None:
    """Check the complete handoff, then pass only each stage's named inputs."""
    provisioner = "PROVISIONING_PASSWORD"
    keycloak_password = "KEYCLOAK_PASSWORD"
    migration = "MIGRATION_PASSWORD"
    runtime = "RUNTIME_PASSWORD"
    credentials = {
        keycloak.get(provisioner),
        keycloak.get(keycloak_password),
        control_roles.get(migration),
        control_roles.get(runtime),
    }
    if (
        keycloak.keys() != {provisioner, keycloak_password}
        or control_roles.keys() != {provisioner, migration, runtime}
        or keycloak[provisioner] != control_roles[provisioner]
        or len(credentials) != 4
        or not all(credentials)
    ):
        raise ValueError(
            "First-install handoff requires all provisioner and distinct application inputs"
        )
    prepare("admission", inputs={provisioner: keycloak[provisioner]})
    prepare("keycloak", inputs=dict(keycloak))
    prepare("control-roles", inputs=dict(control_roles))


@dataclass(frozen=True)
class MigrationInvocation:
    command: tuple[str, ...]
    database_url: str


def migration_invocation(
    mode: str, *, ca: Path, reviewed_ca_sha256: str
) -> MigrationInvocation | None:
    """Admit the mounted CA before choosing the pinned image's native entrypoint."""
    if mode == "repeat":
        return None
    if mode != "first-install":
        raise ValueError("[CHECKOUT_MODE] Unrecognized CloudNativePG checkout preparation mode")
    message = "[CHECKOUT_TRUST] The mounted PostgreSQL CA differs from the reviewed digest."
    try:
        with ca.open("rb") as public_trust:
            digest = hashlib.file_digest(public_trust, "sha256").hexdigest()
    except OSError:
        raise ValueError(message) from None
    if digest != reviewed_ca_sha256:
        raise ValueError(message)
    return MigrationInvocation(
        ("/usr/local/bin/migrate",),
        f"postgresql://perfeng_migration@{HOST}:5432/perfeng"
        f"?sslmode=verify-full&sslrootcert={TRUST}/ca.pem&connect_timeout=5",
    )
