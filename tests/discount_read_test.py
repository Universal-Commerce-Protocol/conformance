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

"""Unit tests: the four discount tests read `discounts` under every SDK.

From ucp-sdk 20260825.0.0 `Checkout.discounts` is a typed member and holds a
`DiscountsObject`; before it, it is an extra field and holds the business's
dict. Four tests in discount_test built the object with
`DiscountsObject(**discounts)`, which takes only the dict, so under
20260825.0.0 each raised a TypeError instead of checking the discount. They
now read it through `discounts_model`, which takes both.

This runs those four suite tests, one subtest each, against the strict test
store. Under 0.4.x and 0.5.x they pass with or without `discounts_model`, so
this guards it under 20260825.0.0 only.
"""

import unittest

from shopping import base
from shopping.discount import discount_test
from tests.strict_store import StrictStore, wired

# The store prices every item at 1050.00 and takes each code at a fixed
# amount in minor units: 10 % and 20 % of 1050.00, and 5.00.
CODES = {"TEN": 10500, "TWENTY": 21000, "FLAT5": 500}
CONFIG = {
  "test_price": 1050.0,
  "test_discount_code": "TEN",
  "test_fixtures": {
    "expected_discount_percentage": 10.0,
    "valid_discount_code_2": "TWENTY",
    "expected_discount_percentage_2": 20.0,
    "valid_fixed_discount_code": "FLAT5",
    "expected_fixed_discount_reduction": 5.0,
  },
}
TESTS = (
  "test_discount_flow",
  "test_multiple_discounts_accepted",
  "test_multiple_discounts_one_rejected",
  "test_fixed_amount_discount",
)


class DiscountsReadTest(unittest.TestCase):
  """The four discount tests read the applied discounts and pass."""

  def test_discount_tests_pass_against_a_conforming_store(self):
    """The store applies the codes; each suite test reads them and passes."""
    for method in TESTS:
      with self.subTest(method):
        store = StrictStore(discount_codes=CODES)
        test = wired(discount_test.DiscountTest, method, store)
        test.fixture_ctx = base.DynamicFixtureContext(CONFIG)
        getattr(test, method)()


if __name__ == "__main__":
  unittest.main()
