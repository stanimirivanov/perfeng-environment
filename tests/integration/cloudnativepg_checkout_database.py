"""Qualify candidate checkout preparation on isolated, digest-pinned PostgreSQL."""

import argparse
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import selectors
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from scripts.cloudnativepg_checkout import (
    HOST,
    TRUST,
    migration_invocation,
    provision_first_install,
)

ROOT = Path(__file__).resolve().parents[2]
PREPARATION = ROOT / "gitops/environments/cloudnativepg-checkout/preparation"
WRONG_HOST = "wrong.perf-platform.svc.cluster.local"
PROVISIONER = "perfeng_checkout_provisioner"
KEYCLOAK = "perfeng_checkout_keycloak"
MIGRATION = "perfeng_migration"
RUNTIME = "perfeng_runtime"
MAX_COMMAND_OUTPUT_BYTES = 16 * 1024 * 1024
PSQL = ["psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1"]
START = r"""
if [ ! -s /var/lib/postgresql/data/PG_VERSION ]; then
    setpriv --reuid=postgres --regid=postgres --init-groups \
        initdb -D /var/lib/postgresql/data --auth-local=peer --auth-host=scram-sha-256
fi
install -o postgres -g postgres -m 0600 /fixture/server.key /tmp/server.key
exec setpriv --reuid=postgres --regid=postgres --init-groups postgres -D /var/lib/postgresql/data -c listen_addresses='*' \
    -c hba_file=/fixture/pg_hba.conf -c ssl=on -c ssl_min_protocol_version=TLSv1.2 \
    -c ssl_cert_file=/fixture/server.crt -c ssl_key_file=/tmp/server.key \
    -c log_destination=csvlog -c logging_collector=on -c log_directory=log \
    "$@"
"""


def require(passed: bool, message: str) -> None:
    if not passed:
        raise AssertionError(message)


def capture_command(
    label: str,
    argv: list[str],
    *,
    sql: str | None,
    env: dict[str, str] | None,
    timeout: int,
) -> subprocess.CompletedProcess[str]:
    """Capture whole streams within a deadline and an aggregate byte limit."""
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryFile() as private_input, selectors.DefaultSelector() as streams:
        if sql is not None:
            private_input.write(sql.encode())
            private_input.seek(0)
        with subprocess.Popen(
            argv,
            stdin=private_input if sql is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        ) as process:
            assert process.stdout is not None and process.stderr is not None
            stdout, stderr = bytearray(), bytearray()
            streams.register(process.stdout, selectors.EVENT_READ, stdout)
            streams.register(process.stderr, selectors.EVENT_READ, stderr)
            try:
                while streams.get_map():
                    remaining = deadline - time.monotonic()
                    ready = streams.select(remaining) if remaining > 0 else []
                    if not ready:
                        raise subprocess.TimeoutExpired(argv, timeout)
                    for key, _ in ready:
                        limit = MAX_COMMAND_OUTPUT_BYTES - len(stdout) - len(stderr)
                        chunk = os.read(key.fd, min(64 * 1024, limit + 1))
                        if len(chunk) > limit:
                            raise AssertionError(
                                f"{label} exceeded the capture limit; output withheld"
                            )
                        if chunk:
                            key.data.extend(chunk)
                        else:
                            streams.unregister(key.fileobj)
                status = process.wait(timeout=max(0, deadline - time.monotonic()))
            except BaseException:
                process.kill()
                raise
    try:
        return subprocess.CompletedProcess(argv, status, stdout.decode(), stderr.decode())
    except UnicodeDecodeError:
        raise AssertionError(f"{label} emitted invalid UTF-8; output withheld") from None


def local_docker_endpoint() -> str:
    """Read the selected engine once and admit only a local Unix socket."""
    override = os.environ.get("DOCKER_HOST")
    if override and not override.startswith("unix:///"):
        raise ValueError("Remote Docker endpoints are not allowed for the checkout fixture")
    command = ["docker", "context", "inspect", "--format", "{{json .Endpoints.docker.Host}}"]
    try:
        result = capture_command("Read Docker context", command, sql=None, env=None, timeout=30)
        endpoint = json.loads(result.stdout)
    except (subprocess.TimeoutExpired, json.JSONDecodeError):
        raise ValueError("Cannot verify the fixture's Docker context") from None
    if result.returncode or not isinstance(endpoint, str) or not endpoint.startswith("unix:///"):
        raise ValueError("Select a local Unix socket Docker context before continuing")
    return endpoint


class Fixture:
    def __init__(self, private: Path, pins: dict[str, str]):
        self.private = private
        self.id = f"perfeng-cnpg-{uuid4().hex}"
        self.label = f"perfeng.cloudnativepg-checkout-fixture={self.id}"
        self.network = f"{self.id}-network"
        self.server = f"{self.id}-postgres"
        self.postgres = pins["postgresqlImage"]
        self.migrator = pins["controlPlaneImage"]
        self.markers = {
            role: secrets.token_urlsafe(24)
            for role in (PROVISIONER, KEYCLOAK, MIGRATION, RUNTIME, "wrong")
        }
        # Whitespace, quoting and a backslash distinguish real binding from SQL interpolation.
        self.passwords = {role: f"{marker} ' \\ end" for role, marker in self.markers.items()}
        self.endpoint: str | None = None
        self.approved_ca_sha256 = ""
        self.server_started = False
        self.log_ready = False

    def docker_command(
        self, args: list[str], env: dict[str, str] | None = None
    ) -> tuple[list[str], dict[str, str]]:
        if self.endpoint is None:
            raise AssertionError("Docker endpoint must be verified before running the fixture")
        environment = dict(os.environ) if env is None else dict(env)
        environment.pop("DOCKER_CONTEXT", None)
        environment.pop("DOCKER_HOST", None)
        return ["docker", f"--host={self.endpoint}", *args], environment

    def run(
        self,
        label: str,
        argv: list[str],
        *,
        sql: str | None = None,
        env: dict[str, str] | None = None,
        timeout: int = 30,
        refusal: str | None = None,
    ) -> str:
        if argv[0] == "docker":
            argv, env = self.docker_command(argv[1:], env)
        try:
            result = capture_command(label, argv, sql=sql, env=env, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise AssertionError(f"{label} timed out after {timeout} seconds") from None
        output = result.stdout + result.stderr
        require(
            not any(marker in output for marker in self.markers.values()),
            f"{label} exposed a synthetic credential",
        )
        if refusal:
            require(
                result.returncode not in {0, 125, 126, 127} and refusal in output,
                f"{label} did not reach the expected refusal ({refusal}, exit {result.returncode}): {result.stderr[-600:].strip()}",
            )
        else:
            require(
                result.returncode == 0,
                f"{label} failed (exit {result.returncode}): {result.stderr[-600:].strip()}",
            )
        return result.stdout

    def container(self) -> list[str]:
        return [
            "docker",
            "run",
            "--pull=never",
            "--platform=linux/amd64",
            "--label",
            self.label,
            "--network",
            self.network,
        ]

    @staticmethod
    def mount(source: Path, destination: str) -> str:
        return f"type=bind,src={source},dst={destination},readonly"

    def make_tls(self) -> None:
        for name in (
            "approved",
            "alternate-ca",
            "wrong-ca",
            "missing-ca",
            "malformed-ca",
            "server",
        ):
            path = self.private / name
            path.mkdir()
            path.chmod(0o755)
        for name in ("approved", "wrong-ca"):
            self.run(
                "Create disposable CA",
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-noenc",
                    "-days",
                    "1",
                    "-subj",
                    f"/CN=CloudNativePG fixture {name}",
                    "-keyout",
                    str(self.private / f"{name}.key"),
                    "-out",
                    str(self.private / name / "ca.pem"),
                ],
            )
            (self.private / f"{name}.key").chmod(0o600)
        approved_ca = (self.private / "approved/ca.pem").read_bytes()
        self.approved_ca_sha256 = hashlib.sha256(approved_ca).hexdigest()
        (self.private / "alternate-ca/ca.pem").write_bytes(
            approved_ca + (self.private / "wrong-ca/ca.pem").read_bytes()
        )
        (self.private / "malformed-ca/ca.pem").write_text("invalid PEM\n", encoding="utf-8")
        for name in ("approved", "alternate-ca", "wrong-ca", "malformed-ca"):
            (self.private / name / "ca.pem").chmod(0o644)
        self.run(
            "Create disposable server request",
            [
                "openssl",
                "req",
                "-new",
                "-newkey",
                "rsa:2048",
                "-noenc",
                "-subj",
                "/CN=CloudNativePG checkout fixture",
                "-keyout",
                str(self.private / "server/server.key"),
                "-out",
                str(self.private / "server.csr"),
            ],
        )
        (self.private / "server/server.key").chmod(0o600)
        for hostname, certificate in ((HOST, "server/server.crt"), (WRONG_HOST, "wrong-host.crt")):
            (self.private / "server.ext").write_text(
                f"subjectAltName=DNS:{hostname}\n", encoding="utf-8"
            )
            self.run(
                "Sign disposable PostgreSQL certificate",
                [
                    "openssl",
                    "x509",
                    "-req",
                    "-days",
                    "1",
                    "-CAcreateserial",
                    "-in",
                    str(self.private / "server.csr"),
                    "-CA",
                    str(self.private / "approved/ca.pem"),
                    "-CAkey",
                    str(self.private / "approved.key"),
                    "-extfile",
                    str(self.private / "server.ext"),
                    "-out",
                    str(self.private / certificate),
                ],
            )
            (self.private / certificate).chmod(0o644)

    def start(self) -> None:
        self.endpoint = local_docker_endpoint()
        for image in (self.postgres, self.migrator):
            observed = self.run(
                "Inspect pinned fixture image",
                [
                    "docker",
                    "image",
                    "inspect",
                    "--format",
                    "{{.Os}}/{{.Architecture}}",
                    image,
                ],
            )
            require(observed.strip() == "linux/amd64", f"Stage {image} for Linux AMD64")
        self.make_tls()
        self.run(
            "Create private Docker network",
            [
                "docker",
                "network",
                "create",
                "--internal",
                "--driver",
                "bridge",
                "--label",
                self.label,
                self.network,
            ],
        )
        [network] = json.loads(
            self.run("Inspect fixture network", ["docker", "network", "inspect", self.network])
        )
        require(network["Internal"] is True, "Fixture requires an internal network")
        [subnet] = [
            entry["Subnet"]
            for entry in network["IPAM"]["Config"]
            if ipaddress.ip_network(entry["Subnet"]).version == 4
        ]
        hba = (
            (PREPARATION / "pg_hba.conf")
            .read_text(encoding="utf-8")
            .replace("10.244.0.0/16", subnet)
        )
        hba_file = self.private / "server/pg_hba.conf"
        hba_file.write_text(hba, encoding="utf-8")
        hba_file.chmod(0o644)
        parameters = json.loads((PREPARATION / "postgresql-parameters.json").read_bytes())
        settings = [flag for key, value in parameters.items() for flag in ("-c", f"{key}={value}")]
        self.run(
            "Start disposable PostgreSQL",
            [
                *self.container(),
                "--detach",
                "--user",
                "0:0",
                "--name",
                self.server,
                "--network-alias",
                HOST,
                "--network-alias",
                WRONG_HOST,
                "--volume",
                "/var/lib/postgresql",
                "--mount",
                self.mount(self.private / "server", "/fixture"),
                "--entrypoint",
                "/bin/sh",
                self.postgres,
                "-eu",
                "-c",
                START,
                "postgres",
                *settings,
            ],
        )
        self.server_started = True
        self.ready()
        self.log_ready = True

    def ready(self) -> None:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            argv, env = self.docker_command(
                [
                    "exec",
                    "--user",
                    "postgres",
                    self.server,
                    "pg_isready",
                    "-q",
                    "-h",
                    "127.0.0.1",
                    "-U",
                    "postgres",
                ]
            )
            result = subprocess.run(
                argv,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
            if result.returncode == 0:
                return
            time.sleep(0.25)
        startup = self.run("Inspect failed server startup", ["docker", "logs", self.server])
        raise AssertionError(
            f"Fixture PostgreSQL was not ready within 30 seconds: {startup[-600:]}"
        )

    def restart(self) -> None:
        self.run("Restart seeded PostgreSQL", ["docker", "restart", "--time", "10", self.server])
        self.ready()

    def dba(self, sql: str, *, db: str = "perfeng") -> str:
        return self.run(
            "Query disposable server over local peer",
            [
                "docker",
                "exec",
                "--interactive",
                "--user",
                "postgres",
                self.server,
                *PSQL,
                "-d",
                db,
            ],
            sql=sql,
        ).strip()

    def client(self, trust: str) -> list[str]:
        return [
            *self.container(),
            "--rm",
            "--interactive",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--mount",
            self.mount(self.private / trust, TRUST),
        ]

    def psql(
        self,
        sql: str,
        *,
        user: str,
        db: str = "perfeng",
        trust: str = "approved",
        host: str = HOST,
        sslmode: str = "verify-full",
        password: str | None = None,
        inputs: dict[str, str] | None = None,
        refusal: str | None = None,
    ) -> str:
        env = {
            "PGHOST": host,
            "PGPORT": "5432",
            "PGUSER": user,
            "PGDATABASE": db,
            "PGSSLMODE": sslmode,
            "PGSSLROOTCERT": f"{TRUST}/ca.pem",
            "PGREQUIREAUTH": "scram-sha-256",
            "PGSSLMINPROTOCOLVERSION": "TLSv1.2",
            "PGGSSENCMODE": "disable",
            "PGCONNECT_TIMEOUT": "5",
            "PGPASSWORD": self.passwords.get(user, self.passwords["wrong"])
            if password is None
            else password,
        }
        env.update(inputs or {})
        return self.run(
            f"TLS client as {user} in {db}",
            [
                *self.client(trust),
                *env_flags(env),
                "--entrypoint",
                "psql",
                self.postgres,
                *PSQL[1:],
            ],
            sql=sql,
            env={**os.environ, **env},
            refusal=refusal,
        ).strip()

    def inputs(self, stage: str, mode: str) -> dict[str, str]:
        names = {
            "admission": (),
            "keycloak": (("KEYCLOAK_PASSWORD", KEYCLOAK),),
            "control-roles": (("MIGRATION_PASSWORD", MIGRATION), ("RUNTIME_PASSWORD", RUNTIME)),
            "migration-admission": (("MIGRATION_PASSWORD", MIGRATION),),
            "qualification": (("MIGRATION_PASSWORD", MIGRATION),),
            "runtime-grants": (("MIGRATION_PASSWORD", MIGRATION),),
        }
        inputs = {variable: self.passwords[role] for variable, role in names[stage]}
        if mode == "first-install" and stage in {"admission", "keycloak", "control-roles"}:
            inputs["PROVISIONING_PASSWORD"] = self.passwords[PROVISIONER]
        return inputs

    def prepare(
        self,
        stage: str,
        mode: str = "first-install",
        *,
        trust: str = "approved",
        inputs: dict[str, str] | None = None,
        refusal: str | None = None,
    ) -> None:
        env = {
            "CHECKOUT_CA_SHA256": self.approved_ca_sha256,
            **(self.inputs(stage, mode) if inputs is None else inputs),
        }
        self.run(
            f"Run {mode} {stage} with {trust} CA",
            [
                *self.client(trust),
                *env_flags(env),
                "--mount",
                self.mount(PREPARATION, "/preparation"),
                "--mount",
                self.mount(ROOT / "gitops/environments/checkout-439/preparation", "/release-sql"),
                "--entrypoint",
                "/bin/sh",
                self.postgres,
                "-eu",
                "/preparation/prepare.sh",
                stage,
                mode,
            ],
            env={**os.environ, **env},
            refusal=refusal,
        )

    def migrate(
        self,
        mode: str,
        *,
        trust: str = "approved",
        reviewed_ca_sha256: str | None = None,
        refusal: str | None = None,
    ) -> bool:
        invocation = migration_invocation(
            mode,
            ca=self.private / trust / "ca.pem",
            reviewed_ca_sha256=(
                self.approved_ca_sha256 if reviewed_ca_sha256 is None else reviewed_ca_sha256
            ),
        )
        if invocation is None:
            return False
        env = {
            "PERFENG_DATABASE_URL": invocation.database_url,
            "PGPASSWORD": self.passwords[MIGRATION],
            "PGAPPNAME": "perfeng-cnpg-native-migrator",
        }
        entrypoint, *args = invocation.command
        self.run(
            "Run exact distroless migration image entrypoint",
            [
                *self.client(trust),
                *env_flags(env),
                "--entrypoint",
                entrypoint,
                self.migrator,
                *args,
            ],
            env={**os.environ, **env},
            refusal=refusal,
        )
        return True

    def catalog(self) -> str:
        # Keep verifiers private while comparing exact retained credential identity.
        return self.dba("""
SELECT jsonb_agg(to_jsonb(r) - 'rolpassword' ||
                 jsonb_build_object('verifierFingerprint', md5(rolpassword),
                                    'comment', shobj_description(oid, 'pg_authid'))
                 ORDER BY rolname)
FROM pg_authid r WHERE rolname LIKE 'perfeng_%' OR rolname='postgres';
SELECT jsonb_agg(to_jsonb(m) ORDER BY m.oid)
FROM pg_auth_members m
WHERE EXISTS (SELECT FROM pg_roles r WHERE r.oid IN (m.roleid, m.member) AND r.rolname LIKE 'perfeng_%');
SELECT jsonb_agg(to_jsonb(d) || jsonb_build_object('comment', shobj_description(oid, 'pg_database'))
                 ORDER BY datname)
FROM pg_database d WHERE datname IN ('perfeng','keycloak');
SELECT jsonb_agg(to_jsonb(ticket)) FROM perfeng_preparation.keycloak_creation ticket;
SELECT jsonb_agg(to_jsonb(n) ORDER BY oid) FROM pg_namespace n WHERE nspname='perfeng_control';
""")

    def bootstrap(self) -> None:
        # Match the CNPG ordering: application owner and database, app SQL as postgres,
        # then SCRAM password reconciliation from a separate private handoff.
        self.dba(
            f"CREATE ROLE {PROVISIONER} LOGIN; CREATE DATABASE perfeng OWNER {PROVISIONER};",
            db="postgres",
        )
        self.dba((PREPARATION / "bootstrap.sql").read_text(encoding="utf-8"))
        salt = secrets.token_bytes(16)
        salted = hashlib.pbkdf2_hmac("sha256", self.passwords[PROVISIONER].encode(), salt, 4096)
        client = hmac.digest(salted, b"Client Key", "sha256")
        server = hmac.digest(salted, b"Server Key", "sha256")
        salt_b64, stored_b64, server_b64 = (
            base64.b64encode(value).decode("ascii")
            for value in (salt, hashlib.sha256(client).digest(), server)
        )
        verifier = f"SCRAM-SHA-256$4096:{salt_b64}${stored_b64}:{server_b64}"
        self.markers["bootstrap verifier"] = verifier
        self.dba(f"""
BEGIN;
SET LOCAL log_statement = 'none';
SET LOCAL log_duration = off;
SET LOCAL log_min_duration_statement = -1;
SET LOCAL log_min_duration_sample = -1;
SET LOCAL log_transaction_sample_rate = 0;
SET LOCAL log_min_error_statement = 'panic';
ALTER ROLE {PROVISIONER} PASSWORD '{verifier}';
COMMIT;
""")

    def check_logs(self) -> str:
        self.run("Scan postmaster output", ["docker", "logs", self.server])
        if not self.log_ready:
            return ""
        return self.run(
            "Scan PostgreSQL CSV feeder for operator logs",
            [
                "docker",
                "exec",
                "--user",
                "postgres",
                self.server,
                "/bin/sh",
                "-ec",
                "cat /var/lib/postgresql/data/log/*.csv",
            ],
        )

    def cleanup(self) -> None:
        owned = self.run(
            "Find owned fixture containers",
            [
                "docker",
                "ps",
                "-aq",
                "--filter",
                f"label={self.label}",
            ],
        ).split()
        if owned:
            self.run(
                "Remove fixture containers and anonymous data", ["docker", "rm", "-fv", *owned]
            )
        networks = self.run(
            "Find owned fixture networks",
            [
                "docker",
                "network",
                "ls",
                "-q",
                "--filter",
                f"label={self.label}",
            ],
        ).split()
        if networks:
            self.run("Remove private fixture network", ["docker", "network", "rm", *networks])


def check_bootstrap(fixture: Fixture) -> None:
    fixture.bootstrap()
    fixture.restart()
    observed = fixture.dba(f"""
SELECT datdba::regrole, rolcanlogin, rolcreatedb, rolcreaterole, rolsuper,
       (SELECT rolpassword IS NULL FROM pg_authid WHERE rolname='postgres')
FROM pg_database CROSS JOIN pg_roles WHERE datname='perfeng' AND rolname='{PROVISIONER}';
""")
    require(
        observed == "postgres|t|t|f|f|t",
        "Bootstrap owner, restricted role or postgres auth differs",
    )
    require(
        fixture.psql("SELECT 1;", user=PROVISIONER) == "1", "Bootstrap login failed after restart"
    )
    fixture.psql("SELECT 1;", user="postgres", refusal="pg_hba.conf rejects connection")
    fixture.psql(
        "CREATE ROLE forbidden;", user=PROVISIONER, refusal="permission denied to create role"
    )
    print(
        "Bootstrap ownership, restricted authority and verified login survived restart.", flush=True
    )


def env_flags(env: dict[str, str]) -> list[str]:
    return [flag for name in env for flag in ("--env", name)]


def check_admission(fixture: Fixture) -> None:
    pristine = fixture.catalog()
    for trust in ("wrong-ca", "missing-ca", "malformed-ca"):
        fixture.prepare("admission", trust=trust, refusal="[CHECKOUT_TRUST]")
    fixture.prepare("admission", inputs={}, refusal="[CHECKOUT_INPUT]")
    fixture.prepare(
        "admission",
        inputs={"PROVISIONING_PASSWORD": fixture.passwords["wrong"]},
        refusal="[CHECKOUT_DATABASE]",
    )
    sql = (PREPARATION / "first-install-admission.sql").read_text(encoding="utf-8")
    for trust, host, sslmode, refusal in (
        ("wrong-ca", HOST, "verify-full", "certificate verify failed"),
        ("missing-ca", HOST, "verify-full", "does not exist"),
        ("malformed-ca", HOST, "verify-full", "could not read root certificate file"),
        ("approved", WRONG_HOST, "verify-full", "does not match host name"),
        ("approved", HOST, "disable", "pg_hba.conf rejects connection"),
        ("approved", HOST, "verify-full", "password authentication failed"),
    ):
        fixture.psql(
            sql,
            user=PROVISIONER,
            trust=trust,
            host=host,
            sslmode=sslmode,
            password=fixture.passwords["wrong"]
            if refusal == "password authentication failed"
            else None,
            refusal=refusal,
        )
    require(fixture.catalog() == pristine, "TLS or credential refusal changed persistent state")

    for conflict, remove, writer in (
        ("CREATE ROLE perfeng_runtime LOGIN;", "DROP ROLE perfeng_runtime;", "control-roles"),
        ("CREATE DATABASE keycloak;", "DROP DATABASE keycloak;", "keycloak"),
        ("CREATE SCHEMA perfeng_control;", "DROP SCHEMA perfeng_control;", "control-roles"),
        (
            "CREATE ROLE foreign_owner; ALTER DATABASE perfeng OWNER TO foreign_owner;",
            "ALTER DATABASE perfeng OWNER TO postgres; DROP ROLE foreign_owner;",
            "control-roles",
        ),
    ):
        fixture.prepare("admission")
        fixture.dba(conflict)
        retained = fixture.catalog()
        fixture.prepare("admission", refusal="[CHECKOUT_DATABASE]")
        require(fixture.catalog() == retained, "Early admission touched either application branch")
        fixture.prepare(writer, refusal="[CHECKOUT_DATABASE]")
        require(
            fixture.catalog() == retained, "The writer recheck changed conflicting retained state"
        )
        fixture.dba(remove)
    for grant, revoke in (
        ("GRANT pg_read_all_data TO {role};", "REVOKE pg_read_all_data FROM {role};"),
        (
            "GRANT CREATE ON DATABASE perfeng TO {role};",
            "REVOKE CREATE ON DATABASE perfeng FROM {role};",
        ),
        (
            "GRANT TEMP ON DATABASE perfeng TO {role};",
            "REVOKE TEMP ON DATABASE perfeng FROM {role};",
        ),
        (
            "GRANT CONNECT ON DATABASE perfeng TO {role} WITH GRANT OPTION;",
            "REVOKE GRANT OPTION FOR CONNECT ON DATABASE perfeng FROM {role};",
        ),
        (
            "REVOKE CONNECT ON DATABASE perfeng FROM {role};",
            "GRANT CONNECT ON DATABASE perfeng TO {role};",
        ),
    ):
        fixture.prepare("admission")
        fixture.dba(grant.format(role=PROVISIONER))
        retained = fixture.catalog()
        fixture.prepare("admission", refusal="[CHECKOUT_DATABASE]")
        for writer in ("keycloak", "control-roles"):
            fixture.prepare(writer, refusal="[CHECKOUT_DATABASE]")
        require(
            fixture.catalog() == retained, "Provisioner authority refusal changed retained state"
        )
        fixture.dba(revoke.format(role=PROVISIONER))
    fixture.prepare("admission")
    require(fixture.catalog() == pristine, "First-install admission changed persistent state")
    print(
        "TLS, trust, credential, early ownership and writer recheck refusals preserved both branches.",
        flush=True,
    )


KEYCLOAK_START = r"""
SELECT pg_catalog.pg_advisory_lock(706572, 448) AS locked \gset
SELECT perfeng_preparation.check_bind_policy() AS checked \gset
\getenv password KEYCLOAK_PASSWORD
SELECT perfeng_preparation.start_keycloak($1::text) AS reserved
\bind :password
\gset
"""


def check_keycloak_handoff(fixture: Fixture) -> None:
    pristine = fixture.catalog()
    inputs = fixture.inputs("keycloak", "first-install")
    fixture.psql(
        r"""
\getenv password KEYCLOAK_PASSWORD
SELECT perfeng_preparation.start_keycloak($1::text)
\bind :password
\g
""",
        user=PROVISIONER,
        inputs=inputs,
        refusal="requires the checkout advisory lock",
    )
    fixture.psql(
        r"""
BEGIN READ ONLY;
SELECT pg_catalog.pg_advisory_lock(706572, 448) AS locked \gset
SELECT perfeng_preparation.check_bind_policy() AS checked \gset
\getenv password KEYCLOAK_PASSWORD
SELECT perfeng_preparation.start_keycloak($1::text)
\bind :password
\g
""",
        user=PROVISIONER,
        inputs=inputs,
        refusal="Provisioning role creation failed",
    )
    require(fixture.catalog() == pristine, "An inner DDL failure changed persistent state")
    fixture.psql(
        (PREPARATION / "keycloak-database.sql").read_text(encoding="utf-8"),
        user=PROVISIONER,
        inputs={**inputs, "PGOPTIONS": "-c debug_print_plan=on"},
        refusal="requires the reviewed PostgreSQL logging settings",
    )
    require(fixture.catalog() == pristine, "Unsafe logging settings changed retained state")
    fixture.check_logs()

    for creation, closed in (
        ("", False),
        (
            "CREATE DATABASE keycloak TEMPLATE template0 OID :reserved ALLOW_CONNECTIONS false;",
            True,
        ),
        (
            "CREATE DATABASE keycloak TEMPLATE template0 ALLOW_CONNECTIONS false;\n"
            "SELECT perfeng_preparation.finish_keycloak();",
            True,
        ),
    ):
        fixture.psql(
            KEYCLOAK_START + creation,
            user=PROVISIONER,
            inputs=inputs,
            refusal="Keycloak database does not match" if "finish_keycloak" in creation else None,
        )
        expect = "perfeng_checkout_provisioner|f" if closed else ""
        require(
            fixture.dba(
                "SELECT datdba::regrole, datallowconn FROM pg_database WHERE datname='keycloak';"
            )
            == expect,
            "Interrupted Keycloak must leave a role alone or a closed provisioner-owned database",
        )
        retained = fixture.catalog()
        require(pristine != retained, "The interrupted stage did not commit the expected role")
        fixture.prepare("admission", refusal="[CHECKOUT_DATABASE]")
        fixture.prepare("keycloak", refusal="[CHECKOUT_DATABASE]")
        fixture.psql(
            r"""
SELECT pg_catalog.pg_advisory_lock(706572, 448) AS locked \gset
SELECT perfeng_preparation.finish_keycloak();
""",
            user=PROVISIONER,
            refusal="Keycloak database does not match",
        )
        require(
            fixture.catalog() == retained,
            "Retry or another session changed a partial Keycloak handoff",
        )
        fixture.dba(
            "DROP DATABASE IF EXISTS keycloak;\nDROP ROLE perfeng_checkout_keycloak;\n"
            "DELETE FROM perfeng_preparation.keycloak_creation;"
        )
    require(fixture.catalog() == pristine, "Fixture cleanup left unexpected Keycloak state")
    print(
        "Keycloak lock and creation identity refused stale handoffs; interrupted roles and closed databases were preserved.",
        flush=True,
    )


def check_quiescence(fixture: Fixture) -> None:
    query = "FROM pg_stat_activity WHERE datname='perfeng' AND usename='perfeng_runtime' AND application_name='fixture-quiescence'"
    with ThreadPoolExecutor(max_workers=1) as client:
        active = client.submit(
            fixture.psql,
            "SELECT pg_sleep(20);",
            user=RUNTIME,
            inputs={"PGAPPNAME": "fixture-quiescence"},
            refusal="terminating connection",
        )
        try:
            deadline = time.monotonic() + 10
            while fixture.dba(f"SELECT count(*) {query};") != "1":
                require(time.monotonic() < deadline, "No live runtime session for quiescence proof")
                time.sleep(0.1)
            fixture.prepare("migration-admission", refusal="[CHECKOUT_DATABASE]")
        finally:
            fixture.dba(f"SELECT pg_terminate_backend(pid) {query};")
        active.result()


def check_incomplete_write_handoff(fixture: Fixture) -> None:
    keycloak = fixture.inputs("keycloak", "first-install")
    control_roles = fixture.inputs("control-roles", "first-install")
    pristine = fixture.catalog()
    del control_roles["RUNTIME_PASSWORD"]
    try:
        provision_first_install(fixture.prepare, keycloak=keycloak, control_roles=control_roles)
    except ValueError as error:
        require("First-install handoff" in str(error), "Unexpected handoff failure")
    else:
        raise AssertionError("Ordered provisioning accepted a missing later-branch credential")
    require(fixture.catalog() == pristine, "Refused write handoff changed persistent state")


def check_native_migration_tls(fixture: Fixture) -> None:
    fixture.prepare("migration-admission")
    pristine = fixture.catalog()
    certificate = fixture.private / "server/server.crt"
    fixture.run(
        "Verify alternate CA bundle trusts the pinned hostname",
        [
            "openssl",
            "verify",
            "-verify_hostname",
            HOST,
            "-CAfile",
            str(fixture.private / "alternate-ca/ca.pem"),
            str(certificate),
        ],
    )
    for trust in ("alternate-ca", "wrong-ca", "missing-ca", "malformed-ca"):
        try:
            fixture.migrate("first-install", trust=trust)
        except ValueError as error:
            require("[CHECKOUT_TRUST]" in str(error), "Unexpected migration CA failure")
        else:
            raise AssertionError(f"Native migration accepted {trust} as reviewed trust")
        require(fixture.catalog() == pristine, "Migration CA refusal changed retained state")

    # A matching digest does not substitute for the native TLS chain check.
    for trust in ("wrong-ca", "malformed-ca"):
        digest = hashlib.sha256((fixture.private / trust / "ca.pem").read_bytes()).hexdigest()
        fixture.migrate(
            "first-install",
            trust=trust,
            reviewed_ca_sha256=digest,
            refusal="Migration connection failed",
        )
        require(fixture.catalog() == pristine, "Native TLS refusal changed retained state")
    approved_certificate = certificate.read_bytes()
    try:
        certificate.write_bytes((fixture.private / "wrong-host.crt").read_bytes())
        fixture.restart()
        fixture.psql("SELECT 1;", user=MIGRATION, refusal="does not match host name")
        fixture.migrate("first-install", refusal="Migration connection failed")
        require(fixture.catalog() == pristine, "Native hostname refusal changed retained state")
    finally:
        certificate.write_bytes(approved_certificate)
        fixture.restart()
    print(
        "Native migration refused mismatched trust, invalid chains and a wrong server name.",
        flush=True,
    )


def check_first_and_repeat(fixture: Fixture) -> None:
    pristine = fixture.catalog()
    for stage, missing in (
        ("keycloak", "PROVISIONING_PASSWORD"),
        ("control-roles", "RUNTIME_PASSWORD"),
    ):
        inputs = fixture.inputs(stage, "first-install")
        inputs.pop(missing)
        fixture.prepare(stage, inputs=inputs, refusal="[CHECKOUT_INPUT]")
        require(fixture.catalog() == pristine, "Missing write input changed persistent state")
    check_incomplete_write_handoff(fixture)
    provision_first_install(
        fixture.prepare,
        keycloak=fixture.inputs("keycloak", "first-install"),
        control_roles=fixture.inputs("control-roles", "first-install"),
    )
    fixture.psql("SELECT 1;", user=KEYCLOAK, refusal="pg_hba.conf rejects connection")
    fixture.psql(
        "SELECT 1;", user=MIGRATION, db="keycloak", refusal="pg_hba.conf rejects connection"
    )
    fixture.psql(
        "SELECT perfeng_preparation.finish_keycloak();",
        user=MIGRATION,
        refusal="permission denied for schema perfeng_preparation",
    )
    fixture.psql(
        "SELECT perfeng_preparation.create_login('perfeng_runtime', 'ignored');",
        user=PROVISIONER,
        refusal="permission denied for function create_login",
    )
    check_quiescence(fixture)
    check_native_migration_tls(fixture)
    fixture.prepare("migration-admission")
    require(fixture.migrate("first-install"), "First install skipped the exact migrator")
    fixture.prepare("migration-admission", refusal="[CHECKOUT_DATABASE]")
    fixture.prepare("qualification")
    fixture.prepare("runtime-grants")
    ledger = "perfeng_control.schema_migrations"
    require(
        fixture.psql(f"SELECT count(*) FROM {ledger};", user=MIGRATION) == "30",
        "Expected exact 30-entry ledger",
    )
    fixture.psql(f"SELECT * FROM {ledger};", user=RUNTIME, refusal="permission denied")
    fixture.psql("SELECT count(*) FROM perfeng_control.runs;", user=RUNTIME)
    fixture.psql(
        "CREATE TABLE perfeng_control.denied (id integer);",
        user=RUNTIME,
        refusal="permission denied",
    )

    def snapshot() -> tuple[str, str]:
        return fixture.catalog(), fixture.dba(f"""
SELECT jsonb_agg(to_jsonb(m) ORDER BY version) FROM {ledger} m;
SELECT jsonb_agg(to_jsonb(n)) FROM pg_namespace n WHERE nspname='perfeng_control';
SELECT jsonb_agg(to_jsonb(c) ORDER BY c.oid) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
 WHERE n.nspname='perfeng_control';
SELECT jsonb_agg(to_jsonb(p) ORDER BY p.oid) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
 WHERE n.nspname='perfeng_control';
""")

    success = snapshot()
    require(
        not fixture.migrate("repeat", trust="missing-ca"), "Repeat invoked the distroless migrator"
    )
    for stage in ("keycloak", "control-roles", "qualification", "runtime-grants"):
        fixture.prepare(stage, "repeat")
    fixture.prepare(
        "keycloak",
        "repeat",
        inputs=fixture.inputs("keycloak", "first-install"),
        refusal="[CHECKOUT_INPUT]",
    )
    require(snapshot() == success, "Repeat changed credentials, catalog identity, ledger or grants")
    for introduce, restore in (
        (
            "GRANT DELETE ON perfeng_control.runs TO perfeng_runtime;",
            "REVOKE DELETE ON perfeng_control.runs FROM perfeng_runtime;",
        ),
        (
            "CREATE FUNCTION perfeng_control.bind_named_checkout() RETURNS int LANGUAGE sql AS 'SELECT 1';",
            "DROP FUNCTION perfeng_control.bind_named_checkout();",
        ),
        (
            "GRANT USAGE ON SEQUENCE perfeng_control.service_access_audit_sequence_seq TO perfeng_runtime;",
            "REVOKE USAGE ON SEQUENCE perfeng_control.service_access_audit_sequence_seq FROM perfeng_runtime;",
        ),
    ):
        fixture.psql(introduce, user=MIGRATION)
        drift = snapshot()
        fixture.prepare("runtime-grants", "repeat", refusal="[CHECKOUT_DATABASE]")
        require(snapshot() == drift, "Repeat repaired drift or wrote grants")
        fixture.psql(restore, user=MIGRATION)
    fixture.dba(
        f"UPDATE {ledger} SET sha256=repeat('0',64) WHERE version='0030_named_checkout_admission.sql';"
    )
    drift = snapshot()
    fixture.prepare("qualification", "repeat", refusal="[CHECKOUT_DATABASE]")
    require(snapshot() == drift, "Repeat repaired migration ledger")
    logs = fixture.check_logs()
    require(
        "Provisioning role creation failed" in logs,
        "Server logs did not exercise the inner DDL refusal",
    )
    for statement in (
        "SELECT perfeng_preparation.start_keycloak($1::text)",
        "SELECT perfeng_preparation.prepare_control_roles($1::text, $2::text)",
    ):
        require(statement in logs, "Missing placeholder-bearing statement in server-log evidence")
    print(
        "Exact distroless migration, ledger and effective grants passed; repeat skipped execution and refused drift.",
        flush=True,
    )
    print(
        "Bound statements and induced inner-DDL refusal emitted no synthetic credentials.",
        flush=True,
    )


def load_pins() -> dict[str, str]:
    selection = json.loads((PREPARATION / "pins.json").read_bytes())
    repositories = {
        "operatorImage": "ghcr.io/cloudnative-pg/cloudnative-pg",
        "postgresqlImage": "ghcr.io/cloudnative-pg/postgresql",
        "controlPlaneImage": "ghcr.io/stanimirivanov/perfeng-control-plane",
    }
    for key, repository in repositories.items():
        require(
            re.fullmatch(
                rf"{re.escape(repository)}(?::[a-z0-9.-]+)?@sha256:[a-f0-9]{{64}}", selection[key]
            )
            is not None,
            f"Expected an immutable {key} image reference",
        )
    for key in ("providerRevision", "controlPlaneRevision"):
        require(
            re.fullmatch(r"[a-f0-9]{40}", selection[key]) is not None, f"Expected immutable {key}"
        )
    return selection


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--images", action="store_true", help="Print the pinned fixture image references"
    )
    mode.add_argument(
        "--execute", action="store_true", help="Run the isolated, staged-image fixture"
    )
    options = parser.parse_args()

    pins = load_pins()
    if options.images:
        print(pins["postgresqlImage"])
        print(pins["controlPlaneImage"])
        return
    print(f"Provider rehearsal revision: {pins['providerRevision']}")
    print(f"PostgreSQL: {pins['postgresqlImage']}")
    print(f"Control Plane: {pins['controlPlaneImage']} (source {pins['controlPlaneRevision']})")
    with tempfile.TemporaryDirectory(prefix="perfeng-cnpg-checkout-") as directory:
        fixture = Fixture(Path(directory), pins)
        failure: BaseException | None = None
        try:
            fixture.start()
            check_bootstrap(fixture)
            check_admission(fixture)
            check_keycloak_handoff(fixture)
            check_first_and_repeat(fixture)
        except BaseException as error:
            failure = error
            raise
        finally:
            diagnostics: list[Exception] = []
            for needed, operation in (
                (fixture.server_started, fixture.check_logs),
                (fixture.endpoint is not None, fixture.cleanup),
            ):
                if needed:
                    try:
                        operation()
                    except Exception as error:
                        diagnostics.append(error)
            if failure is not None:
                for error in diagnostics:
                    failure.add_note(f"Fixture finalization failed: {error}")
            elif diagnostics:
                raise ExceptionGroup("Fixture finalization failed", diagnostics)


if __name__ == "__main__":
    main()
