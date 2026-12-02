"""Run the named preparation Jobs against disposable PostgreSQL on Linux AMD64."""

import argparse
import ipaddress
import json
import os
import re
import secrets
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml

from scripts.cluster import command_deadline, verify_local_docker
from tests.named_checkout_book import DATABASE_STEPS, LOCK, ROOT, book_blocks, git, make_review

GRAPH = Path("gitops/environments/checkout-439")
HOST = "postgres.perf-platform.svc.cluster.local"
WRONG_HOST = "wrong.perf-platform.svc.cluster.local"
CA_MAP = "perfeng-checkout-439-postgres-ca"
TRUST = "/etc/perfeng/postgres-trust"
KEYCLOAK = "perfeng_checkout_keycloak"
ROLE_NAMES = ("postgres", "perfeng_migration", "perfeng_runtime", KEYCLOAK)
PSQL_OPTIONS = "-X -w -qAt -v ON_ERROR_STOP=1".split()
TLS_REFUSALS = (
    ("wrong-ca", HOST, False, "certificate verify failed"),
    ("missing-ca", HOST, False, 'ca.pem" does not exist'),
    ("invalid-ca", HOST, False, "could not read root certificate file"),
    ("approved", WRONG_HOST, False, "does not match host name"),
    ("approved", HOST, True, "pg_hba.conf rejects connection"),
)
POSTGRES_START = """
install -o postgres -g postgres -m 0600 /fixture/server.key /tmp/server.key
install -o postgres -g postgres -m 0644 /fixture/server.crt /tmp/server.crt
install -o postgres -g postgres -m 0644 /fixture/pg_hba.conf /tmp/pg_hba.conf
install -o postgres -g postgres -m 0600 /fixture/initial.password /tmp/initial.password
exec /usr/local/bin/docker-entrypoint.sh postgres -c ssl=on -c ssl_min_protocol_version=TLSv1.2 \
  -c ssl_cert_file=/tmp/server.crt -c ssl_key_file=/tmp/server.key -c hba_file=/tmp/pg_hba.conf \
  -c log_statement=all
"""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


class DatabaseFixture:
    def __init__(self, private: Path):
        review = private / "review"
        review.mkdir()
        documents = make_review(review)
        self.jobs = {step: documents[step][0]["spec"] for step in DATABASE_STEPS}
        [configmap] = documents["configmaps"]
        self.configmap = configmap
        self.docker_checked = False
        self.private = private
        self.label = f"perfeng.named-checkout-fixture={uuid4().hex}"
        self.passwords = {role: secrets.token_urlsafe(24) for role in (*ROLE_NAMES, "alternate")}
        self.secret_inputs = {
            "perfeng-postgres-auth": {"password": self.passwords["postgres"]},
            "perfeng-control-plane-database": {
                "migration-password": self.passwords["perfeng_migration"],
                "runtime-password": self.passwords["perfeng_runtime"],
            },
            "perfeng-checkout-439-keycloak-db": {"password": self.passwords[KEYCLOAK]},
        }
        app = yaml.safe_load(
            (ROOT / GRAPH / "postgres-application.yaml").read_text(encoding="utf-8")
        )
        chart = app["spec"]["sources"][0]
        postgres = yaml.safe_load(
            git(ROOT, "show", f"{chart['targetRevision']}:{chart['path']}/values.yaml")
        )
        self.postgres = postgres["image"]
        self.control = json.loads((ROOT / LOCK).read_text(encoding="utf-8"))["controlPlane"]
        self.migrator = self.control["image"]
        for step in DATABASE_STEPS:
            _, container = self.container(step)
            expected = self.migrator if step == "migration" else self.postgres
            require(container["image"] == expected, f"Unexpected image for {step}")
            require(
                bool(re.fullmatch(r"[\w./:-]+@sha256:[a-f0-9]{64}", expected)),
                "Expected an immutable image reference",
            )

    def run(
        self,
        description: str,
        *argv: str,
        env: dict[str, str] | None = None,
        input_text: str | None = None,
        timeout: int = 30,
        refusal: str = "",
    ) -> str:
        try:
            result = subprocess.run(
                argv, env=env, input=input_text, text=True, capture_output=True, timeout=timeout
            )
        except subprocess.TimeoutExpired:
            raise AssertionError(f"{description} exceeded {timeout} seconds") from None
        output = result.stdout + result.stderr
        require(
            not any(password in output for password in self.passwords.values()),
            f"{description} exposed a synthetic password",
        )
        if refusal:
            require(
                result.returncode not in {0, 125, 126, 127} and refusal in output,
                f"{description} failed to demonstrate the expected refusal ({refusal})",
            )
        else:
            require(
                result.returncode == 0,
                f"{description} failed (exit {result.returncode}): {result.stderr.strip()}",
            )
        return result.stdout.strip()

    def make_tls(self) -> Path:
        server = self.private / "server"
        server.mkdir(mode=0o700)
        # These bind mounts contain public data read by the rendered non-root clients.
        for name in ("approved", "wrong-ca", "missing-ca", "invalid-ca"):
            trust = self.private / name
            trust.mkdir()
            trust.chmod(0o755)
        for name in ("approved", "wrong-ca"):
            trust = self.private / name
            self.run(
                "Create a disposable certificate authority",
                *"openssl req -x509 -newkey rsa:2048 -noenc -days 1".split(),
                "-subj",
                f"/CN=Named checkout fixture {name}",
                "-keyout",
                str(self.private / f"{name}.key"),
                "-out",
                str(trust / "ca.pem"),
            )
            (trust / "ca.pem").chmod(0o644)
        invalid = self.private / "invalid-ca" / "ca.pem"
        invalid.write_text("invalid PEM\n", encoding="utf-8")
        invalid.chmod(0o644)
        request = self.private / "server.csr"
        extensions = self.private / "server.ext"
        extensions.write_text(f"subjectAltName=DNS:{HOST}\n", encoding="utf-8")
        self.run(
            "Create a disposable server key and request",
            *"openssl req -new -newkey rsa:2048 -noenc".split(),
            "-subj",
            "/CN=Named checkout fixture server",
            "-keyout",
            str(server / "server.key"),
            "-out",
            str(request),
        )
        self.run(
            "Sign the disposable PostgreSQL certificate",
            *"openssl x509 -req -days 1 -CAcreateserial".split(),
            "-in",
            str(request),
            "-CA",
            str(self.private / "approved/ca.pem"),
            "-CAkey",
            str(self.private / "approved.key"),
            "-extfile",
            str(extensions),
            "-out",
            str(server / "server.crt"),
        )
        (server / "initial.password").write_text(self.passwords["postgres"], encoding="utf-8")
        (server / "initial.password").chmod(0o600)
        return server

    def start(self) -> None:
        with command_deadline(30):
            verify_local_docker()
        self.docker_checked = True
        for image in (self.postgres, self.migrator):
            platform = self.run(
                f"Inspect staged image {image}",
                *"docker image inspect --format".split(),
                "{{.Os}}/{{.Architecture}}",
                image,
            )
            require(platform == "linux/amd64", f"Stage {image} for Linux AMD64")
        server = self.make_tls()
        self.network = self.run(
            "Create the internal fixture network",
            *"docker network create --driver bridge --internal --label".split(),
            self.label,
            self.label.split("=")[1],
        )
        network = json.loads(
            self.run(
                "Inspect the internal fixture network", "docker", "network", "inspect", self.network
            )
        )[0]
        require(network["Internal"] is True, "Fixture PostgreSQL requires an internal network")
        [subnet] = [
            item["Subnet"]
            for item in network["IPAM"]["Config"]
            if ipaddress.ip_network(item["Subnet"]).version == 4
        ]
        access, _ = yaml.safe_load_all(
            (ROOT / GRAPH / "sources/postgres/access.yaml").read_text(encoding="utf-8")
        )
        # Only the client subnet differs from the reviewed Kubernetes HBA.
        hba = access["data"]["pg_hba.conf"].replace("10.244.0.0/16", subnet)
        (server / "pg_hba.conf").write_text(hba, encoding="utf-8")
        self.server = self.run(
            "Start fixture PostgreSQL",
            *self.container_run(),
            "--detach",
            "--network-alias",
            HOST,
            "--network-alias",
            WRONG_HOST,
            *"--tmpfs /tmp:rw,mode=1777 --tmpfs /var/lib/postgresql/data:rw,mode=0700".split(),
            "--mount",
            self.mount(server, "/fixture"),
            *"--env POSTGRES_DB=perfeng --env POSTGRES_PASSWORD_FILE=/tmp/initial.password --entrypoint /bin/sh".split(),
            self.postgres,
            "-eu",
            "-c",
            POSTGRES_START,
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            ready = subprocess.run(
                [
                    "docker",
                    "exec",
                    self.server,
                    *"pg_isready -h 127.0.0.1 -U postgres -d perfeng".split(),
                ],
                capture_output=True,
                timeout=5,
            )
            if ready.returncode == 0:
                return
            time.sleep(0.25)
        raise AssertionError("Fixture PostgreSQL was not ready within 30 seconds")

    def cleanup(self) -> None:
        containers = self.run(
            "List fixture containers",
            *"docker ps --all --quiet --filter".split(),
            f"label={self.label}",
        ).split()
        networks = self.run(
            "List fixture networks",
            *"docker network ls --quiet --filter".split(),
            f"label={self.label}",
        ).split()
        if containers:
            self.run(
                "Remove fixture containers", "docker", "rm", "--force", "--volumes", *containers
            )
        if networks:
            self.run("Remove fixture internal network", "docker", "network", "rm", *networks)

    def container_run(self) -> list[str]:
        return [
            *"docker run --pull=never --platform linux/amd64".split(),
            "--label",
            self.label,
            "--network",
            self.network,
        ]

    def client(self) -> list[str]:
        return [
            *self.container_run(),
            "--rm",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
        ]

    @staticmethod
    def mount(source: Path, destination: str) -> str:
        return f"type=bind,src={source},dst={destination},readonly"

    def sql(
        self,
        sql: str,
        *,
        role: str = "postgres",
        db: str = "perfeng",
        refusal: str = "",
        hostname: str = HOST,
        sslmode: str = "verify-full",
        trust: str = "approved",
    ) -> str:
        env = {
            "PGHOST": hostname,
            "PGPORT": "5432",
            "PGUSER": role,
            "PGDATABASE": db,
            "PGPASSWORD": self.passwords[role],
            "PGSSLMODE": sslmode,
            "PGSSLROOTCERT": f"{TRUST}/ca.pem",
            "PGREQUIREAUTH": "scram-sha-256",
            "PGGSSENCMODE": "disable",
            "PGSSLMINPROTOCOLVERSION": "TLSv1.2",
            "PGCONNECT_TIMEOUT": "5",
            "PGOPTIONS": "-c statement_timeout=10000",
        }
        flags = [part for key in env for part in ("--env", key)]
        return self.run(
            f"Query fixture {db} as {role} ({trust}, {hostname}, {sslmode})",
            *self.client(),
            *"--interactive --user 999:999 --mount".split(),
            self.mount(self.private / trust, TRUST),
            *flags,
            "--entrypoint",
            "psql",
            self.postgres,
            *PSQL_OPTIONS,
            env={**os.environ, **env},
            input_text=sql,
            refusal=refusal,
        )

    def keycloak_schema(self, sql: str) -> str:
        # The reviewed HBA permits DBA access to this database only through its local peer route.
        return self.run(
            "Query the fixture Keycloak schema as the DBA",
            *"docker exec -i --user postgres".split(),
            self.server,
            "psql",
            *PSQL_OPTIONS,
            "-d",
            "keycloak",
            input_text=sql,
        )

    def container(self, step: str) -> tuple[dict[str, Any], dict[str, Any]]:
        pod = self.jobs[step]["template"]["spec"]
        [container] = pod["containers"]
        return pod, container

    def job(
        self,
        step: str,
        *,
        trust: str = "approved",
        host: str = HOST,
        plaintext: bool = False,
        bad_password: bool = False,
        refusal: str = "",
    ) -> None:
        pod, container = self.container(step)
        user = pod["securityContext"]
        cmd = [*self.client(), "--user", f"{user['runAsUser']}:{user['runAsGroup']}"]
        env = {}
        for entry in container["env"]:
            if "value" in entry:
                env[entry["name"]] = entry["value"]
            else:
                secret = entry["valueFrom"]["secretKeyRef"]
                env[entry["name"]] = self.secret_inputs[secret["name"]][secret["key"]]
        if bad_password:
            env["KEYCLOAK_PASSWORD"] = self.passwords["alternate"]
        if host != HOST or plaintext:
            if step == "migration":
                url = env["PERFENG_DATABASE_URL"].replace(HOST, host)
                env["PERFENG_DATABASE_URL"] = (
                    url.replace("sslmode=verify-full", "sslmode=disable") if plaintext else url
                )
            else:
                env["PGHOST"] = host
                if plaintext:
                    env["PGSSLMODE"] = "disable"
        for name in env:
            cmd.extend(("--env", name))
        volumes = {volume["name"]: volume for volume in pod["volumes"]}
        for mount in container["volumeMounts"]:
            volume = volumes[mount["name"]]["configMap"]
            require(mount["readOnly"] is True, f"Unexpected writable input for {step}")
            if volume["name"] == CA_MAP:
                require(
                    volume["items"] == [{"key": "ca.pem", "path": "ca.pem"}],
                    "The rendered Job must request ca.pem",
                )
                source = self.private / trust
            else:
                require(
                    volume["name"] == self.configmap["metadata"]["name"],
                    f"Unknown rendered input for {step}",
                )
                source = self.private / step
                source.mkdir(exist_ok=True)
                source.chmod(0o755)
                for item in volume["items"]:
                    name = item["path"]
                    require(
                        name == Path(name).name and name not in {".", ".."},
                        f"Unexpected mount file in {step}",
                    )
                    path = source / name
                    path.write_text(self.configmap["data"][item["key"]], encoding="utf-8")
                    path.chmod(0o644)
            cmd.extend(("--mount", self.mount(source, mount["mountPath"])))
        entrypoint, *prefix = container["command"]
        self.run(
            f"Run rendered {step} ({trust}, {host}, plaintext={plaintext})",
            *cmd,
            "--entrypoint",
            entrypoint,
            container["image"],
            *prefix,
            *container.get("args", []),
            env={**os.environ, **env},
            timeout=self.jobs[step]["activeDeadlineSeconds"],
            refusal=refusal,
        )


def check_tls[T](
    fixture: DatabaseFixture, step: str, refusal: str, observe: Callable[[], T]
) -> None:
    retained = observe()
    for trust, host, plaintext, _ in TLS_REFUSALS:
        fixture.job(step, trust=trust, host=host, plaintext=plaintext, refusal=refusal)
        require(
            observe() == retained,
            f"{step} changed retained state on a TLS refusal ({trust}, {host}, plaintext={plaintext})",
        )


def check_keycloak(fixture: DatabaseFixture) -> None:
    def state() -> tuple[str, str, str]:
        role = fixture.sql(f"""
            SELECT to_jsonb(r), shobj_description(r.oid, 'pg_authid')
            FROM pg_authid r WHERE rolname='{KEYCLOAK}';
        """)
        database = fixture.sql("""
            SELECT oid, datdba::regrole, datacl, datallowconn, datistemplate, datconnlimit,
                   shobj_description(oid, 'pg_database') FROM pg_database WHERE datname='keycloak';
        """)
        schema = (
            fixture.keycloak_schema(
                "SELECT oid, nspowner::regrole, nspacl FROM pg_namespace WHERE nspname='public';"
            )
            if database
            else ""
        )
        return role, database, schema

    require(state() == ("", "", ""), "The Keycloak login and database must start absent")
    check_tls(fixture, "keycloak-database", "[KEYCLOAK_DATABASE]", state)
    fixture.job("keycloak-database")
    initial = state()
    require(
        bool(initial[0]) and f"|{KEYCLOAK}|" in initial[1] and "|pg_database_owner|" in initial[2],
        "Keycloak database and schema must have the approved owners",
    )
    require(
        fixture.sql(
            """
        SELECT has_schema_privilege(current_user,'public','CREATE'), has_schema_privilege(current_user,'public','USAGE'),
               NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
        FROM pg_roles WHERE rolname=current_user;
        """,
            role=KEYCLOAK,
            db="keycloak",
        )
        == "t|t|t",
        "Unexpected Keycloak runtime authority",
    )
    fixture.sql("SELECT 1;", role=KEYCLOAK, refusal="pg_hba.conf rejects connection")
    fixture.job("keycloak-database")
    require(state() == initial, "Keycloak exact repeat changed credentials or ownership")

    def refuse(label: str, diagnostic: str, *, bad_password: bool = False) -> None:
        before = state()
        fixture.job("keycloak-database", refusal=diagnostic, bad_password=bad_password)
        require(state() == before, f"Refused Keycloak repeat changed {label} state")

    refuse("password mismatch", "[KEYCLOAK_LOGIN]", bad_password=True)
    fixture.sql(f"ALTER ROLE {KEYCLOAK} CREATEDB;")
    refuse("overprivileged role", "[KEYCLOAK_OWNERSHIP]")
    fixture.sql(f"ALTER ROLE {KEYCLOAK} NOCREATEDB;")

    fixture.sql("ALTER DATABASE keycloak OWNER TO postgres;")
    refuse("foreign database owner", "[KEYCLOAK_OWNERSHIP]")
    fixture.sql(f"ALTER DATABASE keycloak OWNER TO {KEYCLOAK};")

    fixture.keycloak_schema(
        f"ALTER SCHEMA public OWNER TO postgres; GRANT CREATE ON SCHEMA public TO {KEYCLOAK};"
    )
    refuse("foreign schema owner", "[KEYCLOAK_LOGIN]")
    fixture.sql("DROP DATABASE keycloak;")
    refuse("role-only partial state", "[KEYCLOAK_OWNERSHIP]")
    print(
        "Keycloak TLS refusal, first creation, exact repeat, and preserved conflicting states passed.",
        flush=True,
    )


def check_control_plane(fixture: DatabaseFixture) -> None:
    require(
        fixture.sql("""
        SELECT count(*) FROM pg_roles WHERE rolname IN ('perfeng_migration','perfeng_runtime');
        """)
        == "0",
        "The Control Plane logins must start absent",
    )

    def provisioning_state() -> str:
        return fixture.sql("""
            SELECT to_jsonb(r) FROM pg_authid r WHERE rolname IN ('perfeng_migration','perfeng_runtime') ORDER BY rolname;
            SELECT datdba, datacl FROM pg_database WHERE datname=current_database();
            SELECT nspowner, nspacl FROM pg_namespace WHERE nspname='public';
        """)

    check_tls(fixture, "database-roles", "[DATABASE_ROLES]", provisioning_state)
    fixture.job("database-roles")
    provisioned = provisioning_state()
    fixture.job("database-roles")
    require(
        provisioning_state() == provisioned, "Database roles repeat changed credentials or grants"
    )
    [probe] = book_blocks("sql")
    check_tls(fixture, "migration", "Migration connection failed", lambda: fixture.sql(probe))
    require(fixture.sql(probe) == "schema-absent", "DBA probe did not prove the schema was absent")
    fixture.job("migration")
    require(fixture.sql(probe) == "", "DBA probe did not observe the migrated schema")
    migration = "perfeng_migration"
    ledger = "perfeng_control.schema_migrations"
    condition = "version='0030_named_checkout_admission.sql'"

    # The rendered SQL Jobs redact libpq errors. Confirm that each input reaches
    # its intended refusal with the same migration identity and client image.
    for trust, host, plaintext, refusal in TLS_REFUSALS:
        fixture.sql(
            "SELECT 1;",
            role=migration,
            hostname=host,
            sslmode="disable" if plaintext else "verify-full",
            trust=trust,
            refusal=refusal,
        )

    def ledger_state() -> str:
        return fixture.sql(f"SELECT to_jsonb(m) FROM {ledger} m ORDER BY version;", role=migration)

    check_tls(fixture, "schema-qualification", "[SCHEMA-QUALIFICATION]", ledger_state)
    qualified = ledger_state()
    fixture.job("schema-qualification")
    require(ledger_state() == qualified, "Read-only qualification changed the migration ledger")
    expected = fixture.sql(f"SELECT sha256 FROM {ledger} WHERE {condition};", role=migration)
    require(
        bool(re.fullmatch(r"[0-9a-f]{64}", expected)),
        "Selected named admission migration missing from ledger",
    )
    fixture.sql(f"UPDATE {ledger} SET sha256=repeat('0',64) WHERE {condition};", role=migration)
    corrupted = ledger_state()
    fixture.job("schema-qualification", refusal="[SCHEMA-QUALIFICATION]")
    require(
        ledger_state() == corrupted,
        "The refused qualification altered the migration ledger",
    )
    fixture.sql(f"UPDATE {ledger} SET sha256='{expected}' WHERE {condition};", role=migration)
    require(ledger_state() == qualified, "Failed to restore the tested migration ledger")
    fixture.job("schema-qualification")

    def grants_state() -> str:
        return fixture.sql("""
            SELECT oid, nspacl FROM pg_namespace WHERE nspname='perfeng_control';
            SELECT c.oid, c.relacl FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='perfeng_control' ORDER BY c.oid;
            SELECT p.oid, p.proacl FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
            WHERE n.nspname='perfeng_control' ORDER BY p.oid;
        """)

    check_tls(fixture, "runtime-grants", "[RUNTIME-GRANTS]", grants_state)
    fixture.job("runtime-grants")
    runtime = "perfeng_runtime"
    require(
        fixture.sql(
            """
        SELECT has_schema_privilege(current_user,'perfeng_control','USAGE'),
               has_table_privilege(current_user,'perfeng_control.runs','INSERT'),
               has_table_privilege(current_user,'perfeng_control.runs','UPDATE'),
               has_table_privilege(current_user,'perfeng_control.runs','DELETE'),
               has_schema_privilege(current_user,'perfeng_control','CREATE'),
               has_function_privilege(current_user,
                   'perfeng_control.bind_named_checkout(text,text,text,text,text,text,text,text)','EXECUTE'),
               has_function_privilege(current_user,
                   'perfeng_control.set_service_grant(text,text,text,text,text,boolean,text)','EXECUTE');
        """,
            role=runtime,
        )
        == "t|t|t|f|f|t|f",
        "Runtime authority differs from the approved grants",
    )
    require(
        fixture.sql(
            """
        SELECT name
        FROM (VALUES ('identity_delegations'), ('identity_enrollments'), ('run_services'),
                     ('service_grants')) AS tables(name)
        WHERE has_table_privilege(current_user, 'perfeng_control.' || name, 'SELECT')
          AND NOT has_table_privilege(current_user, 'perfeng_control.' || name,
              'INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER, MAINTAIN, SELECT WITH GRANT OPTION')
        ORDER BY name;
        """,
            role=runtime,
        ).splitlines()
        == ["identity_delegations", "identity_enrollments", "run_services", "service_grants"],
        "Expected SELECT-only runtime access to the named access and identity tables",
    )
    fixture.sql("SELECT count(*) FROM perfeng_control.runs;", role=runtime)
    fixture.sql(f"SELECT version FROM {ledger};", role=runtime, refusal="permission denied")
    print(
        "Control Plane TLS refusals, exact migration ledger qualification, and runtime grants passed.",
        flush=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--images", action="store_true", help="Print the two verified digest references for staging"
    )
    options = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="perfeng-named-preparation-") as temporary:
        fixture = DatabaseFixture(Path(temporary))
        if options.images:
            print(fixture.postgres)
            print(fixture.migrator)
            return
        failure: BaseException | None = None
        try:
            print(f"Environment revision: {git(ROOT, 'rev-parse', 'HEAD')}", flush=True)
            print(
                f"Deployment Lock SHA-256: {fixture.configmap['metadata']['annotations']['perfeng.io/deployment-lock-sha256']}",
                flush=True,
            )
            print(f"PostgreSQL: {fixture.postgres}", flush=True)
            print(
                f"Control Plane: {fixture.migrator} (source {fixture.control['sourceRevision']})",
                flush=True,
            )
            fixture.start()
            require(
                fixture.sql("SELECT 1;", hostname=WRONG_HOST, sslmode="verify-ca") == "1",
                "The hostname refusal must test a reachable TLS server with a trusted certificate",
            )
            check_keycloak(fixture)
            check_control_plane(fixture)
        except BaseException as error:
            failure = error
            raise
        finally:
            diagnostics = []
            try:
                if hasattr(fixture, "server"):
                    fixture.run(
                        "Check PostgreSQL server logs for synthetic secrets",
                        "docker",
                        "logs",
                        fixture.server,
                    )
            except Exception as error:
                diagnostics.append(error)
            try:
                if fixture.docker_checked:
                    fixture.cleanup()
            except Exception as error:
                diagnostics.append(error)
            if failure is not None:
                for error in diagnostics:
                    failure.add_note(f"Fixture finalization failed: {error}")
            elif diagnostics:
                raise ExceptionGroup("Fixture finalization failed", diagnostics)


if __name__ == "__main__":
    main()
