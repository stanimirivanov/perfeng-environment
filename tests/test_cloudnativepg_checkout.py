"""Offline boundaries for the CloudNativePG checkout database handoff."""

import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from scripts.cloudnativepg_checkout import migration_invocation, provision_first_install
from tests.integration import cloudnativepg_checkout_database as fixture

KEYCLOAK = {"PROVISIONING_PASSWORD": "provisioning", "KEYCLOAK_PASSWORD": "keycloak"}
CONTROL = {
    "PROVISIONING_PASSWORD": "provisioning",
    "MIGRATION_PASSWORD": "migration",
    "RUNTIME_PASSWORD": "runtime",
}


class WriteHandoffTest(unittest.TestCase):
    def test_incomplete_or_duplicate_handoffs_stop_before_either_writer(self) -> None:
        for inputs in (
            {**CONTROL, "RUNTIME_PASSWORD": ""},
            {**CONTROL, "RUNTIME_PASSWORD": KEYCLOAK["KEYCLOAK_PASSWORD"]},
            {**CONTROL, "PROVISIONING_PASSWORD": "different"},
        ):
            with self.subTest(inputs=inputs):
                prepare = Mock()
                with self.assertRaisesRegex(ValueError, "First-install handoff"):
                    provision_first_install(prepare, keycloak=KEYCLOAK, control_roles=inputs)
                prepare.assert_not_called()

    def test_valid_handoff_orders_admission_and_limits_each_stages_inputs(self) -> None:
        prepare = Mock()
        provision_first_install(prepare, keycloak=KEYCLOAK, control_roles=CONTROL)
        self.assertEqual(
            prepare.call_args_list,
            [
                call("admission", inputs={"PROVISIONING_PASSWORD": "provisioning"}),
                call("keycloak", inputs=KEYCLOAK),
                call("control-roles", inputs=CONTROL),
            ],
        )


class MigrationSelectionTest(unittest.TestCase):
    def test_invalid_mode_refuses_even_when_the_ca_cannot_be_read(self) -> None:
        with self.assertRaisesRegex(ValueError, "CHECKOUT_MODE"):
            migration_invocation("typo", ca=Path("/unavailable"), reviewed_ca_sha256="")

    def test_repeat_skip_does_not_read_the_ca(self) -> None:
        self.assertIsNone(
            migration_invocation("repeat", ca=Path("/unavailable"), reviewed_ca_sha256="")
        )

    def test_first_install_requires_the_independently_reviewed_ca(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            ca = Path(directory) / "ca.pem"
            approved = b"reviewed CA bytes"
            digest = hashlib.sha256(approved).hexdigest()
            with self.assertRaisesRegex(ValueError, "CHECKOUT_TRUST"):
                migration_invocation("first-install", ca=ca, reviewed_ca_sha256=digest)
            ca.write_bytes(b"other CA bytes")
            with self.assertRaisesRegex(ValueError, "CHECKOUT_TRUST"):
                migration_invocation("first-install", ca=ca, reviewed_ca_sha256=digest)
            ca.write_bytes(approved)
            invocation = migration_invocation("first-install", ca=ca, reviewed_ca_sha256=digest)
            assert invocation is not None
            self.assertEqual(invocation.command, ("/usr/local/bin/migrate",))
            self.assertIn("sslmode=verify-full", invocation.database_url)


class RuntimeGrantParityTest(unittest.TestCase):
    def test_read_only_policy_matches_the_existing_grant_transaction(self) -> None:
        environments = Path(__file__).resolve().parents[1] / "gitops/environments"
        retained = (environments / "checkout-439/preparation/runtime-grants.sql").read_text(
            encoding="utf-8"
        )
        candidate = (
            environments / "cloudnativepg-checkout/preparation/verify-runtime-grants.sql"
        ).read_text(encoding="utf-8")
        for policy in ("guard", "verify"):
            with self.subTest(policy=policy):
                _, _, retained_policy = retained.partition(f"DO ${policy}$")
                _, _, candidate_policy = candidate.partition(f"DO ${policy}$")
                self.assertTrue(retained_policy)
                self.assertTrue(candidate_policy)
                self.assertEqual(
                    candidate_policy.partition(f"${policy}$;")[0],
                    retained_policy.partition(f"${policy}$;")[0],
                )


class FixtureCommandTest(unittest.TestCase):
    def test_cleanup_keeps_the_verified_docker_endpoint_after_ambient_changes(self) -> None:
        checkout = fixture.Fixture(Path("/unused"), fixture.load_pins())
        checkout.endpoint = "unix:///verified/docker.sock"
        run = Mock(
            side_effect=[
                subprocess.CompletedProcess([], 0, "container\n", ""),
                subprocess.CompletedProcess([], 0, "", ""),
                subprocess.CompletedProcess([], 0, "network\n", ""),
                subprocess.CompletedProcess([], 0, "", ""),
            ]
        )
        with (
            patch.dict(os.environ, {"DOCKER_CONTEXT": "foreign", "DOCKER_HOST": "tcp://foreign"}),
            patch.object(fixture, "capture_command", run),
        ):
            checkout.cleanup()
        self.assertEqual(len(run.call_args_list), 4)
        for command in run.call_args_list:
            self.assertEqual(command.args[1][:2], ["docker", "--host=unix:///verified/docker.sock"])
            self.assertNotIn("DOCKER_CONTEXT", command.kwargs["env"])
            self.assertNotIn("DOCKER_HOST", command.kwargs["env"])

    def test_capture_is_complete_or_refuses_without_disclosing_output(self) -> None:
        command = [sys.executable, "-c", 'print("one"); print("two")']
        complete = fixture.capture_command("Probe", command, sql=None, env=None, timeout=5)
        self.assertEqual(complete.stdout, "one\ntwo\n")
        command = [
            sys.executable,
            "-c",
            'import sys; sys.stdout.write("x" * 40); sys.stderr.write("private" * 6)',
        ]
        with (
            patch.object(fixture, "MAX_COMMAND_OUTPUT_BYTES", 64),
            self.assertRaisesRegex(
                AssertionError, "^Probe exceeded the capture limit; output withheld$"
            ),
        ):
            fixture.capture_command("Probe", command, sql=None, env=None, timeout=5)
