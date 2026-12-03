"""Run the named preparation guide against fixture-owned inputs."""

import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs/named-checkout-preview.md"
LOCK = Path("deployments/checkout-439.json")
DATABASE_STEPS = (
    "keycloak-database",
    "database-roles",
    "migration",
    "schema-qualification",
    "runtime-grants",
)
STEPS = ("configmaps", "bucket", *DATABASE_STEPS, "execution-registry")


def book_blocks(language: str) -> list[str]:
    guide = GUIDE.read_text(encoding="utf-8")
    blocks = re.findall(rf"^```{language}\n(.*?)^```$", guide, flags=re.MULTILINE | re.DOTALL)
    if not blocks:
        raise AssertionError(f"No {language} blocks found in the named checkout guide")
    return blocks


def git(checkout: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(checkout), *args], text=True, timeout=30
    ).strip()


def run_bash(source: str, checkout: Path, **variables: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    for key in (
        "CHECKOUT_KUBECONFIG",
        "CHECKOUT_CONTEXT",
        "CHECKOUT_API_ENDPOINT",
        "CHECKOUT_CLUSTER_UID",
        "CHECKOUT_BINDING",
        "CHECKOUT_SUBSTRATE_EVIDENCE",
        "CHECKOUT_PRIOR_CHECKPOINT",
        "CHECKOUT_FIRST_CHECKPOINT",
        "CHECKOUT_NEXT_CHECKPOINT",
    ):
        env.pop(key, None)
    env.update({"UV_PROJECT_ENVIRONMENT": sys.prefix, "KUBECONFIG": os.devnull, **variables})
    env.pop("BASH_ENV", None)
    # Bash imports exported functions even without profiles, ahead of executables on PATH.
    env = {key: value for key, value in env.items() if not key.startswith("BASH_FUNC_")}
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-e"],
        input=source,
        cwd=checkout,
        env=env,
        text=True,
        capture_output=True,
        timeout=120,
    )


def make_review(output: Path) -> dict[str, list[dict[str, Any]]]:
    revision = git(ROOT, "rev-parse", "HEAD")
    lock_digest = hashlib.sha256((ROOT / LOCK).read_bytes()).hexdigest()
    [renderer] = [block for block in book_blocks("bash") if "render-checkout-preparation" in block]
    result = run_bash(renderer, ROOT, ENV_REVISION=revision, CHECKOUT_REVIEW_DIR=str(output))
    paths = sorted(output.glob("*.yaml"))
    if result.returncode:
        diagnostics = "\n".join(path.read_text(encoding="utf-8") for path in paths)
        raise AssertionError(f"Named preparation renderer failed: {result.stderr}{diagnostics}")
    if {path.stem for path in paths} != set(STEPS):
        raise AssertionError("Named preparation guide did not render all eight expected files")
    rendered = {
        path.stem: list(yaml.safe_load_all(path.read_text(encoding="utf-8"))) for path in paths
    }
    for step, documents in rendered.items():
        for document in documents:
            annotations = document["metadata"]["annotations"]
            if (
                annotations["perfeng.io/environment-revision"] != revision
                or annotations["perfeng.io/deployment-lock-sha256"] != lock_digest
            ):
                raise AssertionError(
                    f"Rendered {step} does not record the tested revision and lock"
                )
    return rendered
