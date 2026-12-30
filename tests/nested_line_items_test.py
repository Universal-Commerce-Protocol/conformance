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
GRAPH = "test_returned_bundle_has_valid_single_level_parent_references"
TOTALS = "test_returned_bundle_excludes_components_from_checkout_totals"


class BundleStore(StrictStore):
  """A store that sells `kit` as a bundle, with one optional fault."""

  def __init__(
    self,
    fault: str | None = None,
    *,
    priced: bool = False,
    top_level_subtotal: str = "all",
    component_discount: bool = True,
  ) -> None:
    """Take the fault an update or bundle response shows."""
    super().__init__()
    self.fault = fault
    self.priced = priced
    self.top_level_subtotal = top_level_subtotal
    self.component_discount = component_discount
    self.updates: list[list[dict[str, Any]]] = []

  def _component(
    self,
    parent_id: str,
    sku: str,
    amount: int,
    *,
    items_discount: int = 0,
  ) -> dict[str, Any]:
    totals = [{"type": "subtotal", "amount": amount}]
    if items_discount:
      totals.append({"type": "items_discount", "amount": items_discount})
    totals.append({"type": "total", "amount": amount + items_discount})
    return {
      "id": self._new_id("li"),
      "parent_id": parent_id,
      "item": {"id": sku, "title": "Part", "price": amount},
      "quantity": 1,
      "totals": totals,
    }

  def _bundle_components(self, parent_id: str) -> list[dict[str, Any]]:
    if not self.priced:
      comp = self._component(parent_id, "mug", 0)
      if self.fault == "self_parent":
        comp["parent_id"] = comp["id"]
      elif self.fault == "missing_parent":
        comp["parent_id"] = "li_missing"
      elif self.fault == "deep_parent":
        child = self._component(comp["id"], "lid", 0)
        return [comp, child]
      return [comp]
    discount = -200 if self.component_discount else 0
    mug = self._component(parent_id, "mug", 2000, items_discount=discount)
    lid = self._component(parent_id, "lid", 103200)
    return [mug, lid]

  def _apply_top_level_subtotal_mode(self, checkout: dict[str, Any]) -> None:
    if not self.priced:
      return
    lines = checkout["line_items"]
    if self.top_level_subtotal == "none":
      for li in lines:
        if not li.get("parent_id"):
          li["totals"] = [
            t for t in li["totals"] if t.get("type") != "subtotal"
          ]
    elif self.top_level_subtotal == "partial":
      if not any(li["item"]["id"] == "extra" for li in lines):
        lines.append(
          {
            "id": self._new_id("li"),
            "item": {"id": "extra", "title": "Extra", "price": 500},
            "quantity": 1,
            "totals": [{"type": "total", "amount": 500}],
          }
        )
      else:
        for li in lines:
          if not li.get("parent_id") and li["item"]["id"] == "extra":
            li["totals"] = [
              t for t in li["totals"] if t.get("type") != "subtotal"
            ]
    top_subtotal = 0
    for li in lines:
      if li.get("parent_id"):
        continue
      totals = li.get("totals") or []
      subtotal_entry = next(
        (t["amount"] for t in totals if t.get("type") == "subtotal"), None
      )
      if subtotal_entry is not None:
        top_subtotal += subtotal_entry
      else:
        top_subtotal += next(
          (t["amount"] for t in totals if t.get("type") == "total"), 0
        )
    checkout["totals"] = [
      {"type": "subtotal", "amount": top_subtotal},
      {"type": "total", "amount": top_subtotal},
    ]

  def _apply_total_fault(self, checkout: dict[str, Any]) -> None:
    if not self.priced:
      return
    components = [li for li in checkout["line_items"] if li.get("parent_id")]
    if not components:
      return
    if self.fault == "include_component_subtotal":
      extra = sum(
        t["amount"]
        for li in components
        for t in li["totals"]
        if t["type"] == "subtotal"
      )
      for t in checkout["totals"]:
        if t["type"] in ("subtotal", "total"):
          t["amount"] += extra
    elif self.fault == "include_component_items_discount":
      extra = sum(
        t["amount"]
        for li in components
        for t in li["totals"]
        if t["type"] == "items_discount"
      )
      checkout["totals"].insert(1, {"type": "items_discount", "amount": extra})
      for t in checkout["totals"]:
        if t["type"] == "total":
          t["amount"] += extra

  def _create(self, body: dict[str, Any]) -> httpx.Response:
    created = super()._create(body).json()
    checkout = self.checkouts[created["id"]]
    lines = checkout["line_items"]
    if lines[0]["item"]["id"] == "kit":
      lines.extend(self._bundle_components(lines[0]["id"]))
      if self.priced:
        self._apply_top_level_subtotal_mode(checkout)
      self._apply_total_fault(checkout)
    return httpx.Response(201, json=self._view(checkout))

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
    response = super()._update(checkout, {**body, "line_items": top_level})
    if self.priced and response.status_code == 200:
      # StrictStore._settle sums every line including components; restore the
      # top-level-only totals required by checkout/index.md before injecting
      # any fault under test.
      self._apply_top_level_subtotal_mode(checkout)
      self._apply_total_fault(checkout)
      return httpx.Response(200, json=self._view(checkout))
    return response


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

    self.check(GRAPH, BundleStore())()
    self.check(TOTALS, BundleStore(priced=True))()
    self.check(
      TOTALS,
      BundleStore(
        priced=True,
        top_level_subtotal="partial",
        component_discount=True,
      ),
    )()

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
      (GRAPH, "self_parent", "references itself as parent_id"),
      (GRAPH, "missing_parent", "references unknown parent_id"),
      (GRAPH, "deep_parent", "nests deeper than one level"),
    ):
      with self.subTest(method=method, fault=fault):
        self.assertIn(message, failure(self.check(method, BundleStore(fault))))

    for fault, message in (
      ("include_component_subtotal", "subtotal includes component"),
      (
        "include_component_items_discount",
        "items_discount includes component",
      ),
    ):
      with self.subTest(method=TOTALS, fault=fault):
        store = BundleStore(fault, priced=True)
        self.assertIn(message, failure(self.check(TOTALS, store)))

  def test_skips(self):
    """Test the skips for an older server and for one without a bundle."""
    for method in (IGNORES, ACCEPTS, GRAPH, TOTALS):
      with self.assertRaisesRegex(unittest.SkipTest, NOT_APPLICABLE_PREFIX):
        self.check(method, BundleStore(), version="2026-08-25")()
    for method in (ACCEPTS, GRAPH, TOTALS):
      self.assertEqual(
        skipped(self.check(method, StrictStore()))[0], NOT_EXERCISED
      )
      check = self.check(method, BundleStore())
      check.__self__.fixture_ctx._config = {}
      self.assertEqual(skipped(check)[0], NO_TRIGGER)
    self.assertEqual(
      skipped(self.check(TOTALS, BundleStore(priced=False)))[0], NOT_EXERCISED
    )
    for subtotal_mode in ("none", "partial"):
      with self.subTest(top_level_subtotal=subtotal_mode):
        store = BundleStore(
          priced=True,
          top_level_subtotal=subtotal_mode,
          component_discount=False,
        )
        self.assertEqual(skipped(self.check(TOTALS, store))[0], NOT_EXERCISED)


if __name__ == "__main__":
  unittest.main()
