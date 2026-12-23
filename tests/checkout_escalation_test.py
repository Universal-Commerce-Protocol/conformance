#   Copyright 2026 UCP Authors
#
#   Licensed under the Apache License, Version 2.0 (the "License");
#   you may not use this file except in compliance with the License.
#   You may obtain a copy of the License at
#
#       http://www.apache.org/licenses/LICENSE-2.0
#
#   Unless required by applicable law or agreed to in writing, software
#   distributed under the License is distributed on an "AS IS" BASIS,
#   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#   See the License for the specific language governing permissions and
#   limitations under the License.

"""Unit tests for the requires_escalation assertions, run without a server."""

import unittest

from framework.outcomes import ENVIRONMENT, skip_category
import httpx
from shopping.checkout import escalation_test

_TEST_NAME = "test_requires_escalation_carries_continue_url_and_buyer_message"

_VALID = {
  "id": "chk_1",
  "status": "requires_escalation",
  "continue_url": "https://store.example/c/chk_1",
  "messages": [
    {
      "type": "error",
      "code": "buyer_review",
      "content": "Review the order on the store's site.",
      "severity": "requires_buyer_review",
    }
  ],
}


def _run(
  escalated_body: dict,
  created_status: str = "incomplete",
  base_url: str = "https://store.example",
) -> None:
  """Run the conformance test with Complete returning `escalated_body`."""
  created = {"id": "chk_1", "status": created_status}

  def handler(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/complete"):
      return httpx.Response(200, json=escalated_body)
    return httpx.Response(200, json=created)

  class Probe(escalation_test.CheckoutEscalationTest):
    """The escalation test bound to a mock transport."""

    def runTest(self):  # noqa: N802
      """Do nothing; the test method is invoked directly."""

    def create_checkout_session(self, **_kwargs):
      return created

    def get_shopping_url(self, path: str) -> str:
      return f"https://store.example/{path.lstrip('/')}"

    def get_headers(
      self,
      idempotency_key: str | None = None,
      request_id: str | None = None,
      custom_profile_url: str | None = None,
    ) -> dict[str, str]:
      return {}

  probe = Probe()
  probe.base_url = base_url
  with httpx.Client(transport=httpx.MockTransport(handler)) as client:
    probe.client = client
    getattr(probe, _TEST_NAME)()


class EscalationAssertionsTest(unittest.TestCase):
  """Each requires_escalation rule fails on the body that breaks it."""

  def test_valid_escalation_passes(self):
    """A full handoff, with HTTPS continue_url and a buyer message, passes."""
    _run(_VALID)

  def test_no_escalation_skips(self):
    """A business that never escalates skips instead of failing."""
    with self.assertRaises(unittest.SkipTest):
      _run({"id": "chk_1", "status": "incomplete"})

  def test_broken_escalations_fail(self):
    """Each broken body fails the test."""
    broken = {
      "missing continue_url": {**_VALID, "continue_url": None},
      "non-string continue_url": {**_VALID, "continue_url": 42},
      "http continue_url": {**_VALID, "continue_url": "http://store.example/c"},
      "relative continue_url": {**_VALID, "continue_url": "/c/chk_1"},
      "hostless continue_url": {**_VALID, "continue_url": "https://:443/c"},
      "invalid port continue_url": {
        **_VALID,
        "continue_url": "https://store.example:port/c",
      },
      "whitespace continue_url": {
        **_VALID,
        "continue_url": "https://store.example/c /chk_1",
      },
      "messages not a list": {**_VALID, "messages": {}},
      "messages empty string": {**_VALID, "messages": ""},
      "no messages": {**_VALID, "messages": []},
      "only a recoverable error": {
        **_VALID,
        "messages": [{**_VALID["messages"][0], "severity": "recoverable"}],
      },
      "buyer severity on a warning": {
        **_VALID,
        "messages": [{**_VALID["messages"][0], "type": "warning"}],
      },
    }
    for name, body in broken.items():
      with self.subTest(name), self.assertRaises(AssertionError):
        _run(body)

  def test_local_http_continue_url_skips_on_local_http_server(self):
    """Plain HTTP loopback continue_url skips as environment on local HTTP."""
    local_body = {
      **_VALID,
      "continue_url": "http://localhost:8182/checkout/chk_1",
    }
    with self.assertRaises(unittest.SkipTest) as skipped:
      _run(local_body, base_url="http://localhost:8182")
    self.assertEqual(skip_category(str(skipped.exception))[0], ENVIRONMENT)
    with self.assertRaises(AssertionError):
      _run(local_body, base_url="https://store.example")

  def test_local_http_url_with_other_failure_fails_without_skipping(self):
    """A subTest failure is not followed by skip_environment under unittest."""
    broken_local = {
      "id": "chk_1",
      "status": "requires_escalation",
      "continue_url": "http://localhost:8182/checkout/chk_1",
      "messages": [],
    }
    created = {"id": "chk_1", "status": "incomplete"}

    def handler(request: httpx.Request) -> httpx.Response:
      if request.url.path.endswith("/complete"):
        return httpx.Response(200, json=broken_local)
      return httpx.Response(200, json=created)

    class Probe(escalation_test.CheckoutEscalationTest):
      """The escalation test bound to a mock transport for TestResult.run."""

      def setUp(self) -> None:  # noqa: N802
        """Skip server/flag setup; client and base_url are wired by the test."""

      def tearDown(self) -> None:  # noqa: N802
        """Skip teardown; the test manages the mock httpx client."""

      def create_checkout_session(self, **_kwargs):
        return created

      def get_shopping_url(self, path: str) -> str:
        return f"https://store.example/{path.lstrip('/')}"

      def get_headers(
        self,
        idempotency_key: str | None = None,
        request_id: str | None = None,
        custom_profile_url: str | None = None,
      ) -> dict[str, str]:
        return {}

    probe = Probe(_TEST_NAME)
    probe.base_url = "http://localhost:8182"
    result = unittest.TestResult()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
      probe.client = client
      probe.run(result)
    self.assertTrue(result.failures)
    self.assertEqual(result.skipped, [])
    self.assertEqual(result.errors, [])


if __name__ == "__main__":
  unittest.main()
