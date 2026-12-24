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

"""Unit tests for provisional discounts on eligibility claims.

`shopping.discount.semantics_test.DiscountEligibilityTest` checks that a
business which accepts a recognized eligibility claim surfaces a
provisional discount, and that a completed checkout has no remaining
provisional. These tests drive that class against scripted stores: one
that conforms, ones that break each MUST, and the skip postures (no
claim declared, or a business that ignores the claim).
"""

import unittest

from framework.outcomes import NO_TRIGGER
from framework.outcomes import NOT_EXERCISED
from shopping.discount import semantics_test
from tests.strict_store import StrictStore
from tests.strict_store import failure
from tests.strict_store import skipped
from tests.strict_store import wired

CLAIM = "com.example.store_card"
AMOUNT = 500
SURFACE_TEST = (
  semantics_test.DiscountEligibilityTest,
  "test_recognized_claim_surfaces_provisional_discount",
)
COMPLETE_TEST = (
  semantics_test.DiscountEligibilityTest,
  "test_provisional_claims_are_resolved_at_completion",
)
FIXTURES = {"recognized_eligibility_claim": CLAIM}


class EligibilityDiscountStore(StrictStore):
  """A store that prices a recognized eligibility claim.

  The claim in `context.eligibility` takes `AMOUNT` off the total. Unless
  a fault is set, the reduction is listed in `discounts.applied` as a
  provisional discount attributed to the claim, and Complete Checkout
  confirms that discount (`provisional` false) before placing the order.
  """

  def __init__(self, *, eligibility_fault: str | None = None, **kwargs):
    """Configure the store.

    Args:
      eligibility_fault: How the store mishandles the claim. None: it
        conforms. "ignore": the claim changes nothing. "unsurfaced": the
        total drops and `discounts.applied` is left without a provisional
        entry. "unresolved": the checkout completes with the provisional
        flag still set.
      **kwargs: Passed through to `StrictStore`.

    """
    super().__init__(**kwargs)
    self.eligibility_fault = eligibility_fault

  def _claim_on(self, checkout) -> bool:
    """Return whether the recognized claim is on the checkout."""
    claims = (checkout.get("context") or {}).get("eligibility") or []
    return CLAIM in claims

  def _settle(self, checkout) -> None:
    """Price the claim after the base store has rebuilt the totals."""
    super()._settle(checkout)
    if checkout["status"] in (
      "completed",
      "canceled",
      "complete_in_progress",
    ):
      return
    if not self._claim_on(checkout) or self.eligibility_fault == "ignore":
      return
    for entry in checkout["totals"]:
      if entry.get("type") == "total":
        entry["amount"] -= AMOUNT
    if self.eligibility_fault == "unsurfaced":
      return
    discounts = dict(checkout.get("discounts") or {})
    applied = list(discounts.get("applied") or [])
    applied.append(
      {
        "title": "Store Card",
        "amount": AMOUNT,
        "automatic": True,
        "provisional": True,
        "eligibility": CLAIM,
      }
    )
    discounts["applied"] = applied
    discounts.setdefault("codes", [])
    checkout["discounts"] = discounts

  def _place(self, checkout) -> None:
    """Confirm the provisional discount unless the store leaves it."""
    if (
      self.eligibility_fault != "unresolved"
      and self._claim_on(checkout)
      and self.eligibility_fault != "ignore"
    ):
      discounts = dict(checkout.get("discounts") or {})
      applied = []
      for entry in discounts.get("applied") or []:
        if (
          isinstance(entry, dict)
          and entry.get("eligibility") == CLAIM
          and entry.get("provisional") is True
        ):
          entry = {**entry, "provisional": False}
        applied.append(entry)
      if applied:
        discounts["applied"] = applied
        checkout["discounts"] = discounts
    super()._place(checkout)


def run(suite_test, store, fixtures=None):
  """Run one eligibility suite test against `store`."""
  case, method = suite_test
  test = wired(case, method, store, fixtures)
  getattr(test, method)()
  return store


class DiscountEligibilityProvisionalTest(unittest.TestCase):
  """Pass, fail and skip postures of the eligibility discount tests."""

  def test_a_conforming_store_surfaces_and_resolves_the_provisional(self):
    """The claim is priced as a provisional and confirmed at completion."""
    store = EligibilityDiscountStore()
    run(SURFACE_TEST, store, FIXTURES)
    run(COMPLETE_TEST, store, FIXTURES)
    completed = [
      checkout
      for checkout in store.checkouts.values()
      if checkout.get("status") == "completed"
    ]
    self.assertTrue(completed, "the completion test placed no order")
    remaining = [
      entry
      for checkout in completed
      for entry in (checkout.get("discounts") or {}).get("applied") or []
      if isinstance(entry, dict) and entry.get("provisional") is True
    ]
    self.assertEqual(remaining, [])

  def test_pricing_without_a_provisional_discount_fails(self):
    """A total that drops with no applied provisional is a failure."""
    message = failure(
      run,
      SURFACE_TEST,
      EligibilityDiscountStore(eligibility_fault="unsurfaced"),
      FIXTURES,
    )
    self.assertIn(
      "discounts.applied must contain a provisional discount", message
    )

  def test_a_completed_checkout_with_a_provisional_left_fails(self):
    """Completion must not leave `provisional` true on applied[]."""
    message = failure(
      run,
      COMPLETE_TEST,
      EligibilityDiscountStore(eligibility_fault="unresolved"),
      FIXTURES,
    )
    self.assertIn("remaining provisional claims must be resolved", message)

  def test_no_claim_in_the_fixtures_skips(self):
    """Without `recognized_eligibility_claim` the tests skip."""
    for suite_test in (SURFACE_TEST, COMPLETE_TEST):
      with self.subTest(test=suite_test[1]):
        category, detail = skipped(
          run, suite_test, EligibilityDiscountStore(), {}
        )
        self.assertEqual(category, NO_TRIGGER)
        self.assertEqual(detail, "recognized_eligibility_claim")

  def test_a_store_that_ignores_the_claim_skips(self):
    """A declared claim the business does not price is not a failure."""
    for suite_test in (SURFACE_TEST, COMPLETE_TEST):
      with self.subTest(test=suite_test[1]):
        category, detail = skipped(
          run,
          suite_test,
          EligibilityDiscountStore(eligibility_fault="ignore"),
          FIXTURES,
        )
        self.assertEqual(category, NOT_EXERCISED)
        self.assertIn("did not change pricing", detail)

  def test_the_default_strict_store_skips_when_the_claim_is_declared(self):
    """The harness store ignores eligibility, so a declared claim skips."""
    category, detail = skipped(run, SURFACE_TEST, StrictStore(), FIXTURES)
    self.assertEqual(category, NOT_EXERCISED)
    self.assertIn("did not change pricing", detail)


if __name__ == "__main__":
  unittest.main()
