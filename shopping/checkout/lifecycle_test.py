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

import concurrent.futures
import contextlib
import threading
from unittest import mock
import uuid

from absl.testing import absltest
import httpx
from ucp_sdk.models.schemas.shopping import checkout as checkout

from framework.base_test import FLAGS
from framework.decorators import (
  no_rule,
  requires_capability,
  spec_assert,
)
from shopping.base import (
  ShoppingIntegrationTestBase,
  absolute_https_url_problems,
  completion_problem,
  error_messages,
  get_valid_payment_payload,
  placed_order,
)

try:
  from ucp_sdk.models.schemas.shopping.payment import (
    Payment,
  )
except ImportError:
  from ucp_sdk.models.schemas.common.types.payment import (
    Payment,
  )
from ucp_sdk.models.schemas.shopping.types import (
  buyer_update_request,
  fulfillment_group_update_request,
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

    update_payload = self.checkout_update_payload(
      checkout_obj,
      line_items=[line_item_update],
      buyer=buyer_update,
      fulfillment=fulfillment_update,
    )

    response = self.client.put(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      json=update_payload,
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
      self.skip_not_applicable(
        "lost-response fixture requires UCP 2026-08-25 or later"
      )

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
      self.attempt_complete_checkout(checkout_id)

    recovered = self.client.get(checkout_url, headers=self.get_headers())

    self.assertLen(discarded, 1)
    original_response = discarded[0]
    self.assert_response_status(original_response, 200)
    original = original_response.json()
    if original.get("status") == "complete_in_progress":
      self.skip_not_exercised(
        "this fixture requires synchronous Complete Checkout"
      )
    self.assertEqual(
      original.get("status"), "completed", msg=completion_problem(original)
    )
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
  def test_ready_for_complete_has_no_outstanding_action(self):
    """Test that a checkout reporting readiness carries no Action.

    Given a checkout session with a buyer and a selected fulfillment option,
    When the session is read with GET /checkout-sessions/{id},
    Then if the status is 'ready_for_complete', `actions` should be empty.

    The spec defines 'ready_for_complete' as a state in which no Action
    remains outstanding. It does not require a business to reach that
    status: a business may stay 'incomplete' or escalate for its own
    reasons, such as risk or policy, so the test skips when the status is
    anything else.
    """
    response_json = self.create_checkout_session(buyer=self.DEFAULT_BUYER)
    checkout_id = response_json["id"]

    response = self.client.get(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      headers=self.get_headers(),
    )
    self.assert_response_status(response, 200)
    data = response.json()

    if data.get("status") != "ready_for_complete":
      self.skip_not_exercised(
        f"business reported status '{data.get('status')}', not"
        " 'ready_for_complete'; nothing to check"
      )
    self.assertFalse(
      data.get("actions"),
      "Checkout reports 'ready_for_complete' with outstanding Actions:"
      f" {data.get('actions')}",
    )

  def _cancel_checkout(self, checkout_id):
    """Cancel a checkout and check that it is canceled."""
    response = self.client.post(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}/cancel"),
      headers=self.get_headers(),
    )
    self.assert_response_status(response, 200)
    status = response.json().get("status")
    self.assertEqual(
      status,
      "canceled",
      f"Cancel Checkout answered 200 with status {status!r}, not"
      " 'canceled'; the test needs a canceled session",
    )
    return response

  # Words a refusal on a terminal session may use, in a message or a 4xx
  # body, besides the codes a business may choose for it. Explicit phrases
  # avoid bare "complete" (which would also match "incomplete" or "required
  # to complete checkout") and generic terms like "state" or "status".
  TERMINAL_WORDS = (
    "completed",
    "canceled",
    "cancelled",
    "cannot complete",
    "cannot cancel",
    "cannot update",
    "closed",
    "immutable",
    "not allowed",
    "not editable",
    "not found",
    "modifiable",
    "modified",
    "expired",
  )
  TERMINAL_CODES = frozenset(
    {
      "invalid_parameter",
      "invalid_state",
      "not_allowed",
      "not_found",
      "conflict",
      "already_completed",
      "already_canceled",
      "checkout_completed",
      "checkout_canceled",
    }
  )
  # Narrower vocabulary for REQ-SHOPPING-CHECKOUT-0119 (cancel after
  # completion SHOULD fail with an error indicating the operation is not
  # allowed): omits generic/canceled-only terms and "not found", while still
  # allowing free-form error codes and wording permitted by the spec.
  CANCEL_COMPLETED_WORDS = (
    "completed",
    "cannot cancel",
    "not allowed",
    "immutable",
    "closed",
    "modifiable",
    "modified",
  )
  CANCEL_COMPLETED_CODES = frozenset(
    {
      "not_allowed",
      "invalid_state",
      "invalid_parameter",
      "conflict",
      "already_completed",
      "checkout_completed",
    }
  )

  @staticmethod
  def _json_object(response) -> dict | None:
    """Return the parsed JSON object for a 200 response, else None."""
    if response.status_code != 200:
      return None
    with contextlib.suppress(ValueError):
      body = response.json()
      if isinstance(body, dict):
        return body
    return None

  @no_rule(
    "accepts the error REQ-SHOPPING-CHECKOUT-0119 recommends or an "
    "idempotent 200, so it cannot fail on that rule; it only rules out "
    "server errors and answers that are neither"
  )
  def test_repeated_cancel(self):
    """Test repeated cancellation behavior.

    Given a checkout session that has already been canceled,
    When another cancel request is sent,
    Then the server returns the same canceled checkout as an idempotent
    success, or refuses: with a 4xx, or in-band with an Error Response or
    the canceled checkout carrying an error message (checkout/index.md,
    Error Handling; the REST binding's "business outcomes" are HTTP 200
    with messages).
    """
    response_json = self.create_checkout_session()
    checkout_id = checkout.Checkout(**response_json).id

    self._cancel_checkout(checkout_id)

    response = self.client.post(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}/cancel"),
      headers=self.get_headers(),
    )

    self.assertLess(
      response.status_code,
      500,
      msg="Repeated cancellation must not produce a server error.",
    )
    body = self._json_object(response)
    if (
      body is not None
      and body.get("id") is not None
      and not error_messages(body)
    ):
      # Idempotent success: the same canceled checkout again.
      repeated_checkout = checkout.Checkout(**body)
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
    self.assert_business_error(
      response,
      about="cancelling a canceled session",
      paths=("$.status",),
      codes=self.TERMINAL_CODES,
      words=self.TERMINAL_WORDS,
      terminal="canceled",
    )

  @no_rule(
    "checkout/index.md, Status Values: a canceled session 'is invalid "
    "or expired'; no keyword says updates to it must be refused"
  )
  def test_cannot_update_canceled_checkout(self):
    """Test that a canceled checkout cannot be updated.

    Given a canceled checkout session,
    When an update request is sent,
    Then the server refuses it: with a 4xx, or in-band with an Error
    Response or the unchanged canceled checkout carrying an error message.
    """
    response_json = self.create_checkout_session()
    checkout_obj = checkout.Checkout(**response_json)
    checkout_id = checkout_obj.id

    self._cancel_checkout(checkout_id)

    # Try Update
    response = self.client.put(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      json=self.checkout_update_payload(
        checkout_obj,
        line_items=[
          {"id": li.id, "item": {"id": li.item.id}, "quantity": 2}
          for li in checkout_obj.line_items
        ],
      ),
      headers=self.get_headers(),
    )
    self.assert_business_error(
      response,
      about="updating a canceled session",
      paths=("$.status",),
      codes=self.TERMINAL_CODES,
      words=self.TERMINAL_WORDS,
      terminal="canceled",
    )

  NOT_READY_RULE = (
    "checkout/index.md, Complete Checkout: a Business MUST NOT place an "
    "order unless the Checkout is ready_for_complete when the request is "
    "received, and returns the current Checkout with an error Message; "
    "proposed in Universal-Commerce-Protocol/ucp#1181, not yet in the catalog"
  )

  def _assert_unready_complete_refused(
    self, response, checkout_id: str
  ) -> None:
    """Assert Complete placed no order and returned the Checkout with an error.

    ucp#1181 fixes the posture: the current Checkout with an error Message,
    so a bare 4xx or a resourceless Error Response does not pass.
    """
    body = self._json_object(response)
    self.assertIsNone(
      placed_order(body) if body is not None else None,
      "Complete Checkout placed an order from a Checkout that was not "
      "ready_for_complete",
    )
    self.assertEqual(
      response.status_code,
      200,
      "A refused Complete must return the current Checkout with an error "
      f"Message (ucp#1181), not HTTP {response.status_code}: "
      f"{response.text[:500]}",
    )
    self.assertEqual(
      (body or {}).get("id"),
      checkout_id,
      "A refused Complete must return the current Checkout (ucp#1181); got: "
      f"{response.text[:500]}",
    )
    self.assert_business_error(
      response,
      about="completing a checkout that is not ready_for_complete",
      paths=("$.status", "$.fulfillment"),
      codes=self.TERMINAL_CODES | {"fulfillment_required", "missing"},
      words=(
        "fulfillment",
        "hold",
        "not ready",
        "ready_for_complete",
        "required",
      ),
    )

    after = self.client.get(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      headers=self.get_headers(),
    )
    self.assert_response_status(after, 200)
    self.assertNotEqual(
      after.json().get("status"),
      "completed",
      "A refused Complete Checkout left the session completed",
    )
    self.assertIsNone(
      placed_order(after.json()),
      "A refused Complete Checkout left an order on the session",
    )

  @no_rule(NOT_READY_RULE)
  def test_cannot_complete_before_ready_for_complete(self):
    """Test that Complete Checkout places no order before readiness.

    Given a checkout session with a buyer but no fulfillment selection,
    which is not 'ready_for_complete',
    When a complete request is sent,
    Then no order is placed, the response is the current Checkout with an
    error Message, and a later read shows the session still not completed.
    """
    created = self.create_checkout_session(
      buyer=self.DEFAULT_BUYER, select_fulfillment=False
    )
    checkout_id = checkout.Checkout(**created).id
    if created.get("status") == "ready_for_complete":
      self.skipTest(
        "the business reports ready_for_complete without a fulfillment "
        "selection, so this path has no unready checkout to complete"
      )

    response = self.attempt_complete_checkout(checkout_id)
    self._assert_unready_complete_refused(response, checkout_id)

  @no_rule(NOT_READY_RULE)
  def test_cannot_complete_after_hold_since_last_ready(self):
    """Test that readiness is judged when Complete is received.

    Given a checkout the Platform last saw as 'ready_for_complete',
    When the Business then places a hold on it (through the server's
    /testing/simulate-hold hook) and a complete request is sent,
    Then no order is placed and the response is the current Checkout with
    an error Message, although the Platform's last view said ready.
    """
    created = self.create_checkout_session(buyer=self.DEFAULT_BUYER)
    checkout_id = checkout.Checkout(**created).id
    if created.get("status") != "ready_for_complete":
      self.skipTest(
        "the checkout did not reach ready_for_complete, so there is no "
        "ready view for a later hold to contradict"
      )

    headers = self.get_headers()
    headers["Simulation-Secret"] = FLAGS.simulation_secret
    hold = self.client.post(
      f"/testing/simulate-hold/{checkout_id}", headers=headers
    )
    if hold.status_code == 403:
      self.skipTest(
        "simulation secret rejected (/testing/simulate-hold -> 403); "
        "configure --simulation_secret to match the server under test"
      )
    if hold.status_code in (404, 405):
      self.skipTest(
        "server exposes no hold simulation path "
        f"(/testing/simulate-hold -> {hold.status_code}); cannot change "
        "readiness after the Platform last saw ready_for_complete"
      )
    self.assert_response_status(hold, 200)

    response = self.attempt_complete_checkout(checkout_id)
    self._assert_unready_complete_refused(response, checkout_id)

  AT_MOST_ONE_RULE = (
    "checkout/index.md, Complete Checkout: when several new Complete "
    "Checkout requests arrive before the first moves the Checkout out of "
    "ready_for_complete, a Business MUST place an order for at most one, "
    "and a duplicate received while the original is in flight MUST NOT "
    "place an additional order; proposed in "
    "Universal-Commerce-Protocol/ucp#1181, not yet in the catalog"
  )

  def _complete_together(
    self, checkout_id: str, requests: list[tuple[str, dict]]
  ) -> list:
    """Send Complete Checkout requests at the same moment; return responses.

    Each request is (idempotency key, payment payload). A barrier releases
    all threads at once so the requests overlap at the server.
    """
    url = self.get_shopping_url(f"/checkout-sessions/{checkout_id}/complete")
    barrier = threading.Barrier(len(requests))

    def send(key: str, payload: dict):
      headers = self.get_headers(idempotency_key=key)
      barrier.wait()
      return self.client.post(url, json=payload, headers=headers)

    with concurrent.futures.ThreadPoolExecutor(len(requests)) as pool:
      futures = [pool.submit(send, k, p) for k, p in requests]
      return [f.result() for f in futures]

  def _assert_at_most_one_order(self, checkout_id: str, responses) -> None:
    """Assert the overlapping Completes produced at most one distinct order."""
    order_ids = set()
    for response in responses:
      body = self._json_object(response)
      if response.status_code == 200 and body is not None:
        body = self.settle_completion(checkout_id, body)
      order = placed_order(body)
      if order is not None:
        order_ids.add(order["id"])
    after = self.client.get(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      headers=self.get_headers(),
    )
    self.assert_response_status(after, 200)
    final = placed_order(after.json())
    if final is not None:
      order_ids.add(final["id"])
    self.assertLessEqual(
      len(order_ids),
      1,
      "Overlapping Complete Checkout requests placed more than one order "
      f"for one Checkout: {sorted(order_ids)}",
    )

  def _ready_checkout_id(self) -> str:
    """Create a checkout and get it to ready_for_complete; return its id."""
    created = self.create_checkout_session(buyer=self.DEFAULT_BUYER)
    checkout_id = checkout.Checkout(**created).id
    ready = self.ensure_buyer(self.ensure_fulfillment_ready(checkout_id))
    if ready.get("status") != "ready_for_complete":
      self.skipTest(
        "could not get the checkout to ready_for_complete (status "
        f"{ready.get('status')!r}), so there is no ready checkout to race"
      )
    return checkout_id

  @no_rule(AT_MOST_ONE_RULE)
  def test_concurrent_completes_place_at_most_one_order(self):
    """Test that overlapping new Completes place at most one order.

    Given a checkout session that is 'ready_for_complete',
    When two Complete Checkout requests with different idempotency keys
    and different payment instruments arrive at the same moment,
    Then at most one order is placed for the checkout.
    """
    checkout_id = self._ready_checkout_id()
    responses = self._complete_together(
      checkout_id,
      [
        (str(uuid.uuid4()), get_valid_payment_payload("instr_1")),
        (str(uuid.uuid4()), get_valid_payment_payload("instr_2")),
      ],
    )
    self._assert_at_most_one_order(checkout_id, responses)

  @no_rule(AT_MOST_ONE_RULE)
  def test_in_flight_duplicate_places_no_second_order(self):
    """Test that a same-key duplicate sent mid-flight adds no order.

    Given a checkout session that is 'ready_for_complete',
    When two Complete Checkout requests with the same idempotency key
    arrive at the same moment, so the duplicate lands while the original
    is still being processed,
    Then at most one order is placed for the checkout.
    """
    checkout_id = self._ready_checkout_id()
    key = str(uuid.uuid4())
    payload = get_valid_payment_payload()
    responses = self._complete_together(
      checkout_id, [(key, payload), (key, payload)]
    )
    self._assert_at_most_one_order(checkout_id, responses)

  @no_rule(
    "checkout/index.md: Complete Checkout places the order 'from "
    "ready_for_complete'; no keyword says completing a canceled "
    "session must fail"
  )
  def test_cannot_complete_canceled_checkout(self):
    """Test that a canceled checkout cannot be completed.

    Given a canceled checkout session,
    When a complete request is sent,
    Then the server refuses it: with a 4xx, or in-band with an Error
    Response or the unchanged canceled checkout carrying an error message.
    """
    response_json = self.create_checkout_session(buyer=self.DEFAULT_BUYER)
    checkout_id = checkout.Checkout(**response_json).id

    self._cancel_checkout(checkout_id)

    # Try Complete
    response = self.attempt_complete_checkout(checkout_id)
    self.assert_business_error(
      response,
      about="completing a canceled session",
      paths=("$.status",),
      codes=self.TERMINAL_CODES,
      words=self.TERMINAL_WORDS,
      terminal="canceled",
    )

  def _complete_checkout(self, checkout_id):
    """Complete a checkout and verify the order was placed."""
    response = self.attempt_complete_checkout(checkout_id)
    self.assert_response_status(response, 200)
    body = self.settle_completion(checkout_id, response.json())
    problem = completion_problem(body)
    if problem is not None:
      self.fail(problem)
    return body

  @no_rule(
    "checkout/index.md, Business guidelines: a completed session 'is "
    "considered immutable', with no keyword"
  )
  def test_complete_is_idempotent(self):
    """Tests that completing an already completed checkout behaves correctly.

    A second Complete Checkout with a new idempotency key either returns
    the same completed checkout and order again (the session is immutable,
    nothing new is placed), or is refused: with a 4xx, or in-band with an
    Error Response or the completed checkout carrying an error message.
    """
    response_json = self.create_checkout_session(buyer=self.DEFAULT_BUYER)
    checkout_id = checkout.Checkout(**response_json).id

    completed = self._complete_checkout(checkout_id)

    # Try Complete again (new idempotency key)
    response = self.attempt_complete_checkout(checkout_id)
    body = self._json_object(response)
    again = placed_order(body) if body is not None else None
    if again is not None:
      self.assertEqual(
        again["id"],
        completed["order"]["id"],
        "A second completion placed another order; a completed session is"
        " immutable",
      )
      if not error_messages(body):
        return
    self.assert_business_error(
      response,
      about="completing a completed session again",
      paths=("$.status",),
      codes=self.TERMINAL_CODES,
      words=self.TERMINAL_WORDS,
      terminal="completed",
    )

  @no_rule(
    "checkout/index.md, Business guidelines: a completed session 'is "
    "considered immutable', with no keyword"
  )
  def test_cannot_update_completed_checkout(self):
    """Test that a completed checkout cannot be updated.

    Given a completed checkout session,
    When an update request is sent,
    Then the server refuses it: with a 4xx, or in-band with an Error
    Response or the unchanged completed checkout carrying an error message.
    """
    response_json = self.create_checkout_session(buyer=self.DEFAULT_BUYER)
    checkout_obj = checkout.Checkout(**response_json)
    checkout_id = checkout_obj.id

    self._complete_checkout(checkout_id)

    # Try Update
    response = self.client.put(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      json=self.checkout_update_payload(
        checkout_obj,
        line_items=[
          {"id": li.id, "item": {"id": li.item.id}, "quantity": 2}
          for li in checkout_obj.line_items
        ],
      ),
      headers=self.get_headers(),
    )
    self.assert_business_error(
      response,
      about="updating a completed session",
      paths=("$.status",),
      codes=self.TERMINAL_CODES,
      words=self.TERMINAL_WORDS,
      terminal="completed",
    )

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0119",  # cancel after completion SHOULD fail
  )
  def test_cannot_cancel_completed_checkout(self):
    """Test that a completed checkout cannot be canceled.

    Given a completed checkout session,
    When a cancel request is sent,
    Then the server fails it with an error indicating the operation is
    not allowed (checkout/index.md, Cancel Checkout): a 4xx, or in-band an
    Error Response or the unchanged completed checkout carrying the error
    message. The spec names no status code for it.
    """
    response_json = self.create_checkout_session(buyer=self.DEFAULT_BUYER)
    checkout_id = checkout.Checkout(**response_json).id

    self._complete_checkout(checkout_id)

    # Try Cancel
    response = self.client.post(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}/cancel"),
      headers=self.get_headers(),
    )
    self.assert_business_error(
      response,
      about="cancelling a completed session",
      paths=("$.status",),
      codes=self.CANCEL_COMPLETED_CODES,
      words=self.CANCEL_COMPLETED_WORDS,
      terminal="completed",
    )

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0094",  # continue_url MUST be absolute HTTPS
  )
  def test_continue_url_is_absolute_https_url(self):
    """Test that a checkout's continue_url is an absolute HTTPS URL.

    Given two checkouts that are not handed off to the buyer, one without
    a fulfillment selection and one with a buyer and a fulfillment option,
    When either carries a `continue_url`, which a business SHOULD provide
    on a checkout in any non-terminal status,
    Then it is an absolute HTTPS URL. (`CheckoutEscalationTest` checks the
    same of a `requires_escalation` checkout, where the URL is required.)
    A server that leaves the URL out of both gives the rule nothing to
    check, and the test is skipped.

    A server on this machine that is reached over plain HTTP builds its
    `continue_url` from that address, so the URL is `http://localhost...`
    by the run's arrangement, as the server's own endpoints are. Such a URL
    is checked for everything but its scheme, and the test is then skipped
    as a limit of the environment: it neither fails the server for the
    arrangement nor passes a rule it could not check. An `http://` URL on
    any other host, or from a server reached over HTTPS, fails.
    """
    local_http = self.reached_over_local_http()
    statuses = []
    checked = 0
    unchecked = []

    def judge_url(
      label: str, body: dict, *, record_status: bool = True
    ) -> None:
      nonlocal checked
      if record_status:
        statuses.append(body.get("status"))
      url = body.get("continue_url")
      if url is None:
        return
      checked += 1
      where = f"the continue_url of {label}"
      self.assert_no_problems(
        absolute_https_url_problems(url, where=where, local_http_ok=local_http),
        "A continue_url MUST be an absolute HTTPS URL (checkout/index.md, "
        "Continue URL)",
      )
      if absolute_https_url_problems(url, where=where):
        # Let through for being plain HTTP on this machine, and only that.
        unchecked.append(url)

    # Bare checkout without a fulfillment selection (raw response, no SDK).
    judge_url(
      "a checkout without a fulfillment selection",
      self.create_checkout_session(select_fulfillment=False),
    )

    # Checkout with buyer and fulfillment: inspect the raw POST response first
    # so a malformed continue_url is reported by absolute_https_url_problems
    # instead of raising an unhandled Pydantic ValidationError inside
    # ensure_fulfillment_ready.
    request = self.create_checkout_payload(buyer=self.DEFAULT_BUYER)
    response = self.client.post(
      self.get_shopping_url("/checkout-sessions"),
      json=request.model_dump(mode="json", by_alias=True, exclude_none=True),
      headers=self.get_headers(),
    )
    self.assert_response_status(response, [200, 201])
    created = self.checkout_from(response, "Create Checkout")
    judge_url("a checkout with a buyer (created)", created, record_status=False)
    ready = self.ensure_fulfillment_ready(created["id"])
    judge_url("a checkout with a buyer and a fulfillment option", ready)
    if not checked:
      self.skip_not_exercised(
        "neither checkout carries a continue_url, which is optional in "
        f"their statuses ({statuses})"
      )
    if unchecked:
      self.skip_environment(
        f"the server is reached over plain HTTP on this machine "
        f"({self.base_url}) and builds its continue_url from that address "
        f"({unchecked[0]}), so the HTTPS the URL MUST use can't be checked: "
        "serve the server over HTTPS, or test a deployed one"
      )


if __name__ == "__main__":
  absltest.main()
