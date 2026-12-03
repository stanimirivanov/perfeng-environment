"""Render the candidate's pinned Argo CD and native admission resources."""

import hashlib
import json
import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
APP = "perfeng-cloudnativepg-checkout"
ARGO_API_VERSION = "argoproj.io/v1alpha1"
ARGO_NS = "argocd"
PLATFORM_NS = "perf-platform"
APPROVAL = "perfeng-checkout-approval"
RUN_INFO = "perfeng-run-id"
RUN_ANNOTATION = "perfeng.io/run-id"
LAUNCHER = f"proj:{APP}:launcher"
ARGO_SERVER = "system:serviceaccount:argocd:argocd-server"
ARGO_CONTROLLER = "system:serviceaccount:argocd:argocd-application-controller"
ENVIRONMENT_REPO = "https://github.com/stanimirivanov/perfeng-environment.git"
LOCK_PATH = ROOT / "deployments/cloudnativepg-checkout.json"
REVISION = re.compile(r"[0-9a-f]{40}")
RUN_ID = re.compile(r"[0-9a-f]{32}")
TERMINAL_PHASES = ["Succeeded", "Failed", "Error"]


def deployment_lock() -> tuple[dict[str, Any], str]:
    """Read the exact candidate lock and verify its retained workload input."""
    raw = LOCK_PATH.read_bytes()
    lock = json.loads(raw)
    source = lock["controlPlaneSelection"]
    if source["path"] != "deployments/checkout-439.json":
        raise ValueError("Unexpected Control Plane deployment selection")
    path = ROOT / source["path"]
    if hashlib.sha256(path.read_bytes()).hexdigest() != source["sha256"]:
        raise ValueError("Retained Control Plane deployment input differs from candidate lock")
    return lock, hashlib.sha256(raw).hexdigest()


def application_spec(revision: str) -> dict[str, Any]:
    """Select the candidate sources and preserve the reviewed workload pins."""
    if not REVISION.fullmatch(revision):
        raise ValueError("Environment selection requires a full immutable Git revision")
    deployment_lock()
    retained = json.loads((ROOT / "deployments/checkout-439.json").read_bytes())
    original = yaml.safe_load(
        (ROOT / "gitops/environments/checkout-439/control-plane-application.yaml").read_bytes()
    )
    chart, package = original["spec"]["sources"]
    release = retained["deployment"]
    values = chart["helm"]["valuesObject"]
    if (
        any(
            item["targetRevision"] != release["revision"]
            or item["repoURL"] != release["repository"]
            for item in (chart, package)
        )
        or chart["path"] != release["chart"]["path"]
        or package["path"] != release["runtimePackage"]["path"]
        or values["image"] != retained["controlPlane"]["image"]
    ):
        raise ValueError("Control Plane Application sources differ from the Deployment Lock")
    values.update(
        postgresTrustConfigMap="perfeng-cloudnativepg-postgres-ca",
        namedCheckoutSecret="perfeng-cloudnativepg-named-admission",
    )
    return {
        "project": APP,
        "sources": [
            {
                "repoURL": ENVIRONMENT_REPO,
                "targetRevision": revision,
                "path": path,
            }
            for path in (
                "gitops/environments/cloudnativepg-checkout",
                "gitops/environments/checkout-439/preparation",
            )
        ]
        + [chart, package],
        "destination": {
            "server": "https://kubernetes.default.svc",
            "namespace": PLATFORM_NS,
        },
    }


def _cel_literal(value: Any) -> str:
    # CEL checks every collection's element types before evaluating dyn().
    if isinstance(value, dict):
        entries = (f"{json.dumps(key)}: dyn({_cel_literal(item)})" for key, item in value.items())
        return "{" + ", ".join(entries) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(f"dyn({_cel_literal(item)})" for item in value) + "]"
    return json.dumps(value)


def admission_policies(app_spec: dict[str, Any]) -> list[dict[str, Any]]:
    """Allow only the reviewed Application and the reserved full-sync operation."""
    name = f"{APP}.perfeng.io"
    revisions = [source["targetRevision"] for source in app_spec["sources"]]
    conditions = [
        f"request.namespace == {json.dumps(ARGO_NS)}",
        f"object.metadata.name == {json.dumps(APP)}",
    ]
    validation = [
        (
            f"dyn(object.spec) == {_cel_literal(app_spec)}",
            "The CloudNativePG checkout Application must use the exact reviewed sources and spec.",
        ),
        (
            "!variables.clearing || "
            f"(request.userInfo.username == {json.dumps(ARGO_CONTROLLER)} && "
            "has(object.status.operationState) && "
            f"object.status.operationState.phase in {json.dumps(TERMINAL_PHASES)} && "
            "dyn(object.status.operationState.operation) == dyn(oldObject.operation))",
            "Only the application controller may clear the matching terminal operation.",
        ),
        (
            "!variables.submitting || (oldObject != null && !has(oldObject.operation) && "
            f"request.userInfo.username == {json.dumps(ARGO_SERVER)} && "
            f"object.operation.initiatedBy.username == {json.dumps(LAUNCHER)} && "
            "!has(object.operation.initiatedBy.automated) && "
            "(!has(object.operation.retry) || dyn(object.operation.retry) == {}) && "
            "size(object.operation.info) == 1 && "
            f"object.operation.info[0].name == {json.dumps(RUN_INFO)} && "
            r'object.operation.info[0].value.matches("^[0-9a-f]{32}$") && '
            "(!has(oldObject.status) || !has(oldObject.status.operationState) || "
            "!has(oldObject.status.operationState.operation.info) || "
            "!oldObject.status.operationState.operation.info.exists(i, "
            f"i.name == {json.dumps(RUN_INFO)} && i.value == object.operation.info[0].value)))",
            "A new CloudNativePG checkout sync requires the reserved launcher and a new run ID.",
        ),
        (
            "!variables.submitting || "
            f'dyn(object.operation.sync) == {{"revisions": dyn({json.dumps(revisions)}), '
            '"sources": dyn(object.spec.sources), "syncStrategy": dyn({"hook": {}})}',
            "CloudNativePG checkout sync requires an exact pinned full sync with hooks and no options.",
        ),
    ]
    rules = {
        "matchPolicy": "Equivalent",
        "namespaceSelector": {},
        "objectSelector": {},
        "resourceRules": [
            {
                "apiGroups": ["argoproj.io"],
                "apiVersions": ["v1alpha1"],
                "operations": ["CREATE", "UPDATE"],
                "resources": ["applications", "applications/status"],
                "scope": "Namespaced",
            },
        ],
    }
    variables = [
        {
            "name": "submitting",
            "expression": "has(object.operation) && "
            "(oldObject == null || !has(oldObject.operation) || "
            "object.operation != oldObject.operation)",
        },
        {
            "name": "clearing",
            "expression": "oldObject != null && has(oldObject.operation) && !has(object.operation)",
        },
    ]

    def policy(
        policy_name: str,
        checks: list[tuple[str, str]],
        *,
        approval_required: bool = False,
    ) -> list[dict[str, Any]]:
        spec: dict[str, Any] = {
            "failurePolicy": "Fail",
            "matchConstraints": rules,
            "matchConditions": [
                {"name": f"candidate-{index}", "expression": expression}
                for index, expression in enumerate(conditions)
            ],
            "variables": variables,
            "validations": [{"expression": expr, "message": message} for expr, message in checks],
        }
        binding: dict[str, Any] = {"policyName": policy_name, "validationActions": ["Deny"]}
        if approval_required:
            spec["paramKind"] = {"apiVersion": "v1", "kind": "Secret"}
            # Match conditions are evaluated before the validation expressions.
            spec["matchConditions"].append(
                {
                    "name": "new-operation",
                    "expression": variables[0]["expression"],
                }
            )
            binding["paramRef"] = {
                "name": APPROVAL,
                "namespace": PLATFORM_NS,
                "parameterNotFoundAction": "Deny",
            }
        return [
            {
                "apiVersion": "admissionregistration.k8s.io/v1",
                "kind": "ValidatingAdmissionPolicy",
                "metadata": {"name": policy_name},
                "spec": spec,
            },
            {
                "apiVersion": "admissionregistration.k8s.io/v1",
                "kind": "ValidatingAdmissionPolicyBinding",
                "metadata": {"name": policy_name},
                "spec": binding,
            },
        ]

    return policy(name, validation) + policy(
        f"{APP}-approval.perfeng.io",
        [
            (
                "has(params.metadata.annotations) && "
                f"{json.dumps(RUN_ANNOTATION)} in params.metadata.annotations && "
                f"params.metadata.annotations[{json.dumps(RUN_ANNOTATION)}] "
                "== object.operation.info[0].value",
                "The approved checkout handoff must name this exact run ID.",
            )
        ],
        approval_required=True,
    )


def render(revision: str) -> list[dict[str, Any]]:
    """Render a manual Application, scoped role policies and admission resources offline."""
    app_spec = application_spec(revision)
    target = f"{APP}/{APP}"
    project_roles = [
        {
            "name": role,
            "policies": [
                f"p, proj:{APP}:{role}, applications, {action}, {target}, allow"
                for action in actions
            ],
        }
        for role, actions in (("launcher", ("get", "sync")), ("observer", ("get",)))
    ]
    metadata = {
        "name": APP,
        "namespace": ARGO_NS,
        "labels": {"app.kubernetes.io/managed-by": "perfeng-environment"},
    }
    return [
        {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {
                "name": APPROVAL,
                "namespace": PLATFORM_NS,
                "annotations": {RUN_ANNOTATION: "idle"},
                "labels": {"app.kubernetes.io/managed-by": "perfeng-foundation"},
            },
            "type": "Opaque",
            "data": {"run-id": "aWRsZQ=="},
        },
        {
            "apiVersion": ARGO_API_VERSION,
            "kind": "AppProject",
            "metadata": metadata,
            "spec": {
                "sourceRepos": list(
                    dict.fromkeys(source["repoURL"] for source in app_spec["sources"])
                ),
                "destinations": [
                    app_spec["destination"],
                    app_spec["destination"] | {"namespace": "perf-generators"},
                ],
                "namespaceResourceWhitelist": [
                    {"group": group, "kind": kind}
                    for group, kinds in (
                        ("", ("ConfigMap", "Service", "ServiceAccount")),
                        ("apps", ("Deployment",)),
                        ("batch", ("Job",)),
                        ("networking.k8s.io", ("NetworkPolicy",)),
                        ("rbac.authorization.k8s.io", ("Role", "RoleBinding")),
                        ("postgresql.cnpg.io", ("Cluster",)),
                    )
                    for kind in kinds
                ],
                "roles": project_roles,
            },
        },
        *admission_policies(app_spec),
        {
            "apiVersion": ARGO_API_VERSION,
            "kind": "Application",
            "metadata": metadata,
            "spec": app_spec,
        },
    ]
