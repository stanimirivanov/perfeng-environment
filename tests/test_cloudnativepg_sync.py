"""Exercise the CloudNativePG checkout operator command."""

import subprocess
import sys
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
REVISION = "8f378af097451e25d83b6f22bf0586315a041540"
APPLICATION = "perfeng-cloudnativepg-checkout"


class CloudNativePGSyncTest(unittest.TestCase):
    def test_preview_renders_only_the_bound_candidate_and_scoped_roles(self):
        result = subprocess.run(
            [sys.executable, "-m", "scripts.cloudnativepg_sync", "render", "--revision", REVISION],
            cwd=ROOT,
            capture_output=True,
            check=True,
            timeout=10,
        )
        documents = {item["kind"]: item for item in yaml.safe_load_all(result.stdout)}
        app = documents["Application"]
        self.assertEqual(app["metadata"]["name"], APPLICATION)
        self.assertEqual(app["metadata"]["namespace"], "argocd")
        self.assertEqual(
            [item["targetRevision"] for item in app["spec"]["sources"]],
            [
                REVISION,
                REVISION,
                "8678185529e58226663d6d253b19c9423fed6e4e",
                "8678185529e58226663d6d253b19c9423fed6e4e",
            ],
        )
        self.assertNotIn("syncPolicy", app["spec"])
        roles = documents["AppProject"]["spec"]["roles"]
        self.assertEqual(
            [policy for role in roles for policy in role["policies"]],
            [
                f"p, proj:{APPLICATION}:launcher, applications, get, {APPLICATION}/{APPLICATION}, allow",
                f"p, proj:{APPLICATION}:launcher, applications, sync, {APPLICATION}/{APPLICATION}, allow",
                f"p, proj:{APPLICATION}:observer, applications, get, {APPLICATION}/{APPLICATION}, allow",
            ],
        )
        self.assertEqual(documents["ValidatingAdmissionPolicy"]["spec"]["failurePolicy"], "Fail")
        self.assertEqual(
            documents["ValidatingAdmissionPolicyBinding"]["spec"]["validationActions"], ["Deny"]
        )
