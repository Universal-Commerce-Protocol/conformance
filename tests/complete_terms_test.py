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

"""Unit tests for the check that Complete Checkout keeps the purchase terms.

The sample server advertises 2026-04-08, so a run against it skips the check.
"""

from typing import Any
import unittest

from framework.discovery import UcpProfile
from framework.outcomes import NOT_APPLICABLE_PREFIX, NOT_EXERCISED
import httpx
from shopping.checkout import complete_terms_test
from tests.strict_store import StrictStore, _error, failure, skipped, wired


class TermsStore(StrictStore):
  """A store that changes the checkout as it completes, in one way."""

  def __init__(self, fault: str | None = None, **options: Any) -> None:
    """Take the fault a completion shows."""
    super().__init__(**options)
    self.fault = fault

  def _complete(
    self, checkout: dict[str, Any], body: dict[str, Any]
  ) -> httpx.Response:
    if self.fault in ("409", "500"):
      return httpx.Response(int(self.fault), json={"detail": "Try later"})
    if self.fault == "refuse":
      view = self._view(checkout)
      view["status"] = "incomplete"
      view["messages"] = [_error("price_changed", "$.totals", "New price")]
      return httpx.Response(200, json=view)
    return super()._complete(checkout, body)

  def _view(self, checkout: dict[str, Any]) -> dict[str, Any]:
    view = super()._view(checkout)
    if checkout["status"] != "completed":
      return view
    line = view["line_items"][0]
    if self.fault == "fee":
      total = next(t for t in view["totals"] if t["type"] == "total")
      total["amount"] += 500
    elif self.fault == "currency":
      view["currency"] = "CAD"
    elif self.fault == "quantity":
      line["quantity"] += 1
    elif self.fault == "price":
      line["item"]["price"] += 500
    elif self.fault == "item":
      line["item"]["id"] = "other"
    elif self.fault == "extra_line":
      view["line_items"].append({**line, "id": "li_extra"})
    elif self.fault == "late_fee" and self.requests[-1].method == "GET":
      view["totals"][-1]["amount"] += 500
    return view


class CompleteTermsTest(unittest.TestCase):
  """Tests for the check, against a store that keeps or breaks the rule."""

  def check(self, store: StrictStore, version: str = "2027-01-07"):
    """Return the conformance test, wired to the store."""
    method = "test_complete_keeps_the_purchase_terms"
    case = wired(
      complete_terms_test.CompleteTermsTest,
      method,
      store,
      {"valid_item": {"sku": "roses"}},
    )
    case.server_profile = UcpProfile({"ucp": {"version": version}})
    return getattr(case, method)

  def test_conforming_store_passes(self):
    """Test stores that keep the terms, completing at once or later."""
    for options in ({}, {"tax": 100}, {"async_completion": True}):
      with self.subTest(options=options):
        store = TermsStore(**options)
        self.check(store)()
        self.assertEqual(len(store.orders), 1)

  def test_faults_fail(self):
    """Test that each change to the terms fails the check."""
    for fault, message in (
      ("fee", "Complete Checkout changed the reviewed total"),
      ("currency", "changed the reviewed currency"),
      ("quantity", "changed the reviewed line_items"),
      ("price", "changed the reviewed line_items"),
      ("item", "changed the reviewed line_items"),
      ("extra_line", "changed the reviewed line_items"),
      ("late_fee", "Get Checkout after completion changed the reviewed total"),
    ):
      with self.subTest(fault=fault):
        self.assertIn(message, failure(self.check(TermsStore(fault))))

  def test_skips(self):
    """Test the skips for an older server and for a refused completion."""
    with self.assertRaisesRegex(unittest.SkipTest, NOT_APPLICABLE_PREFIX):
      self.check(TermsStore(), version="2026-08-25")()
    category, detail = skipped(self.check(TermsStore("refuse")))
    self.assertEqual(category, NOT_EXERCISED)
    self.assertIn("New price", detail)
    category, detail = skipped(self.check(TermsStore("409")))
    self.assertEqual(category, NOT_EXERCISED)
    self.assertIn("HTTP 409", detail)

  def test_server_error_fails(self):
    """Test that a 5xx is a failure, not a refusal."""
    self.assertIn("500", failure(self.check(TermsStore("500"))))


if __name__ == "__main__":
  unittest.main()
