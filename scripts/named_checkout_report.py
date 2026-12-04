"""Verify the original named Console report against its scoped claims and policy."""

import hashlib
import json
import re
from pathlib import Path

from .control_plane_release import SHA256, revision_reader
from .kubernetes_acceptance.schemas import Schemas
from .kubernetes_benchmark_contract import REPOSITORY, document, finite_float, invalid_number
from .workspace import unique_object

MAX_REPORT_BYTES = 16 * 1024 * 1024
UUID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
RUN_ID = re.compile(r"perf-[0-9]{8}-[0-9]{6}-[0-9a-f]{8}")
CLAIM_FIELDS = {"id", "runId", "kind", "format", "sha256", "sizeBytes", "mediaType"}
CONTRACT_REVISION = "badd9206a88a48042dda54a25c6e362088d23858"
REPORT = "schemas/analysis/v1/analysis-result.schema.json"
POLICY = "schemas/policy/v1/performance-policy.schema.json"
METRIC = {"name": "api.http.duration", "statistic": "p95", "unit": "ms"}


def load_schemas(root: Path) -> Schemas:
    """Resolve the reviewed 0.13.0 schema closure from immutable local Git objects."""
    read = revision_reader(root, REPOSITORY, CONTRACT_REVISION)
    manifest = document(read("contracts.json"))
    if manifest["version"] != "0.13.0":
        raise ValueError("Checkout contracts release version mismatch")
    return Schemas(
        {item["schema"]: document(read(item["schema"])) for item in manifest["contracts"]}
    )


def registrations(run_id: str, observations: dict) -> tuple[dict, dict]:
    claims = observations.get("artifacts")
    if set(observations) != {"artifacts"} or not isinstance(claims, list):
        raise ValueError("Missing authenticated artifact registrations")
    ids = set()
    reports, candidates = [], []
    for item in claims:
        if not isinstance(item, dict):
            raise ValueError("Malformed authenticated artifact registration")
        is_report = item.get("format") == "analysis-result/v1"
        if set(item) != CLAIM_FIELDS | ({"downloadable"} if is_report else set()):
            raise ValueError("Malformed or unexpected Console artifact projection")
        identity = item["id"]
        if (
            item["runId"] != run_id
            or not isinstance(identity, str)
            or not UUID.fullmatch(identity)
            or identity in ids
            or type(item["sizeBytes"]) is not int
            or item["sizeBytes"] < 0
            or not isinstance(item["sha256"], str)
            or not SHA256.fullmatch(item["sha256"])
        ):
            raise ValueError("Malformed or foreign artifact registration")
        ids.add(identity)
        if is_report or item["format"] == "normalized-result/v1":
            if (
                item["kind"] != "normalized"
                or item["mediaType"] != "application/json"
                or item["sizeBytes"] < 1
            ):
                raise ValueError("Invalid report or candidate registration")
            (reports if is_report else candidates).append(item)
    if len(reports) != 1 or len(candidates) != 1:
        raise ValueError("Expected exactly one report and one candidate registration")
    claim = reports[0]
    if claim["downloadable"] is not True or claim["sizeBytes"] > MAX_REPORT_BYTES:
        raise ValueError("Authenticated report is unavailable or exceeds its size bound")
    return claim, candidates[0]


def verify(
    content: bytes,
    claim: dict,
    candidate: dict,
    request: dict,
    entry: dict,
    policy: dict,
    schemas: Schemas,
) -> dict:
    """Return a single-Run checkout observation only for verified original report bytes."""
    if len(content) != claim["sizeBytes"] or hashlib.sha256(content).hexdigest() != claim["sha256"]:
        raise ValueError("Report bytes differ from the authenticated size or SHA-256")
    try:
        report = json.loads(
            content.decode("utf-8"),
            object_pairs_hook=unique_object,
            parse_float=finite_float,
            parse_constant=invalid_number,
        )
    except (ValueError, RecursionError):
        raise ValueError("Report bytes are not a valid UTF-8 JSON document") from None
    schemas.validate(REPORT, report)
    run_id = claim["runId"]
    if (
        report["runId"] != run_id
        or report["testId"] != entry["testId"]
        or report["contractsVersion"] != entry["contractsVersion"]
        or report["producer"] != entry["reportProducer"]
        or report["candidateArtifact"]
        != {**candidate, "uri": f"s3://perfeng-artifacts/runs/{run_id}/normalized-result.json"}
        or report["policy"] != {**request["policy"], "mode": policy["spec"]["mode"]}
        or report["blocking"] is not False
    ):
        raise ValueError("Report Run, producer, candidate registration or selected policy differs")
    rules = {rule["id"]: rule for rule in policy["spec"]["rules"]}
    outcomes = {item["ruleId"]: item for item in report["evaluations"]}
    if (
        len(rules) != len(policy["spec"]["rules"])
        or len(outcomes) != len(report["evaluations"])
        or rules.keys() != outcomes.keys()
    ):
        raise ValueError("Report must account for every selected policy rule exactly once")
    if report["referenceArtifacts"]:
        raise ValueError(
            "Checkout report claims baseline evidence outside this single-Run observation"
        )
    for rule_id, rule in rules.items():
        _check_evaluation(rule, outcomes[rule_id])
    rule = rules.get("checkout-latency", {})
    if rule.get("metric") != METRIC or set(rule.get("slo", {})) != {"max"}:
        raise ValueError("Missing selected checkout p95 maximum rule")
    evaluation = outcomes[rule["id"]]
    slo = evaluation["slo"]
    observation = {
        "verdict": {"PASS": "MET", "FAIL": "EXCEEDED"}.get(slo["status"], "UNRESOLVED"),
        "ruleId": rule["id"],
        "metric": rule["metric"],
        "quality": evaluation["quality"]["status"],
        "slo": slo["status"],
        "p95Ms": slo.get("value"),
        "maxMs": rule["slo"]["max"],
    }
    if observation["verdict"] == "UNRESOLVED":
        observation["qualityReasons"] = evaluation["quality"]["reasons"]
        observation["sloReasons"] = slo["reasons"]
    return observation


def _check_evaluation(rule: dict, evaluation: dict) -> None:
    if evaluation["metric"] != rule["metric"]:
        raise ValueError("A rule evaluation differs from its policy metric selector")
    quality, slo, regression = (evaluation[key] for key in ("quality", "slo", "regression"))
    if any(
        section["status"] != "PASS" and not section["reasons"]
        for section in (quality, slo, regression)
    ):
        raise ValueError("Non-passing outcomes must record their reasons")
    expected_regression = "INCONCLUSIVE" if "regression" in rule else "NOT_EVALUATED"
    if regression["status"] != expected_regression or set(regression) != {"status", "reasons"}:
        raise ValueError("Report claims baseline evidence outside the selected checkout policy")
    if quality["status"] == "PASS":
        required = rule.get("quality", {})
        if (
            "minSamples" in required
            and quality.get("samples", 0) < required["minSamples"]
            or "maxCv" in required
            and quality.get("cv", float("inf")) > required["maxCv"]
        ):
            raise ValueError("Quality PASS contradicts selected sampling or variability bounds")
    bounds = rule.get("slo")
    if bounds is None:
        if slo["status"] != "NOT_EVALUATED":
            raise ValueError("Rule without an SLO claims an SLO evaluation")
    elif quality["status"] == "PASS":
        if slo["status"] not in {"PASS", "FAIL"}:
            raise ValueError("Passing measurement lacks the configured SLO outcome")
        value = slo["value"]
        if rule["metric"] == METRIC and value < 0:
            raise ValueError("Checkout latency must be non-negative")
        inside = bounds.get("min", float("-inf")) <= value <= bounds.get("max", float("inf"))
        if (slo["status"] == "PASS") != inside:
            raise ValueError("SLO status contradicts the measured value or selected bounds")
    elif slo["status"] != "INCONCLUSIVE":
        raise ValueError("Unsuitable measurement quality cannot yield a decisive SLO outcome")
