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

"""Fulfillment tests for the UCP SDK Server."""

import uuid

from absl.testing import absltest
from framework.decorators import (
  no_rule,
  older_version,
  outside_catalog,
  requires_capability,
  scenario,
  spec_assert,
)
from shopping.base import CustomerFixture
from shopping.base import first_non_none
from shopping.base import shopping_test_data
from shopping.base import ShoppingIntegrationTestBase
from ucp_sdk.models.schemas.shopping import checkout as checkout

try:
  from ucp_sdk.models.schemas.shopping.payment import (
    Payment,
  )
except ImportError:
  from ucp_sdk.models.schemas.common.types.payment import (
    Payment,
  )
try:
  from ucp_sdk.models.schemas.shopping.types import postal_address
except ImportError:
  from ucp_sdk.models.schemas.common.types import postal_address

# Rebuild models to resolve forward references
checkout.Checkout.model_rebuild(_types_namespace={"Payment": Payment})


@requires_capability("dev.ucp.shopping.fulfillment")
class FulfillmentTest(ShoppingIntegrationTestBase):
  """Tests for fulfillment logic.

  Validated Paths:
  - POST /checkout-sessions
  - PUT /checkout-sessions/{id}
  """

  def _build_buyer_payload(self, customer: CustomerFixture) -> dict[str, str]:
    """Build a create-checkout buyer payload from a customer fixture."""
    return {
      "fullName": customer.get("full_name", "Known Customer"),
      "email": customer["email"],
    }

  def _address_matches(self, destination: dict, address: dict) -> bool:
    """Check whether a returned destination carries the address content.

    Only the fields declared in the fixture address are compared; the
    destination id is server-assigned and never part of the match.
    """
    return all(
      destination.get(field) == value
      for field, value in address.items()
      if field != "id" and value is not None
    )

  def _find_matching_destination(
    self, destinations: list[dict], address: dict
  ) -> dict | None:
    """Find the destination whose content matches the given address."""
    return next(
      (d for d in destinations if self._address_matches(d, address)), None
    )

  def _zero_cost_offered_at(
    self, quantity: int = 1, item_id: str | None = None
  ) -> bool:
    """Run the create-then-destination flow; report a zero-cost option.

    Used as the attribution control for both free-shipping rules, so a control
    leg and the leg it attributes differ in exactly one variable, the quantity
    for the order-value rule and the ordered item for the item rule.
    """
    response_json = self.create_checkout_session(
      quantity=quantity, item_id=item_id
    )
    checkout_obj = checkout.Checkout(**response_json)
    dest_data = self.fixture_ctx.get_test_destination()
    payload = {
      "methods": [
        {
          "type": "shipping",
          "id": "method_1",
          "line_item_ids": [checkout_obj.line_items[0].id],
          "destinations": [
            {
              "id": "dest_ship",
              "address_country": dest_data["address_country"],
              "postal_code": dest_data["postal_code"],
            }
          ],
          "selected_destination_id": "dest_ship",
        }
      ]
    }
    updated = checkout.Checkout(
      **self.update_checkout_session(checkout_obj, fulfillment=payload)
    )
    options = updated.model_extra["fulfillment"]["methods"][0]["groups"][0][
      "options"
    ]
    return self._get_free_shipping_option(options) is not None

  def _checkout_with_option_selected(
    self, checkout_obj, group: dict, option_id: str, address: dict
  ):
    """Select one option and return the checkout that comes back.

    Offering a zero-cost option and charging nothing for it are two claims.
    A test that only reads the offered options checks the first and says
    nothing about the second, and reading only the `fulfillment` entries
    would still miss a server that leaves that entry at zero and puts the
    charge in the grand total instead.
    """
    payload = {
      "methods": [
        {
          "type": "shipping",
          "id": "method_1",
          "line_item_ids": group.get("line_item_ids", []),
          "destinations": [address],
          "selected_destination_id": address["id"],
          "groups": [
            {
              "id": group.get("id", "group_1"),
              "line_item_ids": group.get("line_item_ids", []),
              "selected_option_id": option_id,
            }
          ],
        }
      ]
    }
    return checkout.Checkout(
      **self.update_checkout_session(checkout_obj, fulfillment=payload)
    )

  def _get_free_shipping_option(self, options: list[dict]) -> dict | None:
    """Find a fulfillment option offered at a total cost of zero."""
    for option in options:
      if any(
        t["type"] == "total" and t["amount"] == 0
        for t in option.get("totals", [])
      ):
        return option
    return None

  @no_rule(
    "fulfillment.md, Overview: Checkout fulfillment covers 'selection and "
    "cost'; no keyword says the total includes the selected option's cost"
  )
  def test_fulfillment_flow(self) -> None:
    """Test the complete fulfillment selection flow.

    Given a newly created checkout session,
    When a fulfillment address is added and a fulfillment option is selected,
    Then the checkout totals should update to include the selected fulfillment
    cost.
    """
    response_json = self.create_checkout_session(select_fulfillment=False)
    checkout_obj = checkout.Checkout(**response_json)

    # 1. Update with Fulfillment Address
    # We explicitly construct the extended fulfillment payload here because
    # the helper method assumes a flatter, older structure.
    # Use dynamic destination address from fixture_ctx or CSV fallback
    ctx = getattr(self, "fixture_ctx", None)
    dest_data = ctx.get_test_destination() if ctx else None
    if not dest_data:
      addr_csv = shopping_test_data.addresses[0]
      dest_data = {
        "street": addr_csv["street_address"],
        "city": addr_csv["city"],
        "state": addr_csv["state"],
        "postal_code": addr_csv["postal_code"],
        "country": addr_csv["country"],
      }
    address = postal_address.PostalAddress(
      full_name="John Doe",
      street_address=dest_data.get(
        "street_address", dest_data.get("street", "123 Market St")
      ),
      address_locality=first_non_none(
        dest_data, "address_locality", "locality", "city"
      ),
      address_region=first_non_none(
        dest_data, "address_region", "region", "state"
      ),
      postal_code=dest_data.get("postal_code", "94105"),
      address_country=dest_data.get(
        "address_country", dest_data.get("country", "US")
      ),
    )

    # Construct fulfillment payload
    address_data = address.model_dump(exclude_none=True)
    address_data["id"] = "dest_1"  # Mock ID matching the injected address

    fulfillment_payload = {
      "methods": [
        {
          "type": "shipping",
          "id": "method_1",
          "line_item_ids": [checkout_obj.line_items[0].id],
          "destinations": [address_data],
          "selected_destination_id": "dest_1",
        }
      ]
    }

    response_json = self.update_checkout_session(
      checkout_obj, fulfillment=fulfillment_payload
    )
    checkout_with_options = checkout.Checkout(**response_json)

    # Verify options are generated in the nested structure
    methods = (
      response_json.get("fulfillment", {})
      .get("root", response_json.get("fulfillment", {}))
      .get("methods", [])
    )
    self.assertTrue(methods)
    method = methods[0]
    self.assertTrue(method.get("groups"))
    group = method["groups"][0]
    options = group.get("options", [])

    self.assertTrue(
      options,
      f"Fulfillment options not generated. Resp: {response_json}",
    )

    # 2. Select each kind of option the server offers
    # The totals assertion below compares the `fulfillment` entry against the
    # cost of the option selected here, so the two kinds of option test
    # different things: a priced one proves the cost reaches the totals, and
    # a zero-cost one proves the buyer is charged nothing for it. Checking
    # only the first listed leaves the other kind unchecked, so both are
    # selected in turn when the server offers both. A zero-cost selection
    # does not distinguish a `fulfillment` entry of zero from no entry at
    # all, since both sum to zero, and the spec does not require one.
    def _option_total(option: dict) -> int:
      return next(
        (t["amount"] for t in option["totals"] if t["type"] == "total"), 0
      )

    priced = next((o for o in options if _option_total(o) != 0), None)
    free = next((o for o in options if _option_total(o) == 0), None)
    selections = [o for o in (priced, free) if o is not None]

    for selected in selections:
      option_id = selected["id"]
      option_cost = _option_total(selected)

      # Update payload to select the option
      # We must preserve the destination to keep options available
      fulfillment_payload["methods"][0]["groups"] = [
        {
          "id": group.get("id", "group_1"),
          "line_item_ids": group.get("line_item_ids", []),
          "selected_option_id": option_id,
        }
      ]

      response_json = self.update_checkout_session(
        checkout_with_options, fulfillment=fulfillment_payload
      )
      final_checkout = checkout.Checkout(**response_json)

      # The selected option's cost appears as the checkout's `fulfillment`
      # total(s), and the grand total obeys the spec's own check
      # (checkout/index.md, Verification): the sum of every non-`total` entry
      # equals the `total` entry. Tax, fees and discounts are the business's
      # own, so the total is not assumed to be price + shipping.
      entries = [(t.type, t.amount) for t in final_checkout.totals]
      fulfillment_total = sum(
        t.amount for t in final_checkout.totals if t.type == "fulfillment"
      )
      self.assertEqual(
        fulfillment_total,
        option_cost,
        msg=(
          f"The fulfillment totals should add up to the cost of the selected"
          f" option {option_id!r}, {option_cost}; the totals are {entries}"
        ),
      )
      # Inside the loop on purpose. Run once after it and this only ever
      # checks the last selection, which hides a grand total that is wrong
      # for a priced option whenever a free one is offered alongside.
      self.assert_totals_consistent(
        final_checkout, self.fixture_ctx.get_test_price()
      )

  @scenario(
    "the domestic and international destinations offer the option IDs set "
    "in the fixtures, which are the store's own data"
  )
  def test_dynamic_fulfillment(self) -> None:
    """Test that fulfillment options are dynamically generated based on address.

    Given a checkout session,
    When the fulfillment address is updated to the domestic destination, then
    the option id declared for it in the fixtures is available.
    When the fulfillment address is updated to the international destination,
    then the option id declared for it in the fixtures is available.
    """
    dynamic = self.require_trigger("dynamic_fulfillment")

    response_json = self.create_checkout_session(select_fulfillment=False)
    checkout_obj = checkout.Checkout(**response_json)

    # 1. Update with the domestic destination
    domestic = dynamic["domestic"]
    domestic_dest = {
      "id": "dest_domestic",
      **domestic["destination"],
    }
    fulfillment_domestic = {
      "methods": [
        {
          "type": "shipping",
          "id": "method_1",
          "line_item_ids": [checkout_obj.line_items[0].id],
          "destinations": [domestic_dest],
          "selected_destination_id": "dest_domestic",
        }
      ]
    }

    response_json = self.update_checkout_session(
      checkout_obj, fulfillment=fulfillment_domestic
    )
    domestic_checkout = checkout.Checkout(**response_json)

    # Check that the declared domestic option is available
    options = domestic_checkout.model_extra["fulfillment"]["methods"][0][
      "groups"
    ][0]["options"]
    self.assertTrue(
      options
      and any(o["id"] == domestic["expected_option_id"] for o in options),
      "Expected domestic option "
      f"{domestic['expected_option_id']}, got {options}",
    )

    # 2. Update with the international destination
    international = dynamic["international"]
    international_dest = {
      "id": "dest_international",
      **international["destination"],
    }
    fulfillment_international = {
      "methods": [
        {
          "type": "shipping",
          "id": "method_1",
          "line_item_ids": [checkout_obj.line_items[0].id],
          "destinations": [international_dest],
          "selected_destination_id": "dest_international",
        }
      ]
    }

    response_json = self.update_checkout_session(
      domestic_checkout, fulfillment=fulfillment_international
    )
    international_checkout = checkout.Checkout(**response_json)

    # Check that the declared international option is available
    options = international_checkout.model_extra["fulfillment"]["methods"][0][
      "groups"
    ][0]["options"]
    self.assertTrue(
      options
      and any(o["id"] == international["expected_option_id"] for o in options),
      "Expected international option "
      f"{international['expected_option_id']}, got {options}",
    )

  @scenario(
    "an unknown buyer gets no saved addresses filled in; filling in a "
    "buyer's saved addresses is a store feature no rule requires"
  )
  def test_unknown_customer_no_address(self) -> None:
    """Test that an unknown customer gets no automatic address injection."""
    # Create checkout with a randomized buyer email so it cannot collide
    # with a customer that the server under test happens to know.
    response_json = self.create_checkout_session(
      buyer={
        "fullName": "Unknown Person",
        "email": f"unknown-{uuid.uuid4().hex}@example.com",
      },
      select_fulfillment=False,
    )
    checkout_obj = checkout.Checkout(**response_json)

    # Trigger fulfillment update (empty payload to trigger sync)
    response_json = self.update_checkout_session(
      checkout_obj,
      fulfillment={
        "methods": [
          {
            "id": "method_1",
            "type": "shipping",
            "line_item_ids": [checkout_obj.line_items[0].id],
          }
        ]
      },
    )
    updated_checkout = checkout.Checkout(**response_json)

    # Verify no destinations injected
    method = updated_checkout.model_extra["fulfillment"]["methods"][0]
    destinations = method.get("destinations")
    self.assertTrue(destinations is None or len(destinations) == 0)

  @scenario(
    "a known buyer with no saved addresses gets none filled in; filling in "
    "a user-authenticated buyer's saved addresses is a store feature no "
    "rule requires"
  )
  def test_known_customer_no_address(self) -> None:
    """Test that a known customer with no stored address gets no injection."""
    customer = self.require_trigger("known_customer_without_address")
    self.act_as(customer, key="known_customer_without_address")
    response_json = self.create_checkout_session(
      buyer=self._build_buyer_payload(customer),
      select_fulfillment=False,
    )
    checkout_obj = checkout.Checkout(**response_json)

    response_json = self.update_checkout_session(
      checkout_obj,
      fulfillment={
        "methods": [
          {
            "id": "method_1",
            "type": "shipping",
            "line_item_ids": [checkout_obj.line_items[0].id],
          }
        ]
      },
    )
    updated_checkout = checkout.Checkout(**response_json)

    method = updated_checkout.model_extra["fulfillment"]["methods"][0]
    destinations = method.get("destinations")
    self.assertTrue(destinations is None or len(destinations) == 0)

  @scenario(
    "a known, user-authenticated buyer's saved addresses are filled in as "
    "destinations; filling them in is a store feature no rule requires"
  )
  def test_known_customer_one_address(self) -> None:
    """Test that a known customer's stored addresses get injected."""
    customer = self.require_trigger("known_customer")
    self.act_as(customer)
    if not customer.get("addresses"):
      self.skip_no_trigger("known_customer with stored addresses")
    stored_addresses = customer["addresses"]

    response_json = self.create_checkout_session(
      buyer=self._build_buyer_payload(customer),
      select_fulfillment=False,
    )
    checkout_obj = checkout.Checkout(**response_json)

    response_json = self.update_checkout_session(
      checkout_obj,
      fulfillment={
        "methods": [
          {
            "id": "method_1",
            "type": "shipping",
            "line_item_ids": [checkout_obj.line_items[0].id],
          }
        ]
      },
    )
    updated_checkout = checkout.Checkout(**response_json)

    method = updated_checkout.model_extra["fulfillment"]["methods"][0]
    destinations = method.get("destinations")
    self.assertTrue(destinations, "Stored addresses were not injected")
    self.assertGreaterEqual(len(destinations), len(stored_addresses))
    for address in stored_addresses:
      self.assertIsNotNone(
        self._find_matching_destination(destinations, address),
        f"Stored address {address} not found in destinations {destinations}",
      )

  @spec_assert(
    "REQ-SHOPPING-FULFILLMENT-0012",  # same selected_destination_id returned
    "REQ-SHOPPING-FULFILLMENT-0013",  # one matching typed destination entry
    "REQ-SHOPPING-FULFILLMENT-0015",  # no silent substitution of destination
  )
  def test_known_customer_multiple_addresses_selection(self) -> None:
    """Test selecting between multiple addresses for a known customer."""
    customer = self.require_trigger("known_customer")
    self.act_as(customer)
    stored_addresses = customer.get("addresses", [])
    if len(stored_addresses) < 2:
      self.skip_no_trigger("known_customer with at least two stored addresses")

    response_json = self.create_checkout_session(
      buyer=self._build_buyer_payload(customer),
      select_fulfillment=False,
    )
    checkout_obj = checkout.Checkout(**response_json)

    # Trigger injection
    response_json = self.update_checkout_session(
      checkout_obj,
      fulfillment={
        "methods": [
          {
            "id": "method_1",
            "type": "shipping",
            "line_item_ids": [checkout_obj.line_items[0].id],
          }
        ]
      },
    )
    updated_checkout = checkout.Checkout(**response_json)

    method = updated_checkout.model_extra["fulfillment"]["methods"][0]
    destinations = method.get("destinations") or []
    self.assertGreaterEqual(len(destinations), len(stored_addresses))

    # Find each stored address by content; ids are server-assigned.
    matches = []
    for address in stored_addresses:
      match = self._find_matching_destination(destinations, address)
      self.assertIsNotNone(
        match,
        f"Stored address {address} not found in destinations {destinations}",
      )
      matches.append(match)

    # Select the second stored address by its server-assigned id.
    target_address = stored_addresses[1]
    target_id = matches[1].get("id")
    self.assertTrue(target_id, f"Destination has no id: {matches[1]}")

    fulfillment_payload = {
      "methods": [
        {
          "id": method.get("id", "method_1"),
          "type": "shipping",
          "selected_destination_id": target_id,
          "line_item_ids": [checkout_obj.line_items[0].id],
        }
      ]
    }
    response_json = self.update_checkout_session(
      updated_checkout, fulfillment=fulfillment_payload
    )
    final_checkout = checkout.Checkout(**response_json)

    # Verify selection in hierarchical model
    self.assertEqual(
      final_checkout.model_extra["fulfillment"]["methods"][0][
        "selected_destination_id"
      ],
      target_id,
    )

    # Verify the selected destination carries the expected address content
    method = final_checkout.model_extra["fulfillment"]["methods"][0]
    selected_dest = next(
      d for d in method["destinations"] if d["id"] == target_id
    )
    self.assertTrue(
      self._address_matches(selected_dest, target_address),
      f"Selected destination {selected_dest} does not match {target_address}",
    )

  @older_version(
    "2026-04-08",
    "accepts a server-substituted selected_destination_id; the draft "
    "forbids returning a different one (REQ-SHOPPING-FULFILLMENT-0015)",
  )
  def test_known_customer_new_address(self) -> None:
    """Test that providing a new address works for a known customer."""
    customer = self.require_trigger("known_customer")
    # The address is the platform's own, so nothing stored is expected back.
    self.act_as(customer, expects_stored_state=False)

    response_json = self.create_checkout_session(
      buyer=self._build_buyer_payload(customer)
    )
    checkout_obj = checkout.Checkout(**response_json)

    # Provide a new explicit destination, built from the configured
    # shippable test destination rather than a hardcoded locale. The
    # client-side id is randomized so reruns cannot collide with state
    # the server persisted for this customer earlier.
    dest_data = self.fixture_ctx.get_test_destination()
    new_dest_id = f"dest_new_{uuid.uuid4().hex[:12]}"
    new_address = {
      "id": new_dest_id,
      "address_country": dest_data["address_country"],
      "postal_code": dest_data["postal_code"],
      "street_address": dest_data["street_address"],
    }
    if any(
      self._address_matches(new_address, stored)
      for stored in customer.get("addresses", [])
    ):
      self.skip_no_trigger(
        "a shipping_locations.domestic_destination that is not one of "
        "known_customer's stored addresses"
      )

    fulfillment_payload = {
      "methods": [
        {
          "type": "shipping",
          "id": "method_1",
          "line_item_ids": [checkout_obj.line_items[0].id],
          "destinations": [new_address],
          "selected_destination_id": new_dest_id,
        }
      ]
    }

    response_json = self.update_checkout_session(
      checkout_obj, fulfillment=fulfillment_payload
    )
    updated_checkout = checkout.Checkout(**response_json)

    method = updated_checkout.model_extra["fulfillment"]["methods"][0]

    # Should see the new address (and potentially the injected ones if the
    # server merges them). The server returns a union of known + provided.
    # The server may keep the client-supplied id or canonicalize the
    # destination to an id of its own (e.g. when it already stores
    # identical content for this customer), so match on content.
    destinations = method.get("destinations") or []
    self.assertGreaterEqual(len(destinations), 1)
    provided_content = {k: v for k, v in new_address.items() if k != "id"}
    match = self._find_matching_destination(destinations, provided_content)
    self.assertIsNotNone(
      match,
      f"Provided address {provided_content} not found in destinations"
      f" {destinations}",
    )

    # The requested selection should resolve to that destination — either
    # under the client-supplied id or the server's canonical id for it.
    self.assertIn(
      method.get("selected_destination_id"),
      {new_dest_id, match.get("id")},
      "Selection does not resolve to the provided destination",
    )

    # And the server should compute options for the provided destination
    group = method["groups"][0]
    self.assertTrue(
      group.get("options"),
      f"No fulfillment options generated for new destination: {group}",
    )

  @scenario(
    "a user-authenticated buyer's resubmitted saved-address content comes "
    "back under its existing ID, a store feature (address de-duplication) "
    "that no rule covers"
  )
  def test_known_user_existing_address_reuse(self) -> None:
    """Test that an existing address is reused (same ID returned).

    Given a known user with existing addresses in the database,
    When an update provides an address matching an existing one (content-wise),
    Then the server should reuse the existing address ID.
    """
    customer = self.require_trigger("known_customer")
    self.act_as(customer)
    if not customer.get("addresses"):
      self.skip_no_trigger("known_customer with stored addresses")
    stored_address = customer["addresses"][0]

    response_json = self.create_checkout_session(
      buyer=self._build_buyer_payload(customer),
      select_fulfillment=False,
    )
    checkout_obj = checkout.Checkout(**response_json)

    # Trigger injection to learn the server-assigned id of the stored address
    response_json = self.update_checkout_session(
      checkout_obj,
      fulfillment={
        "methods": [
          {
            "id": "method_1",
            "type": "shipping",
            "line_item_ids": [checkout_obj.line_items[0].id],
          }
        ]
      },
    )
    injected_checkout = checkout.Checkout(**response_json)
    method = injected_checkout.model_extra["fulfillment"]["methods"][0]
    injected = self._find_matching_destination(
      method.get("destinations") or [], stored_address
    )
    self.assertIsNotNone(
      injected, f"Stored address {stored_address} was not injected"
    )
    injected_id = injected.get("id")
    self.assertTrue(injected_id, f"Injected destination has no id: {injected}")

    # Send the same address content back without an ID
    matching_address = {k: v for k, v in stored_address.items() if k != "id"}
    matching_address["id"] = ""

    fulfillment_payload = {
      "methods": [
        {
          "type": "shipping",
          "id": "method_1",
          "line_item_ids": [checkout_obj.line_items[0].id],
          "destinations": [matching_address],
        }
      ]
    }

    response_json = self.update_checkout_session(
      injected_checkout, fulfillment=fulfillment_payload
    )
    updated_checkout = checkout.Checkout(**response_json)

    method = updated_checkout.model_extra["fulfillment"]["methods"][0]
    self.assertIsNotNone(method["destinations"])
    self.assertGreaterEqual(len(method["destinations"]), 1)

    # The matching content should still be served under the existing id
    match_ids = [
      d.get("id")
      for d in method["destinations"]
      if self._address_matches(d, stored_address)
    ]
    self.assertIn(
      injected_id,
      match_ids,
      "Resubmitted stored address was not reused under its existing id",
    )

  @staticmethod
  def _all_destinations(checkout_json: dict) -> list[dict]:
    """Return every destination of every fulfillment method in a response."""
    fulfillment = checkout_json.get("fulfillment")
    if not isinstance(fulfillment, dict):
      return []
    root = fulfillment.get("root")
    container = root if isinstance(root, dict) else fulfillment
    methods = container.get("methods") or []
    return [
      destination
      for method in methods
      if isinstance(method, dict)
      for destination in method.get("destinations") or []
      if isinstance(destination, dict)
    ]

  @outside_catalog(
    "common/identity-linking/index.md, Business-Populated Response Values "
    "(a page the catalog doesn't cover): 'Businesses MUST NOT return "
    "stored user-specific state unless the request is user-authenticated "
    "and authorized for the operation'"
  )
  def test_saved_addresses_need_a_user_authenticated_request(self) -> None:
    """Test that an email alone brings back none of a buyer's saved addresses.

    Given a known customer the business stores addresses for,
    When a checkout names that customer's email on requests that carry no
    user credentials,
    Then none of the stored addresses is offered as a destination.

    The rule is stated from 2026-08-25, so the release is checked first: an
    older server is not applicable whatever its fixtures declare. The
    requests carry what every request of the suite carries, the platform's
    own credentials among it; the customer's `headers` are what would make
    them user-authenticated, and they are left out. A business that gates
    checkout on user authentication may refuse an unauthenticated create or
    update with 401 or 403, which also satisfies the rule.
    """
    self.skip_unless_server_implements(
      self.STORED_STATE_NEEDS_USER_AUTH_SINCE,
      "dev.ucp.shopping.checkout",
      what="that stored user state needs a user-authenticated request",
    )
    customer = self.require_trigger("known_customer")
    stored_addresses = customer.get("addresses") or []
    if not stored_addresses:
      self.skip_no_trigger("known_customer with stored addresses")

    create_payload = self.create_checkout_payload(
      buyer=self._build_buyer_payload(customer),
      include_fulfillment=False,
    )
    create_response = self.client.post(
      self.get_shopping_url("/checkout-sessions"),
      json=create_payload.model_dump(
        mode="json", by_alias=True, exclude_none=True
      ),
      headers=self.get_headers(),
    )
    if create_response.status_code in (401, 403):
      return
    self.assert_response_status(create_response, [200, 201])
    response_json = create_response.json()
    offered = self._all_destinations(response_json)
    checkout_obj = checkout.Checkout(**response_json)

    # The update that makes a business fill in a buyer's addresses.
    update_response = self.client.put(
      self.get_shopping_url(f"/checkout-sessions/{checkout_obj.id}"),
      json=self.checkout_update_payload(
        checkout_obj,
        fulfillment={
          "methods": [
            {
              "id": "method_1",
              "type": "shipping",
              "line_item_ids": [checkout_obj.line_items[0].id],
            }
          ]
        },
      ),
      headers=self.get_headers(),
    )
    if update_response.status_code not in (401, 403):
      self.assert_response_status(update_response, 200)
      offered += self._all_destinations(update_response.json())

    returned = [
      address
      for address in stored_addresses
      if self._find_matching_destination(offered, address) is not None
    ]
    self.assertFalse(
      returned,
      "The business offered the buyer's stored addresses to a request that "
      f"names the buyer by email and is not user-authenticated: {returned} "
      "(identity-linking, Business-Populated Response Values: a business "
      "MUST NOT return stored user-specific state unless the request is "
      "user-authenticated and authorized for the operation)",
    )

  @scenario(
    "a zero-cost option above the store's free-shipping threshold (fixtures)"
  )
  def test_free_shipping_on_expensive_order(self) -> None:
    """Test that free shipping is offered above the configured threshold."""
    threshold = self.require_trigger("free_shipping_min_subtotal")

    # Order enough items to push the subtotal strictly above the threshold.
    price = self.fixture_ctx.get_test_price()
    quantity = threshold // price + 1

    response_json = self.create_checkout_session(quantity=quantity)
    checkout_obj = checkout.Checkout(**response_json)

    dest_data = self.fixture_ctx.get_test_destination()
    address = {
      "id": "dest_ship",
      "address_country": dest_data["address_country"],
      "postal_code": dest_data["postal_code"],
    }

    fulfillment_payload = {
      "methods": [
        {
          "type": "shipping",
          "id": "method_1",
          "line_item_ids": [checkout_obj.line_items[0].id],
          "destinations": [address],
          "selected_destination_id": "dest_ship",
        }
      ]
    }

    response_json = self.update_checkout_session(
      checkout_obj, fulfillment=fulfillment_payload
    )
    updated_checkout = checkout.Checkout(**response_json)

    group = updated_checkout.model_extra["fulfillment"]["methods"][0]["groups"][
      0
    ]
    options = group["options"]

    # A zero-cost option must be offered; its id and title are the
    # server's own to choose.
    free_shipping_option = self._get_free_shipping_option(options)
    self.assertIsNotNone(
      free_shipping_option,
      "No zero-cost fulfillment option offered above the configured"
      f" free-shipping threshold. Options: {options}",
    )

    # The assertion held. Decide whether it can be credited to the order-value
    # rule, by repeating the flow strictly below the threshold. A zero-cost
    # option there means something else is paying for shipping, so this run
    # shows nothing about the rule under test. Withdraw the pass; never
    # suppress the failure above, which is why this runs after the assertion.
    # `(threshold - 1) // price` is the largest quantity whose subtotal is
    # strictly below the threshold, which matters when the threshold is an
    # exact multiple of the price: `quantity - 1` would land on it, and the
    # rule is `subtotal >= threshold`.
    below_quantity = (threshold - 1) // price
    if below_quantity < 1:
      self.skip_no_trigger(
        "free_shipping_min_subtotal above the price of valid_item, so that"
        " some smaller order falls below the threshold: one unit of"
        f" {self.fixture_ctx.get_test_sku()} costs {price} minor units and"
        f" the declared threshold is {threshold}, so every order already"
        " meets it and a zero-cost option cannot be attributed to the"
        " order-value rule"
      )
    if self._zero_cost_offered_at(quantity=below_quantity):
      self.skip_not_exercised(
        "a zero-cost fulfillment option is offered below the declared"
        f" free-shipping threshold as well ({threshold} minor units, probed at"
        f" quantity {below_quantity}), so this server offers one either side"
        " of the threshold and the result cannot be attributed to the"
        " order-value rule."
      )

    # Offering the option and charging nothing for it are two claims. Select
    # it and read the resulting `fulfillment` total, so a server that lists a
    # zero-cost option and then bills for it does not pass.
    selected = self._checkout_with_option_selected(
      updated_checkout, group, free_shipping_option["id"], address
    )
    charged = sum(
      total.amount for total in selected.totals if total.type == "fulfillment"
    )
    self.assertEqual(
      charged,
      0,
      "The server offered a zero-cost fulfillment option above the"
      f" free-shipping threshold but charged {charged} minor units once it"
      " was selected.",
    )
    # The entries alone would miss a charge that reaches only the grand
    # total, so the spec formula is checked on this selection too. The
    # expected subtotal comes from the declared fixtures, not from any
    # response: a server that inflates the subtotal does so in every
    # response, so comparing one of its answers with another of its answers
    # would agree with itself whatever it charged.
    self.assert_totals_consistent(selected, price * quantity)

  @scenario("a zero-cost option for the store's free-shipping item (fixtures)")
  def test_free_shipping_for_specific_item(self) -> None:
    """Test that free shipping is offered for eligible items."""
    eligible_sku = self.require_trigger("free_shipping_item_sku")

    response_json = self.create_checkout_session(item_id=eligible_sku)
    checkout_obj = checkout.Checkout(**response_json)

    dest_data = self.fixture_ctx.get_test_destination()
    address = {
      "id": "dest_ship",
      "address_country": dest_data["address_country"],
      "postal_code": dest_data["postal_code"],
    }

    fulfillment_payload = {
      "methods": [
        {
          "type": "shipping",
          "id": "method_1",
          "line_item_ids": [checkout_obj.line_items[0].id],
          "destinations": [address],
          "selected_destination_id": "dest_ship",
        }
      ]
    }

    response_json = self.update_checkout_session(
      checkout_obj, fulfillment=fulfillment_payload
    )
    updated_checkout = checkout.Checkout(**response_json)

    group = updated_checkout.model_extra["fulfillment"]["methods"][0]["groups"][
      0
    ]
    options = group["options"]

    # A zero-cost option must be offered; its id and title are the
    # server's own to choose.
    free_shipping_option = self._get_free_shipping_option(options)
    self.assertIsNotNone(
      free_shipping_option,
      "No zero-cost fulfillment option offered for the configured"
      f" free-shipping-eligible item. Options: {options}",
    )

    # The assertion held. Decide whether it can be credited to the item rule.
    # Two things can produce a zero-cost option for this cart instead: the
    # order-value rule reaching it, and shipping that is free for every cart.
    # The first is arithmetic against the declared threshold, the second needs
    # a probe, so both run. Either withdraws the pass; neither can suppress
    # the failure above, which is why they run after it.
    threshold = self.fixture_ctx.get_free_shipping_min_subtotal()
    if threshold is not None:
      # From the line items, not from `totals`. `create_checkout_session`
      # selects a fulfillment option, so a server that bills a free option
      # through the subtotal has already inflated the `subtotal` entry here.
      # Reading it would let that charge push the cart over the threshold
      # and withdraw the pass, turning the `Subtotal mismatch` failure below
      # into a skip. This is the same baseline the assertion at the end of
      # this test uses.
      subtotal = sum(
        item.item.price * item.quantity for item in checkout_obj.line_items
      )
      if subtotal >= threshold:
        self.skip_no_trigger(
          "free_shipping_min_subtotal above the price of"
          f" free_shipping_item_sku: this cart of {eligible_sku} comes to"
          f" {subtotal} minor units against a declared threshold of"
          f" {threshold}, so the order-value rule covers it and a zero-cost"
          " option cannot be attributed to the item rule"
        )

    control_sku = self.fixture_ctx.get_test_sku()
    control_price = self.fixture_ctx.get_test_price()
    if threshold is not None and control_price >= threshold:
      self.skip_no_trigger(
        "free_shipping_min_subtotal above the price of valid_item as well:"
        f" one {control_sku} costs {control_price} minor units against a"
        f" declared threshold of {threshold}, so the order-value rule covers"
        " the control cart too and the probe below cannot tell the two rules"
        " apart"
      )
    if control_sku == eligible_sku:
      self.skip_no_trigger(
        "free_shipping_item_sku differing from valid_item.sku, so that some"
        f" ineligible item exists to compare against: both are {eligible_sku},"
        " so a zero-cost option cannot be attributed to the item rule"
      )
    if self._zero_cost_offered_at(item_id=control_sku):
      self.skip_not_exercised(
        f"a zero-cost fulfillment option is offered for `{control_sku}` too,"
        f" which `free_shipping_item_sku` does not name, so a free option for"
        f" `{eligible_sku}` cannot be attributed to the item rule"
      )

    # Same two claims as the threshold test: offered, and not charged for.
    selected = self._checkout_with_option_selected(
      updated_checkout, group, free_shipping_option["id"], address
    )
    charged = sum(
      total.amount for total in selected.totals if total.type == "fulfillment"
    )
    self.assertEqual(
      charged,
      0,
      "The server offered a zero-cost fulfillment option for"
      f" `{eligible_sku}` but charged {charged} minor units once it was"
      " selected.",
    )
    # As above. The eligible item has no declared price, so the baseline is
    # the line items the server echoed back, which is still its own data but
    # is at least independent of the totals being checked.
    self.assert_totals_consistent(
      selected,
      sum(item.item.price * item.quantity for item in selected.line_items),
    )


if __name__ == "__main__":
  absltest.main()
