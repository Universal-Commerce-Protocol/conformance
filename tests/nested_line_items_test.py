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

"""Unit tests for the nested line item update checks.

The sample server advertises 2026-04-08, so a run against it skips them.
"""

from typing import Any
import unittest

from framework.discovery import UcpProfile
from framework.outcomes import NO_TRIGGER, NOT_APPLICABLE_PREFIX, NOT_EXERCISED
import httpx
from shopping.checkout import nested_line_items_test
from tests.strict_store import StrictStore, _error, failure, skipped, wired

IGNORES = "test_update_ignores_lines_with_parent_id"
ACCEPTS = "test_update_accepts_a_returned_bundle"


class BundleStore(StrictStore):
  """A store that sells `kit` as a bundle, with one optional fault."""

  def __init__(self, fault: str | None = None) -> None:
    """Take the fault an update shows."""
    super().__init__()
    self.fault = fault
    self.updates: list[list[dict[str, Any]]] = []

  def _component(self, parent_id: str, sku: str, amount: int) -> dict[str, Any]:
    return {
      "id": self._new_id("li"),
      "parent_id": parent_id,
      "item": {"id": sku, "title": "Part", "price": amount},
      "quantity": 1,
      "totals": [
        {"type": "subtotal", "amount": amount},
        {"type": "total", "amount": amount},
      ],
    }

  def _create(self, body: dict[str, Any]) -> httpx.Response:
    created = super()._create(body).json()
    lines = self.checkouts[created["id"]]["line_items"]
    if lines[0]["item"]["id"] == "kit":
      lines.append(self._component(lines[0]["id"], "mug", 0))
    return httpx.Response(201, json=self._view(self.checkouts[created["id"]]))

  def _update(
    self, checkout: dict[str, Any], body: dict[str, Any]
  ) -> httpx.Response:
    sent = body["line_items"]
    self.updates.append(sent)
    nested = [li for li in sent if li.get("parent_id")]
    refused = nested if self.fault != "refuse_parent" else not nested
    if self.fault in ("refuse", "refuse_parent") and refused:
      return httpx.Response(400, json={"detail": "line_items"})
    if self.fault == "refuse_in_band" and nested:
      return self._error_response("invalid", "$.line_items", "parent_id")
    if self.fault == "refuse_in_checkout" and nested:
      view = self._view(checkout)
      view["messages"] = [_error("invalid", "$.line_items[1]", "parent_id")]
      return httpx.Response(200, json=view)
    if self.fault == "drop" and not nested:
      checkout["line_items"] = [
        li for li in checkout["line_items"] if not li.get("parent_id")
      ]
    if self.fault in ("keep", "count", "promote"):
      for li in nested:
        # "count" hides the line but charges for it.
        line = self._component(
          li["parent_id"], li["item"]["id"], 0 if self.fault == "keep" else 500
        )
        if self.fault == "count":
          line["item"]["id"] = "other"
        if self.fault == "promote":
          del line["parent_id"]
        checkout["line_items"].append(line)
    top_level = [li for li in sent if not li.get("parent_id")]
    return super()._update(checkout, {**body, "line_items": top_level})


class NestedLineItemsTest(unittest.TestCase):
  """Tests for both checks, against a store that keeps or breaks the rule."""

  def check(self, method: str, store: StrictStore, version="2027-01-07"):
    """Return the conformance test, wired to the store."""
    case = wired(
      nested_line_items_test.NestedLineItemsTest,
      method,
      store,
      {"valid_item": {"sku": "roses"}, "bundle_item": "kit"},
    )
    case.server_profile = UcpProfile({"ucp": {"version": version}})
    return getattr(case, method)

  def test_conforming_store_passes(self):
    """Test what each check sends to a store that passes it."""
    store = BundleStore()
    self.check(IGNORES, store)()
    ((line, added),) = store.updates
    self.assertEqual(added["parent_id"], line["id"])

    store = BundleStore()
    self.check(ACCEPTS, store)()
    echo, parent = store.updates
    self.assertEqual([bool(li.get("parent_id")) for li in echo], [False, True])
    self.assertEqual([li["id"] for li in parent], [echo[0]["id"]])

  def test_faults_fail(self):
    """Test that each way to break a rule fails its check."""
    for method, fault, message in (
      (IGNORES, "refuse", "400"),
      (IGNORES, "refuse_in_band", "Error Response"),
      (IGNORES, "keep", "keeps the line"),
      (IGNORES, "promote", "changed the top-level"),
      (IGNORES, "count", "changed the subtotal"),
      (ACCEPTS, "refuse", "400"),
      (ACCEPTS, "refuse_parent", "400"),
      (ACCEPTS, "promote", "changed the top-level"),
      (ACCEPTS, "count", "changed the subtotal"),
      (ACCEPTS, "keep", "changed the bundle's components"),
      (ACCEPTS, "drop", "did not return the bundle's components"),
      (IGNORES, "refuse_in_checkout", "refused the line items"),
      (ACCEPTS, "refuse_in_checkout", "refused the line items"),
    ):
      with self.subTest(method=method, fault=fault):
        self.assertIn(message, failure(self.check(method, BundleStore(fault))))

  def test_skips(self):
    """Test the skips for an older server and for one without a bundle."""
    for method in (IGNORES, ACCEPTS):
      with self.assertRaisesRegex(unittest.SkipTest, NOT_APPLICABLE_PREFIX):
        self.check(method, BundleStore(), version="2026-08-25")()
    self.assertEqual(
      skipped(self.check(ACCEPTS, StrictStore()))[0], NOT_EXERCISED
    )
    check = self.check(ACCEPTS, BundleStore())
    check.__self__.fixture_ctx._config = {}
    self.assertEqual(skipped(check)[0], NO_TRIGGER)


if __name__ == "__main__":
  unittest.main()
