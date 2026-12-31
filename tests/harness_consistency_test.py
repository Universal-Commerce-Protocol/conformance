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

"""Offline tests for async completion settlement and harness flag handling."""

import asyncio
import json
import os
import unittest
from unittest import mock

from absl import flags
from absl.testing import flagsaver
from common.payments import (
  ap2_support,
  ap2_test,
  card_credential_test,
  terms_support,
  terms_test,
  token_binding_test,
)
from core import protocol_test
import httpx
from shopping.checkout import lifecycle_test
from shopping.order import webhook_structure_test, webhook_test
from shopping.validation import validation_test
from tests import strict_store


class AsyncCompletionTests(unittest.TestCase):
  """Completion tests settle `complete_in_progress` responses via GET."""

  def test_completion_tests_settle_async(self) -> None:
    """Lifecycle, token binding, and card credential tests poll GET."""
    cases = [
      (lifecycle_test.CheckoutLifecycleTest, "test_complete_checkout", True),
      (
        token_binding_test.TokenBindingTest,
        "test_token_binding_completion",
        False,
      ),
      (
        card_credential_test.CardCredentialTest,
        "test_card_credential_payment",
        False,
      ),
    ]
    for cls, method, needs_buyer in cases:
      with self.subTest(test=f"{cls.__name__}.{method}"):
        store = strict_store.StrictStore(
          needs_buyer=needs_buyer, async_completion=True
        )
        case = strict_store.wired(cls, method, store)
        self.addCleanup(case.client.close)
        getattr(case, method)()
        completes = [
          r for r in store.requests if r.url.path.endswith("/complete")
        ]
        self.assertEqual(len(completes), 1)
        self.assertEqual(store.requests[-1].method, "GET")

  def test_payment_failure_settles_async(self) -> None:
    """`test_payment_failure` settles async declines and rejects completions."""

    class AsyncDeclineStore(strict_store.StrictStore):
      """Store that answers `complete_in_progress`, then declines or places."""

      def __init__(self, *, decline: bool) -> None:
        super().__init__(async_completion=True)
        self._decline = decline
        self._pending_declines: set[str] = set()

      def _complete(self, checkout, body) -> httpx.Response:
        checkout["status"] = "complete_in_progress"
        if self._decline:
          self._pending_declines.add(checkout["id"])
        else:
          self._pending.add(checkout["id"])
        return httpx.Response(200, json=self._view(checkout))

      def _get(self, checkout) -> httpx.Response:
        if checkout["id"] in self._pending_declines:
          self._pending_declines.discard(checkout["id"])
          checkout["status"] = "ready_for_complete"
          checkout["messages"] = [
            {
              "type": "error",
              "code": "payment_failed",
              "path": "$.payment",
              "content": "The card was declined.",
              "severity": "recoverable",
            }
          ]
          return httpx.Response(200, json=self._view(checkout))
        return super()._get(checkout)

    decline_store = AsyncDeclineStore(decline=True)
    case = strict_store.wired(
      validation_test.ValidationTest, "test_payment_failure", decline_store
    )
    self.addCleanup(case.client.close)
    case.test_payment_failure()
    completes = [
      r for r in decline_store.requests if r.url.path.endswith("/complete")
    ]
    self.assertEqual(len(completes), 1)
    self.assertEqual(decline_store.requests[-1].method, "GET")

    bad_store = AsyncDeclineStore(decline=False)
    bad_case = strict_store.wired(
      validation_test.ValidationTest, "test_payment_failure", bad_store
    )
    self.addCleanup(bad_case.client.close)
    with self.assertRaises(AssertionError):
      bad_case.test_payment_failure()


class WebhookUnparsedFlagsTest(unittest.TestCase):
  """Webhook test setup works under pytest when absl flags are unparsed."""

  def test_webhook_setups_default_port_when_flags_unparsed(self) -> None:
    """Both webhook suites fall back to port 8284 without parsed flags."""
    unparsed = flags.FlagValues()
    flags.DEFINE_integer(
      "mock_webhook_port", 8284, "test", flag_values=unparsed
    )
    targets = [
      (webhook_test, webhook_test.WebhookTest("test_webhook_event_stream")),
      (
        webhook_structure_test,
        webhook_structure_test.WebhookStructureTest(
          "test_delivery_carries_standard_webhook_headers"
        ),
      ),
    ]
    for mod, case in targets:
      with (
        self.subTest(suite=type(case).__name__),
        mock.patch.object(mod.ShoppingIntegrationTestBase, "setUp"),
        mock.patch.object(case, "skip_unless_webhooks_reachable"),
        mock.patch.object(mod, "FLAGS", unparsed),
        mock.patch.object(mod, "MockWebhookServer") as mock_server_cls,
      ):
        case.setUp()
        mock_server_cls.assert_called_once_with(port=8284)
        mock_server_cls.return_value.start.assert_called_once_with()


class ProtocolExtractDocumentUrlsTest(unittest.TestCase):
  """`_extract_document_urls` labels capabilities by name in dict and list."""

  def test_dict_and_list_capabilities(self) -> None:
    """Dict keys name capabilities (indexed on multi-entry); lists work."""
    case = protocol_test.ProtocolTest("test_discovery_urls")

    dict_profile = {
      "ucp": {
        "capabilities": {
          "dev.ucp.shopping.checkout": [
            {"version": "2026-04-08", "spec": "https://ucp.dev/v1/checkout"},
            {"version": "2026-08-25", "spec": "https://ucp.dev/v2/checkout"},
          ],
          "dev.ucp.shopping.order": [
            {"version": "2026-08-25", "schema": "https://ucp.dev/order.json"}
          ],
        }
      }
    }
    self.assertEqual(
      dict(case._extract_document_urls(dict_profile)),
      {
        "ucp.capabilities['dev.ucp.shopping.checkout'][0].spec": (
          "https://ucp.dev/v1/checkout"
        ),
        "ucp.capabilities['dev.ucp.shopping.checkout'][1].spec": (
          "https://ucp.dev/v2/checkout"
        ),
        "ucp.capabilities['dev.ucp.shopping.order'].schema": (
          "https://ucp.dev/order.json"
        ),
      },
    )

    list_profile = {
      "ucp": {
        "capabilities": [
          {"name": "dev.ucp.shopping.checkout", "spec": "https://ucp.dev/c"},
          {"schema": "https://ucp.dev/unnamed.json"},
        ]
      }
    }
    self.assertEqual(
      dict(case._extract_document_urls(list_profile)),
      {
        "ucp.capabilities['dev.ucp.shopping.checkout'].spec": (
          "https://ucp.dev/c"
        ),
        "ucp.capabilities['index_1'].schema": "https://ucp.dev/unnamed.json",
      },
    )


class Ap2RemoteFlagsTest(unittest.TestCase):
  """`Ap2MandateTest` honors discovery, profile, and webhook flags."""

  def test_ap2_profile_url_respects_agent_profile_url(self) -> None:
    """Swaps suite profile paths and preserves external URLs."""
    case = ap2_test.Ap2MandateTest("test_complete_without_mandate_is_rejected")
    with (
      flagsaver.flagsaver(agent_profile_url=None),
      mock.patch.dict(os.environ),
    ):
      os.environ.pop("FLAGS_agent_profile_url", None)
      self.assertRegex(
        case._ap2_profile_url(),
        r"^http://localhost:\d+/profiles/shopping-agent-ap2\.json$",
      )
    for flag, expected in [
      (
        "https://agent.example/profiles/agent.json",
        "https://agent.example/profiles/shopping-agent-ap2.json",
      ),
      (
        "https://agent.example/sub/profiles/shopping-agent.json",
        "https://agent.example/sub/profiles/shopping-agent-ap2.json",
      ),
      (
        "https://external.example/.well-known/ucp",
        "https://external.example/.well-known/ucp",
      ),
    ]:
      with flagsaver.flagsaver(agent_profile_url=flag):
        self.assertEqual(case._ap2_profile_url(), expected)

  def test_ap2_setup_fetches_discovery_url(self) -> None:
    """`Ap2MandateTest.setUp` fetches `self.discovery_url`."""
    case = ap2_test.Ap2MandateTest("test_complete_without_mandate_is_rejected")
    custom_discovery = "https://profiles.example/custom/ucp.json"
    requested: list[str] = []
    profile_body = {
      "ucp": {
        "version": "2026-08-25",
        "capabilities": {
          "dev.ucp.shopping.checkout": [{"version": "2026-08-25"}],
          "dev.ucp.common.payment.ap2_mandate": [
            {"version": "2026-08-25", "extends": "dev.ucp.shopping.checkout"}
          ],
        },
      }
    }

    def handler(request: httpx.Request) -> httpx.Response:
      requested.append(str(request.url))
      return httpx.Response(200, json=profile_body)

    def fake_super_setup(self_obj) -> None:
      self_obj.conformance_config = {"ucp_version": "2026-08-25"}
      self_obj.discovery_url = custom_discovery
      self_obj.client = httpx.Client(
        base_url="https://shop.example", transport=httpx.MockTransport(handler)
      )
      self.addCleanup(self_obj.client.close)

    platform_resp = httpx.Response(
      200,
      json=profile_body,
      request=httpx.Request("GET", "https://agent.example/ap2.json"),
    )
    with (
      mock.patch.object(
        ap2_test.ShoppingIntegrationTestBase,
        "setUp",
        autospec=True,
        side_effect=fake_super_setup,
      ),
      mock.patch.object(ap2_test.httpx, "get", return_value=platform_resp),
    ):
      case.setUp()
    self.assertEqual(requested, [custom_discovery])

  def test_ap2_profile_server_uses_webhook_base_url(self) -> None:
    """`/profiles/shopping-agent-ap2.json` interpolates `webhook_base_url`."""
    server = ap2_support.Ap2AgentProfileServer(
      port=8285,
      webhook_port=8284,
      ucp_version="2026-08-25",
      webhook_base_url="https://hooks.example/",
    )

    async def fetch() -> httpx.Response:
      async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server.app),
        base_url="http://testserver",
      ) as client:
        return await client.get(
          ap2_support.Ap2AgentProfileServer.AP2_PROFILE_PATH
        )

    response = asyncio.run(fetch())
    self.assertEqual(response.status_code, 200)
    serialized = json.dumps(response.json())
    self.assertIn("https://hooks.example/", serialized)
    self.assertNotIn("http://localhost:8284", serialized)


class TermsRemoteFlagsTest(unittest.TestCase):
  """`PaymentTermsTest` honors agent profile and webhook flags."""

  def test_terms_profile_url_respects_agent_profile_url(self) -> None:
    """Swaps suite profile paths and preserves external URLs."""
    case = terms_test.PaymentTermsTest(
      "test_selected_term_names_an_offered_term"
    )
    with (
      flagsaver.flagsaver(agent_profile_url=None),
      mock.patch.dict(os.environ),
    ):
      os.environ.pop("FLAGS_agent_profile_url", None)
      self.assertRegex(
        case._terms_profile_url(),
        r"^http://localhost:\d+/profiles/shopping-agent-terms\.json$",
      )
    for flag, expected in [
      (
        "https://agent.example/profiles/agent.json",
        "https://agent.example/profiles/shopping-agent-terms.json",
      ),
      (
        "https://agent.example/sub/profiles/shopping-agent.json",
        "https://agent.example/sub/profiles/shopping-agent-terms.json",
      ),
      (
        "https://external.example/.well-known/ucp",
        "https://external.example/.well-known/ucp",
      ),
    ]:
      with flagsaver.flagsaver(agent_profile_url=flag):
        self.assertEqual(case._terms_profile_url(), expected)

  def test_terms_profile_server_uses_webhook_base_url(self) -> None:
    """`/profiles/shopping-agent-terms.json` interpolates `webhook_base_url`."""
    server = terms_support.TermsAgentProfileServer(
      port=8285,
      webhook_port=8284,
      ucp_version="2026-08-25",
      webhook_base_url="https://hooks.example/",
    )

    async def fetch() -> httpx.Response:
      async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server.app),
        base_url="http://testserver",
      ) as client:
        return await client.get(
          terms_support.TermsAgentProfileServer.TERMS_PROFILE_PATH
        )

    response = asyncio.run(fetch())
    self.assertEqual(response.status_code, 200)
    serialized = json.dumps(response.json())
    self.assertIn("https://hooks.example/", serialized)
    self.assertNotIn("http://localhost:8284", serialized)

  def test_terms_start_agent_server_passes_webhook_base_url(self) -> None:
    """`_start_agent_server` forwards `webhook_base_url` to the server."""
    case = terms_test.PaymentTermsTest(
      "test_selected_term_names_an_offered_term"
    )
    case.conformance_config = {"ucp_version": "2026-08-25"}
    with (
      flagsaver.flagsaver(webhook_base_url="https://hooks.example/"),
      mock.patch.object(
        terms_test, "TermsAgentProfileServer"
      ) as mock_server_cls,
    ):
      case._start_agent_server()
      mock_server_cls.assert_called_once()
      self.assertEqual(
        mock_server_cls.call_args.kwargs["webhook_base_url"],
        "https://hooks.example/",
      )


class LostCompleteVersionGatingTest(unittest.TestCase):
  """`test_get_checkout_after_lost_complete_response` honors version_gating."""

  def test_version_gating_on_and_off(self) -> None:
    """Skips 2026-04-08 when gating is on; runs when `--version_gating=off`."""
    store = strict_store.StrictStore()
    case = strict_store.wired(
      lifecycle_test.CheckoutLifecycleTest,
      "test_get_checkout_after_lost_complete_response",
      store,
    )
    self.addCleanup(case.client.close)
    case.conformance_config["ucp_version"] = "2026-04-08"

    with flagsaver.flagsaver(version_gating=None), mock.patch.dict(os.environ):
      os.environ.pop("FLAGS_version_gating", None)
      with self.assertRaisesRegex(
        unittest.SkipTest, "requires UCP 2026-08-25 or later"
      ):
        case.test_get_checkout_after_lost_complete_response()

    with mock.patch.dict(os.environ, {"FLAGS_version_gating": "off"}):
      case.test_get_checkout_after_lost_complete_response()


if __name__ == "__main__":
  unittest.main()
