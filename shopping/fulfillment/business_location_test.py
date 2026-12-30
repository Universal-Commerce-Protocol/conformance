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

"""Conformance test for the Business Location Destination shape.

fulfillment.md, Destinations > Business Location Destination: "The
Business **MUST** return `type: "business_location"`, `id`, and its
Buyer-facing `name`, and **MAY** return its Postal Address in `address`."
That is REQ-SHOPPING-FULFILLMENT-0009, a MUST since 2026-08-25, and no test
looks at a business location today.

Business locations are response-only: under a `pickup` method the business
enumerates them in `destinations[]`, and the platform selects one through
`selected_destination_id`. The test reads every destination the business
returns on create; if none is a business location, it asks for a `pickup`
method for the first line item (type and line items only, since
`destinations[]` is not a request field there) and reads the update and a
later Get Checkout.

Each `business_location` destination must carry a non-empty string `id`
and a non-empty string `name`. A destination listed under a `pickup` method
must also say `type: "business_location"`: a pickup location without that
type is a business location the business did not label.

A business that offers no pickup, refuses the pickup request, or returns
no business location is not checked: the rule only binds what the business
returns, so the test skips as not exercised.
"""

from typing import Any

from absl.testing import absltest
from framework.decorators import requires_capability
from framework.decorators import spec_assert
from framework.sdk_models import Checkout
from shopping.base import ShoppingIntegrationTestBase

_FULFILLMENT_CAPABILITY = "dev.ucp.shopping.fulfillment"
_BUSINESS_LOCATION = "business_location"


def _methods(response_json: Any) -> list[dict]:
  """Return the fulfillment ``methods[]`` from a raw checkout response."""
  if not isinstance(response_json, dict):
    return []
  fulfillment = response_json.get("fulfillment")
  if not isinstance(fulfillment, dict):
    return []
  if "methods" not in fulfillment and isinstance(fulfillment.get("root"), dict):
    fulfillment = fulfillment["root"]
  methods = fulfillment.get("methods")
  if not isinstance(methods, list):
    return []
  return [m for m in methods if isinstance(m, dict)]


def business_locations(response_json: Any) -> list[tuple[str, dict]]:
  """Return the business locations a checkout response lists, with paths.

  A destination counts when its `type` is `business_location`, or when it
  sits under a `pickup` method, where every destination is one.
  """
  found = []
  for m, method in enumerate(_methods(response_json)):
    pickup = method.get("type") == "pickup"
    destinations = method.get("destinations")
    if not isinstance(destinations, list):
      continue
    for d, destination in enumerate(destinations):
      if not isinstance(destination, dict):
        continue
      if pickup or destination.get("type") == _BUSINESS_LOCATION:
        found.append(
          (f"$.fulfillment.methods[{m}].destinations[{d}]", destination)
        )
  return found


def location_problems(path: str, destination: dict) -> list[str]:
  """Say what a business location lacks of `type`, `id` and `name`."""
  problems = []
  if destination.get("type") != _BUSINESS_LOCATION:
    problems.append(
      f"{path} is a pickup location with type"
      f" {destination.get('type')!r}, not 'business_location'"
    )
  for field in ("id", "name"):
    value = destination.get(field)
    if not isinstance(value, str) or not value.strip():
      problems.append(f"{path}.{field} is {value!r}, not a non-empty string")
  return problems


@requires_capability(_FULFILLMENT_CAPABILITY)
class BusinessLocationTest(ShoppingIntegrationTestBase):
  """Business Location Destinations carry their type, id and name.

  Validated Paths:
  - POST /checkout-sessions
  - PUT /checkout-sessions/{id}
  - GET /checkout-sessions/{id}
  """

  @spec_assert(
    "REQ-SHOPPING-FULFILLMENT-0009",  # business_location: type, id, name
  )
  def test_business_locations_carry_type_id_and_name(self) -> None:
    """Every business location says its type, id and buyer-facing name.

    Given a checkout whose business returns pickup locations, on create or
    once the platform asks for a pickup method,
    When a destination is a business location,
    Then it carries `type: "business_location"`, a non-empty `id` and a
    non-empty `name` (fulfillment.md, Business Location Destination).
    """
    created = self.create_checkout_session(select_fulfillment=False)
    seen = {"the create response": business_locations(created)}

    if not seen["the create response"]:
      # The update below replaces fulfillment, so the returned value, which
      # the business may have sent malformed, is not validated or carried over.
      checkout_obj = Checkout(
        **{k: v for k, v in created.items() if k != "fulfillment"}
      )
      fulfillment = {
        "methods": [
          {
            "type": "pickup",
            "line_item_ids": [created["line_items"][0]["id"]],
          }
        ]
      }
      url = self.get_shopping_url(f"/checkout-sessions/{created['id']}")
      response = self.client.put(
        url,
        json=self.checkout_update_payload(
          checkout_obj, fulfillment=fulfillment
        ),
        headers=self.get_headers(),
      )
      # A business without pickup may refuse the method with a 4xx or an
      # in-band Error Response; the rule does not cover that, so a refusal
      # leaves nothing to check. A 5xx is a server error, not a refusal.
      # A 200 that is neither a checkout nor that Error Response is a
      # broken answer: checkout_from fails it, including a body that is
      # not JSON.
      if response.status_code == 200:
        try:
          body = response.json()
        except ValueError:
          body = None
        if not (
          isinstance(body, dict)
          and isinstance(body.get("ucp"), dict)
          and body["ucp"].get("status") == "error"
          and not body.get("id")
        ):
          updated = self.checkout_from(response, "Update Checkout")
          seen["the update that asks for pickup"] = business_locations(updated)
          response = self.client.get(url, headers=self.get_headers())
          self.assert_response_status(response, 200)
          read = self.checkout_from(response, "Get Checkout")
          seen["Get Checkout after the update"] = business_locations(read)
      elif not 400 <= response.status_code < 500:
        self.assert_response_status(response, 200)

    if not any(seen.values()):
      self.skip_not_exercised(
        "the business returns no business_location destination, on create"
        " or for a pickup method"
      )

    problems = [
      f"{where}: {problem}"
      for where, locations in seen.items()
      for path, destination in locations
      for problem in location_problems(path, destination)
    ]
    self.assertFalse(
      problems,
      "A Business Location Destination MUST carry type"
      ' "business_location", id, and its buyer-facing name:\n'
      + "\n".join(problems),
    )


if __name__ == "__main__":
  absltest.main()
