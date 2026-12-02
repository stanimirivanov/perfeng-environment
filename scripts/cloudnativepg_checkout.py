"""Plan the candidate checkout's native migration execution for a reviewed mode."""

from collections.abc import Mapping
from dataclasses import dataclass

HOST = "perfeng-checkout-db-rw.perf-platform.svc.cluster.local"
TRUST = "/etc/perfeng/postgres-trust"


def check_write_inputs(handoff: Mapping[str, str]) -> None:
    """Require every distinct credential before starting either provisioning branch."""
    expected = (
        "PROVISIONING_PASSWORD",
        "KEYCLOAK_PASSWORD",
        "MIGRATION_PASSWORD",
        "RUNTIME_PASSWORD",
    )
    credentials = [handoff.get(name) for name in expected]
    if not all(credentials) or len(set(credentials)) != len(expected):
        raise ValueError(
            "First-install handoff requires all provisioner and distinct application inputs"
        )


@dataclass(frozen=True)
class MigrationInvocation:
    command: tuple[str, ...]
    database_url: str


def migration_invocation(mode: str) -> MigrationInvocation | None:
    """Select the pinned migration image's native entrypoint for first install."""
    if mode == "repeat":
        return None
    if mode != "first-install":
        raise ValueError("Unrecognized CloudNativePG checkout preparation mode")
    return MigrationInvocation(
        ("/usr/local/bin/migrate",),
        f"postgresql://perfeng_migration@{HOST}:5432/perfeng"
        f"?sslmode=verify-full&sslrootcert={TRUST}/ca.pem&connect_timeout=5",
    )
