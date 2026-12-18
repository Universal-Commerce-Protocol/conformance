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

"""Update Checkout sends back no model default the business did not send.

From ucp-sdk 20260825.0.0 `discounts` and `fulfillment` are typed members of
`Checkout`. Dumped with their defaults, every applied discount gained
`automatic: false` and `provisional: false`, which the business never sent.
`model_json` dumps only what was set. Under 0.4.x and 0.5.x both members are
the business's dicts. `buyer` is a typed member on every SDK; its subtest
checks that it gains no field either.
"""

import unittest

from framework.sdk_models import Checkout
from shopping.discount import discount_test
from tests import strict_store


def added_fields(sent, body, path=""):
  """Return the paths of fields in `body` that are not in `sent`."""
  if isinstance(sent, dict) and isinstance(body, dict):
    return [
      p
      for key, value in body.items()
      for p in (
        added_fields(sent[key], value, f"{path}.{key}")
        if key in sent
        else [f"{path}.{key}"]
      )
    ]
  if isinstance(sent, list) and isinstance(body, list):
    extra = [f"{path}[{i}]" for i in range(len(sent), len(body))]
    return extra + [
      p
      for i, (s, b) in enumerate(zip(sent, body, strict=False))
      for p in added_fields(s, b, f"{path}[{i}]")
    ]
  return []


class UpdateCarryOverTest(unittest.TestCase):
  """The members carried over into an update hold only what was sent."""

  def test_carried_members_add_no_defaults(self):
    """`buyer`, `discounts` and `fulfillment` gain no field left out."""
    store = strict_store.StrictStore(discount_codes={"FLAT5": 500})
    test = strict_store.wired(
      discount_test.DiscountTest, "test_fixed_amount_discount", store
    )
    created = test.create_checkout_session(buyer=test.DEFAULT_BUYER)
    discounted = test.update_checkout_session(
      Checkout(**created), discounts={"codes": ["FLAT5"]}
    )
    self.assertTrue(discounted["discounts"]["applied"], discounted)
    self.assertTrue(discounted["fulfillment"]["methods"], discounted)
    self.assertTrue(discounted["buyer"], discounted)

    body = test.checkout_update_payload(Checkout(**discounted))

    for member in ("buyer", "discounts", "fulfillment"):
      with self.subTest(member):
        self.assertEqual(
          added_fields(discounted[member], body[member], member), []
        )


if __name__ == "__main__":
  unittest.main()
