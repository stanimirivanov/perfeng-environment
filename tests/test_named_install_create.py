"""Exercise the explicit native kubectl submission boundary."""

import http.client
import json
import os
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from scripts.named_install_create import create_job
from scripts.named_install_substrate import LiveReads
from tests.test_named_checkout_book import pinned_kubectl

METADATA = {
    "namespace": "perf-platform",
    "name": "perfeng-checkout-439-bucket-test-attempt",
    "annotations": {"perfeng.io/preparation-attempt": "fixture-attempt-id"},
}
JOB = {"apiVersion": "batch/v1", "kind": "Job", "metadata": METADATA}
MANIFEST = json.dumps(JOB).encode()
CREATED = JOB | {"metadata": METADATA | {"uid": "d50eb3b9-7ab6-4b56-8f33-b3dbcf6c0d0e"}}


class NamedInstallCreateTests(unittest.TestCase):
    def setUp(self):
        try:
            self.kubectl = pinned_kubectl()
        except ValueError as error:
            if os.environ.get("PERFENG_REQUIRE_NAMED_CHECKOUT_PREFLIGHT") == "1":
                self.fail(str(error))
            self.skipTest(str(error))
        self.api = Mock(spec=LiveReads)
        self.api.create_job.return_value = json.dumps(CREATED).encode()

    def test_native_client_submits_the_exact_reviewed_job_once(self):
        self.assertEqual(create_job(self.api, MANIFEST, kubectl=self.kubectl), CREATED)
        self.api.create_job.assert_called_once_with("perf-platform", MANIFEST)

    def test_broker_refuses_other_bodies_and_a_second_request(self):
        def replay(args, **kwargs):
            endpoint = urlsplit(
                next(arg.split("=", 1)[1] for arg in args if arg.startswith("--server="))
            )
            assert endpoint.hostname is not None
            route = args[args.index("--raw") + 1]
            for path, body, expected in (
                ("/other", MANIFEST, 409),
                (route, MANIFEST + b"\n", 409),
                (route, MANIFEST, 201),
                (route, MANIFEST, 409),
            ):
                connection = http.client.HTTPConnection(endpoint.hostname, endpoint.port, timeout=5)
                try:
                    connection.request("POST", path, body=body)
                    with connection.getresponse() as response:
                        self.assertEqual(response.status, expected)
                        response.read()
                finally:
                    connection.close()

        with patch("scripts.named_install_create.subprocess.run", side_effect=replay):
            self.assertEqual(create_job(self.api, MANIFEST, kubectl=self.kubectl), CREATED)
        self.api.create_job.assert_called_once_with("perf-platform", MANIFEST)

    def test_refused_upstream_create_cannot_yield_an_acknowledgement(self):
        self.api.create_job.side_effect = ValueError("fixture result lost")
        with self.assertRaisesRegex(ValueError, "preserve the pending attempt"):
            create_job(self.api, MANIFEST, kubectl=self.kubectl)
        self.api.create_job.assert_called_once_with("perf-platform", MANIFEST)
