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

"""Idempotency tests for the shopping checkout endpoints."""

import uuid
from absl.testing import absltest
from framework.decorators import (
  outside_catalog,
  requires_capability,
)
from shopping.base import (
  completion_problem,
  get_valid_payment_payload,
  ShoppingIntegrationTestBase,
)
from ucp_sdk.models.schemas.shopping import checkout as checkout

try:
  from ucp_sdk.models.schemas.shopping.payment import (
    Payment,
  )
except ImportError:
  from ucp_sdk.models.schemas.common.types.payment import (
    Payment,
  )

# Rebuild models to resolve forward references
checkout.Checkout.model_rebuild(_types_namespace={"Payment": Payment})


@requires_capability("dev.ucp.shopping.checkout")
class IdempotencyTest(ShoppingIntegrationTestBase):
  """Tests for Idempotency-Key handling on state-changing checkout requests.

  Validated Paths:
  - POST /checkout-sessions
  - PUT /checkout-sessions/{id}
  - POST /checkout-sessions/{id}/complete
  - POST /checkout-sessions/{id}/cancel
  """

  @outside_catalog(
    "checkout/rest.md, Specific Header Requirements (rendered by the "
    "header_requirements macro, so the catalog lacks it): when an "
    "Idempotency-Key is provided the server MUST return the cached result "
    "for a duplicate key with a matching body and 409 Conflict for a "
    "mismatched body"
  )
  def test_idempotency_create(self) -> None:
    """Test that checkout creation is idempotent.

    Given a checkout creation request with a specific idempotency key,
    When the same request is sent multiple times,
    Then the subsequent responses should match the first response exactly,
    and a modified request with the same key should result in a 409 Conflict.
    """
    idem_key = str(uuid.uuid4())
    create_payload = self.create_checkout_payload()

    # 1. Initial Request
    headers = self.get_headers(idempotency_key=idem_key)
    response1 = self.client.post(
      self.get_shopping_url("/checkout-sessions"),
      json=create_payload.model_dump(
        mode="json", by_alias=True, exclude_none=True
      ),
      headers=headers,
    )
    self.assert_response_status(response1, [200, 201])

    # 2. Duplicate Request
    response2 = self.client.post(
      self.get_shopping_url("/checkout-sessions"),
      json=create_payload.model_dump(
        mode="json", by_alias=True, exclude_none=True
      ),
      headers=headers,
    )
    self.assertEqual(
      response2.status_code,
      response1.status_code,
      msg="Idempotency Failed: Status code mismatch.",
    )
    self.assertEqual(
      response2.json(),
      response1.json(),
      msg="Idempotency Failed: Response body mismatch.",
    )

    # 3. Conflict Request
    conflict_payload = create_payload.model_copy(deep=True)
    conflict_payload.line_items[0].quantity += 1
    response3 = self.client.post(
      self.get_shopping_url("/checkout-sessions"),
      json=conflict_payload.model_dump(
        mode="json", by_alias=True, exclude_none=True
      ),
      headers=headers,
    )
    self.assert_response_status(response3, 409)

  @outside_catalog(
    "checkout/rest.md, Specific Header Requirements (rendered by the "
    "header_requirements macro, so the catalog lacks it): when an "
    "Idempotency-Key is provided the server MUST return the cached result "
    "for a duplicate key with a matching body and 409 Conflict for a "
    "mismatched body"
  )
  def test_idempotency_update(self) -> None:
    """Test that checkout update is idempotent.

    Given a checkout update request with a specific idempotency key,
    When the same update request is sent multiple times,
    Then the subsequent responses should match the first response exactly,
    and a modified update request with the same key should result in a 409
    Conflict that leaves the checkout as the first update left it.
    """
    response_json = self.create_checkout_session()
    checkout_obj = checkout.Checkout(**response_json)

    # 1. Initial Update
    idem_key = str(uuid.uuid4())
    headers = self.get_headers(idempotency_key=idem_key)

    # The shared payload helper carries the checkout over (and copes with a
    # checkout that has no `payment` member); only the quantity changes.
    # The request itself is sent by hand to control the idempotency key.
    update_payload = self.checkout_update_payload(
      checkout_obj,
      line_items=[
        {"id": li.id, "item": {"id": li.item.id}, "quantity": 2}
        for li in checkout_obj.line_items
      ],
    )

    response1 = self.client.put(
      self.get_shopping_url(f"/checkout-sessions/{checkout_obj.id}"),
      json=update_payload,
      headers=headers,
    )
    self.assert_response_status(response1, 200)

    # 2. Duplicate Request
    response2 = self.client.put(
      self.get_shopping_url(f"/checkout-sessions/{checkout_obj.id}"),
      json=update_payload,
      headers=headers,
    )
    self.assertEqual(
      response2.status_code,
      200,
      msg="Idempotency Update Failed: Status code mismatch.",
    )
    self.assertEqual(
      response2.json(),
      response1.json(),
      msg="Idempotency Update Failed: Response body mismatch.",
    )

    # 3. Conflict Request
    conflict_payload = update_payload.copy()
    conflict_payload["line_items"][0]["quantity"] = 3

    response3 = self.client.put(
      self.get_shopping_url(f"/checkout-sessions/{checkout_obj.id}"),
      json=conflict_payload,
      headers=headers,
    )
    self.assert_response_status(response3, 409)

    # 4. The rejected update was not executed. signatures.md, Idempotency
    # Key Requirements: on a mismatched payload, reject with 409 Conflict
    # and "do not execute". A server that applies the update and only then
    # answers 409 passes step 3, so read the checkout back.
    response4 = self.client.get(
      self.get_shopping_url(f"/checkout-sessions/{checkout_obj.id}"),
      headers=self.get_headers(),
    )
    self.assert_response_status(response4, 200)
    first = response1.json()
    after = response4.json()
    self.assertEqual(
      [li.get("quantity") for li in after.get("line_items", [])],
      [li.get("quantity") for li in first.get("line_items", [])],
      msg=(
        "Idempotency Update Failed: the update rejected with 409 changed "
        "the line item quantities."
      ),
    )
    self.assertEqual(
      after.get("totals"),
      first.get("totals"),
      msg="Idempotency Update Failed: the update rejected with 409 changed "
      "the totals.",
    )

  @outside_catalog(
    "checkout/rest.md, Specific Header Requirements (rendered by the "
    "header_requirements macro, so the catalog lacks it): when an "
    "Idempotency-Key is provided the server MUST return the cached result "
    "for a duplicate key with a matching body and 409 Conflict for a "
    "mismatched body"
  )
  def test_idempotency_complete(self) -> None:
    """Test that checkout completion is idempotent.

    Given a checkout completion request with a specific idempotency key,
    When the same completion request is sent multiple times,
    Then the subsequent responses should match the first response exactly,
    and a modified completion request with the same key should result in a 409
    Conflict.
    """
    # A checkout that can be completed: a buyer and a selected fulfillment
    # option, like create_completed_order sets up. Without them a business
    # may answer both completions with the same recoverable error, and two
    # identical refusals would pass the replay check without an order ever
    # being placed.
    response_json = self.create_checkout_session(buyer=self.DEFAULT_BUYER)
    checkout_id = checkout.Checkout(**response_json).id

    # 1. Initial Complete
    idem_key = str(uuid.uuid4())
    headers = self.get_headers(idempotency_key=idem_key)
    complete_payload = get_valid_payment_payload()

    response1 = self.client.post(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}/complete"),
      json=complete_payload,
      headers=headers,
    )
    self.assert_response_status(response1, 200)
    first = self.settle_completion(checkout_id, response1.json())
    problem = completion_problem(first)
    if problem is not None:
      self.fail(problem)

    # 2. Duplicate Request
    response2 = self.client.post(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}/complete"),
      json=complete_payload,
      headers=headers,
    )
    self.assertEqual(
      response2.status_code,
      200,
      msg="Idempotency Complete Failed: Status code mismatch.",
    )
    self.assertEqual(
      response2.json(),
      response1.json(),
      msg="Idempotency Complete Failed: Response body mismatch.",
    )

    # 3. Conflict Request
    complete_payload_diff = get_valid_payment_payload()
    complete_payload_diff["payment"]["instruments"][0]["credential"][
      "token"
    ] = "different_token"
    response3 = self.client.post(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}/complete"),
      json=complete_payload_diff,
      headers=headers,
    )
    self.assert_response_status(response3, 409)

  @outside_catalog(
    "checkout/rest.md, Specific Header Requirements (rendered by the "
    "header_requirements macro, so the catalog lacks it): when an "
    "Idempotency-Key is provided the server MUST return the cached result "
    "for a duplicate key with a matching body"
  )
  def test_idempotency_cancel(self) -> None:
    """Test that checkout cancellation is idempotent.

    Given a checkout cancellation request with a specific idempotency key,
    When the same cancellation request is sent multiple times,
    Then the subsequent responses should match the first response exactly.
    """
    response_json = self.create_checkout_session()
    checkout_id = checkout.Checkout(**response_json).id

    # 1. Initial Cancel
    idem_key = str(uuid.uuid4())
    headers = self.get_headers(idempotency_key=idem_key)

    response1 = self.client.post(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}/cancel"),
      headers=headers,
    )
    self.assert_response_status(response1, 200)

    # 2. Duplicate Request
    response2 = self.client.post(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}/cancel"),
      headers=headers,
    )
    self.assertEqual(
      response2.status_code,
      200,
      msg="Idempotency Cancel Failed: Status code mismatch.",
    )
    self.assertEqual(
      response2.json(),
      response1.json(),
      msg="Idempotency Cancel Failed: Response body mismatch.",
    )


if __name__ == "__main__":
  absltest.main()
