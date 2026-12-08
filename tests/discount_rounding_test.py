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

"""Unit tests for the amounts two stacked percentage codes may produce.

discount.md and total.json leave percentage rounding to the business, so
`_achievable_two_discounts` must accept every amount a conformant business
can produce and nothing else. No server or fixture file is needed.
"""

import math
import unittest
from fractions import Fraction

from shopping.discount import discount_test


def achievable(price, first, second):
  """Return the amounts the suite accepts for two stacked codes."""
  return discount_test._achievable_two_discounts(price, first, second)


class AchievableTwoDiscountsTest(unittest.TestCase):
  """Amounts accepted for 10% and 20% codes stacked on one price."""

  def test_exact_sequential_steps_rounded_separately(self):
    """Each step on exact values, rounded on its own: 199 + 359.

    10% of 1999 is 199.9; 20% of the exact remainder 1799.1 is 359.82.
    """
    self.assertIn(558, achievable(1999, 10, 20))

  def test_rounded_remainder_steps_still_accepted(self):
    """The second code on the rounded remainder: 200 + 360."""
    self.assertIn(560, achievable(1999, 10, 20))

  def test_cumulative_stacking_still_accepted(self):
    """Both codes on the original price, rounded per code: 200 + 400."""
    self.assertIn(600, achievable(1999, 10, 20))

  def test_order_of_codes_does_not_matter(self):
    """The codes may be applied in either order."""
    self.assertEqual(achievable(1999, 10, 20), achievable(1999, 20, 10))

  def test_amounts_outside_every_rounding_mode_are_rejected(self):
    """No rounding mode reaches past the sequential or cumulative range."""
    amounts = achievable(1999, 10, 20)
    self.assertNotIn(557, amounts)
    self.assertNotIn(561, amounts)
    self.assertNotIn(597, amounts)
    self.assertNotIn(601, amounts)

  def test_every_amount_is_within_one_of_an_exact_stacking(self):
    """Rounding moves each step by less than one minor unit."""
    price, p1, p2 = 1999, Fraction(10), Fraction(20)
    exact = [
      price * (p1 + p2) / 100,
      price * p1 / 100 + (price - price * p1 / 100) * p2 / 100,
    ]
    for amount in achievable(price, 10, 20):
      self.assertTrue(
        any(math.floor(e) - 1 <= amount <= math.ceil(e) + 1 for e in exact),
        amount,
      )

  def test_exact_percentages_give_a_single_sequential_amount(self):
    """With nothing to round, only the two exact stackings remain."""
    amounts = achievable(2000, 10, 20)
    self.assertIn(560, amounts)
    self.assertIn(600, amounts)
    self.assertEqual(amounts, {560, 600})


if __name__ == "__main__":
  unittest.main()
