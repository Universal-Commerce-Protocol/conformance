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

"""Totals-integrity structural tests for the UCP SDK Server.

These tests assert structural invariants of the checkout ``totals`` cost
breakdown that the spec mandates for every checkout response, independent
of the specific amounts a business computes:

- Exactly one ``subtotal`` entry and exactly one ``total`` entry
  (Totals: "MUST contain exactly one subtotal and one total entry").
- Every entry carries both a ``type`` and an ``amount``.
- Additive charge entries (``subtotal``, ``fulfillment``, ``tax``, ``fee``)
  are non-negative; a ``discount`` entry is negative
  (SignedAmount: "the sign is intrinsic ... discounts are negative,
  charges are positive").
- An entry of a type outside the well-known set includes ``display_text``
  (Totals: "unknown types MUST include `display_text`").
- The ``lines`` of an itemized entry add up to its ``amount``
  (Sub-Lines: "`sum(lines[].amount)` MUST equal the parent entry's
  `amount`").

Assertions operate on the raw wire payload (``response.json()``) rather
than the parsed SDK model, so they validate the on-the-wire contract
directly and do not presume a client uses the SDK's coercing model.
"""

from collections.abc import Callable
import functools
from typing import Any

from absl.testing import absltest
from framework.decorators import (
  no_rule,
  requires_capability,
  spec_assert,
)
from shopping.base import (
  DISCOUNT_TOTAL_TYPES,
  itemized_total_entries,
  ShoppingIntegrationTestBase,
  total_sub_lines_problems,
  unknown_total_entries,
  unknown_total_type_problems,
)
from ucp_sdk.models.schemas.shopping import checkout as checkout

try:
  from ucp_sdk.models.schemas.shopping.payment import Payment
except ImportError:
  from ucp_sdk.models.schemas.common.types.payment import Payment

# Rebuild models to resolve forward references (needed to parse a full
# checkout response before driving a discount update).
checkout.Checkout.model_rebuild(_types_namespace={"Payment": Payment})

# Entry types whose amount is an additive charge and MUST be non-negative
# (total.json: minimum 0 for these types).
_ADDITIVE_TYPES = frozenset({"subtotal", "fulfillment", "tax", "fee"})

# Entry types whose amount MUST be negative (total.json: exclusiveMaximum 0).
_NEGATIVE_TYPES = DISCOUNT_TOTAL_TYPES


@requires_capability("dev.ucp.shopping.checkout")
class TotalsTest(ShoppingIntegrationTestBase):
  """Structural-integrity tests for the checkout ``totals`` breakdown.

  Validated Paths:
  - POST /checkout-sessions
  - PUT /checkout-sessions/{id}
  """

  def _create_checkout_totals(self) -> list[dict]:
    """Create a fulfillment-selected checkout and return its raw totals.

    Returns:
        The ``totals`` list from the raw checkout response JSON.

    """
    checkout_json = self.create_checkout_session(select_fulfillment=True)
    totals = checkout_json.get("totals")
    self.assertIsInstance(
      totals, list, "Checkout response must include a totals[] list."
    )
    self.assertTrue(totals, "Checkout totals[] must not be empty.")
    return totals

  def _discounted_checkout_totals(self) -> list[dict]:
    """Create a checkout, apply a discount, and return its raw totals.

    Returns:
        The ``totals`` list from the raw checkout response JSON after a
        discount code has been applied.

    """
    checkout_json = self.create_checkout_session(select_fulfillment=True)
    checkout_obj = checkout.Checkout(**checkout_json)
    discount_code = self.fixture_ctx.get_test_discount_code()
    updated = self.update_checkout_session(
      checkout_obj, discounts={"codes": [discount_code]}
    )
    totals = updated.get("totals")
    self.assertIsInstance(
      totals, list, "Checkout response must include a totals[] list."
    )
    return totals

  def _judge_new_checkout_totals(
    self,
    entries_of: Callable[[Any], list],
    problems_of: Callable[[Any], list[str]],
    about: str,
    **payload: Any,
  ) -> bool:
    """Create a checkout that ships somewhere and judge its raw totals.

    The totals are judged twice, as the server sent them: those Create
    Checkout returns, then those of the checkout once a fulfillment option
    is selected, for an entry that depends on one. Selecting the option
    takes the checkout through the SDK's model, which refuses totals that
    break the schema, so the created checkout's are judged before that:
    what a test is there to report then fails it in the test's own words.

    Args:
      entries_of: Returns the entries of a `totals[]` the test is about.
      problems_of: Returns what is wrong with them.
      about: What a problem means, to head the failure message.
      **payload: What `create_checkout_payload` takes, such as the item or
        the destination.

    Returns:
      Whether either `totals[]` had an entry the test is about.

    """
    request = self.create_checkout_payload(**payload)
    response = self.client.post(
      self.get_shopping_url("/checkout-sessions"),
      json=request.model_dump(mode="json", by_alias=True, exclude_none=True),
      headers=self.get_headers(),
    )
    self.assert_response_status(response, [200, 201])
    created = self.checkout_from(response, "Create Checkout")
    self.assert_no_problems(problems_of(created.get("totals")), about)
    ready = self.ensure_fulfillment_ready(
      created["id"], destination=payload.get("destination")
    )
    self.assert_no_problems(problems_of(ready.get("totals")), about)
    return any(entries_of(body.get("totals")) for body in (created, ready))

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0133",  # Exactly one "subtotal" MUST be present
  )
  def test_single_subtotal_entry(self):
    """Test that totals contain exactly one subtotal entry.

    Given a checkout session,
    When its totals breakdown is returned,
    Then exactly one entry of type 'subtotal' must be present.
    """
    totals = self._create_checkout_totals()
    subtotals = [t for t in totals if t.get("type") == "subtotal"]
    self.assertEqual(
      len(subtotals),
      1,
      f"totals[] must contain exactly one 'subtotal' entry, found {totals}.",
    )

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0134",  # Exactly one "total" MUST be present
  )
  def test_single_total_entry(self):
    """Test that totals contain exactly one total entry.

    Given a checkout session,
    When its totals breakdown is returned,
    Then exactly one entry of type 'total' must be present.
    """
    totals = self._create_checkout_totals()
    grand_totals = [t for t in totals if t.get("type") == "total"]
    self.assertEqual(
      len(grand_totals),
      1,
      f"totals[] must contain exactly one 'total' entry, found {totals}.",
    )

  @no_rule(
    "checkout/index.md, totals[] invariants: 'Every entry carries a type and "
    "an amount' and 'Amounts are signed integers', with no keyword"
  )
  def test_entries_have_type_and_amount(self):
    """Test that every totals entry carries a type and an amount.

    Given a checkout session,
    When its totals breakdown is returned,
    Then every entry must carry a non-empty string 'type' and an integer
    'amount' (minor units) on the wire.
    """
    totals = self._create_checkout_totals()
    for entry in totals:
      self.assertIn("type", entry, f"totals entry missing 'type': {entry}.")
      self.assertIn("amount", entry, f"totals entry missing 'amount': {entry}.")
      self.assertIsInstance(
        entry["type"], str, f"totals 'type' must be a string: {entry}."
      )
      self.assertTrue(
        entry["type"], f"totals 'type' must be non-empty: {entry}."
      )
      self.assertIsInstance(
        entry["amount"],
        int,
        f"totals 'amount' must be an integer minor-unit value: {entry}.",
      )
      self.assertNotIsInstance(
        entry["amount"],
        bool,
        f"totals 'amount' must be an integer, not a boolean: {entry}.",
      )

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0143",  # additive types MUST be non-negative
  )
  def test_additive_entries_non_negative(self):
    """Test that additive charge entries have a non-negative amount.

    Given a checkout session,
    When its totals breakdown is returned,
    Then every additive charge entry (subtotal, fulfillment, tax, fee)
    that is present must have an amount >= 0.
    """
    totals = self._create_checkout_totals()
    additive = [t for t in totals if t.get("type") in _ADDITIVE_TYPES]
    self.assertTrue(
      additive,
      "Expected at least one additive charge entry (e.g. subtotal).",
    )
    for entry in additive:
      self.assertGreaterEqual(
        entry["amount"],
        0,
        f"Additive '{entry.get('type')}' entry must be >= 0: {entry}.",
      )

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0142",  # subtractive types MUST be negative
  )
  @requires_capability("dev.ucp.shopping.discount")
  def test_discount_entry_is_negative(self):
    """Test that a discount totals entry has a negative amount.

    Given a checkout session with a valid discount applied,
    When its totals breakdown is returned,
    Then every discount entry (type 'discount' or 'items_discount') must
    have an amount < 0 (the sign is intrinsic to the value). If the server
    emits no such entry, there is nothing to assert and the test is skipped.
    """
    totals = self._discounted_checkout_totals()
    discounts = [t for t in totals if t.get("type") in _NEGATIVE_TYPES]
    if not discounts:
      self.skip_not_exercised(
        "the server emitted no discount entry in totals[]"
      )
    for entry in discounts:
      self.assertLess(
        entry["amount"],
        0,
        f"A '{entry.get('type')}' totals entry must be negative: {entry}.",
      )

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0132",  # unknown types MUST include display_text
    "REQ-SHOPPING-CHECKOUT-0145",  # the same, under Well-Known Types
  )
  def test_unknown_total_types_include_display_text(self):
    """Test that a total of the business's own type carries display text.

    Given a checkout whose totals have an entry of a type outside the
    well-known set: a default checkout if it has one, else the checkout of
    the item the fixtures declare as `custom_total_item_sku`,
    When its totals breakdown is returned,
    Then every such entry includes a non-blank 'display_text', which is all
    a platform has to render it by. A server none of whose checkouts shows
    such an entry gives the rules nothing to check, and the test is skipped.
    """
    judge = functools.partial(
      self._judge_new_checkout_totals,
      unknown_total_entries,
      unknown_total_type_problems,
      "A totals[] entry of an unknown type has no display_text",
    )
    if not judge():
      item_id = self.require_trigger("custom_total_item_sku")
      if not judge(item_id=item_id):
        self.skip_no_trigger(
          "a custom_total_item_sku whose checkout carries a totals[] entry "
          f"of a type outside the well-known set (that of {item_id!r} "
          "carries none)"
        )

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0148",  # sum(lines[].amount) MUST equal the amount
  )
  def test_sub_lines_sum_equals_parent_amount(self):
    """Test that the sub-lines of a totals entry add up to its amount.

    Given a checkout one of whose totals is itemized in 'lines': a default
    checkout if it has one, else the checkout the fixtures declare. A
    business itemizes a total for its own reasons, the item bought
    (`total_lines_item_sku`) or where the order ships
    (`total_lines_destination`, as with a tax that jurisdictions add to),
    and the first of the two that is declared is used,
    When its totals breakdown is returned,
    Then for every itemized entry the amounts of its lines sum to its own
    amount. A server none of whose checkouts shows a breakdown gives the
    rule nothing to check, and the test is skipped.
    """
    judge = functools.partial(
      self._judge_new_checkout_totals,
      itemized_total_entries,
      total_sub_lines_problems,
      "The lines[] of a totals[] entry do not add up to its amount",
    )
    if not judge():
      key, declared = self.require_any_trigger(
        "total_lines_item_sku", "total_lines_destination"
      )
      if key == "total_lines_item_sku":
        itemized = judge(item_id=declared)
      else:
        itemized = judge(destination=declared)
      if not itemized:
        self.skip_no_trigger(
          f"a {key} whose checkout carries a totals[] entry with a lines[] "
          f"breakdown (that of {declared!r} carries none)"
        )


if __name__ == "__main__":
  absltest.main()
