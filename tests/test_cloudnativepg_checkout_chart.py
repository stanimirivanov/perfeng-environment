"""Check the candidate's ordered resources at the Helm renderer boundary."""

import shutil
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CHART = ROOT / "gitops/environments/cloudnativepg-checkout"


@unittest.skipUnless(shutil.which("helm"), "Helm is required to render the candidate")
class CandidateChartTests(unittest.TestCase):
    def test_database_and_issuer_gate_the_pinned_deployments(self) -> None:
        result = subprocess.run(
            ["helm", "template", "perfeng-cloudnativepg-checkout", str(CHART)],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        manifests = list(yaml.safe_load_all(result.stdout))
        resources = {
            resource["metadata"]["name"]: resource
            for resource in manifests
            if resource and resource["kind"] in {"Cluster", "Job", "Deployment"}
        }
        expected_order = [
            "perfeng-checkout-db",
            "checkout-keycloak-database",
            "checkout-control-roles",
            "checkout-migration-admission",
            "checkout-migration",
            "checkout-qualification",
            "checkout-runtime-grants",
            "perfeng-cloudnativepg-keycloak",
            "checkout-issuer-discovery",
        ]
        waves = [
            int(resources[name]["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"])
            for name in expected_order
        ]
        self.assertEqual(waves, sorted(set(waves)))
        self.assertLess(waves[-1], 0)
        cluster = resources["perfeng-checkout-db"]["spec"]
        self.assertEqual(cluster["storage"]["storageClass"], "local-retained")
        self.assertFalse(cluster["enableSuperuserAccess"])
        for name in expected_order[1:-2] + expected_order[-1:]:
            job = resources[name]
            self.assertEqual(job["metadata"]["annotations"]["argocd.argoproj.io/hook"], "Sync")
            self.assertEqual(job["spec"]["backoffLimit"], 0)
            self.assertFalse(job["spec"]["template"]["spec"]["automountServiceAccountToken"])
        for job in (item for item in resources.values() if item["kind"] == "Job"):
            name = job["metadata"]["name"]
            volumes = job["spec"]["template"]["spec"]["volumes"]
            provisioner = [
                volume
                for volume in volumes
                if volume.get("secret", {}).get("secretName") == "perfeng-checkout-provisioning"
            ]
            self.assertEqual(
                bool(provisioner), name in {"checkout-keycloak-database", "checkout-control-roles"}
            )
        keycloak_volumes = resources["perfeng-cloudnativepg-keycloak"]["spec"]["template"]["spec"][
            "volumes"
        ]
        realm = next(volume["secret"] for volume in keycloak_volumes if volume["name"] == "realm")
        self.assertEqual(
            realm["items"], [{"key": "checkout-realm.json", "path": "perfeng-realm.json"}]
        )
