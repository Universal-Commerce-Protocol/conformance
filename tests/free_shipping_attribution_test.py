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

"""Unit tests for the free-shipping attribution controls.

A server can offer a zero-cost fulfillment option for more than one reason.
When two reasons cover the same cart, a test that only asks whether a free
option appeared cannot say which rule produced it, and then it holds even
against a server that implements neither.

Each free-shipping test therefore asserts first and attributes second: the
assertion fails exactly as it would without the control, and only a pass
that cannot be credited to the rule under test is withdrawn. These tests pin
that order, because a control placed before the assertion turns a real
failure into a skip and nothing else in the suite would notice.
"""

import unittest

from framework.discovery import UcpProfile
from framework.outcomes import NO_TRIGGER, NOT_EXERCISED
from shopping.fulfillment import fulfillment_test
from ucp_sdk.models.schemas.shopping import checkout
from tests.strict_store import StrictStore, failure, skipped, wired

CHECKOUT = "dev.ucp.shopping.checkout"
VERSION = "2026-04-08"

# `valid_item` is what every test orders unless it names another item.
ROSES = "bouquet_roses"
TULIPS = "bouquet_tulips"

# The store prices every line item from the fixture, so these are the two
# prices the tests reason about.
ROSES_PRICE = 3500


def _fixtures(**overrides):
  """Return a `test_fixtures` mapping with the keys both tests read."""
  declared = {
    "valid_item": {"sku": ROSES, "expected_price": 35.0, "quantity": 1},
    "test_destination": {
      "address_country": "US",
      "postal_code": "94103",
      "address_locality": "San Francisco",
    },
  }
  declared.update(overrides)
  return declared


def _test(method, store, **overrides):
  """Return a wired FulfillmentTest for `method`."""
  wired_test = wired(
    fulfillment_test.FulfillmentTest, method, store, _fixtures(**overrides)
  )
  wired_test.server_profile = UcpProfile(
    {
      "ucp": {
        "version": VERSION,
        "capabilities": {CHECKOUT: [{"version": VERSION}]},
      }
    }
  )
  return wired_test


THRESHOLD = "test_free_shipping_on_expensive_order"
ITEM = "test_free_shipping_for_specific_item"


class ThresholdTestAttribution(unittest.TestCase):
  """The order-value test fails for an absent rule and skips for a confound."""

  def test_an_absent_order_value_rule_still_fails(self):
    """The control must never convert a real failure into a skip.

    A store with no free shipping at all offers no zero-cost option above
    the threshold, which is the defect the test exists to catch.
    """
    store = StrictStore()
    test = _test(THRESHOLD, store, free_shipping_min_subtotal=100.0)
    message = failure(getattr(test, THRESHOLD))
    self.assertIn("No zero-cost fulfillment option offered", message)

  def test_an_absent_rule_fails_even_when_one_unit_meets_the_threshold(self):
    """The fixture-shape skip must not fire ahead of the assertion either.

    With a threshold below the price of one item there is no smaller order
    to compare against, but the assertion still has something to say.
    """
    store = StrictStore()
    test = _test(THRESHOLD, store, free_shipping_min_subtotal=20.0)
    message = failure(getattr(test, THRESHOLD))
    self.assertIn("No zero-cost fulfillment option offered", message)

  def test_free_shipping_for_every_cart_withdraws_the_pass(self):
    """A free option either side of the threshold attributes to nothing."""
    store = StrictStore(free_shipping_always=True)
    test = _test(THRESHOLD, store, free_shipping_min_subtotal=100.0)
    category, detail = skipped(getattr(test, THRESHOLD))
    self.assertEqual(category, NOT_EXERCISED)
    self.assertIn("either side of the threshold", detail)

  def test_one_unit_meeting_the_threshold_is_a_fixture_problem(self):
    """With no smaller order to compare, the fixtures cannot separate them."""
    store = StrictStore(free_shipping_min_subtotal=2000, item_price=ROSES_PRICE)
    test = _test(THRESHOLD, store, free_shipping_min_subtotal=20.0)
    category, detail = skipped(getattr(test, THRESHOLD))
    self.assertEqual(category, NO_TRIGGER)
    self.assertIn("free_shipping_min_subtotal above the price", detail)

  def test_a_subtotal_inflated_from_the_moment_the_option_is_offered(self):
    """A subtotal read from any response of this server is already wrong.

    The surcharge appears in every response that offers a zero-cost option,
    so comparing one of its subtotals with another agrees with itself. This
    test checks the threshold side, where the baseline is the declared
    fixture price; the item side has no declared price and uses the line
    items instead, which this surcharge leaves alone.
    """
    store = StrictStore(
      free_shipping_min_subtotal=10000,
      item_price=ROSES_PRICE,
      surcharge_when_free_offered=500,
    )
    test = _test(THRESHOLD, store, free_shipping_min_subtotal=100.0)
    self.assertIn("Subtotal mismatch", failure(getattr(test, THRESHOLD)))

  def test_a_working_order_value_rule_passes(self):
    """A server that implements only the order-value rule is attributable."""
    store = StrictStore(
      free_shipping_min_subtotal=10000, item_price=ROSES_PRICE
    )
    test = _test(THRESHOLD, store, free_shipping_min_subtotal=100.0)
    getattr(test, THRESHOLD)()

  def test_an_option_listed_free_and_then_billed_fails(self):
    """Offering a zero-cost option and charging nothing are two claims."""
    store = StrictStore(
      free_shipping_min_subtotal=10000,
      free_shipping_billed=500,
      item_price=ROSES_PRICE,
    )
    test = _test(THRESHOLD, store, free_shipping_min_subtotal=100.0)
    message = failure(getattr(test, THRESHOLD))
    self.assertIn("charged 500 minor units", message)

  def test_a_free_option_billed_only_in_the_grand_total_fails(self):
    """The charge need not appear in the `fulfillment` entry to be a charge.

    Summing the entries alone leaves this server green, which is how the
    coverage `main` got from the collision was nearly lost.
    """
    store = StrictStore(
      free_shipping_min_subtotal=10000,
      free_shipping_billed_in_total_only=500,
      item_price=ROSES_PRICE,
    )
    test = _test(THRESHOLD, store, free_shipping_min_subtotal=100.0)
    self.assertIn("Total math mismatch", failure(getattr(test, THRESHOLD)))

  def test_a_free_option_billed_through_the_subtotal_fails(self):
    """A charge hidden in the subtotal keeps the totals adding up.

    Reading the expected subtotal back from the same response would compare
    it with itself and see nothing, so it comes from the declared fixture
    price instead.
    """
    store = StrictStore(
      free_shipping_min_subtotal=10000,
      item_price=ROSES_PRICE,
      free_shipping_billed_via_subtotal=500,
    )
    test = _test(THRESHOLD, store, free_shipping_min_subtotal=100.0)
    self.assertIn("Subtotal mismatch", failure(getattr(test, THRESHOLD)))


class StoreModes(unittest.TestCase):
  """The store modes the other tests rely on must do what they claim.

  A kill that rests on an unchecked store behavior is not a kill: if
  `free_option_last` quietly stopped moving the free option, the selection
  tests would still pass while proving nothing.
  """

  def _options(self, **options):
    """Return the fulfillment options the store offers for a default cart."""
    store = StrictStore(**options)
    test = _test(THRESHOLD, store, free_shipping_min_subtotal=100.0)
    response = test.create_checkout_session(quantity=3)
    checkout_obj = checkout.Checkout(**response)
    destination = test.fixture_ctx.get_test_destination()
    payload = {
      "methods": [
        {
          "type": "shipping",
          "id": "method_1",
          "line_item_ids": [checkout_obj.line_items[0].id],
          "destinations": [
            {
              "id": "dest_ship",
              "address_country": destination["address_country"],
              "postal_code": destination["postal_code"],
            }
          ],
          "selected_destination_id": "dest_ship",
        }
      ]
    }
    updated = checkout.Checkout(
      **test.update_checkout_session(checkout_obj, fulfillment=payload)
    )
    return updated.model_extra["fulfillment"]["methods"][0]["groups"][0][
      "options"
    ]

  @staticmethod
  def _total(option):
    return next(
      (t["amount"] for t in option["totals"] if t["type"] == "total"), 0
    )

  def test_the_free_option_is_first_by_default(self):
    """By default the store zeroes the cheapest option."""
    options = self._options(
      free_shipping_min_subtotal=10000, item_price=ROSES_PRICE
    )
    self.assertEqual(self._total(options[0]), 0)

  def test_free_option_last_moves_it_off_the_front(self):
    """With the mode on, the first option costs something and a free one exists.

    This is what the selection tests depend on.
    """
    options = self._options(
      free_shipping_min_subtotal=10000,
      item_price=ROSES_PRICE,
      free_option_last=True,
    )
    self.assertNotEqual(self._total(options[0]), 0)
    self.assertIn(0, [self._total(option) for option in options])


class ThresholdProbeBoundaries(unittest.TestCase):
  """The probe quantity and its boundaries, pinned case by case.

  The order-value control probes the largest order strictly below the
  declared threshold. Which quantity that is matters: probing one unit, or
  one unit too many, each changes what the control can see, and the shipped
  fixtures exercise neither boundary.
  """

  def test_a_threshold_that_is_an_exact_multiple_of_the_price(self):
    """`(threshold - 1) // price` rather than `threshold // price`.

    At a threshold of 70.00 against a unit price of 3500 the largest order
    below it is one unit. `threshold // price` would probe two, whose
    subtotal is exactly the threshold, so the probe would find the free
    option it is meant to be looking beneath and withdraw a sound pass.
    This also pins `below_quantity < 1` against `<= 1`, since one unit is
    the boundary that distinguishes them.
    """
    store = StrictStore(free_shipping_min_subtotal=7000, item_price=ROSES_PRICE)
    test = _test(THRESHOLD, store, free_shipping_min_subtotal=70.0)
    getattr(test, THRESHOLD)()

  def test_an_undeclared_threshold_beneath_the_declared_one(self):
    """The probe must use the quantity it computed, not one unit.

    This server gives free shipping from 7000 while the fixtures declare
    10000, so a free option appears at two units but not at one. Probing a
    single unit would miss it and credit the pass to the declared rule.
    """
    store = StrictStore(free_shipping_min_subtotal=7000, item_price=ROSES_PRICE)
    test = _test(THRESHOLD, store, free_shipping_min_subtotal=100.0)
    category, detail = skipped(getattr(test, THRESHOLD))
    self.assertEqual(category, NOT_EXERCISED)
    self.assertIn("probed at quantity 2", detail)

  def test_the_free_option_is_the_one_selected(self):
    """The charge check must select the option the test found.

    Here free shipping is an extra option after the priced ones, so taking
    the first listed would select a priced option instead and the charge
    check would read that option's cost rather than zero.
    """
    store = StrictStore(
      free_shipping_min_subtotal=10000,
      item_price=ROSES_PRICE,
      free_option_last=True,
      free_shipping_billed=500,
    )
    test = _test(THRESHOLD, store, free_shipping_min_subtotal=100.0)
    self.assertIn("charged 500 minor units", failure(getattr(test, THRESHOLD)))


class ItemTestAttribution(unittest.TestCase):
  """The item test fails for an absent rule and skips for a confound."""

  def test_an_absent_item_rule_still_fails(self):
    """The defect the test exists to catch stays a failure."""
    store = StrictStore()
    test = _test(ITEM, store, free_shipping_item_sku=TULIPS)
    message = failure(getattr(test, ITEM))
    self.assertIn("No zero-cost fulfillment option offered", message)

  def test_an_order_value_rule_covering_the_cart_withdraws_the_pass(self):
    """Arithmetic against the declared threshold, no probe needed.

    One eligible unit meeting the declared threshold means the order-value
    rule covers this cart, so a free option says nothing about the item
    rule. This is the case an empirical probe alone misses, because the
    probe orders `valid_item`, which may sit below the threshold.
    """
    # `valid_item` below the threshold, the eligible item above it. Only the
    # arithmetic control sees this: the probe orders `valid_item`, which does
    # not qualify, so it comes back clean.
    store = StrictStore(
      free_shipping_min_subtotal=4000,
      item_prices={ROSES: ROSES_PRICE, TULIPS: 4500},
    )
    test = _test(
      ITEM,
      store,
      free_shipping_item_sku=TULIPS,
      free_shipping_min_subtotal=40.0,
    )
    category, detail = skipped(getattr(test, ITEM))
    self.assertEqual(category, NO_TRIGGER)
    self.assertIn("above the price of free_shipping_item_sku", detail)

  def test_free_shipping_for_every_cart_withdraws_the_pass(self):
    """The probe catches what the arithmetic cannot see."""
    store = StrictStore(free_shipping_always=True)
    test = _test(ITEM, store, free_shipping_item_sku=TULIPS)
    category, detail = skipped(getattr(test, ITEM))
    self.assertEqual(category, NOT_EXERCISED)
    self.assertIn("does not name", detail)

  def test_the_eligible_item_matching_valid_item_is_a_fixture_problem(self):
    """With no ineligible item there is nothing to compare against."""
    store = StrictStore(free_shipping_item_ids=(ROSES,))
    test = _test(ITEM, store, free_shipping_item_sku=ROSES)
    category, detail = skipped(getattr(test, ITEM))
    self.assertEqual(category, NO_TRIGGER)
    self.assertIn("differing from valid_item.sku", detail)

  def test_a_threshold_reaching_the_control_cart_is_a_fixture_problem(self):
    """The probe cart must not qualify on order value either.

    Otherwise the probe sees a free option for the ineligible item and would
    report that the server ignores eligibility, when the order-value rule is
    what covered that cart.
    """
    # The eligible item sits below the threshold, so the arithmetic control
    # has nothing to say; `valid_item` sits above it, so the probe cart does.
    store = StrictStore(
      free_shipping_item_ids=(TULIPS,),
      free_shipping_min_subtotal=2000,
      item_prices={ROSES: ROSES_PRICE, TULIPS: 1500},
    )
    test = _test(
      ITEM,
      store,
      free_shipping_item_sku=TULIPS,
      free_shipping_min_subtotal=20.0,
    )
    category, detail = skipped(getattr(test, ITEM))
    self.assertEqual(category, NO_TRIGGER)
    self.assertIn("above the price of valid_item as well", detail)
    self.assertNotIn("above the price of free_shipping_item_sku", detail)

  def test_an_eligible_cart_exactly_at_the_threshold_withdraws_the_pass(self):
    """`subtotal >= threshold`, not `>`.

    A cart whose subtotal lands exactly on the declared threshold is covered
    by the order-value rule, so a free option says nothing about the item
    rule.
    """
    store = StrictStore(
      free_shipping_item_ids=(TULIPS,),
      free_shipping_min_subtotal=4000,
      item_prices={ROSES: ROSES_PRICE, TULIPS: 4000},
    )
    test = _test(
      ITEM,
      store,
      free_shipping_item_sku=TULIPS,
      free_shipping_min_subtotal=40.0,
    )
    category, detail = skipped(getattr(test, ITEM))
    self.assertEqual(category, NO_TRIGGER)
    self.assertIn("above the price of free_shipping_item_sku", detail)

  def test_a_control_cart_exactly_at_the_threshold_withdraws_the_pass(self):
    """`control_price >= threshold`, not `>`.

    The probe cart landing exactly on the threshold qualifies on order
    value, so the probe cannot isolate the item rule.
    """
    store = StrictStore(
      free_shipping_item_ids=(TULIPS,),
      free_shipping_min_subtotal=3500,
      item_prices={ROSES: ROSES_PRICE, TULIPS: 1500},
    )
    test = _test(
      ITEM,
      store,
      free_shipping_item_sku=TULIPS,
      free_shipping_min_subtotal=35.0,
    )
    category, detail = skipped(getattr(test, ITEM))
    self.assertEqual(category, NO_TRIGGER)
    self.assertIn("above the price of valid_item as well", detail)

  def test_the_free_option_is_the_one_selected(self):
    """Same as the order-value test: select what was found, not the first."""
    store = StrictStore(
      free_shipping_item_ids=(TULIPS,),
      free_option_last=True,
      free_shipping_billed=500,
    )
    test = _test(ITEM, store, free_shipping_item_sku=TULIPS)
    self.assertIn("charged 500 minor units", failure(getattr(test, ITEM)))

  def test_a_working_item_rule_passes(self):
    """A server that implements only the item rule is attributable."""
    store = StrictStore(free_shipping_item_ids=(TULIPS,))
    test = _test(ITEM, store, free_shipping_item_sku=TULIPS)
    getattr(test, ITEM)()

  def test_an_option_listed_free_and_then_billed_fails(self):
    """Same two claims as the order-value test."""
    store = StrictStore(
      free_shipping_item_ids=(TULIPS,), free_shipping_billed=500
    )
    test = _test(ITEM, store, free_shipping_item_sku=TULIPS)
    message = failure(getattr(test, ITEM))
    self.assertIn("charged 500 minor units", message)

  def test_a_free_option_billed_only_in_the_grand_total_fails(self):
    """Same hole as the order-value test, from the item side."""
    store = StrictStore(
      free_shipping_item_ids=(TULIPS,), free_shipping_billed_in_total_only=500
    )
    test = _test(ITEM, store, free_shipping_item_sku=TULIPS)
    self.assertIn("Total math mismatch", failure(getattr(test, ITEM)))

  def test_a_free_option_billed_through_the_subtotal_fails(self):
    """A charge hidden in the subtotal keeps the totals adding up.

    Reading the expected subtotal back from the totals would compare them
    with themselves and see nothing, so it comes from the line items the
    server echoed back instead.
    """
    store = StrictStore(
      free_shipping_item_ids=(TULIPS,),
      free_shipping_billed_via_subtotal=500,
    )
    test = _test(ITEM, store, free_shipping_item_sku=TULIPS)
    self.assertIn("Subtotal mismatch", failure(getattr(test, ITEM)))

  def test_a_subtotal_inflated_across_the_threshold_still_fails(self):
    """The attribution control may not be read from the totals it checks.

    `create_checkout_session` selects a fulfillment option, so the surcharge
    this server adds whenever it offers a free one is already in the first
    response. Reading the cart subtotal from those totals puts it on the
    declared threshold and the order-value control withdraws the pass, so
    the hidden charge goes unreported. The cart is below the threshold on
    the server's own line items: 3000 minor units against 3500.
    """
    store = StrictStore(
      free_shipping_item_ids=(TULIPS,),
      item_prices={ROSES: 2000, TULIPS: 3000},
      surcharge_when_free_offered=500,
    )
    test = _test(
      ITEM,
      store,
      valid_item={"sku": ROSES, "expected_price": 20.0, "quantity": 1},
      free_shipping_item_sku=TULIPS,
      free_shipping_min_subtotal=35.0,
    )
    self.assertIn("Subtotal mismatch", failure(getattr(test, ITEM)))

  def test_a_subtotal_billed_across_the_threshold_still_fails(self):
    """The twin of the case above, for the other way to hide the charge.

    `surcharge_when_free_offered` inflates the subtotal whenever a free
    option is offered; this one inflates it once a free option is selected.
    `create_checkout_session` selects one, so both reach the control, and
    both must leave the failure below intact.
    """
    store = StrictStore(
      free_shipping_item_ids=(TULIPS,),
      item_prices={ROSES: 2000, TULIPS: 3000},
      free_shipping_billed_via_subtotal=500,
    )
    test = _test(
      ITEM,
      store,
      valid_item={"sku": ROSES, "expected_price": 20.0, "quantity": 1},
      free_shipping_item_sku=TULIPS,
      free_shipping_min_subtotal=35.0,
    )
    self.assertIn("Subtotal mismatch", failure(getattr(test, ITEM)))


class ControlOrder(unittest.TestCase):
  """An absent rule stays a failure under every fixture shape.

  Each case pairs a server with no rule at all, so the assertion must fail,
  with a fixture shape that would make one of the controls skip. Any control
  moved ahead of its assertion turns the failure into a skip, and that is
  the regression these pin.
  """

  def test_absent_item_rule_fails_when_the_arithmetic_would_skip(self):
    """Eligible cart meets the declared threshold; no item rule exists."""
    store = StrictStore(item_prices={ROSES: ROSES_PRICE, TULIPS: 4500})
    test = _test(
      ITEM,
      store,
      free_shipping_item_sku=TULIPS,
      free_shipping_min_subtotal=40.0,
    )
    self.assertIn(
      "No zero-cost fulfillment option offered", failure(getattr(test, ITEM))
    )

  def test_absent_item_rule_fails_when_the_control_cart_would_skip(self):
    """`valid_item` meets the declared threshold; no item rule exists."""
    store = StrictStore(item_prices={ROSES: ROSES_PRICE, TULIPS: 1500})
    test = _test(
      ITEM,
      store,
      free_shipping_item_sku=TULIPS,
      free_shipping_min_subtotal=20.0,
    )
    self.assertIn(
      "No zero-cost fulfillment option offered", failure(getattr(test, ITEM))
    )

  def test_absent_item_rule_fails_when_the_same_sku_would_skip(self):
    """The eligible SKU is `valid_item.sku`; no item rule exists."""
    store = StrictStore()
    test = _test(ITEM, store, free_shipping_item_sku=ROSES)
    self.assertIn(
      "No zero-cost fulfillment option offered", failure(getattr(test, ITEM))
    )


class FulfillmentFlowOptionSelection(unittest.TestCase):
  """The flow test checks every kind of option the server offers."""

  FLOW = "test_fulfillment_flow"

  def test_a_priced_option_left_out_of_the_total_fails(self):
    """Even when a free option is offered alongside it.

    The consistency check runs per selection. Run once after the loop and
    it would only ever see the last one, the free option, and a grand total
    that is wrong for the priced option would pass.
    """
    store = StrictStore(
      free_shipping_always=True,
      item_price=ROSES_PRICE,
      omit_priced_shipping_from_total=True,
    )
    test = _test(self.FLOW, store)
    self.assertIn("Total math mismatch", failure(getattr(test, self.FLOW)))

  def test_a_free_option_that_is_billed_fails(self):
    """A zero-cost option must cost the buyer nothing once selected."""
    store = StrictStore(
      free_shipping_always=True,
      item_price=ROSES_PRICE,
      free_shipping_billed=500,
    )
    test = _test(self.FLOW, store)
    message = failure(getattr(test, self.FLOW))
    self.assertIn("fulfillment totals should add up", message)

  def test_both_kinds_of_option_are_selected(self):
    """A server offering both gets both checked, not just the first."""
    store = StrictStore(free_shipping_always=True, item_price=ROSES_PRICE)
    test = _test(self.FLOW, store)
    getattr(test, self.FLOW)()
    selected = [
      (request.read() or b"").decode("utf-8") for request in store.requests
    ]
    chosen = [body for body in selected if "selected_option_id" in body]
    self.assertGreaterEqual(len(chosen), 2)


if __name__ == "__main__":
  unittest.main()
