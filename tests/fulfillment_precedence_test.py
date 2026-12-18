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

"""Offline tests for fulfillment precedence and pickup location acceptance."""

import json
from typing import Any
import unittest

from framework import marker_check
from framework.base_test import BaseIntegrationTest
from framework.outcomes import NO_TRIGGER, skip_category
import httpx
from shopping import base
from shopping.catalog import catalog_test
from shopping.fulfillment import structure_test
from tests.strict_store import StrictStore, failure, wired

FULFILLMENT_CAP = "dev.ucp.shopping.fulfillment"
LOOKUP_CAP = catalog_test.LOOKUP
CHECKOUT_CAP = "dev.ucp.shopping.checkout"
ENDPOINT = "https://store.example/ucp"

FULFILLS_TO_FIXTURE = {
  "catalog_fulfills_to": {
    "item_id": "var_shoe_10",
    "fulfills_to": {"address_country": "US", "postal_code": "94105"},
    "conflicting_location": "loc_other_region",
  }
}


class PrecedenceStore(StrictStore):
  """A `StrictStore` configurable for FULFILLMENT-0002 and -0035 postures."""

  def __init__(
    self,
    *,
    context_overrides_dest: bool = False,
    context_changes_options: bool = False,
    no_options: bool = False,
    pickup_mode: str = "accept",
    **options: Any,
  ) -> None:
    """Configure the store.

    Args:
      context_overrides_dest: Rewrite `selected_destination_id` when
        `context.location` is sent.
      context_changes_options: Alter fulfillment option rates when
        `context.location` is sent.
      no_options: Omit fulfillment options on shipping responses.
      pickup_mode: "accept" (echoes location_id in destinations[]),
        "drop_pickup" (omits pickup method), "wrong_id" (changes
        selected_destination_id), or "missing_dest" (omits matching
        destination entry).
      **options: Arguments forwarded to `StrictStore`.

    """
    super().__init__(**options)
    self.context_overrides_dest = context_overrides_dest
    self.context_changes_options = context_changes_options
    self.no_options = no_options
    self.pickup_mode = pickup_mode

  def handle(self, request: httpx.Request) -> httpx.Response:
    """Handle checkout requests with configurable fulfillment behavior."""
    asked = json.loads(request.content) if request.content else {}
    response = super().handle(request)
    if request.method != "PUT" or response.status_code != 200:
      return response
    body = json.loads(response.content)
    asked_methods = (asked.get("fulfillment") or {}).get("methods") or []
    has_pickup = any(
      isinstance(m, dict) and m.get("type") == "pickup" for m in asked_methods
    )
    if has_pickup:
      req_pickup = next(m for m in asked_methods if m.get("type") == "pickup")
      loc_id = req_pickup.get("selected_destination_id")
      if self.pickup_mode == "drop_pickup":
        body["fulfillment"] = {"methods": []}
      elif self.pickup_mode == "wrong_id":
        body["fulfillment"] = {
          "methods": [
            {
              "id": "method_pickup_1",
              "type": "pickup",
              "line_item_ids": req_pickup.get("line_item_ids", []),
              "selected_destination_id": "loc_other",
              "destinations": [
                {
                  "id": "loc_other",
                  "type": "business_location",
                  "name": "Other Store",
                }
              ],
            }
          ]
        }
      elif self.pickup_mode == "missing_dest":
        body["fulfillment"] = {
          "methods": [
            {
              "id": "method_pickup_1",
              "type": "pickup",
              "line_item_ids": req_pickup.get("line_item_ids", []),
              "selected_destination_id": loc_id,
              "destinations": [],
            }
          ]
        }
      else:
        body["fulfillment"] = {
          "methods": [
            {
              "id": "method_pickup_1",
              "type": "pickup",
              "line_item_ids": req_pickup.get("line_item_ids", []),
              "selected_destination_id": loc_id,
              "destinations": [
                {
                  "id": loc_id,
                  "type": "business_location",
                  "name": "Downtown Store",
                }
              ],
            }
          ]
        }
      return httpx.Response(200, json=body)

    methods = (body.get("fulfillment") or {}).get("methods") or []
    if methods:
      method = methods[0]
      if self.no_options:
        method["groups"] = []
      has_context = isinstance(asked.get("context"), dict) and asked[
        "context"
      ].get("location")
      if has_context and self.context_overrides_dest:
        method["selected_destination_id"] = asked["context"]["location"]
      if has_context and self.context_changes_options:
        for group in method.get("groups") or []:
          for opt in group.get("options") or []:
            opt["title"] = "Overridden by Context"
    return httpx.Response(200, json=body)


class CatalogLookupBusiness:
  """Minimal mock `/catalog/lookup` server for FULFILLMENT-0001 tests."""

  def __init__(
    self,
    *,
    context_changes_availability: bool = False,
    omit_fulfillment: bool = False,
  ) -> None:
    """Configure the lookup business.

    Args:
      context_changes_availability: Return different availability when
        `context.location` is present alongside `filters.fulfills_to`.
      omit_fulfillment: Omit `fulfillment.methods` on the variant.

    """
    self.context_changes_availability = context_changes_availability
    self.omit_fulfillment = omit_fulfillment
    self.requests: list[dict[str, Any]] = []

  def handle(self, request: httpx.Request) -> httpx.Response:
    """Serve POST /catalog/lookup."""
    body = json.loads(request.content) if request.content else {}
    self.requests.append(body)
    has_context = isinstance(body.get("context"), dict) and bool(
      body["context"].get("location")
    )
    availability = (
      "out_of_stock"
      if (has_context and self.context_changes_availability)
      else "in_stock"
    )
    variant: dict[str, Any] = {
      "id": "var_shoe_10",
      "inputs": [{"id": "var_shoe_10", "match": "exact"}],
    }
    if not self.omit_fulfillment:
      variant["fulfillment"] = {
        "methods": [
          {
            "type": "shipping",
            "location": "wh_us_west",
            "availability": availability,
          }
        ]
      }
    return httpx.Response(
      200,
      json={
        "ucp": {"version": "2026-08-25"},
        "products": [{"id": "prod_shoe", "variants": [variant]}],
      },
    )

  def client(self) -> httpx.Client:
    """Return an httpx client wired to this business."""
    return httpx.Client(transport=httpx.MockTransport(self.handle))


class FulfillmentPrecedenceTest(unittest.TestCase):
  """Tests for FULFILLMENT-0002 (`selected_destination_id` over context)."""

  METHOD = "test_selected_destination_id_takes_precedence_over_context_location"

  def _run(self, **store_options: Any) -> None:
    test = wired(
      structure_test.FulfillmentStructureTest,
      self.METHOD,
      PrecedenceStore(**store_options),
    )
    getattr(test, self.METHOD)()

  def test_passes_when_selected_destination_and_options_hold(self) -> None:
    """Adding `context.location` does not disturb `selected_destination_id`."""
    self._run()

  def test_fails_when_context_overrides_selected_destination(self) -> None:
    """Overriding `selected_destination_id` from context fails."""
    msg = failure(self._run, context_overrides_dest=True)
    self.assertIn("FULFILLMENT-0002", msg)

  def test_fails_when_context_changes_method_options(self) -> None:
    """Changing options when `context.location` is sent fails."""
    msg = failure(self._run, context_changes_options=True)
    self.assertIn("FULFILLMENT-0002", msg)

  def test_skips_when_baseline_returns_no_options(self) -> None:
    """Without baseline options the test skips as no trigger declared."""
    with self.assertRaises(unittest.SkipTest) as caught:
      self._run(no_options=True)
    self.assertEqual(skip_category(str(caught.exception))[0], NO_TRIGGER)


class PickupLocationAcceptanceTest(unittest.TestCase):
  """Tests for FULFILLMENT-0035 (`pickup_location_id` accepted in Checkout)."""

  METHOD = "test_pickup_location_id_accepted_as_selected_destination_id"

  def _run(
    self, fixtures: dict[str, Any] | None = None, **store_options: Any
  ) -> None:
    test = wired(
      structure_test.FulfillmentStructureTest,
      self.METHOD,
      PrecedenceStore(**store_options),
      fixtures=fixtures,
    )
    getattr(test, self.METHOD)()

  def test_skips_without_trigger(self) -> None:
    """Without `pickup_location_id`, the test skips as NO_TRIGGER."""
    with self.assertRaises(unittest.SkipTest) as caught:
      self._run()
    self.assertEqual(
      skip_category(str(caught.exception)), (NO_TRIGGER, "pickup_location_id")
    )

  def test_passes_when_pickup_location_accepted(self) -> None:
    """Echoing `selected_destination_id` and keeping destination passes."""
    self._run(fixtures={"pickup_location_id": "loc_downtown"})

  def test_fails_when_pickup_dropped_or_id_mismatched(self) -> None:
    """Dropping pickup, changing the ID, or omitting destination fails."""
    for mode in ("drop_pickup", "wrong_id", "missing_dest"):
      with self.subTest(mode=mode):
        failure(
          self._run,
          fixtures={"pickup_location_id": "loc_downtown"},
          pickup_mode=mode,
        )


class CatalogFulfillsToPrecedenceTest(unittest.TestCase):
  """Tests for FULFILLMENT-0001 (`filters.fulfills_to` over `context`)."""

  METHOD = "test_catalog_fulfills_to_takes_precedence_over_context_location"

  def _wired(
    self,
    business: CatalogLookupBusiness,
    fixtures: dict[str, Any] | None = None,
  ) -> BaseIntegrationTest:
    test = structure_test.CatalogFulfillmentPrecedenceTest(self.METHOD)
    test.client = business.client()
    test.endpoint = ENDPOINT
    test.conformance_config = {}
    test.fixture_ctx = base.DynamicFixtureContext(
      {"test_fixtures": fixtures or {}}
    )
    return test

  def test_requires_lookup_and_fulfillment_without_checkout(self) -> None:
    """Catalog-only servers can run this test without Checkout."""
    self.assertEqual(
      marker_check.required_capabilities(
        structure_test.CatalogFulfillmentPrecedenceTest, None
      ),
      {LOOKUP_CAP, FULFILLMENT_CAP},
    )
    self.assertNotIn(
      CHECKOUT_CAP,
      marker_check.required_capabilities(
        structure_test.CatalogFulfillmentPrecedenceTest, None
      ),
    )

  def test_skips_without_trigger(self) -> None:
    """Without `catalog_fulfills_to`, no lookup is sent."""
    business = CatalogLookupBusiness()
    test = self._wired(business)
    with self.assertRaises(unittest.SkipTest) as caught:
      getattr(test, self.METHOD)()
    self.assertEqual(
      skip_category(str(caught.exception)),
      (NO_TRIGGER, "catalog_fulfills_to"),
    )
    self.assertEqual(business.requests, [])

  def test_passes_when_context_does_not_override_fulfills_to(self) -> None:
    """Identical variant fulfillment scope with and without context passes."""
    business = CatalogLookupBusiness()
    getattr(self._wired(business, FULFILLS_TO_FIXTURE), self.METHOD)()
    self.assertEqual(len(business.requests), 2)
    self.assertNotIn("context", business.requests[0])
    self.assertEqual(
      business.requests[1]["context"], {"location": "loc_other_region"}
    )

  def test_fails_when_context_overrides_availability(self) -> None:
    """Availability changing when `context.location` is added fails."""
    business = CatalogLookupBusiness(context_changes_availability=True)
    msg = failure(
      getattr(self._wired(business, FULFILLS_TO_FIXTURE), self.METHOD)
    )
    self.assertIn("FULFILLMENT-0001", msg)

  def test_skips_when_baseline_omits_fulfillment_methods(self) -> None:
    """When lookup returns no variant fulfillment.methods, skips NO_TRIGGER."""
    business = CatalogLookupBusiness(omit_fulfillment=True)
    test = self._wired(business, FULFILLS_TO_FIXTURE)
    with self.assertRaises(unittest.SkipTest) as caught:
      getattr(test, self.METHOD)()
    self.assertEqual(skip_category(str(caught.exception))[0], NO_TRIGGER)


if __name__ == "__main__":
  unittest.main()
