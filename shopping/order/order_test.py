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

"""Order tests for the UCP SDK Server."""

import datetime
import uuid
from absl import flags
from absl.testing import absltest
from framework.decorators import (
  requires_capability,
  scenario,
  spec_assert,
)
from pydantic import AnyUrl
from shopping.base import get_valid_payment_payload
from shopping.base import shopping_test_data
from shopping.base import ShoppingIntegrationTestBase
from ucp_sdk.models.schemas.shopping import checkout as checkout
from ucp_sdk.models.schemas.shopping import order

try:
  from ucp_sdk.models.schemas.shopping.payment import (
    Payment,
  )
except ImportError:
  from ucp_sdk.models.schemas.common.types.payment import (
    Payment,
  )
from ucp_sdk.models.schemas.shopping.types import adjustment
from ucp_sdk.models.schemas.shopping.types import fulfillment_event

try:
  from ucp_sdk.models.schemas.shopping.types import total
except ImportError:
  from ucp_sdk.models.schemas.common.types import total

# Rebuild models to resolve forward references
checkout.Checkout.model_rebuild(_types_namespace={"Payment": Payment})

FLAGS = flags.FLAGS


@requires_capability("dev.ucp.shopping.order")
class OrderTest(ShoppingIntegrationTestBase):
  """Tests for order management.

  Validated Paths:
  - GET /orders/{id}
  - PUT /orders/{id}
  """

  @spec_assert(
    "REQ-SHOPPING-ORDER-0008",  # full order entity on every response
  )
  def test_order_retrieval(self) -> None:
    """Test successful order retrieval.

    Given a completed checkout/order,
    When a GET request is sent to /orders/{id},
    Then the response should be 200 OK and return the correct order data with
    matching IDs.
    """
    checkout_data = self.create_checkout_session()
    checkout_id = checkout_data["id"]
    complete_data = self.complete_checkout_session(checkout_id)
    order_id = complete_data["order"]["id"]

    # Get Order
    response = self.client.get(
      self.get_order_url(order_id), headers=self.get_headers()
    )
    self.assert_response_status(response, 200)

    order_data = order.Order(**response.json())
    self.assertEqual(order_data.id, order_id, "Order ID mismatch")
    self.assertEqual(
      order_data.checkout_id, checkout_id, "Checkout ID mismatch"
    )

  @scenario(
    "the order's first expectation reuses the selected option's title as "
    "its description, a sample server choice that no rule requires"
  )
  def test_order_fulfillment_retrieval(self) -> None:
    """Test that fulfillment expectations are persisted in the order.

    Given a checkout session where a fulfillment option is selected,
    When the checkout is completed,
    Then the resulting order should contain fulfillment expectations
    matching the selected option.
    """
    checkout_data = self.create_checkout_session()
    checkout_obj = checkout.Checkout(**checkout_data)
    checkout_id = checkout_obj.id

    # Update with Address to get options
    # Use helper to get a valid address from CSV
    address_data = shopping_test_data.addresses[0]
    fulfillment_address = {
      "id": "dest_manual",
      "type": "shipping_address",
      "full_name": "Jane Doe",
      "street_address": address_data["street_address"],
      "address_locality": address_data["city"],
      "address_region": address_data["state"],
      "postal_code": address_data["postal_code"],
      "address_country": address_data["country"],
    }

    fulfillment_payload = {
      "methods": [
        {
          "id": "method_1",
          "line_item_ids": [checkout_obj.line_items[0].id],
          "type": "shipping",
          "destinations": [fulfillment_address],
          "selected_destination_id": "dest_manual",
        }
      ]
    }

    update_payload = {
      "id": checkout_id,
      "currency": checkout_obj.currency,
      "line_items": [
        {
          "item": {"id": li.item.id, "title": li.item.title},
          "quantity": li.quantity,
          "id": li.id,
        }
        for li in checkout_obj.line_items
      ],
      "payment": get_valid_payment_payload()["payment"],
      "fulfillment": fulfillment_payload,
    }

    response = self.client.put(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      json=update_payload,
      headers=self.get_headers(),
    )
    self.assert_response_status(response, 200)

    checkout.Checkout(**response.json())

    # Check options in hierarchical structure
    checkout_json = response.json()
    options = []
    group_info = {}
    if checkout_json.get("fulfillment"):
      ful = checkout_json["fulfillment"]
      methods = ful.get("root", ful).get("methods", [])
      if methods and methods[0].get("groups"):
        group_info = methods[0]["groups"][0]
        options = group_info.get("options", [])

    self.assertTrue(options, "No options returned")

    # Select Option
    option_id = options[0]["id"]

    # Update payload to select option
    # Need to preserve the method structure
    update_payload["fulfillment"]["methods"][0]["groups"] = [
      {
        "id": group_info.get("id", "group_1"),
        "line_item_ids": group_info.get(
          "line_item_ids", [checkout_obj.line_items[0].id]
        ),
        "selected_option_id": option_id,
      }
    ]

    response = self.client.put(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      json=update_payload,
      headers=self.get_headers(),
    )
    self.assert_response_status(response, 200)

    # Complete
    complete_data = self.complete_checkout_session(checkout_id)
    order_id = complete_data["order"]["id"]

    # Get Order and verify fulfillment details
    response = self.client.get(
      self.get_order_url(order_id), headers=self.get_headers()
    )
    self.assert_response_status(response, 200)
    order_obj = order.Order(**response.json())

    self.assertTrue(
      order_obj.fulfillment.expectations, "No expectations in order"
    )
    # Verify the expectation description matches the selected option title
    self.assertEqual(
      order_obj.fulfillment.expectations[0].description,
      options[0]["title"],
      "Expectation description mismatch",
    )

  @scenario(
    "adds a shipped event through PUT /orders/{id}, the sample server's own "
    "endpoint; the spec defines only GET /orders/{id}"
  )
  def test_order_update(self) -> None:
    """Test updating an existing order.

    Given a completed order,
    When a PUT request is sent to /orders/{id} with updated fulfillment events
    (e.g., adding shipment info),
    Then the response should be 200 OK and the retrieved order should reflect
    the new event.
    """
    checkout_data = self.create_checkout_session()
    checkout_obj = checkout.Checkout(**checkout_data)
    checkout_id = checkout_obj.id

    # Update with Address to get options
    # Use helper to get a valid address from CSV
    address_data = shopping_test_data.addresses[0]
    addr = {
      "id": "dest_manual_2",
      "type": "shipping_address",
      "full_name": "Jane Doe",
      "street_address": address_data["street_address"],
      "address_locality": address_data["city"],
      "address_region": address_data["state"],
      "postal_code": address_data["postal_code"],
      "address_country": address_data["country"],
    }

    fulfillment_payload = {
      "methods": [
        {
          "id": "method_1",
          "line_item_ids": [checkout_obj.line_items[0].id],
          "type": "shipping",
          "destinations": [addr],
          "selected_destination_id": "dest_manual_2",
        }
      ]
    }

    update_payload = {
      "id": checkout_id,
      "currency": checkout_obj.currency,
      "line_items": [
        {
          "item": {"id": li.item.id, "title": li.item.title},
          "quantity": li.quantity,
          "id": li.id,
        }
        for li in checkout_obj.line_items
      ],
      "payment": get_valid_payment_payload()["payment"],
      "fulfillment": fulfillment_payload,
    }

    resp = self.client.put(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      json=update_payload,
      headers=self.get_headers(),
    )
    self.assert_response_status(resp, 200)

    checkout_resp = resp.json()
    options = []
    group_info = {}
    if checkout_resp.get("fulfillment"):
      ful = checkout_resp["fulfillment"]
      methods = ful.get("root", ful).get("methods", [])
      if methods and methods[0].get("groups"):
        group_info = methods[0]["groups"][0]
        options = group_info.get("options", [])

    self.assertTrue(options)

    # Select option
    update_payload["fulfillment"]["methods"][0]["groups"] = [
      {
        "id": group_info.get("id", "group_1"),
        "line_item_ids": group_info.get(
          "line_item_ids", [checkout_obj.line_items[0].id]
        ),
        "selected_option_id": options[0]["id"],
      }
    ]

    self.client.put(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      json=update_payload,
      headers=self.get_headers(),
    )

    # Complete
    complete_data = self.complete_checkout_session(checkout_id)
    order_id = complete_data["order"]["id"]

    # Get Order
    resp = self.client.get(
      self.get_order_url(order_id), headers=self.get_headers()
    )
    self.assert_response_status(resp, 200)
    order_obj = order.Order(**resp.json())

    # Update Order (Add Shipment Event)
    new_event = fulfillment_event.FulfillmentEvent(
      id=f"evt_{uuid.uuid4()}",
      occurred_at=datetime.datetime.now(datetime.timezone.utc),
      type="shipped",
      line_items=[
        fulfillment_event.LineItem(id=li.id, quantity=li.quantity.total)
        for li in order_obj.line_items
      ],
      tracking_number="TRACK123",
      tracking_url=AnyUrl("https://track.me/123"),
      description="Shipped via FedEx",
    )

    if order_obj.fulfillment.events is None:
      order_obj.fulfillment.events = []
    order_obj.fulfillment.events.append(new_event)

    resp = self.put_order_or_skip(
      order_id,
      order_obj.model_dump(mode="json", by_alias=True, exclude_none=True),
    )
    self.assert_response_status(resp, 200)

    updated_order = order.Order(**resp.json())
    self.assertTrue(updated_order.fulfillment.events, "No events returned")
    self.assertEqual(
      updated_order.fulfillment.events[0].tracking_number,
      "TRACK123",
      msg="Order event not persisted",
    )

  @scenario(
    "adds a refund adjustment through PUT /orders/{id}, the sample server's "
    "own endpoint; the spec defines only GET /orders/{id}"
  )
  def test_order_adjustments(self) -> None:
    """Test that order adjustments are persisted.

    Given a completed order,
    When the order is updated to include an adjustment (e.g., refund),
    Then the retrieved order should correctly retain the adjustment.
    """
    order_id = self.create_completed_order()

    # Get Order
    resp = self.client.get(
      self.get_order_url(order_id), headers=self.get_headers()
    )
    self.assert_response_status(resp, 200)
    order_obj = order.Order(**resp.json())

    # Add Adjustment
    adj = adjustment.Adjustment(
      id=f"adj_{uuid.uuid4()}",
      type="refund",
      occurred_at=datetime.datetime.now(datetime.timezone.utc),
      status="pending",
      totals=[total.Total(type="total", amount=-500)],
      description="Customer refund request",
    )

    if order_obj.adjustments is None:
      order_obj.adjustments = []
    order_obj.adjustments.append(adj)

    # Update Order
    resp = self.put_order_or_skip(
      order_id,
      order_obj.model_dump(mode="json", by_alias=True, exclude_none=True),
    )
    self.assert_response_status(resp, 200)

    updated_order = order.Order(**resp.json())
    self.assertTrue(updated_order.adjustments, "No adjustments returned")
    self.assertEqual(updated_order.adjustments[0].totals[0].amount, -500)
    self.assertEqual(updated_order.adjustments[0].type, "refund")

  @spec_assert(
    "REQ-SHOPPING-ORDER-0006",  # settlement adjustment carries settled measure
    "REQ-SHOPPING-ORDER-0007",  # unit identity matches pricing basis, qty 0
  )
  def test_measurement_price_settlement_adjustment_carries_settled_measure(
    self,
  ) -> None:
    """Measurement settlement carries `measure` matching pricing basis.

    Given a declared `settlement_item_sku` whose order settles price against an
    actual measurement,
    When a checkout for that item is completed and the order is retrieved,
    Then the order carries a measurement settlement adjustment whose `measure`
    matches the line's pricing basis (no unit conversion) and uses
    `quantity: 0` for a pure price settlement.
    """
    sku = self.require_trigger("settlement_item_sku")
    checkout_data = self.create_checkout_session(item_id=sku)
    complete_data = self.complete_checkout_session(checkout_data["id"])
    order_id = complete_data["order"]["id"]

    resp = self.client.get(
      self.get_order_url(order_id), headers=self.get_headers()
    )
    self.assert_response_status(resp, 200)
    self.assert_order_measurement_settlement(
      resp.json(), where=f"GET /orders/{order_id} ({sku!r})"
    )


if __name__ == "__main__":
  absltest.main()
