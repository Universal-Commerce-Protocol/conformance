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

"""Unit tests for the unadvertised consent entries check.

`shopping.checkout.buyer_consent_test` checks buyer-consent.md requirement 3:
businesses MUST ignore purposes and segments in a request that were not
advertised in a prior response. The reference server advertises the
2026-04-08 release, where consent is still a set of booleans, so the
conformance run skips the check. These tests drive it against mock
businesses instead: one that ignores the unadvertised entries, and ones
that break the rule in each way the check looks for.
"""

import copy
import json
import unittest

from framework.outcomes import NOT_EXERCISED
from framework.outcomes import skip_category
import httpx
from shopping.base import DynamicFixtureContext

# Import the module, not the class, so pytest does not collect the
# conformance test as a test of this file.
from shopping.checkout import buyer_consent_test

BASE_URL = "http://business.test"
MARKETING = "dev.ucp.consent.marketing"
ANALYTICS = "dev.ucp.consent.analytics"
EMAIL = "dev.ucp.consent.marketing.email"


def advertised_consent() -> dict:
  """Return the consent options a business advertises on create."""
  return {
    MARKETING: {
      "granted": False,
      "source": "business",
      "description": "Promotional communications",
      "segments": {
        EMAIL: {
          "granted": False,
          "source": "business",
          "description": "Promotional emails",
        }
      },
    },
    ANALYTICS: {
      "granted": True,
      "source": "business",
      "description": "Site analytics",
    },
  }


class MockBusiness:
  """A business that advertises consent and ignores unadvertised entries.

  Each attribute changes one behavior, so a test can make the business
  break requirement 3 in one specific way.
  """

  def __init__(self) -> None:
    """Start with the advertised consent and conforming behavior."""
    self.consent: dict | None = advertised_consent()
    self.keep_unadvertised = False
    self.refuse_unadvertised = False
    self.refuse_in_band = False
    self.consent_after_create: dict | None = None
    self.omit_consent_after_create = False
    self.store_but_hide_on_update = False
    self.updates: list[dict] = []

  def checkout(self, consent: dict | None) -> dict:
    """Return the checkout as the business serves it."""
    buyer: dict = {"email": "consent@example.com"}
    if consent is not None:
      buyer["consent"] = consent
    return {
      "id": "chk_1",
      "currency": "USD",
      "status": "incomplete",
      "line_items": [
        {"id": "li_1", "item": {"id": "sku_1", "price": 3500}, "quantity": 1}
      ],
      "buyer": buyer,
      "payment": {"instruments": []},
    }

  def handle(self, request: httpx.Request) -> httpx.Response:
    """Serve create, update, and read of one checkout session."""
    path = request.url.path
    if request.method == "POST" and path == "/ucp/checkout-sessions":
      return httpx.Response(201, json=self.checkout(self.consent))
    if path == "/ucp/checkout-sessions/chk_1":
      if request.method == "PUT":
        body = json.loads(request.content)
        self.updates.append(body)
        confirm = body["buyer"].get("consent") or {}
        if self.refuse_unadvertised and self._has_unadvertised(confirm):
          return httpx.Response(
            400, json={"code": "invalid_request", "content": "consent"}
          )
        if self.refuse_in_band and self._has_unadvertised(confirm):
          return httpx.Response(
            200,
            json={
              "ucp": {"version": "2026-08-25", "status": "error"},
              "messages": [
                {
                  "type": "error",
                  "code": "invalid_request",
                  "content": "Unknown consent purpose",
                  "severity": "unrecoverable",
                }
              ],
            },
          )
        if self.omit_consent_after_create:
          return httpx.Response(200, json=self.checkout(None))
        if self.keep_unadvertised:
          self.consent = self._merge(confirm)
        if self.store_but_hide_on_update:
          self.consent = self._merge(confirm)
          return httpx.Response(200, json=self.checkout(advertised_consent()))
        return httpx.Response(200, json=self.checkout(self.consent))
      if request.method == "GET":
        if self.omit_consent_after_create:
          return httpx.Response(200, json=self.checkout(None))
        return httpx.Response(200, json=self.checkout(self.consent))
    return httpx.Response(404, json={"error": f"{request.method} {path}"})

  @staticmethod
  def _has_unadvertised(confirm: dict) -> bool:
    return bool(buyer_consent_test.unadvertised_entries(confirm))

  def _merge(self, confirm: dict) -> dict:
    """Keep the advertised entries and add the unadvertised ones."""
    merged = copy.deepcopy(advertised_consent())
    unadvertised = buyer_consent_test._UNADVERTISED_PURPOSE
    segment = buyer_consent_test._UNADVERTISED_SEGMENT
    if unadvertised in confirm:
      merged[unadvertised] = {
        **confirm[unadvertised],
        "description": "Unadvertised",
      }
    for key, purpose in confirm.items():
      segments = purpose.get("segments") or {}
      if key in merged and segment in segments:
        merged[key].setdefault("segments", {})[segment] = {
          **segments[segment],
          "description": "Unadvertised",
        }
    return merged


class ConsentUnadvertisedTest(unittest.TestCase):
  """Tests for `test_unadvertised_consent_entries_are_ignored`."""

  def run_check(self, business: MockBusiness) -> None:
    """Run the conformance test against the mock business."""
    case = buyer_consent_test.BuyerConsentUnadvertisedTest(
      "test_unadvertised_consent_entries_are_ignored"
    )
    case.conformance_config = {"ucp_version": "2026-08-25", "test_sku": "sku_1"}
    case.fixture_ctx = DynamicFixtureContext({})
    case._shopping_service_endpoint = f"{BASE_URL}/ucp"
    case.client = httpx.Client(
      base_url=BASE_URL, transport=httpx.MockTransport(business.handle)
    )
    self.addCleanup(case.client.close)
    case.test_unadvertised_consent_entries_are_ignored()

  def test_passes_when_the_business_ignores_them(self):
    """A business that drops the unadvertised entries passes."""
    business = MockBusiness()
    self.run_check(business)
    sent = business.updates[0]["buyer"]["consent"]
    self.assertIn(buyer_consent_test._UNADVERTISED_PURPOSE, sent)
    self.assertIn(
      buyer_consent_test._UNADVERTISED_SEGMENT, sent[MARKETING]["segments"]
    )
    self.assertIn(EMAIL, sent[MARKETING]["segments"])
    self.assertEqual(
      set(sent) - {buyer_consent_test._UNADVERTISED_PURPOSE},
      {MARKETING, ANALYTICS},
    )

  def test_confirm_echoes_advertised_values_unchanged(self):
    """The advertised entries go back with their advertised values."""
    business = MockBusiness()
    self.run_check(business)
    sent = business.updates[0]["buyer"]["consent"]
    self.assertEqual(
      (sent[ANALYTICS]["granted"], sent[ANALYTICS]["source"]),
      (True, "business"),
    )
    self.assertEqual(
      sent[MARKETING]["segments"][EMAIL],
      {"granted": False, "source": "business"},
    )

  def test_fails_when_the_business_keeps_them(self):
    """A business that stores and echoes the entries fails."""
    business = MockBusiness()
    business.keep_unadvertised = True
    with self.assertRaisesRegex(AssertionError, "never advertised"):
      self.run_check(business)

  def test_fails_when_only_a_later_read_shows_them(self):
    """A business that hides them on update but keeps them fails on read."""
    business = MockBusiness()
    business.store_but_hide_on_update = True
    with self.assertRaisesRegex(AssertionError, "Get Checkout"):
      self.run_check(business)

  def test_fails_when_the_business_refuses_the_update(self):
    """Refusing the update because of the entries is not ignoring them."""
    business = MockBusiness()
    business.refuse_unadvertised = True
    with self.assertRaisesRegex(AssertionError, "must not be refused"):
      self.run_check(business)

  def test_fails_when_the_business_refuses_the_update_in_band(self):
    """An HTTP 200 Error Response refusing the update is not ignoring them."""
    business = MockBusiness()
    business.refuse_in_band = True
    with self.assertRaisesRegex(AssertionError, "Error Response"):
      self.run_check(business)

  def test_skips_when_no_consent_is_advertised(self):
    """Nothing advertised on create means nothing to confirm."""
    business = MockBusiness()
    business.consent = None
    with self.assertRaises(unittest.SkipTest) as raised:
      self.run_check(business)
    category, _ = skip_category(str(raised.exception))
    self.assertEqual(category, NOT_EXERCISED)

  def test_skips_when_no_advertised_purpose_can_be_confirmed(self):
    """A consent map without granted/source entries is not exercised."""
    business = MockBusiness()
    business.consent = {MARKETING: True, ANALYTICS: False}
    with self.assertRaises(unittest.SkipTest) as raised:
      self.run_check(business)
    category, _ = skip_category(str(raised.exception))
    self.assertEqual(category, NOT_EXERCISED)
    self.assertEqual(business.updates, [])

  def test_passes_when_update_and_read_carry_no_consent(self):
    """An update and read without buyer.consent list no unadvertised entry."""
    business = MockBusiness()
    business.omit_consent_after_create = True
    self.run_check(business)
    self.assertEqual(len(business.updates), 1)

  def test_unadvertised_entries_finds_purposes_and_segments(self):
    """The helper reports an unadvertised purpose and segment."""
    find = buyer_consent_test.unadvertised_entries
    self.assertEqual(find(advertised_consent()), [])
    self.assertEqual(find(None), [])
    consent = advertised_consent()
    consent[buyer_consent_test._UNADVERTISED_PURPOSE] = {"granted": True}
    consent[ANALYTICS]["segments"] = {
      buyer_consent_test._UNADVERTISED_SEGMENT: {"granted": True}
    }
    self.assertEqual(
      find(consent),
      [
        buyer_consent_test._UNADVERTISED_PURPOSE,
        f"{ANALYTICS}.segments.{buyer_consent_test._UNADVERTISED_SEGMENT}",
      ],
    )


if __name__ == "__main__":
  unittest.main()
