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

"""Unit tests for the Business Location Destination check.

`test_business_locations_carry_type_id_and_name` checks fulfillment.md,
Business Location Destination: the business MUST return
`type: "business_location"`, `id`, and its buyer-facing `name`. The sample
server offers no pickup, so the conformance run skips the check there.
These tests drive it against a scripted store that offers pickup locations,
conforming and not.
"""

import copy
import json
import unittest

import httpx
from framework.outcomes import NOT_EXERCISED

# Import the module, not the class, so pytest does not collect the
# conformance test as a test of this file.
from shopping.fulfillment import business_location_test
from tests import strict_store

METHOD = "test_business_locations_carry_type_id_and_name"

DOWNTOWN = {
  "type": "business_location",
  "id": "loc_downtown",
  "name": "Downtown Store",
  "address": {
    "street_address": "123 Main St",
    "address_locality": "Springfield",
    "address_region": "IL",
    "postal_code": "62701",
    "address_country": "US",
  },
}
AIRPORT = {"type": "business_location", "id": "loc_airport", "name": "Airport"}


class _PickupStore(strict_store.StrictStore):
  """A store that lists pickup locations for a pickup method.

  Args:
    locations: The destinations it lists under the pickup method.
    on_create: List the pickup method on create already.
    refuse: Refuse a pickup request: "in_band" with an HTTP 200 Error
      Response, "http" with a 400, "crash" with a 500. "empty" answers
      HTTP 200 with `{}`. "non_json" answers HTTP 200 with a page that
      is not JSON. "error_object" answers HTTP 200 with `{"error": ...}`
      and no `ucp.status`.
    forget_on_read: Drop the pickup method again on Get Checkout.

  """

  def __init__(
    self,
    locations: list[dict] | None = None,
    on_create: bool = False,
    refuse: str | None = None,
    forget_on_read: bool = False,
  ) -> None:
    super().__init__()
    self.locations = [DOWNTOWN, AIRPORT] if locations is None else locations
    self.on_create = on_create
    self.refuse = refuse
    self.forget_on_read = forget_on_read
    self.pickup_requests: list[dict] = []

  def _pickup_method(self, checkout) -> dict:
    return {
      "id": "method_pickup",
      "type": "pickup",
      "line_item_ids": [checkout["line_items"][0]["id"]],
      "destinations": copy.deepcopy(self.locations),
      "selected_destination_id": None,
      "groups": [],
    }

  def handle(self, request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content) if request.content else {}
    methods = (body.get("fulfillment") or {}).get("methods") or []
    if request.method == "PUT" and methods and methods[0]["type"] == "pickup":
      self.pickup_requests.append(methods[0])
      if self.refuse == "in_band":
        return self._error_response(
          "unsupported", "$.fulfillment.methods[0].type", "No pickup here."
        )
      if self.refuse == "http":
        return httpx.Response(400, json={"detail": "no pickup"})
      if self.refuse == "crash":
        return httpx.Response(500, json={"detail": "internal error"})
      if self.refuse == "empty":
        return httpx.Response(200, json={})
      if self.refuse == "non_json":
        return httpx.Response(200, text="<html>Bad Gateway</html>")
      if self.refuse == "error_object":
        return httpx.Response(200, json={"error": "no pickup"})
      checkout = self.checkouts[request.url.path.rsplit("/", 1)[-1]]
      self.requests.append(request)
      checkout["fulfillment"] = {"methods": [self._pickup_method(checkout)]}
      return httpx.Response(200, json=self._view(checkout))
    response = super().handle(request)
    if request.method == "POST" and self.on_create:
      created = response.json()
      checkout = self.checkouts[created["id"]]
      checkout["fulfillment"] = {"methods": [self._pickup_method(checkout)]}
      return httpx.Response(201, json=self._view(checkout))
    if request.method == "GET" and self.forget_on_read:
      checkout = self.checkouts[request.url.path.rsplit("/", 1)[-1]]
      checkout.pop("fulfillment", None)
      return httpx.Response(200, json=self._view(checkout))
    return response


class _MalformedFulfillmentStore(_PickupStore):
  """A pickup store whose create response carries a malformed fulfillment."""

  def __init__(self, fulfillment: object) -> None:
    super().__init__()
    self.malformed = fulfillment

  def handle(self, request: httpx.Request) -> httpx.Response:
    response = super().handle(request)
    if request.method == "POST":
      created = response.json()
      created["fulfillment"] = copy.deepcopy(self.malformed)
      return httpx.Response(201, json=created)
    return response


def _check(store: _PickupStore):
  """Return the suite test method wired to `store`."""
  test = strict_store.wired(
    business_location_test.BusinessLocationTest, METHOD, store
  )
  return getattr(test, METHOD)


class BusinessLocationTest(unittest.TestCase):
  """Tests for `test_business_locations_carry_type_id_and_name`."""

  def test_passes_for_complete_locations_after_a_pickup_request(self):
    """Locations with type, id and name pass; the request is type-only."""
    store = _PickupStore()
    _check(store)()
    self.assertEqual(len(store.pickup_requests), 1)
    sent = store.pickup_requests[0]
    self.assertEqual(sent["type"], "pickup")
    self.assertNotIn("destinations", sent)
    self.assertEqual(len(sent["line_item_ids"]), 1)

  def test_passes_for_locations_on_create_without_a_pickup_request(self):
    """Locations already on create are checked; no pickup is requested."""
    store = _PickupStore(on_create=True)
    _check(store)()
    self.assertEqual(store.pickup_requests, [])

  def test_passes_without_the_optional_address(self):
    """`address` is a MAY; a location without one passes."""
    _check(_PickupStore(locations=[AIRPORT]))()

  def test_skips_when_the_business_lists_no_location(self):
    """A pickup method without destinations leaves nothing to check."""
    category, _ = strict_store.skipped(_check(_PickupStore(locations=[])))
    self.assertEqual(category, NOT_EXERCISED)

  def test_skips_when_the_business_refuses_pickup(self):
    """A refusal in-band or over HTTP is outside the rule; it skips."""
    for refuse in ("in_band", "http"):
      with self.subTest(refuse=refuse):
        category, _ = strict_store.skipped(_check(_PickupStore(refuse=refuse)))
        self.assertEqual(category, NOT_EXERCISED)

  def test_fails_when_the_pickup_request_crashes_the_server(self):
    """A 5xx on the pickup request is a server error, not a refusal."""
    message = strict_store.failure(_check(_PickupStore(refuse="crash")))
    self.assertIn("500", message)

  def test_fails_when_the_pickup_update_returns_an_empty_object(self):
    """HTTP 200 with `{}` is a broken checkout, not a refusal to skip."""
    message = strict_store.failure(_check(_PickupStore(refuse="empty")))
    self.assertIn("Update Checkout", message)

  def test_fails_when_the_pickup_update_is_not_json(self):
    """HTTP 200 that is not JSON fails as an assertion, not a decode error."""
    message = strict_store.failure(_check(_PickupStore(refuse="non_json")))
    self.assertIn("no JSON object", message)

  def test_fails_when_the_pickup_update_returns_an_error_object(self):
    """HTTP 200 `{"error": ...}` without ucp.status error is not a refusal."""
    message = strict_store.failure(_check(_PickupStore(refuse="error_object")))
    self.assertIn("Update Checkout", message)

  def test_skips_against_the_plain_strict_store(self):
    """A store that ignores the pickup method returns no location."""
    test = strict_store.wired(
      business_location_test.BusinessLocationTest,
      METHOD,
      strict_store.StrictStore(),
    )
    category, _ = strict_store.skipped(getattr(test, METHOD))
    self.assertEqual(category, NOT_EXERCISED)

  def test_fails_for_a_location_without_a_name(self):
    """A missing or blank name fails."""
    for name in (None, "", "   "):
      location = {"type": "business_location", "id": "loc_1"}
      if name is not None:
        location["name"] = name
      with self.subTest(name=name):
        message = strict_store.failure(
          _check(_PickupStore(locations=[DOWNTOWN, location]))
        )
        self.assertIn("destinations[1].name", message)

  def test_fails_for_a_location_without_an_id(self):
    """A location without an id cannot be selected, and fails."""
    location = {"type": "business_location", "name": "Mall"}
    message = strict_store.failure(_check(_PickupStore(locations=[location])))
    self.assertIn("destinations[0].id", message)

  def test_fails_for_a_pickup_location_without_its_type(self):
    """A pickup destination that is not labelled business_location fails."""
    for kind in (None, "store"):
      location = {"id": "loc_1", "name": "Mall"}
      if kind:
        location["type"] = kind
      with self.subTest(type=kind):
        message = strict_store.failure(
          _check(_PickupStore(locations=[location]))
        )
        self.assertIn("not 'business_location'", message)

  def test_fails_on_create_too(self):
    """A bad location on create fails without a pickup request."""
    location = {"type": "business_location", "id": "loc_1"}
    message = strict_store.failure(
      _check(_PickupStore(locations=[location], on_create=True))
    )
    self.assertIn("the create response", message)

  def test_reads_the_update_even_when_a_later_read_drops_pickup(self):
    """Locations on the update are checked even if Get no longer has them."""
    location = {"type": "business_location", "id": "loc_1"}
    message = strict_store.failure(
      _check(_PickupStore(locations=[location], forget_on_read=True))
    )
    self.assertIn("the update that asks for pickup", message)

  def test_business_locations_finds_them_by_type_and_by_method(self):
    """The helper takes typed locations anywhere and any pickup destination."""
    response = {
      "fulfillment": {
        "methods": [
          {
            "type": "shipping",
            "destinations": [
              {"type": "shipping_address", "id": "d1"},
              {"type": "business_location", "id": "loc_9", "name": "Hub"},
            ],
          },
          {"type": "pickup", "destinations": [{"id": "loc_2"}, "junk"]},
        ]
      }
    }
    found = business_location_test.business_locations(response)
    self.assertEqual(
      [path for path, _ in found],
      [
        "$.fulfillment.methods[0].destinations[1]",
        "$.fulfillment.methods[1].destinations[0]",
      ],
    )
    self.assertEqual(business_location_test.business_locations(None), [])
    self.assertEqual(business_location_test.business_locations({}), [])

  def test_business_locations_ignores_malformed_fulfillment_shapes(self):
    """Wrong-typed fulfillment, methods, or destinations yield no locations."""
    for body in (
      {"fulfillment": "bad"},
      {"fulfillment": ["bad"]},
      {"fulfillment": 123},
      {"fulfillment": {"methods": 123}},
      {"fulfillment": {"methods": "bad"}},
      {"fulfillment": {"methods": [{"type": "pickup", "destinations": 123}]}},
      {"fulfillment": {"methods": [{"type": "pickup", "destinations": "bad"}]}},
    ):
      with self.subTest(body=body):
        self.assertEqual(business_location_test.business_locations(body), [])

  def test_malformed_fulfillment_on_create_does_not_crash(self):
    """A create whose fulfillment is the wrong type still asks for pickup."""
    for fulfillment in (
      "bad",
      ["bad"],
      123,
      {"methods": 123},
      {"methods": [{"type": "pickup", "destinations": 123}]},
    ):
      with self.subTest(fulfillment=fulfillment):
        store = _MalformedFulfillmentStore(fulfillment)
        _check(store)()
        self.assertEqual(len(store.pickup_requests), 1)


if __name__ == "__main__":
  unittest.main()
