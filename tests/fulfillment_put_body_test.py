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

"""Unit tests for the body the destination-selection tests PUT.

PUT replaces the whole checkout, so a field left out of the body is a field
the platform asks the business to drop. `checkout_update_payload` is where
that carrying-over lives. A raw helper that does not assert the status
still has to send the same body, or a rejection test quietly also clears
fields it never mentioned.
"""

import json
import unittest

import httpx
from shopping import base
from shopping.fulfillment import selection_test
from ucp_sdk.models.schemas.shopping import checkout as checkout_model


def _probe(handler) -> selection_test.FulfillmentSelectionTest:
  """Return a FulfillmentSelectionTest bound to `handler`, with no server."""

  class Probe(selection_test.FulfillmentSelectionTest):
    """A FulfillmentSelectionTest bound to a mock transport."""

    def runTest(self):  # noqa: N802
      """Do nothing; the helper under test is invoked directly."""

    def get_headers(self, **kwargs) -> dict[str, str]:
      del kwargs
      return {}

  probe = Probe()
  probe._shopping_service_endpoint = "https://store.example/shopping"
  probe.conformance_config = {}
  probe.fixture_ctx = base.DynamicFixtureContext({})
  probe.client = httpx.Client(
    base_url="https://store.example",
    transport=httpx.MockTransport(handler),
  )
  return probe


def _as_model(current: dict):
  """Parse `current` into the Checkout model the shared helper expects."""
  return checkout_model.Checkout(**current)


def _current() -> dict:
  """Return a checkout carrying every field the body must preserve."""
  return {
    "ucp": {
      "version": "2026-04-08",
      "capabilities": {},
      "payment_handlers": {},
    },
    "id": "chk_1",
    "status": "ready_for_complete",
    "currency": "USD",
    "line_items": [
      {
        "id": "li_1",
        "quantity": 2,
        "item": {"id": "bouquet_roses", "title": "Roses", "price": 3500},
        "parent_id": "li_0",
        "totals": [
          {"type": "subtotal", "amount": 7000},
          {"type": "total", "amount": 7000},
        ],
      }
    ],
    "payment": {
      "instruments": [
        {"id": "instr_1", "handler_id": "mock_payment_handler", "type": "card"}
      ]
    },
    "totals": [
      {"type": "subtotal", "amount": 7000},
      {"type": "total", "amount": 7000},
    ],
    "discounts": {},
    "buyer": {"email_address": "buyer@example.com"},
    "links": [],
  }


class ShippingDestinationTest(unittest.TestCase):
  """A platform-authored destination carries only what the fixture has.

  `AddressFixture` is `total=False` and `get_dynamic_fulfillment` returns
  fixture dicts verbatim, so a minimal fixture has no `street_address` or
  `postal_code` at all. And `postal_address.json` types `address_region` as a
  non-nullable string, so sending it as null is a schema violation that a
  strict validator answers 422, which the rejection test would read as the
  refusal it was looking for without ever testing the destination id.
  """

  def test_a_minimal_fixture_does_not_raise(self):
    """Only `address_country` is present, which is a legal fixture."""
    probe = _probe(lambda request: httpx.Response(200, json={}))
    dest = probe._shipping_destination({"address_country": "US"}, "dest_1")
    self.assertEqual(
      dest,
      {"id": "dest_1", "type": "shipping_address", "address_country": "US"},
      dest,
    )

  def test_an_absent_region_is_absent_not_null(self):
    """A country without regions must not send `address_region: null`."""
    probe = _probe(lambda request: httpx.Response(200, json={}))
    dest = probe._shipping_destination(
      {
        "street_address": "1 Example Way",
        "address_locality": "Springfield",
        "postal_code": "11111",
        "address_country": "US",
      },
      "dest_1",
    )
    self.assertNotIn("address_region", dest, dest)

  def test_a_null_value_in_the_fixture_is_dropped_too(self):
    """A fixture may carry the key with no value; that is still absent."""
    probe = _probe(lambda request: httpx.Response(200, json={}))
    dest = probe._shipping_destination(
      {"address_country": "US", "address_region": None}, "dest_1"
    )
    self.assertNotIn("address_region", dest, dest)

  def test_every_present_field_is_carried(self):
    """Nothing the fixture does have is lost."""
    probe = _probe(lambda request: httpx.Response(200, json={}))
    fixture = {
      "street_address": "1 Example Way",
      "address_locality": "Springfield",
      "address_region": "IL",
      "postal_code": "11111",
      "address_country": "US",
    }
    dest = probe._shipping_destination(fixture, "dest_1")
    for key, value in fixture.items():
      self.assertEqual(dest.get(key), value, dest)


class ShippingMethodIdTest(unittest.TestCase):
  """The method id is sourced, never hardcoded.

  The schema makes `id` optional on update (`ucp_request.update: optional`,
  and `FulfillmentMethodUpdateRequest.id` is `str | None`), but the reference
  types its update request with the RESPONSE model, whose `FulfillmentMethod`
  requires `id`, so even the update that introduces a method has to name one
  there: omitting it was tried and the reference answered 422 with `Field
  required` at `fulfillment.methods[0].id`. After that the id belongs to the
  business, so every later update reads it back from the resource. A test that
  re-sent an id of its own would be asserting against a value it invented.
  """

  def _method(self, *args):
    probe = _probe(lambda request: httpx.Response(200, json={}))
    return probe._shipping_method(
      "li_1", {"id": "dest_1", "type": "shipping_address"}, "dest_1", *args
    )

  def test_the_id_has_no_default(self):
    """The caller has to source it, so the builder cannot invent one.

    Omitting it was tried and the reference answered 422 "Field required at
    fulfillment.methods[0].id", because it types its update request with the
    response model rather than FulfillmentMethodUpdateRequest, where the id is
    optional on update. Which id is right depends on whether the
    method exists, which only the caller knows.
    """
    with self.assertRaises(TypeError):
      self._method()

  def test_the_given_id_is_sent(self):
    """A later update carries the id the business assigned."""
    method = self._method("method_7f3a9c")["methods"][0]
    self.assertEqual(method.get("id"), "method_7f3a9c", method)

  def test_the_proposed_id_cannot_collide_with_a_server_default(self):
    """The id the platform introduces must not be one a server mints.

    If it collides, the update that was meant to introduce a method lands on
    a method the business already has, and the test proves something else.
    `method_1` is exactly such a value: the scripted store of this suite names
    its method that, and `selection_test.py` hardcoded it before the review.
    """
    self.assertNotIn(
      selection_test._PROPOSED_METHOD_ID,
      {"method_1", "method_0", "method", "1"},
      selection_test._PROPOSED_METHOD_ID,
    )
    self.assertIn("conformance", selection_test._PROPOSED_METHOD_ID)

  def test_no_other_id_is_invented(self):
    """Nothing in the builder may name a method of its own."""
    method = self._method("method_7f3a9c")["methods"][0]
    self.assertEqual(
      [k for k, v in method.items() if k == "id"], ["id"], method
    )
    self.assertNotEqual(method.get("id"), "method_1", method)


class PutRawBodyTest(unittest.TestCase):
  """The raw PUT sends the body checkout_update_payload would build."""

  def _capture(self):
    sent = {}

    def handler(request: httpx.Request) -> httpx.Response:
      sent.clear()
      sent.update(json.loads(request.content))
      return httpx.Response(200, json={"id": "chk_1"})

    return sent, handler

  def test_put_raw_sends_the_shared_update_body(self):
    """Byte for byte what the shared helper builds for the same input."""
    sent, handler = self._capture()
    probe = _probe(handler)
    current = _current()
    fulfillment = {"methods": []}

    probe._put_raw(current, fulfillment)

    expected = probe.checkout_update_payload(
      _as_model(current), fulfillment=fulfillment
    )
    self.assertEqual(
      sent,
      expected,
      "the raw PUT body differs from what checkout_update_payload builds "
      f"for the same resource:\n sent     {sent}\n expected {expected}",
    )


if __name__ == "__main__":
  unittest.main()
