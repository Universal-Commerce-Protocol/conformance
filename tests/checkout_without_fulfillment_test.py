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

"""Checkout helpers skip fulfillment when the business does not advertise it.

Fulfillment (dev.ucp.shopping.fulfillment) is an optional extension for
physical goods. Businesses that sell digital goods or services omit it from
their discovery profile and return checkouts without a fulfillment member.
These offline tests verify that:

- REST checkout helpers omit fulfillment on create, do not fail in
  ensure_fulfillment_ready, and complete checkouts cleanly when discovery
  omits dev.ucp.shopping.fulfillment.
- Update Checkout tests still exercise line-item and buyer updates when
  fulfillment is not advertised, and still exercise destination updates when
  it is.
- Servers that advertise dev.ucp.shopping.fulfillment (or runs without a
  discovery profile) keep the existing fulfillment flow, and a server that
  advertises fulfillment yet omits it in checkout responses still fails.
- Order and webhook tests that build shipping fulfillment payloads skip with
  the capability category when dev.ucp.shopping.fulfillment is not advertised.
"""

import io
import json
import unittest
from unittest import mock

from absl.testing import flagsaver
from framework.base_test import BaseIntegrationTest
from framework.discovery import UcpProfile
from framework.outcomes import CAPABILITY, PASSED, SKIPPED, RecordingResult
from shopping import base
from shopping.checkout import lifecycle_test
from shopping.order import order_test, webhook_test
from tests import strict_store


def _profile(*capabilities: str) -> UcpProfile:
  """Return a discovery profile advertising only the named capabilities."""
  return UcpProfile(
    {
      "ucp": {
        "version": "2026-04-08",
        "capabilities": {
          name: [{"version": "2026-04-08"}] for name in capabilities
        },
      }
    }
  )


def _probe(store: strict_store.StrictStore) -> base.ShoppingIntegrationTestBase:
  """Return a test instance whose requests land in the given store."""

  class Probe(base.ShoppingIntegrationTestBase):
    """A test instance wired to a scripted store."""

    def runTest(self):  # noqa: N802
      """Do nothing; helpers are called directly."""

  probe = Probe()
  probe.client = store.client()
  probe._shopping_service_endpoint = strict_store.ENDPOINT
  probe.conformance_config = {}
  probe.fixture_ctx = base.DynamicFixtureContext({})
  probe.COMPLETION_POLL_SECONDS = 0
  return probe


def _run_test_method(
  case_cls: type[unittest.TestCase],
  method_name: str,
  *,
  store: strict_store.StrictStore | None = None,
  server_profile: UcpProfile | None = None,
) -> RecordingResult:
  """Run a single unittest method with patched profile and optional store."""
  test = case_cls(method_name)
  orig_setup = case_cls.setUp

  def _setup(self):
    orig_setup(self)
    if store is not None:
      self.client = store.client()
      self._shopping_service_endpoint = strict_store.ENDPOINT
      self.conformance_config = {}
      self.fixture_ctx = base.DynamicFixtureContext({})
      self.COMPLETION_POLL_SECONDS = 0

  suite = unittest.TestSuite([test])
  result = RecordingResult(io.StringIO(), descriptions=False, verbosity=0)
  with (
    flagsaver.flagsaver(server_url=strict_store.ORIGIN),
    mock.patch.dict("os.environ", {"SERVER_URL": strict_store.ORIGIN}),
    mock.patch.object(BaseIntegrationTest, "server_profile", server_profile),
    mock.patch.object(BaseIntegrationTest, "_start_agent_server"),
    mock.patch.object(case_cls, "setUpClass", classmethod(lambda cls: None)),
    mock.patch.object(case_cls, "tearDownClass", classmethod(lambda cls: None)),
    mock.patch.object(case_cls, "setUp", _setup),
  ):
    suite.run(result)
  return result


class AdvertisesFulfillmentTest(unittest.TestCase):
  """advertises_fulfillment reflects the fetched discovery profile."""

  def test_false_when_profile_omits_fulfillment(self) -> None:
    """A profile without dev.ucp.shopping.fulfillment returns False."""
    probe = _probe(strict_store.StrictStore(ships=False))
    profile = _profile("dev.ucp.shopping.checkout")
    with mock.patch.object(BaseIntegrationTest, "server_profile", profile):
      self.assertFalse(probe.advertises_fulfillment())

  def test_true_when_profile_advertises_fulfillment(self) -> None:
    """A profile with dev.ucp.shopping.fulfillment returns True."""
    probe = _probe(strict_store.StrictStore(ships=True))
    profile = _profile(
      "dev.ucp.shopping.checkout",
      base.FULFILLMENT_CAPABILITY,
    )
    with mock.patch.object(BaseIntegrationTest, "server_profile", profile):
      self.assertTrue(probe.advertises_fulfillment())

  def test_true_when_no_discovery_profile(self) -> None:
    """Without a discovery profile, historic fulfillment behavior is kept."""
    probe = _probe(strict_store.StrictStore(ships=True))
    with mock.patch.object(BaseIntegrationTest, "server_profile", None):
      self.assertTrue(probe.advertises_fulfillment())


class CheckoutWithoutFulfillmentTest(unittest.TestCase):
  """Checkout helpers against a business that does not advertise fulfillment."""

  def setUp(self) -> None:
    """Wire a non-shipping store and a checkout-only discovery profile."""
    super().setUp()
    self.store = strict_store.StrictStore(ships=False)
    self.probe = _probe(self.store)
    self.profile = _profile("dev.ucp.shopping.checkout")

  def test_create_checkout_payload_omits_fulfillment_by_default(self) -> None:
    """create_checkout_payload omits fulfillment unless explicitly requested."""
    with mock.patch.object(BaseIntegrationTest, "server_profile", self.profile):
      default_body = self.probe.create_checkout_payload().model_dump(
        mode="json", by_alias=True, exclude_none=True
      )
      explicit_body = self.probe.create_checkout_payload(
        include_fulfillment=True
      ).model_dump(mode="json", by_alias=True, exclude_none=True)

    self.assertNotIn("fulfillment", default_body)
    self.assertIn("fulfillment", explicit_body)

  def test_create_checkout_session_skips_fulfillment_block_and_selection(
    self,
  ) -> None:
    """create_checkout_session sends no fulfillment block and no PUT."""
    with mock.patch.object(BaseIntegrationTest, "server_profile", self.profile):
      created = self.probe.create_checkout_session(
        buyer=self.probe.DEFAULT_BUYER
      )

    self.assertNotIn("fulfillment", created)
    methods = [r.method for r in self.store.requests]
    self.assertEqual(methods, ["POST"])
    post_body = json.loads(self.store.requests[0].content)
    self.assertNotIn("fulfillment", post_body)

  def test_ensure_fulfillment_ready_is_noop_without_fulfillment_capability(
    self,
  ) -> None:
    """ensure_fulfillment_ready returns the checkout without crashing or PUT."""
    with mock.patch.object(BaseIntegrationTest, "server_profile", self.profile):
      created = self.probe.create_checkout_session(
        buyer=self.probe.DEFAULT_BUYER
      )
      ready = self.probe.ensure_fulfillment_ready(created["id"])

    self.assertEqual(ready["id"], created["id"])
    self.assertNotIn("fulfillment", ready)
    puts = [r for r in self.store.requests if r.method == "PUT"]
    self.assertEqual(puts, [])

  def test_complete_checkout_session_succeeds_without_fulfillment(self) -> None:
    """A full create + complete cycle succeeds with no fulfillment extension."""
    with mock.patch.object(BaseIntegrationTest, "server_profile", self.profile):
      created = self.probe.create_checkout_session(
        buyer=self.probe.DEFAULT_BUYER
      )
      completed = self.probe.complete_checkout_session(created["id"])

    self.assertEqual(completed["status"], "completed")
    self.assertIn("order", completed)
    puts = [r for r in self.store.requests if r.method == "PUT"]
    self.assertEqual(puts, [])

  def test_lifecycle_update_checkout_passes_without_fulfillment(self) -> None:
    """test_update_checkout checks line items and buyer without fulfillment."""
    result = _run_test_method(
      lifecycle_test.CheckoutLifecycleTest,
      "test_update_checkout",
      store=self.store,
      server_profile=self.profile,
    )
    outcomes = list(result.outcomes.values())
    self.assertEqual([o.status for o in outcomes], [PASSED], outcomes)
    puts = [r for r in self.store.requests if r.method == "PUT"]
    self.assertEqual(len(puts), 1)
    put_body = json.loads(puts[0].content)
    self.assertNotIn("fulfillment", put_body)


class CheckoutWithFulfillmentAndFallbackTest(unittest.TestCase):
  """Fulfillment-advertised servers and profile-less runs keep strict checks."""

  def test_advertised_fulfillment_runs_full_selection_flow(self) -> None:
    """When fulfillment is advertised, create sends it and selects an option."""
    store = strict_store.StrictStore(ships=True)
    probe = _probe(store)
    profile = _profile(
      "dev.ucp.shopping.checkout",
      base.FULFILLMENT_CAPABILITY,
    )
    with mock.patch.object(BaseIntegrationTest, "server_profile", profile):
      created = probe.create_checkout_session(buyer=probe.DEFAULT_BUYER)

    post_body = json.loads(store.requests[0].content)
    self.assertIn("fulfillment", post_body)
    selected = created["fulfillment"]["methods"][0]["groups"][0][
      "selected_option_id"
    ]
    self.assertIsNotNone(selected)

  def test_no_discovery_profile_preserves_fulfillment_flow(self) -> None:
    """When server_profile is None, fulfillment is still sent and selected."""
    store = strict_store.StrictStore(ships=True)
    probe = _probe(store)
    with mock.patch.object(BaseIntegrationTest, "server_profile", None):
      created = probe.create_checkout_session(buyer=probe.DEFAULT_BUYER)

    post_body = json.loads(store.requests[0].content)
    self.assertIn("fulfillment", post_body)
    selected = created["fulfillment"]["methods"][0]["groups"][0][
      "selected_option_id"
    ]
    self.assertIsNotNone(selected)

  def test_negative_control_advertised_fulfillment_missing_in_response_fails(
    self,
  ) -> None:
    """Advertising fulfillment yet omitting it in checkout responses fails."""
    store = strict_store.StrictStore(ships=False)
    probe = _probe(store)
    profile = _profile(
      "dev.ucp.shopping.checkout",
      base.FULFILLMENT_CAPABILITY,
    )
    with (
      mock.patch.object(BaseIntegrationTest, "server_profile", profile),
      self.assertRaises(AssertionError) as ctx,
    ):
      probe.create_checkout_session(buyer=probe.DEFAULT_BUYER)

    self.assertIn(base.FULFILLMENT_CAPABILITY, str(ctx.exception))

  def test_lifecycle_update_checkout_updates_fulfillment_when_advertised(
    self,
  ) -> None:
    """test_update_checkout updates and asserts destination when advertised."""
    store = strict_store.StrictStore(ships=True)
    profile = _profile(
      "dev.ucp.shopping.checkout",
      base.FULFILLMENT_CAPABILITY,
    )
    result = _run_test_method(
      lifecycle_test.CheckoutLifecycleTest,
      "test_update_checkout",
      store=store,
      server_profile=profile,
    )
    outcomes = list(result.outcomes.values())
    self.assertEqual([o.status for o in outcomes], [PASSED], outcomes)
    puts = [r for r in store.requests if r.method == "PUT"]
    last_put = json.loads(puts[-1].content)
    self.assertEqual(
      last_put["fulfillment"]["methods"][0]["selected_destination_id"],
      "dest_2",
    )


class FulfillmentDependentTestsSkipByCapabilityTest(unittest.TestCase):
  """Order and webhook shipping tests skip with CAPABILITY when unadvertised."""

  def test_fulfillment_dependent_order_and_webhook_tests_skip(self) -> None:
    """Shipping-dependent order/webhook tests skip with CAPABILITY category."""
    profile = _profile(
      "dev.ucp.shopping.checkout",
      "dev.ucp.shopping.order",
    )
    cases = [
      (webhook_test.WebhookTest, "test_webhook_order_address_known_customer"),
      (webhook_test.WebhookTest, "test_webhook_order_address_new_address"),
      (order_test.OrderTest, "test_order_fulfillment_retrieval"),
      (order_test.OrderTest, "test_order_update"),
    ]
    for case_cls, method_name in cases:
      with self.subTest(test=f"{case_cls.__name__}.{method_name}"):
        result = _run_test_method(
          case_cls,
          method_name,
          server_profile=profile,
        )
        outcomes = list(result.outcomes.values())
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0].status, SKIPPED)
        self.assertEqual(outcomes[0].category, CAPABILITY)
        self.assertIn(base.FULFILLMENT_CAPABILITY, outcomes[0].detail)


if __name__ == "__main__":
  unittest.main()
