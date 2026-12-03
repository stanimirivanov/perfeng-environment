"""Serialize approved sync attempts and retain sanitized terminal observations."""

import base64
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from scripts.cloudnativepg_sync_manifests import (
    APP,
    ARGO_NS,
    PLATFORM_NS,
    RUN_ANNOTATION,
    RUN_ID,
    RUN_INFO,
    TERMINAL_PHASES,
    application_spec,
    deployment_lock,
)
from scripts.cloudnativepg_sync_target import (
    DATABASE_CLUSTER,
    KEYCLOAK,
    Argo,
    Target,
    complete,
    matches,
    private_bytes,
    require,
    resource,
)
from scripts.contracts_inspect import json_data
from scripts.contracts_materialize import owned_store
from scripts.control_plane_maintenance import SELECTOR as CONTROL_PLANE_SELECTOR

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
UTC_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
SAFE_JOB_RESULT = {"Succeeded", "Failed", "Error", "Running", "Pending", "Terminating"}
JOB_REFUSALS = (
    "CHECKOUT_APPROVAL",
    "CHECKOUT_MODE",
    "CHECKOUT_TRUST",
    "CHECKOUT_INPUT",
    "CHECKOUT_DATABASE",
    "CHECKOUT_MIGRATION",
    "CHECKOUT_ISSUER",
)


def operation_run(operation: object) -> str | None:
    if not isinstance(operation, dict):
        return None
    info = operation.get("info")
    if isinstance(info, list) and len(info) == 1 and isinstance(info[0], dict):
        item = info[0]
        if item.get("name") == RUN_INFO and matches(RUN_ID, item.get("value")):
            return item["value"]
    return None


def operation_state(app: dict[str, Any]) -> dict[str, Any]:
    status = app.get("status")
    if status is None:
        return {}
    if not isinstance(status, dict):
        raise ValueError("Malformed Application status")
    state = status.get("operationState")
    if state is None:
        return {}
    if not isinstance(state, dict):
        raise ValueError("Malformed Application operation state")
    return state


def selection(target: Target) -> dict[str, Any]:
    binding = target.binding
    fields = (
        "revision",
        "deploymentLockSha256",
        "providerProfileSha256",
        "registration",
        "clusterName",
        "context",
        "apiEndpoint",
        "clusterUid",
        "applicationUid",
        "caSha256",
        "issuerCaSha256",
    )
    return {key: binding[key] for key in fields if key in binding} | {
        "application": {"namespace": ARGO_NS, "name": APP, "project": APP},
    }


def verify_quiescence(target: Target) -> None:
    """Reject any earlier candidate workload, hook or retained storage before first install."""
    for kind, names in (
        ("clusters.postgresql.cnpg.io", (DATABASE_CLUSTER,)),
        ("deployment", (KEYCLOAK, "control-plane")),
        ("job", HOOKS),
    ):
        for name in names:
            require(
                not target.get(PLATFORM_NS, kind, name, optional=True),
                "First install requires an absent candidate Cluster, workload and hook inventory",
            )
    require(
        not inventory(target, PLATFORM_NS, "replicasets,pods", "-l", CONTROL_PLANE_SELECTOR),
        "First install requires absence of retained Control Plane ReplicaSets and Pods",
    )
    require(
        not candidate_storage(target, PLATFORM_NS, "pvc")
        and not candidate_storage(target, "", "pv"),
        "First install requires absence of retained candidate storage",
    )


def inventory(target: Target, namespace: str, kind: str, *options: str) -> list[dict[str, Any]]:
    values = json_data(target.kubectl(namespace, "get", kind, *options, "-o", "json"))
    if not isinstance(values, dict) or not isinstance(values.get("items"), list):
        raise ValueError(f"Unexpected live inventory for {kind}")
    items = values["items"]
    require(all(isinstance(item, dict) for item in items), f"Invalid live inventory for {kind}")
    return items


def candidate_storage(target: Target, namespace: str, kind: str) -> list[dict[str, Any]]:
    return [
        item
        for item in inventory(target, namespace, kind)
        if item.get("metadata", {}).get("labels", {}).get("cnpg.io/cluster") == DATABASE_CLUSTER
        or item.get("metadata", {}).get("name", "").startswith(f"{DATABASE_CLUSTER}-")
        or (item.get("spec", {}).get("claimRef") or {})
        .get("name", "")
        .startswith(f"{DATABASE_CLUSTER}-")
    ]


def storage_identity(target: Target) -> dict[str, str]:
    """Bind the CloudNativePG Cluster and its exact owned PVC/PV without changing them."""
    lock, _ = deployment_lock()
    selected = lock["database"]
    database = target.get(PLATFORM_NS, "clusters.postgresql.cnpg.io", DATABASE_CLUSTER)
    owner = resource(database, "Cluster", DATABASE_CLUSTER, PLATFORM_NS)
    state = database["status"]
    name = state.get("currentPrimary")
    require(
        isinstance(name, str)
        and re.fullmatch(rf"{DATABASE_CLUSTER}-[1-9][0-9]*", name)
        and state.get("readyInstances") == 1
        and database["spec"].get("imageName") == selected["image"]
        and database["spec"].get("storage", {}).get("storageClass") == selected["storageClass"],
        "Candidate database is not ready on the reviewed image and storage class",
    )
    pod = target.get(PLATFORM_NS, "pod", name)
    pod_owner = resource(pod, "Pod", name, PLATFORM_NS)
    claim = target.get(PLATFORM_NS, "pvc", name)
    claim_owner = resource(claim, "PersistentVolumeClaim", name, PLATFORM_NS)
    require(
        all(
            any(
                ref.get("uid") == owner["uid"]
                and ref.get("kind") == "Cluster"
                and ref.get("name") == DATABASE_CLUSTER
                for ref in metadata.get("ownerReferences", [])
            )
            for metadata in (pod_owner, claim_owner)
        )
        and any(
            mount.get("persistentVolumeClaim", {}).get("claimName") == name
            for mount in pod["spec"].get("volumes", [])
        )
        and claim["status"].get("phase") == "Bound"
        and claim["spec"].get("storageClassName") == selected["storageClass"],
        "Candidate primary and bound claim do not match the live CloudNativePG Cluster",
    )
    return {
        "cluster": DATABASE_CLUSTER,
        "clusterUid": owner["uid"],
        "claim": name,
        "claimUid": claim_owner["uid"],
    } | volume_identity(target, claim, selected["storageClass"])


def volume_identity(
    target: Target, claim: dict[str, Any], storage_class: str, *, optional: bool = False
) -> dict[str, str]:
    volume_name = claim["spec"].get("volumeName")
    if optional and volume_name is None and claim.get("status", {}).get("phase") != "Bound":
        return {}
    require(
        isinstance(volume_name, str) and re.fullmatch(r"[a-z0-9-]{1,253}", volume_name),
        "Unexpected retained volume name",
    )
    volume = target.get("", "pv", volume_name, optional=optional)
    if optional and not volume:
        return {}
    volume_owner = resource(volume, "PersistentVolume", volume_name)
    claim_owner = claim["metadata"]
    linked = volume["spec"].get("claimRef", {})
    require(
        linked.get("name") == claim_owner["name"]
        and linked.get("namespace") == PLATFORM_NS
        and linked.get("uid") == claim_owner["uid"]
        and volume["spec"].get("persistentVolumeReclaimPolicy") == "Retain"
        and volume["spec"].get("storageClassName") == storage_class
        and (optional or volume["status"].get("phase") == "Bound"),
        "Retained volume does not bind to the exact candidate claim",
    )
    return {"volume": volume_name, "volumeUid": volume_owner["uid"]}


def failed_install_storage(target: Target) -> dict[str, str] | None:
    """Observe retained identities from a refused install, even before primary readiness."""
    database = target.get(
        PLATFORM_NS, "clusters.postgresql.cnpg.io", DATABASE_CLUSTER, optional=True
    )
    claims = candidate_storage(target, PLATFORM_NS, "pvc")
    if not database:
        require(
            not claims and not candidate_storage(target, "", "pv"),
            "Retained candidate storage has no live CloudNativePG Cluster",
        )
        return None
    lock, _ = deployment_lock()
    selected = lock["database"]
    owner = resource(database, "Cluster", DATABASE_CLUSTER, PLATFORM_NS)
    require(
        database["spec"].get("imageName") == selected["image"]
        and database["spec"].get("storage", {}).get("storageClass") == selected["storageClass"]
        and len(claims) <= 1,
        "Unexpected database selection or claim inventory after the refused install",
    )
    identity = {"cluster": DATABASE_CLUSTER, "clusterUid": owner["uid"]}
    if not claims:
        return identity
    claim = claims[0]
    name = claim["metadata"].get("name")
    require(
        matches(re.compile(rf"{DATABASE_CLUSTER}-[1-9][0-9]*"), name),
        "Unexpected candidate claim name",
    )
    claim_owner = resource(claim, "PersistentVolumeClaim", name, PLATFORM_NS)
    require(
        claim["spec"].get("storageClassName") == selected["storageClass"]
        and any(
            ref.get("uid") == owner["uid"]
            and ref.get("kind") == "Cluster"
            and ref.get("name") == DATABASE_CLUSTER
            for ref in claim_owner.get("ownerReferences", [])
        ),
        "Retained candidate claim lacks the exact CloudNativePG owner and storage class",
    )
    return (
        identity
        | {
            "claim": name,
            "claimUid": claim_owner["uid"],
        }
        | volume_identity(target, claim, selected["storageClass"], optional=True)
    )


def ready_workloads(target: Target) -> dict[str, dict[str, str]]:
    """Observe the two selected images ready on the current deployment generations."""
    lock, _ = deployment_lock()
    control_plane = application_spec(target.binding["revision"])["sources"][2]["helm"][
        "valuesObject"
    ]["image"]
    workloads = {}
    for name, image in ((KEYCLOAK, lock["keycloakImage"]), ("control-plane", control_plane)):
        deployment = target.get(PLATFORM_NS, "deployment", name)
        metadata = resource(deployment, "Deployment", name, PLATFORM_NS)
        spec, status = deployment["spec"], deployment["status"]
        replicas = spec.get("replicas")
        require(
            type(replicas) is int
            and replicas > 0
            and all(
                status.get(field) == replicas
                for field in (
                    "availableReplicas",
                    "readyReplicas",
                    "updatedReplicas",
                )
            )
            and status.get("observedGeneration") == metadata["generation"]
            and image
            in {container["image"] for container in spec["template"]["spec"]["containers"]}
            and matches(UTC_TIMESTAMP, metadata.get("creationTimestamp")),
            f"Selected Deployment {name} has not reached readiness",
        )
        workloads[name] = {"uid": metadata["uid"], "createdAt": metadata["creationTimestamp"]}
    return workloads


def job_evidence(target: Target, state: dict[str, Any], run_id: str) -> list[dict[str, Any]]:
    """Keep only fixed names, matching run markers, and attributable Job outcomes."""
    resources = (state.get("syncResult") or {}).get("resources", [])
    observations = []
    for name in HOOKS:
        results = [
            item
            for item in resources
            if item.get("kind") == "Job"
            and item.get("name") == name
            and item.get("namespace") == PLATFORM_NS
            and item.get("hookType") == "Sync"
        ]
        if len(results) != 1 or results[0].get("hookPhase") not in SAFE_JOB_RESULT:
            continue
        result = results[0]["hookPhase"]
        job = target.get(PLATFORM_NS, "job", name, optional=True)
        if not job:
            continue
        metadata = resource(job, "Job", name, PLATFORM_NS)
        observation = {"name": name, "phase": result, "uid": metadata["uid"]}
        ended = job.get("status", {}).get("completionTime")
        if matches(UTC_TIMESTAMP, ended):
            observation["completedAt"] = ended
        try:
            logs = target.kubectl(PLATFORM_NS, "logs", f"job/{name}", "--all-containers=true")
        except ValueError:
            logs = b""
        lines = logs.decode("utf-8", errors="replace").splitlines()
        observation["matchedRun"] = f"Checkout run {run_id}." in lines
        if result == "Succeeded":
            require(complete(job), f"Argo result and live completion differ for {name}")
            if name == "checkout-issuer-discovery":
                observation["verifiedIssuer"] = "Checkout issuer verified." in lines
        else:
            observation["logRefusals"] = [
                code
                for code in JOB_REFUSALS
                if any(line.startswith(f"[{code}] ") for line in lines)
            ]
        observations.append(observation)
    return observations


def write_record(path: Path, record: dict[str, Any]) -> None:
    """Persist complete records across interruption, keeping all attempted run IDs."""
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = stream.name
            stream.write((json.dumps(record, sort_keys=True) + "\n").encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def read_record(store: Path, run_id: str) -> dict[str, Any]:
    require(matches(RUN_ID, run_id), "Invalid retained run identity")
    # owned_store already anchors this path beneath a checked, locked directory fd.
    value = json_data(private_bytes(store / f"{run_id}.json", anchored=True))
    require(
        isinstance(value, dict)
        and value.get("schemaVersion") == 1
        and value.get("runId") == run_id,
        "Invalid retained checkout run record",
    )
    return value


def handoff_run(value: dict[str, Any]) -> str:
    try:
        run_id = base64.b64decode(value["data"]["run-id"], validate=True).decode("ascii")
        require(
            value["metadata"]["annotations"][RUN_ANNOTATION] == run_id,
            "Checkout handoff run ID does not match admission approval",
        )
        return run_id
    except (ValueError, KeyError, TypeError):
        raise ValueError("Invalid recorded checkout handoff run ID") from None


def review_database(target: Target, path: Path | None, storage: dict[str, str] | None) -> None:
    binding = target.binding
    if binding["priorRunId"] is None:
        require(path is None, "A fresh checkout cannot reuse another attempt's database review")
        return
    if path is None:
        raise ValueError("A fresh approval after a terminal run requires a private DBA review")
    raw = private_bytes(path)
    require(
        hashlib.sha256(raw).hexdigest() == binding["databaseReviewSha256"],
        "DBA review does not match the freshly approved bytes",
    )
    require(
        json_data(raw)
        == {
            "schemaVersion": 1,
            "priorRunId": binding["priorRunId"],
            "clusterUid": binding["clusterUid"],
            "applicationUid": binding["applicationUid"],
            "decision": "confirm-absence" if storage is None else "verify-repeat",
            "storage": storage,
        },
        "DBA review does not bind the same operation, database state and target",
    )


def launch(
    target: Target, argo: Argo, state_directory: Path, database_review: Path | None = None
) -> str:
    """Stage a single approved attempt and submit only the manual Argo full-sync request."""
    binding = target.binding
    run_id = binding["runId"]
    prior = binding["priorRunId"]
    with owned_store(state_directory) as store:
        require(not store.stat().st_mode & 0o077, "Checkout evidence directory must be private")
        attempt = store / f"{run_id}.json"
        pending = [
            read_record(store, record.stem)
            for record in store.glob("*.json")
            if matches(RUN_ID, record.stem)
        ]
        require(
            not any(value.get("phase") == "Pending" for value in pending),
            "A pending checkout attempt requires reconciliation before any new launch",
        )
        require(not attempt.exists(), "This approved checkout run ID has already been used")
        app = target.application()
        argo_app = argo.application()
        target.check_application(argo_app)
        state = operation_state(app)
        require(
            not app.get("operation")
            and not argo_app.get("operation")
            and state.get("phase") not in {"Running", "Terminating"},
            "A candidate operation remains active",
        )
        handoff = target.handoff()
        require(
            handoff_run(handoff) == (prior or "idle"),
            "The live private handoff belongs to a different attempt; reconcile it first",
        )
        selected = selection(target)
        if prior is not None:
            previous = read_record(store, prior)
            require(
                previous.get("selection") == selected
                and previous.get("phase") in TERMINAL_PHASES
                and previous.get("phase") == state.get("phase")
                and operation_run(state.get("operation") or {}) == prior,
                "The approved prior attempt lacks matching terminal evidence",
            )
        else:
            require(not state.get("operation"), "The live Application has a prior operation")
        target.verify_admission()
        target.external_prerequisites()
        retained: dict[str, str] | None = None
        workloads: dict[str, dict[str, str]] | None = None
        if binding["mode"] == "first-install":
            verify_quiescence(target)
        else:
            retained_success = read_record(store, binding["successfulRunId"])
            retained = storage_identity(target)
            require(
                retained_success.get("selection") == selected
                and retained_success.get("phase") == "Succeeded"
                and retained_success.get("storage") == retained,
                "Repeat requires matching retained success for this selection and storage",
            )
            workloads = ready_workloads(target)
        review_database(target, database_review, retained)
        record = {
            "schemaVersion": 1,
            "runId": run_id,
            "mode": binding["mode"],
            "phase": "Pending",
            "selection": selected,
            "storage": retained,
            "workloads": workloads,
            "priorRunId": prior,
            "databaseReviewSha256": binding.get("databaseReviewSha256"),
        }
        write_record(attempt, record)
        target.stage(handoff, record)
        try:
            response = argo.submit(run_id)
            target.check_application(response)
            operation = (
                response.get("operation") or operation_state(response).get("operation") or {}
            )
            require(operation_run(operation) == run_id, "Unexpected submitted operation")
        except ValueError:
            raise ValueError(
                f"Run {run_id} submission is uncertain. Reconcile against the live Application."
            ) from None
        return run_id


def reconcile(target: Target, state_directory: Path) -> str:
    """Reconcile a recorded attempt only against its exact live Argo operation."""
    run_id = target.binding["runId"]
    with owned_store(state_directory) as store:
        require(not store.stat().st_mode & 0o077, "Checkout evidence directory must be private")
        stored = read_record(store, run_id)
        require(stored.get("selection") == selection(target), "Pending run selection differs")
        app = target.application()
        state = operation_state(app)
        live = app.get("operation") or {}
        if live:
            require(operation_run(live) == run_id, "A different live checkout operation is active")
            return "Pending"
        require(
            operation_run(state.get("operation") or {}) == run_id,
            "Submission remains uncertain; no matching live operation or terminal result exists",
        )
        phase = state.get("phase")
        if phase not in TERMINAL_PHASES:
            return "Pending"
        if stored.get("phase") != "Pending":
            require(stored.get("phase") == phase, "Retained terminal outcome differs")
            return phase
        require(
            matches(UTC_TIMESTAMP, state.get("startedAt"))
            and matches(UTC_TIMESTAMP, state.get("finishedAt")),
            "Missing authoritative operation timestamps",
        )
        evidence = stored | {
            "phase": phase,
            "startedAt": state["startedAt"],
            "finishedAt": state["finishedAt"],
            "jobs": job_evidence(target, state, run_id),
        }
        if phase == "Succeeded":
            jobs = evidence["jobs"]
            require(
                len(jobs) == len(HOOKS)
                and all(
                    item["phase"] == "Succeeded"
                    and item["matchedRun"] is True
                    and "completedAt" in item
                    for item in jobs
                )
                and jobs[-1]["verifiedIssuer"] is True,
                "Retained success requires verified Job outcomes and issuer discovery",
            )
            evidence["storage"] = storage_identity(target)
            evidence["workloads"] = ready_workloads(target)
            if stored["mode"] == "repeat":
                require(
                    evidence["storage"] == stored["storage"]
                    and evidence["workloads"] == stored["workloads"],
                    "Changed candidate storage or workload identity during repeat",
                )
            else:
                workloads = evidence["workloads"]
                require(
                    max(item["completedAt"] for item in jobs[:-1])
                    <= workloads[KEYCLOAK]["createdAt"]
                    <= jobs[-1]["completedAt"]
                    <= workloads["control-plane"]["createdAt"],
                    "Workload observations do not follow the reviewed Job waves",
                )
        elif stored["mode"] == "first-install":
            evidence["storage"] = failed_install_storage(target)
        write_record(store / f"{run_id}.json", evidence)
        return phase
