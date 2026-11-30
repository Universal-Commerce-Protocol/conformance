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

"""Checkout Lifecycle tests for the UCP SDK Server."""

from unittest import mock

from absl.testing import absltest
from framework.decorators import (
  no_rule,
  partly,
  requires_capability,
  spec_assert,
)
import httpx
from shopping.base import ShoppingIntegrationTestBase, get_valid_payment_payload
from ucp_sdk.models.schemas.shopping import (
  checkout_update_request as checkout_update_req,
)
from ucp_sdk.models.schemas.shopping import checkout as checkout

try:
  from ucp_sdk.models.schemas.shopping import payment_update_request
except ImportError:
  from ucp_sdk.models.schemas.common.types import payment_update_request

try:
  from ucp_sdk.models.schemas.shopping.payment import (
    Payment,
  )
except ImportError:
  from ucp_sdk.models.schemas.common.types.payment import (
    Payment,
  )
from ucp_sdk.models.schemas.shopping.types import buyer_update_request
from ucp_sdk.models.schemas.shopping.types import (
  fulfillment_group_update_request,
)
from ucp_sdk.models.schemas.shopping.types import (
  fulfillment_method_update_request,
  item_update_request,
  line_item_update_request,
  shipping_destination_update_request,
)

# Rebuild models to resolve forward references
checkout.Checkout.model_rebuild(_types_namespace={"Payment": Payment})


@requires_capability("dev.ucp.shopping.checkout")
class CheckoutLifecycleTest(ShoppingIntegrationTestBase):
  """Tests for the lifecycle of a checkout session.

  Validated Paths:
  - POST /checkout-sessions
  - GET /checkout-sessions/{id}
  - PUT /checkout-sessions/{id}
  - POST /checkout-sessions/{id}/complete
  - POST /checkout-sessions/{id}/cancel
  """

  DEFAULT_BUYER = {
    "email": "conformance-test-buyer@example.com",
    "name": "Conformance Test Buyer",
  }

  @no_rule(
    "checkout/index.md, Operations: Create Checkout 'Initiates a new "
    "checkout session'; the response's id is schema-required, with no "
    "keyword"
  )
  def test_create_checkout(self):
    """Test successful checkout creation.

    Given a valid checkout creation payload,
    When a POST request is sent to /checkout-sessions,
    Then the response should have a 200/201 status and include a checkout ID.
    """
    response_json = self.create_checkout_session()
    created_checkout = checkout.Checkout(**response_json)
    self.assertTrue(created_checkout.id, "Created checkout missing ID")

  @no_rule(
    "checkout/index.md, Get Checkout: 'It provides the latest state of "
    "the checkout resource', with no keyword"
  )
  def test_get_checkout(self):
    """Test successful checkout retrieval.

    Given an existing checkout session,
    When a GET request is sent to /checkout-sessions/{id},
    Then the response should be 200 OK and return the correct checkout data.
    """
    response_json = self.create_checkout_session()
    checkout_id = checkout.Checkout(**response_json).id

    response = self.client.get(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      headers=self.get_headers(),
    )
    self.assert_response_status(response, 200)

    retrieved_checkout = checkout.Checkout(**response.json())
    self.assertEqual(
      retrieved_checkout.id,
      checkout_id,
      msg="Get checkout returned wrong ID",
    )

  @no_rule(
    "checkout/index.md, Update Checkout: the request 'will replace the "
    "existing checkout session state on the business side', with no "
    "keyword"
  )
  def test_update_checkout(self):
    """Test successful checkout update.

    Given an existing checkout session,
    When a PUT request is sent to /checkout-sessions/{id} with updated line
    items, buyer, and fulfillment address,
    Then the response should be 200 OK and reflect the updates.
    """
    response_json = self.create_checkout_session()
    checkout_obj = checkout.Checkout(**response_json)
    checkout_id = checkout_obj.id

    # Construct Update Request
    item_update = item_update_request.ItemUpdateRequest(
      id=checkout_obj.line_items[0].item.id,
    )
    line_item_update = line_item_update_request.LineItemUpdateRequest(
      id=checkout_obj.line_items[0].id,
      item=item_update,
      quantity=2,
    )

    payment_update = payment_update_request.PaymentUpdateRequest(
      instruments=checkout_obj.payment.instruments,
      handlers=[
        h.model_dump(mode="json", exclude_none=True)
        for h in checkout_obj.payment.instruments
      ],
    )

    buyer_update = buyer_update_request.BuyerUpdateRequest(
      email="update-checkout-buyer@example.com",
      first_name="Jane",
      last_name="Doe",
      phone_number="+15555555556",
    )

    new_destination = (
      shipping_destination_update_request.ShippingDestinationUpdateRequest(
        id="dest_2",
        address_country="US",
        postal_code="90210",
        address_locality="Beverly Hills",
        address_region="CA",
        street_address="456 Elm St",
      )
    )

    existing_method = checkout_obj.fulfillment["methods"][0]
    existing_group = existing_method["groups"][0]

    group_update = (
      fulfillment_group_update_request.FulfillmentGroupUpdateRequest(
        id=existing_group["id"],
        selected_option_id=existing_group["selected_option_id"],
        line_item_ids=existing_group["line_item_ids"],
      )
    )

    method_update = (
      fulfillment_method_update_request.FulfillmentMethodUpdateRequest(
        id=existing_method["id"],
        type="shipping",
        destinations=[new_destination],
        selected_destination_id="dest_2",
        line_item_ids=[li.id for li in checkout_obj.line_items],
        groups=[group_update],
      )
    )

    fulfillment_update = {
      "methods": [
        method_update.model_dump(mode="json", exclude_none=True, by_alias=True)
      ]
    }

    update_payload = checkout_update_req.CheckoutUpdateRequest(
      id=checkout_id,
      currency=checkout_obj.currency,
      line_items=[line_item_update],
      payment=payment_update,
      buyer=buyer_update,
      fulfillment=fulfillment_update,
    )

    response = self.client.put(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      json=update_payload.model_dump(
        mode="json", by_alias=True, exclude_none=True
      ),
      headers=self.get_headers(),
    )

    self.assert_response_status(response, 200)

    # Verify updates in the response
    resp_json = response.json()
    self.assertEqual(
      resp_json.get("buyer", {}).get("email"),
      "update-checkout-buyer@example.com",
    )
    self.assertEqual(resp_json.get("buyer", {}).get("first_name"), "Jane")
    self.assertEqual(resp_json.get("buyer", {}).get("last_name"), "Doe")

    fulfillment_resp = resp_json.get("fulfillment", {})
    self.assertTrue(fulfillment_resp, "Fulfillment missing in response")
    method_resp = fulfillment_resp.get("methods", [{}])[0]
    self.assertEqual(method_resp.get("selected_destination_id"), "dest_2")

    destinations = method_resp.get("destinations", [])
    selected_dest = next(
      (d for d in destinations if d.get("id") == "dest_2"), None
    )
    self.assertIsNotNone(
      selected_dest, "Selected destination not found in response destinations"
    )
    self.assertEqual(selected_dest.get("postal_code"), "90210")
    self.assertEqual(selected_dest.get("street_address"), "456 Elm St")
    self.assertEqual(selected_dest.get("address_locality"), "Beverly Hills")
    self.assertEqual(selected_dest.get("address_region"), "CA")

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0120",  # non-terminal checkouts SHOULD be cancelable
  )
  def test_cancel_checkout(self):
    """Test successful checkout cancellation.

    Given an existing checkout session in progress,
    When a POST request is sent to /checkout-sessions/{id}/cancel,
    Then the response should be 200 OK and the status should update to
    'canceled'.
    """
    response_json = self.create_checkout_session()
    checkout_id = checkout.Checkout(**response_json).id

    response = self.client.post(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}/cancel"),
      headers=self.get_headers(),
    )
    self.assert_response_status(response, 200)

    canceled_checkout = checkout.Checkout(**response.json())
    self.assertEqual(
      canceled_checkout.status,
      "canceled",
      msg=f"Checkout status not 'canceled', got '{canceled_checkout.status}'",
    )

  @no_rule(
    "checkout/index.md, Complete Checkout: on completion, status is "
    "completed and order carries id and permalink_url, with no keyword"
  )
  def test_complete_checkout(self):
    """Test successful checkout completion.

    Given an existing checkout session with valid payment details,
    When a POST request is sent to /checkout-sessions/{id}/complete,
    Then the response should be 200 OK, the status should be 'completed', and an
    order ID should be generated.
    """
    response_json = self.create_checkout_session(buyer=self.DEFAULT_BUYER)
    checkout_obj = checkout.Checkout(**response_json)
    checkout_id = checkout_obj.id

    response = self.client.post(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}/complete"),
      json=get_valid_payment_payload(),
      headers=self.get_headers(),
    )

    self.assert_response_status(response, 200)

    completed_checkout = checkout.Checkout(**response.json())
    self.assertEqual(
      completed_checkout.status,
      "completed",
      msg=(
        f"Checkout status not 'completed', got '{completed_checkout.status}'"
      ),
    )
    self.assertIsNotNone(
      completed_checkout.order, "order object missing in completion response"
    )
    self.assertTrue(
      completed_checkout.order.id,
      "order.id missing",
    )
    self.assertTrue(
      completed_checkout.order.permalink_url,
      "order.permalink_url missing",
    )

  @no_rule(
    "checkout/index.md, Get Checkout and Complete Checkout: the Business "
    "exposes the latest checkout state and a synchronously completed "
    "checkout includes the placed order. Both are described without an "
    "RFC 2119 keyword."
  )
  def test_get_checkout_after_lost_complete_response(self) -> None:
    """Verify the Business exposes the placed order through Get Checkout."""
    if self.ucp_version < "2026-08-25":
      self.skipTest("Lost-response fixture requires UCP 2026-08-25 or later")

    checkout_data = self.create_checkout_session(buyer=self.DEFAULT_BUYER)
    checkout_id = checkout_data["id"]
    checkout_url = self.get_shopping_url(f"/checkout-sessions/{checkout_id}")
    discarded: list[httpx.Response] = []

    def discard_complete_response(response: httpx.Response) -> None:
      # Simulate response loss at the test-client boundary. The test keeps
      # the Business's response to compare its order ID with the later Get.
      response.read()
      discarded.append(response)
      raise httpx.ReadError(
        "simulated loss of Complete response", request=response.request
      )

    hooks = self.client.event_hooks
    with (
      mock.patch.dict(
        hooks, response=[*hooks["response"], discard_complete_response]
      ),
      self.assertRaisesRegex(httpx.ReadError, "simulated loss of Complete"),
    ):
      self.client.post(
        f"{checkout_url}/complete",
        json=get_valid_payment_payload(),
        headers=self.get_headers(),
      )

    recovered = self.client.get(checkout_url, headers=self.get_headers())

    self.assertLen(discarded, 1)
    original_response = discarded[0]
    self.assert_response_status(original_response, 200)
    original = original_response.json()
    if original.get("status") == "complete_in_progress":
      self.skipTest("This fixture requires synchronous Complete Checkout")
    self.assertEqual(original.get("status"), "completed")
    original_order_id = (original.get("order") or {}).get("id")
    self.assertTrue(original_order_id, "Complete response is missing order.id")

    self.assert_response_status(recovered, 200)
    checkout_data = recovered.json()
    self.assertEqual(checkout_data.get("id"), checkout_id)
    self.assertEqual(checkout_data.get("status"), "completed")
    self.assertEqual(
      (checkout_data.get("order") or {}).get("id"),
      original_order_id,
      "Get Checkout did not recover the original order ID",
    )

  @no_rule(
    "checkout/index.md, Status Values: 'ready_for_complete' means the session "
    "'has all necessary information' and 'No Action remains outstanding', "
    "with no keyword"
  )
  def test_ready_for_complete_when_nothing_is_outstanding(self):
    """Test that a checkout with nothing outstanding reports readiness.

    Given a checkout session with a buyer, a selected fulfillment destination
    and a selected fulfillment option, carrying no error message and no Action,
    When the session is read with GET /checkout-sessions/{id} and then
    completed with POST /checkout-sessions/{id}/complete,
    Then the completion should succeed, which shows nothing was outstanding,
    and the status read before it should have been 'ready_for_complete'.
    """
    response_json = self.create_checkout_session(buyer=self.DEFAULT_BUYER)
    checkout_id = response_json["id"]

    response = self.client.get(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      headers=self.get_headers(),
    )
    self.assert_response_status(response, 200)
    before = response.json()

    method = before["fulfillment"]["methods"][0]
    self.assertTrue(
      method.get("selected_destination_id"),
      "Fixture did not reach a selected fulfillment destination",
    )
    self.assertTrue(
      method["groups"][0].get("selected_option_id"),
      "Fixture did not reach a selected fulfillment option",
    )
    errors = [
      m for m in before.get("messages") or [] if m.get("type") == "error"
    ]
    self.assertFalse(errors, f"Checkout carries error messages: {errors}")
    self.assertFalse(
      before.get("actions"),
      f"Checkout carries outstanding Actions: {before.get('actions')}",
    )

    # The business accepts Complete Checkout from this state without any
    # further input, so nothing was outstanding when the status was read.
    response = self.client.post(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}/complete"),
      json=get_valid_payment_payload(),
      headers=self.get_headers(),
    )
    self.assert_response_status(response, 200)
    self.assertEqual(
      response.json().get("status"),
      "completed",
      msg="Complete Checkout did not place the order",
    )

    self.assertEqual(
      before.get("status"),
      "ready_for_complete",
      msg=(
        "The business completed this checkout programmatically with nothing"
        f" outstanding, but reported status '{before.get('status')}' before"
        " completion, expected 'ready_for_complete'."
      ),
    )

  def _cancel_checkout(self, checkout_id):
    """Cancel a checkout."""
    response = self.client.post(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}/cancel"),
      headers=self.get_headers(),
    )
    self.assert_response_status(response, 200)
    return response

  @no_rule(
    "accepts the error REQ-SHOPPING-CHECKOUT-0119 recommends or an "
    "idempotent 200, so it cannot fail on that rule; it only rules out "
    "server errors"
  )
  def test_repeated_cancel(self):
    """Test repeated cancellation behavior.

    Given a checkout session that has already been canceled,
    When another cancel request is sent,
    Then the server should return a client error, as recommended by the spec,
    or return the same canceled resource as an idempotent success.
    """
    response_json = self.create_checkout_session()
    checkout_id = checkout.Checkout(**response_json).id

    self._cancel_checkout(checkout_id)

    response = self.client.post(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}/cancel"),
      headers=self.get_headers(),
    )

    if response.status_code == 200:
      repeated_checkout = checkout.Checkout(**response.json())
      self.assertEqual(
        repeated_checkout.id,
        checkout_id,
        msg="Repeated cancellation returned a different checkout.",
      )
      self.assertEqual(
        repeated_checkout.status,
        "canceled",
        msg=(
          "Repeated cancellation returned status "
          f"'{repeated_checkout.status}', expected 'canceled'."
        ),
      )
      return

    self.assertGreaterEqual(
      response.status_code,
      400,
      msg="Repeated cancellation must return 200 or a client error.",
    )
    self.assertLess(
      response.status_code,
      500,
      msg="Repeated cancellation must not produce a server error.",
    )

  @no_rule(
    "checkout/index.md, Status Values: a canceled session 'is invalid "
    "or expired'; no keyword says updates to it must be refused"
  )
  def test_cannot_update_canceled_checkout(self):
    """Test that a canceled checkout cannot be updated.

    Given a canceled checkout session,
    When an update request is sent,
    Then the server should refuse it with a client error, commonly 409.
    """
    response_json = self.create_checkout_session()
    checkout_obj = checkout.Checkout(**response_json)
    checkout_id = checkout_obj.id

    self._cancel_checkout(checkout_id)

    # Try Update
    item_update = item_update_request.ItemUpdateRequest(
      id=checkout_obj.line_items[0].item.id,
    )
    line_item_update = line_item_update_request.LineItemUpdateRequest(
      id=checkout_obj.line_items[0].id,
      item=item_update,
      quantity=2,
    )
    payment_update = payment_update_request.PaymentUpdateRequest(
      instruments=checkout_obj.payment.instruments,
      handlers=[
        h.model_dump(mode="json", exclude_none=True)
        for h in checkout_obj.payment.instruments
      ],
    )
    update_payload = checkout_update_req.CheckoutUpdateRequest(
      id=checkout_id,
      currency=checkout_obj.currency,
      line_items=[line_item_update],
      payment=payment_update,
    )

    response = self.client.put(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      json=update_payload.model_dump(
        mode="json", by_alias=True, exclude_none=True
      ),
      headers=self.get_headers(),
    )
    self.assertGreaterEqual(
      response.status_code,
      400,
      msg="Updating a canceled checkout must be refused with a client error.",
    )
    self.assertLess(
      response.status_code,
      500,
      msg="Updating a canceled checkout must not produce a server error.",
    )

  @no_rule(
    "checkout/index.md: Complete Checkout places the order 'from "
    "ready_for_complete'; no keyword says completing a canceled "
    "session must fail"
  )
  def test_cannot_complete_canceled_checkout(self):
    """Test that a canceled checkout cannot be completed.

    Given a canceled checkout session,
    When a complete request is sent,
    Then the server should refuse it with a client error.
    """
    response_json = self.create_checkout_session(buyer=self.DEFAULT_BUYER)
    checkout_id = checkout.Checkout(**response_json).id

    self._cancel_checkout(checkout_id)

    # Try Complete
    response = self.client.post(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}/complete"),
      json=get_valid_payment_payload(),
      headers=self.get_headers(),
    )
    self.assertGreaterEqual(
      response.status_code,
      400,
      msg="Completing a canceled checkout must be refused with a client error.",
    )
    self.assertLess(
      response.status_code,
      500,
      msg="Completing a canceled checkout must not produce a server error.",
    )

  def _complete_checkout(self, checkout_id):
    """Complete a checkout."""
    response = self.client.post(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}/complete"),
      json=get_valid_payment_payload(),
      headers=self.get_headers(),
    )
    self.assert_response_status(response, 200)
    return response

  @no_rule(
    "checkout/index.md, Business guidelines: a completed session 'is "
    "considered immutable', with no keyword"
  )
  def test_complete_is_idempotent(self):
    """Tests that completing an already completed checkout behaves correctly.

    # Note: checkout_service.py raises CheckoutNotModifiableError (409) if
    # status is COMPLETED. Idempotency is handled by the idempotency key
    # check BEFORE the status check. If we use a different key (which
    # default get_headers does), it should fail.
    """
    response_json = self.create_checkout_session(buyer=self.DEFAULT_BUYER)
    checkout_id = checkout.Checkout(**response_json).id

    self._complete_checkout(checkout_id)

    # Try Complete again (new idempotency key)
    response = self.client.post(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}/complete"),
      json=get_valid_payment_payload(),
      headers=self.get_headers(),
    )
    self.assertGreaterEqual(
      response.status_code,
      400,
      msg="Completing a completed checkout must be refused with a 4xx.",
    )
    self.assertLess(
      response.status_code,
      500,
      msg="Completing a completed checkout must not be a server error.",
    )

  @no_rule(
    "checkout/index.md, Business guidelines: a completed session 'is "
    "considered immutable', with no keyword"
  )
  def test_cannot_update_completed_checkout(self):
    """Test that a completed checkout cannot be updated.

    Given a completed checkout session,
    When an update request is sent,
    Then the server should refuse it with a client error.
    """
    response_json = self.create_checkout_session(buyer=self.DEFAULT_BUYER)
    checkout_obj = checkout.Checkout(**response_json)
    checkout_id = checkout_obj.id

    self._complete_checkout(checkout_id)

    # Try Update
    item_update = item_update_request.ItemUpdateRequest(
      id=checkout_obj.line_items[0].item.id,
    )
    line_item_update = line_item_update_request.LineItemUpdateRequest(
      id=checkout_obj.line_items[0].id,
      item=item_update,
      quantity=2,
    )
    payment_update = payment_update_request.PaymentUpdateRequest(
      instruments=checkout_obj.payment.instruments,
      handlers=[
        h.model_dump(mode="json", exclude_none=True)
        for h in checkout_obj.payment.instruments
      ],
    )
    update_payload = checkout_update_req.CheckoutUpdateRequest(
      id=checkout_id,
      currency=checkout_obj.currency,
      line_items=[line_item_update],
      payment=payment_update,
    )

    response = self.client.put(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      json=update_payload.model_dump(
        mode="json", by_alias=True, exclude_none=True
      ),
      headers=self.get_headers(),
    )
    self.assertGreaterEqual(
      response.status_code,
      400,
      msg="Updating a completed checkout must be refused with a client error.",
    )
    self.assertLess(
      response.status_code,
      500,
      msg="Updating a completed checkout must not produce a server error.",
    )

  @spec_assert(
    partly(
      "REQ-SHOPPING-CHECKOUT-0119",  # cancel after completion SHOULD fail
      "only a 4xx status, so an in-band error fails and the error's content "
      "isn't checked",
    ),
  )
  def test_cannot_cancel_completed_checkout(self):
    """Test that a completed checkout cannot be canceled.

    Given a completed checkout session,
    When a cancel request is sent,
    Then the server should refuse it with a client error.
    """
    response_json = self.create_checkout_session(buyer=self.DEFAULT_BUYER)
    checkout_id = checkout.Checkout(**response_json).id

    self._complete_checkout(checkout_id)

    # Try Cancel
    response = self.client.post(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}/cancel"),
      headers=self.get_headers(),
    )
    self.assertGreaterEqual(
      response.status_code,
      400,
      msg="Canceling a completed checkout must be refused with a client error.",
    )
    self.assertLess(
      response.status_code,
      500,
      msg="Canceling a completed checkout must not produce a server error.",
    )


if __name__ == "__main__":
  absltest.main()
