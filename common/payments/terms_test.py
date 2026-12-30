# Copyright 2026 UCP Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Shopping checkout conformance tests for payment terms (terms.md).

Binds the domain-agnostic PT-001 through PT-007 checks in
``common.payments.terms_mixin`` to the shopping checkout and order
endpoints while preserving all existing test IDs and semantics.
"""

from typing import Any

from absl.testing import absltest
from common.payments.terms_mixin import (
  PaymentTermsBaseMixin,
  is_fully_deferred_without_handler,
)
from common.payments.terms_support import PT_CAPABILITY
from framework.decorators import requires_capability
import httpx
from shopping.base import ShoppingIntegrationTestBase
from shopping.base import UnifiedUpdate
from shopping.base import get_valid_payment_payload
from ucp_sdk.models.schemas.shopping import checkout as checkout
from ucp_sdk.models.schemas.shopping.types import item_update_request
from ucp_sdk.models.schemas.shopping.types import line_item_update_request

try:
  # ucp#741 moved the payment constructs from schemas/shopping/ to
  # schemas/common/types/ (ucp-sdk>=0.5.0).
  from ucp_sdk.models.schemas.common.types.payment import Payment
except ImportError:
  # ucp-sdk<=0.4.6, pre-#741.
  from ucp_sdk.models.schemas.shopping.payment import Payment

# Rebuild models to resolve forward references (needed to parse a full
# checkout response before driving a selection update).
checkout.Checkout.model_rebuild(_types_namespace={"Payment": Payment})


@requires_capability(PT_CAPABILITY)
class PaymentTermsTest(PaymentTermsBaseMixin, ShoppingIntegrationTestBase):
  """Payment-terms capability conformance for shopping checkout (terms.md).

  Every request uses the mock agent profile that declares the payment-terms
  extension, so a Business computing the capability intersection negotiates it.
  ``@requires_capability`` skips the suite when the Business does not advertise
  Payment Terms, before the mock agent server starts, and accumulates with
  whatever the base class requires.
  """

  session_noun = "checkout"
  completed_record_noun = "order"

  # ── shopping checkout session hooks ─────────────────────────────────────
  def _create_terms_session(
    self, *, ready_for_complete: bool = False
  ) -> dict[str, Any]:
    """Create a checkout session, leaving fulfillment unselected by default.

    Fulfillment is left unselected by default, so the create response is
    read before any fulfillment update recomputes it. A case that needs a
    checkout it can drive to readiness passes ready_for_complete=True, so
    the create carries a fulfillment method: a business that honors the
    selection on create is then ready without any update, and one that
    does not leaves the readiness helper a method to update instead of
    none to build from. That build-from-nothing path omits a field the
    update requires, which is reported upstream in #102.

    ``create_checkout_session(select_fulfillment=True)`` already calls
    ``ensure_fulfillment_ready`` and returns the readied checkout
    (``shopping/base.py``), so PT-006 can complete directly without a hidden
    second readiness pass.
    """
    return self.create_checkout_session(select_fulfillment=ready_for_complete)

  def _select_term(self, raw: dict[str, Any], term_id: str) -> dict[str, Any]:
    """Select a term via checkout update; return the raw updated dict."""
    return self.update_checkout_session(
      checkout.Checkout(**raw),
      payment={"selected_term_id": term_id},
    )

  def _raw_selection_put(
    self, raw: dict[str, Any], term_id: str
  ) -> httpx.Response:
    """PUT a minimal selection update; return the response unchecked.

    Sends a valid update body (id, currency, line items, payment) and
    returns the raw httpx response so a test can accept either spec
    posture (a 4xx rejection or a 200 carrying a warning) instead of
    requiring 200. Callers that rely on a 4xx being attributable to the
    payload's selected_term_id must first prove this body shape is
    otherwise acceptable with a control call using a valid id.
    """
    checkout_obj = checkout.Checkout(**raw)
    line_items = [
      line_item_update_request.LineItemUpdateRequest(
        id=li.id,
        item=item_update_request.ItemUpdateRequest(id=li.item.id),
        quantity=li.quantity,
        parent_id=li.parent_id,
      )
      for li in checkout_obj.line_items
    ]
    body = UnifiedUpdate(
      id=checkout_obj.id,
      currency=checkout_obj.currency,
      line_items=line_items,
      payment={"selected_term_id": term_id},
    ).model_dump(mode="json", by_alias=True, exclude_none=True)
    return self.client.put(
      self.get_shopping_url(f"/checkout-sessions/{checkout_obj.id}"),
      json=body,
      headers=self.get_headers(),
    )

  @staticmethod
  def _completion_payload(ready: dict[str, Any]) -> dict[str, Any]:
    """Return the complete request body for a ready checkout."""
    if is_fully_deferred_without_handler(ready):
      return {"payment": {}}
    return get_valid_payment_payload()

  def _complete_ready_session(self, ready: dict[str, Any]) -> dict[str, Any]:
    """Complete a ready checkout without a hidden second readiness pass.

    Posting directly to /complete avoids complete_checkout_session running
    ensure_fulfillment_ready again and discarding its result, which could
    trigger a recomputing update after ``ready`` was captured.
    """
    resp = self.client.post(
      self.get_shopping_url(f"/checkout-sessions/{ready['id']}/complete"),
      json=self._completion_payload(ready),
      headers=self.get_headers(),
    )
    self.assert_response_status(resp, 200)
    return resp.json()

  @staticmethod
  def _has_embedded_order(order_ref: dict[str, Any]) -> bool:
    """Return whether a completion order reference embeds the order data."""
    payment = order_ref.get("payment")
    return bool(
      isinstance(payment, dict)
      and payment.get("accepted_term")
      and order_ref.get("totals")
    )

  def _fetch_order(self, order_ref: dict[str, Any]) -> dict[str, Any]:
    """Return the full order dict, following the id if the embed is thin.

    The suite's own precedent (order_test.py) reads the order id from
    the completion response and GETs the order for content assertions;
    a business may embed only a reference. Assert on the embedded order
    only when it already carries the accepted term and totals, otherwise
    on the GET, so a thin or partial embed is never mistaken for the
    authoritative order record.
    """
    if self._has_embedded_order(order_ref):
      return order_ref
    order_id = order_ref.get("id")
    self.assertIsNotNone(
      order_id, f"completion order reference carries no id: {order_ref}"
    )
    resp = self.client.get(
      self.get_order_url(order_id),
      headers=self.get_headers(),
    )
    self.assert_response_status(resp, 200)
    return resp.json()

  def _resolve_completed_record(
    self, complete_data: dict[str, Any]
  ) -> dict[str, Any]:
    """Return the order projected from a completed checkout."""
    order_ref = complete_data.get("order")
    self.assertIsInstance(
      order_ref, dict, "the completion response must reference the order"
    )
    return self._fetch_order(order_ref)

  # ── PT-001..PT-007 (preserving shopping test IDs) ───────────────────────
  def test_selected_term_names_an_offered_term(self):
    """PT-001: Every response carrying terms names one as selected."""
    self.assert_selected_term_names_an_offered_term()

  def test_term_ids_unique_within_checkout(self):
    """PT-002: Term ids are unique within the checkout."""
    self.assert_term_ids_unique()

  def test_selected_term_schedules_sum_to_checkout_total(self):
    """PT-003: Selected term schedule amounts sum to the checkout total."""
    self.assert_selected_term_schedules_sum_to_total()

  def test_selecting_each_term_recomputes_the_checkout(self):
    """PT-004: Each selection is honored or warned and keeps the sum."""
    self.assert_selecting_each_term_recomputes_session()

  def test_unresolvable_selection_is_not_silently_substituted(self):
    """PT-005: An unresolvable selection is rejected or warned, never silent."""
    self.assert_unresolvable_selection_not_silently_substituted()

  def test_accepted_term_travels_to_the_order(self):
    """PT-006: Order preserves accepted term and unadjusted total."""
    self.assert_accepted_term_travels_to_completed_record()

  def test_due_at_when_present_is_rfc3339(self):
    """PT-007: Every schedule due_at present on the wire is RFC 3339."""
    self.assert_due_at_when_present_is_rfc3339()


if __name__ == "__main__":
  absltest.main()
