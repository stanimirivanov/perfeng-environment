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

    def test_bad_approval_refuses_before_mutation(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            private = Path(directory)
            approval = private / "approval.json"
            approval.write_text('{"schemaVersion": 1, "mode": "first-install"}')
            approval.chmod(0o600)
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "scripts.cloudnativepg_sync",
                    "launch",
                    "--execute",
                    "--approval",
                    str(approval),
                    "--state-dir",
                    str(private),
                    "--kubeconfig",
                    str(private / "config"),
                    "--provider-binding",
                    str(private / "provider.json"),
                    "--argo-token-file",
                    str(private / "token"),
                    "--argo-ca-file",
                    str(private / "ca.pem"),
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("Invalid private checkout approval", result.stderr)
            self.assertEqual(list(private.iterdir()), [approval])

    def test_an_uncertain_submission_is_persisted_and_never_automatically_retried(self):
        import json
        import tempfile
        from unittest.mock import Mock

        from scripts.cloudnativepg_sync_lifecycle import launch

        run_id = "4" * 32
        target = Mock()
        target.binding = {
            "runId": run_id,
            "mode": "first-install",
            "revision": REVISION,
            "clusterUid": "f6888c6e-2e0c-4a6d-85fd-55248d80eb21",
            "applicationUid": "546e78c2-f9d4-4524-8ace-040120b84a97",
            "deploymentLockSha256": "a" * 64,
            "providerProfileSha256": "b" * 64,
            "priorRunId": None,
        }
        target.application.return_value = {"status": {}}
        target.handoff.return_value = {
            "data": {"run-id": "aWRsZQ=="},
            "metadata": {"annotations": {"perfeng.io/run-id": "idle"}},
        }
        target.get.return_value = {}
        target.kubectl.return_value = b'{"items": []}'
        argo = Mock()
        argo.application.return_value = {"status": {}}
        with tempfile.TemporaryDirectory() as directory:
            journal = Path(directory)
            attempt = journal / f"{run_id}.json"

            def lose_response(_run_id):
                self.assertEqual(json.loads(attempt.read_bytes())["phase"], "Pending")
                raise ValueError("vendor response contains private material")

            argo.submit.side_effect = lose_response
            with self.assertRaisesRegex(ValueError, "submission is uncertain"):
                launch(target, argo, journal)
            self.assertEqual(json.loads(attempt.read_bytes())["phase"], "Pending")
            self.assertNotIn(b"private material", attempt.read_bytes())
            with self.assertRaisesRegex(ValueError, "pending"):
                launch(target, argo, journal)
            argo.submit.assert_called_once_with(run_id)
