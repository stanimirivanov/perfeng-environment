"""Observe the pinned checkout's real kind sync and retained PostgreSQL state."""

import argparse
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from scripts.cloudnativepg_sync_manifests import APP, ARGO_NS, PLATFORM_NS, RUN_ID, RUN_INFO
from scripts.cloudnativepg_sync_target import ROOT

HOOKS = (
    "checkout-sql-probe",
    "checkout-keycloak-database",
    "checkout-control-roles",
    "checkout-migration-admission",
    "checkout-migration",
    "checkout-qualification",
    "checkout-runtime-grants",
    "checkout-issuer-discovery",
)
CLUSTER = "perfeng-checkout-db"
KEYCLOAK = "perfeng-cloudnativepg-keycloak"
SNAPSHOT = """
BEGIN READ ONLY;
SELECT md5(string_agg(to_jsonb(r)::text, ',' ORDER BY r.oid))
FROM pg_authid r WHERE rolname LIKE 'perfeng_%' OR rolname='postgres';
SELECT md5(string_agg(to_jsonb(d)::text, ',' ORDER BY d.oid))
FROM pg_database d WHERE datname IN ('perfeng', 'keycloak');
SELECT md5(string_agg(to_jsonb(m)::text, ',' ORDER BY m.version))
FROM perfeng_control.schema_migrations m;
SELECT count(*) FROM perfeng_control.schema_migrations;
SELECT md5(string_agg(concat_ws('|', oid, relname, relowner, relkind, relacl), ',' ORDER BY oid))
FROM pg_class WHERE relnamespace = 'perfeng_control'::regnamespace;
SELECT md5(string_agg(concat_ws('|', oid, proname, proowner, proacl), ',' ORDER BY oid))
FROM pg_proc WHERE pronamespace = 'perfeng_control'::regnamespace;
SELECT pg_get_userbyid(datdba), rolcanlogin, rolcreatedb, rolcreaterole, rolsuper,
       (SELECT rolpassword IS NULL FROM pg_authid WHERE rolname='postgres')
FROM pg_database CROSS JOIN pg_roles
WHERE datname='perfeng' AND rolname='perfeng_checkout_provisioner';
COMMIT;
"""


def require(passed: bool, message: str) -> None:
    if not passed:
        raise ValueError(message)


class Observation:
    def __init__(self, kubeconfig: Path, approval: Path) -> None:
        self.approval = json.loads(approval.read_text(encoding="utf-8"))
        self.run_id = self.approval["runId"]
        declaration = json.loads((ROOT / "targets/cloudnativepg-checkout.json").read_bytes())
        context = f"kind-{declaration['clusterName']}"
        require(
            declaration.get("disposable") is True
            and self.approval.get("context") == context
            and bool(RUN_ID.fullmatch(self.run_id)),
            "Fixture requires the dedicated disposable checkout and an approved run ID",
        )
        self.command = [
            "kubectl",
            "--kubeconfig",
            str(kubeconfig.resolve(strict=True)),
            "--context",
            context,
            "--request-timeout=15s",
        ]
        config = json.loads(self.kube("config", "view", "--minify", "-o", "json"))
        require(
            config["clusters"][0]["cluster"]["server"] == self.approval["apiEndpoint"],
            "Fixture target API endpoint differs",
        )
        identity = self.get("namespace", "kube-system")
        require(identity["metadata"]["uid"] == self.approval["clusterUid"], "Fixture UID differs")
        self.application = self.get("application.argoproj.io", APP, namespace=ARGO_NS)
        require(
            self.application["metadata"]["uid"] == self.approval["applicationUid"],
            "Fixture Application UID differs",
        )

    def kube(self, *args: str, stdin: str | None = None) -> str:
        result = subprocess.run(
            [*self.command, *args],
            text=True,
            input=stdin,
            capture_output=True,
            timeout=30,
            check=False,
        )
        require(result.returncode == 0, "A Kubernetes fixture observation failed")
        return result.stdout

    def get(self, kind: str, name: str, *, namespace: str = PLATFORM_NS) -> dict[str, Any]:
        return json.loads(self.kube("-n", namespace, "get", kind, name, "-o", "json"))

    def workload(self, name: str) -> dict[str, Any]:
        deployment = self.get("deployment", name)
        status = deployment["status"]
        replicas = deployment["spec"]["replicas"]
        require(
            status.get("observedGeneration") == deployment["metadata"]["generation"]
            and status.get("availableReplicas") == replicas
            and status.get("readyReplicas") == replicas,
            f"{name} has not reached full readiness",
        )
        return deployment

    def observe_repeat_availability(self) -> None:
        deadline = time.monotonic() + 420
        while time.monotonic() < deadline:
            for name in (KEYCLOAK, "control-plane"):
                self.workload(name)
            self.application = self.get("application.argoproj.io", APP, namespace=ARGO_NS)
            require(
                self.application["metadata"]["uid"] == self.approval["applicationUid"],
                "The candidate Application changed while observing repeat",
            )
            operation = self.application.get("status", {}).get("operationState", {})
            if not self.application.get("operation") and operation.get("operation", {}).get(
                "info"
            ) == [{"name": RUN_INFO, "value": self.run_id}]:
                self.verify_operation("Succeeded")
                return
            time.sleep(1)
        raise ValueError("The approved repeat did not reach a terminal state in time")

    def verify_operation(self, phase: str) -> None:
        status = self.application["status"]["operationState"]
        require(not self.application.get("operation"), "The Application operation has not cleared")
        require(status["phase"] == phase, f"The expected terminal phase was {phase}")
        require(
            status["operation"]["info"] == [{"name": RUN_INFO, "value": self.run_id}],
            "The live operation differs from the approved run",
        )
        require(
            status["operation"]["sync"]["revisions"]
            == [item["targetRevision"] for item in self.application["spec"]["sources"]],
            "The operation selected different source revisions",
        )

    def verify_sequence(self) -> None:
        self.verify_operation("Succeeded")
        keycloak, control_plane = self.workload(KEYCLOAK), self.workload("control-plane")
        jobs = [self.get("job", name) for name in HOOKS]
        for job in jobs:
            name = job["metadata"]["name"]
            require(job["status"].get("succeeded") == 1, f"{name} did not complete successfully")
            spec = job["spec"]["template"]["spec"]
            require(
                spec.get("automountServiceAccountToken") is False,
                f"{name} has unexpected API credential access",
            )
            logs = self.kube("-n", PLATFORM_NS, "logs", f"job/{name}", "-c", "verify")
            require(
                f"Checkout run {self.run_id}." in logs.splitlines(), f"{name} ran another approval"
            )
        for before, after in zip(jobs, jobs[1:], strict=False):
            require(
                before["status"]["completionTime"] <= after["metadata"]["creationTimestamp"],
                "Observed Jobs ran out of wave order",
            )
        if self.approval["mode"] == "repeat":
            log = self.kube("-n", PLATFORM_NS, "logs", "job/checkout-migration", "-c", "verify")
            require(
                "Checkout native migration skipped on repeat." in log.splitlines(),
                "Repeat did not skip the writer executable",
            )
            require(
                self.kube(
                    "-n",
                    PLATFORM_NS,
                    "get",
                    "secret",
                    "perfeng-checkout-provisioning",
                    "--ignore-not-found",
                    "-o",
                    "name",
                )
                == "",
                "Repeat retained a provisioning credential",
            )
            return
        keycloak_ready = next(
            condition["lastTransitionTime"]
            for condition in keycloak["status"]["conditions"]
            if condition["type"] == "Available" and condition["status"] == "True"
        )
        require(
            jobs[-2]["status"]["completionTime"] <= keycloak["metadata"]["creationTimestamp"]
            and keycloak_ready <= jobs[-1]["metadata"]["creationTimestamp"]
            and jobs[-1]["status"]["completionTime"]
            <= control_plane["metadata"]["creationTimestamp"],
            "Database, Keycloak, issuer and Control Plane readiness were observed out of order",
        )

    def verify_database_refusal(self, hook: str) -> dict[str, Any]:
        self.verify_operation("Failed")
        for name in HOOKS[: HOOKS.index(hook) + 1]:
            job = self.get("job", name)
            condition = "Failed" if name == hook else "Complete"
            require(
                any(
                    item.get("type") == condition and item.get("status") == "True"
                    for item in job.get("status", {}).get("conditions", [])
                ),
                f"The expected {condition} Job result was not observed for {name}",
            )
            logs = self.kube("-n", PLATFORM_NS, "logs", f"job/{name}", "-c", "verify")
            require(
                f"Checkout run {self.run_id}." in logs.splitlines(),
                f"{name} ran another approval",
            )
        for kind, name in [
            *(("job", name) for name in HOOKS[HOOKS.index(hook) + 1 :]),
            ("deployment", KEYCLOAK),
            ("deployment", "control-plane"),
        ]:
            require(
                not self.kube(
                    "-n", PLATFORM_NS, "get", kind, name, "--ignore-not-found", "-o", "name"
                ),
                f"A later checkout resource started after the database refusal: {name}",
            )
        cluster = self.get("cluster.postgresql.cnpg.io", CLUSTER)
        claim = self.get("pvc", cluster["status"]["currentPrimary"])
        volume = self.get("pv", claim["spec"]["volumeName"])
        require(
            volume["spec"]["claimRef"]["uid"] == claim["metadata"]["uid"]
            and volume["spec"]["persistentVolumeReclaimPolicy"] == "Retain",
            "The database refusal did not retain the expected PVC/PV binding",
        )
        return {
            "failedHook": hook,
            "clusterUid": cluster["metadata"]["uid"],
            "pvcUid": claim["metadata"]["uid"],
            "pvUid": volume["metadata"]["uid"],
        }

    def snapshot(self) -> dict[str, Any]:
        cluster = self.get("cluster.postgresql.cnpg.io", CLUSTER)
        primary = cluster["status"]["currentPrimary"]
        require(
            primary.startswith(f"{CLUSTER}-") and primary[len(CLUSTER) + 1 :].isdigit(),
            "Unexpected primary",
        )
        pod = self.get("pod", primary)
        require(
            any(
                owner["uid"] == cluster["metadata"]["uid"]
                for owner in pod["metadata"]["ownerReferences"]
            ),
            "Unexpected database pod owner",
        )
        catalog = self.kube(
            "-n",
            PLATFORM_NS,
            "exec",
            "-i",
            primary,
            "-c",
            "postgres",
            "--",
            "psql",
            "-X",
            "-w",
            "-qAt",
            "-d",
            "perfeng",
            "-v",
            "ON_ERROR_STOP=1",
            stdin=SNAPSHOT,
        ).splitlines()
        require(
            len(catalog) == 7 and catalog[3] == "30" and catalog[6] == "postgres|t|t|f|f|t",
            "Bootstrap ownership, restricted login or exact migration ledger differs",
        )
        claim = self.get("pvc", primary)
        volume = self.get("pv", claim["spec"]["volumeName"])
        require(
            claim["status"]["phase"] == "Bound"
            and claim["spec"]["storageClassName"] == "local-retained"
            and volume["spec"]["persistentVolumeReclaimPolicy"] == "Retain"
            and volume["spec"]["claimRef"]["uid"] == claim["metadata"]["uid"],
            "Database storage is not the expected retained binding",
        )
        return {
            "clusterUid": cluster["metadata"]["uid"],
            "pvcUid": claim["metadata"]["uid"],
            "pvUid": volume["metadata"]["uid"],
            "databaseSnapshotSha256": hashlib.sha256("\n".join(catalog).encode()).hexdigest(),
            "workloads": {
                name: self.workload(name)["metadata"]["uid"] for name in (KEYCLOAK, "control-plane")
            },
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", required=True)
    parser.add_argument("--kubeconfig", required=True, type=Path)
    parser.add_argument("--approval", required=True, type=Path)
    parser.add_argument("--compare-to", type=Path, help="Compare with the first-run snapshot")
    parser.add_argument(
        "--watch-repeat", action="store_true", help="Sample both workloads during repeat"
    )
    parser.add_argument("--failed-database-hook", choices=HOOKS[:-1])
    args = parser.parse_args()
    try:
        observation = Observation(args.kubeconfig, args.approval)
        if args.failed_database_hook:
            require(
                observation.approval["mode"] == "first-install",
                "Refusal probe requires first install",
            )
            print(
                json.dumps(
                    observation.verify_database_refusal(args.failed_database_hook), sort_keys=True
                )
            )
            return 0
        if args.watch_repeat:
            require(observation.approval["mode"] == "repeat", "Availability probe requires repeat")
            observation.observe_repeat_availability()
        observation.verify_sequence()
        snapshot = observation.snapshot()
        if args.compare_to:
            require(
                snapshot == json.loads(args.compare_to.read_text(encoding="utf-8")),
                "Database, storage or workload identity changed during repeat",
            )
        print(json.dumps(snapshot, sort_keys=True))
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        StopIteration,
        subprocess.TimeoutExpired,
    ) as exc:
        print(f"Checkout kind verification refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
