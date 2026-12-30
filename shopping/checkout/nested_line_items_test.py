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

"""Conformance tests for updates of checkouts with nested line items."""

from typing import Any

from absl.testing import absltest
from framework.base_test import flag_value
from framework.decorators import (
  VERSION_RE,
  outside_catalog,
  requires_capability,
)
from shopping.base import (
  ShoppingIntegrationTestBase,
  describe_messages,
  error_messages,
  explains,
)
from ucp_sdk.models.schemas.shopping import checkout

_CHECKOUT = "dev.ucp.shopping.checkout"


def _quantities(body: dict[str, Any], *, nested: bool) -> dict[str, int]:
  """Return the quantity per item id of the component or top-level lines."""
  result: dict[str, int] = {}
  for line in body["line_items"]:
    if bool(line.get("parent_id")) == nested:
      item_id = line["item"]["id"]
      result[item_id] = result.get(item_id, 0) + line["quantity"]
  return result


def _line_item_errors(body: dict[str, Any]) -> list[dict[str, Any]]:
  return [
    m for m in error_messages(body) if explains(m, paths=("$.line_items",))
  ]


def _subtotal(body: dict[str, Any]) -> int | None:
  totals = body.get("totals") or []
  return next((t["amount"] for t in totals if t["type"] == "subtotal"), None)


def _total_sum(totals: list[dict[str, Any]] | None, total_type: str) -> int:
  return sum(t["amount"] for t in (totals or []) if t.get("type") == total_type)


def _has_non_zero_total(lines: list[dict[str, Any]], total_type: str) -> bool:
  return any(
    t.get("type") == total_type and t.get("amount")
    for line in lines
    for t in (line.get("totals") or [])
  )


@requires_capability(_CHECKOUT)
class NestedLineItemsTest(ShoppingIntegrationTestBase):
  """Tests for lines that carry `parent_id` on Update Checkout.

  Validated Paths:
  - POST /checkout-sessions
  - PUT /checkout-sessions/{id}
  - GET /checkout-sessions/{id}
  """

  @outside_catalog(
    "checkout/index.md, Nested Line Items, Submission (added by ucp#976, "
    "after the catalog's commit): businesses MUST ignore schema-valid line "
    "items carrying parent_id on update and MUST NOT reject an otherwise "
    "valid request solely because they appear"
  )
  def test_update_ignores_lines_with_parent_id(self) -> None:
    """Test that a component the platform made up is ignored.

    Given a checkout,
    When an update repeats its top-level lines and adds a line with
    `parent_id`,
    Then the update succeeds, and neither its response nor Get Checkout
    shows the added line or a change it made.
    """
    self._skip_unless_stated()
    created = self.create_checkout_session(select_fulfillment=False)
    lines = self._top_level_lines(created)
    item_id = lines[0]["item"]["id"]
    # No id: a business may have its own reasons to refuse one it never gave.
    added = {
      "item": {"id": item_id},
      "quantity": 1,
      "parent_id": lines[0]["id"],
    }
    updated = self.update_checkout_session(
      checkout.Checkout(**created), line_items=[*lines, added]
    )
    response = self.client.get(
      self.get_shopping_url(f"/checkout-sessions/{created['id']}"),
      headers=self.get_headers(),
    )
    self.assert_response_status(response, 200)
    read = self.checkout_from(response, "Get Checkout")
    for where, body in (("Update Checkout", updated), ("Get Checkout", read)):
      self.assertLessEqual(
        _quantities(body, nested=True).get(item_id, 0),
        _quantities(created, nested=True).get(item_id, 0),
        f"{where} keeps the line the platform sent with parent_id",
      )
      self._assert_same_purchase(created, body, where)

  @outside_catalog(
    "checkout/index.md, Nested Line Items, Submission (added by ucp#976, "
    "after the catalog's commit): businesses MUST accept a returned parent's "
    "id and item.id on subsequent updates, and MUST NOT reject a request "
    "solely because lines carrying parent_id appear"
  )
  def test_update_accepts_a_returned_bundle(self) -> None:
    """Test that a returned bundle can be sent back, whole or by its parent.

    Given a checkout whose business returned a parent and its components,
    When one update echoes every line and the next sends the parent alone,
    Then both succeed and leave the top-level lines and subtotal unchanged.
    """
    self._skip_unless_stated()
    created = self.create_checkout_session(
      item_id=self.require_trigger("bundle_item"), select_fulfillment=False
    )
    if not _quantities(created, nested=True):
      self.skip_not_exercised("the bundle_item checkout has no parent_id line")
    # Without line_items the helper echoes every line, parent_id included.
    components = _quantities(created, nested=True)
    body = self.update_checkout_session(checkout.Checkout(**created))
    self._assert_same_purchase(created, body, "The echo of every line")
    self.assertEqual(
      _quantities(body, nested=True),
      components,
      "The echo of every line changed the bundle's components",
    )
    body = self.update_checkout_session(
      checkout.Checkout(**body), line_items=self._top_level_lines(body)
    )
    self._assert_same_purchase(created, body, "The update with the parent")
    self.assertEqual(
      _quantities(body, nested=True),
      components,
      "The update with the parent did not return the bundle's components",
    )

  @outside_catalog(
    "checkout/index.md, Nested Line Items (added by ucp#976, after the "
    "catalog's commit): in a Business response, parent_id MUST reference the "
    "id of a different top-level line item in the same line_items[] array, "
    "and MUST NOT nest deeper than one level"
  )
  def test_returned_bundle_has_valid_single_level_parent_references(
    self,
  ) -> None:
    """Test that returned `parent_id` links form a valid single-level graph.

    Given a checkout whose business returned a parent and its components,
    When the checkout is created, updated with its top-level lines, and read
    back with Get Checkout,
    Then every `parent_id` in each response resolves to a different top-level
    line item in the same `line_items[]` array.
    """
    self._skip_unless_stated()
    created = self.create_checkout_session(
      item_id=self.require_trigger("bundle_item"), select_fulfillment=False
    )
    if not _quantities(created, nested=True):
      self.skip_not_exercised("the bundle_item checkout has no parent_id line")
    self._assert_valid_nesting_graph(created, "Create Checkout")
    updated = self.update_checkout_session(
      checkout.Checkout(**created), line_items=self._top_level_lines(created)
    )
    self._assert_valid_nesting_graph(updated, "Update Checkout")
    response = self.client.get(
      self.get_shopping_url(f"/checkout-sessions/{created['id']}"),
      headers=self.get_headers(),
    )
    self.assert_response_status(response, 200)
    read = self.checkout_from(response, "Get Checkout")
    self._assert_valid_nesting_graph(read, "Get Checkout")

  @outside_catalog(
    "checkout/index.md, Nested Line Items (added by ucp#976, after the "
    "catalog's commit): aggregation over line_items[] counts top-level lines "
    "only; businesses MUST exclude line items carrying parent_id from checkout "
    "subtotal and items_discount"
  )
  def test_returned_bundle_excludes_components_from_checkout_totals(
    self,
  ) -> None:
    """Test that priced bundle components are excluded from checkout totals.

    Given a checkout whose business returned a bundle with non-zero component
    `subtotal` or `items_discount` entries,
    When the checkout is created and updated with its top-level lines,
    Then checkout `subtotal` and `items_discount` match top-level lines only.
    """
    self._skip_unless_stated()
    created = self.create_checkout_session(
      item_id=self.require_trigger("bundle_item"), select_fulfillment=False
    )
    components = [li for li in created["line_items"] if li.get("parent_id")]
    if not components:
      self.skip_not_exercised("the bundle_item checkout has no parent_id line")
    if not (
      _has_non_zero_total(components, "subtotal")
      or _has_non_zero_total(components, "items_discount")
    ):
      self.skip_not_exercised(
        "the bundle_item components carry no non-zero subtotal or "
        "items_discount"
      )
    self._assert_components_excluded_from_totals(created, "Create Checkout")
    updated = self.update_checkout_session(
      checkout.Checkout(**created), line_items=self._top_level_lines(created)
    )
    self._assert_components_excluded_from_totals(updated, "Update Checkout")

  def _assert_valid_nesting_graph(
    self, body: dict[str, Any], where: str
  ) -> None:
    line_items = body.get("line_items") or []
    by_id: dict[str, dict[str, Any]] = {}
    for line in line_items:
      line_id = line["id"]
      self.assertNotIn(
        line_id, by_id, f"{where} contains duplicate line item id {line_id!r}"
      )
      by_id[line_id] = line
    nested = [line for line in line_items if line.get("parent_id")]
    self.assertTrue(nested, f"{where} returned no component line items")
    for line in nested:
      line_id = line["id"]
      parent_id = line["parent_id"]
      self.assertNotEqual(
        parent_id,
        line_id,
        f"{where} line {line_id!r} references itself as parent_id",
      )
      self.assertIn(
        parent_id,
        by_id,
        f"{where} line {line_id!r} references unknown parent_id {parent_id!r}",
      )
      self.assertFalse(
        by_id[parent_id].get("parent_id"),
        f"{where} line {line_id!r} nests deeper than one level under "
        f"{parent_id!r}",
      )

  def _assert_components_excluded_from_totals(
    self, body: dict[str, Any], where: str
  ) -> None:
    line_items = body.get("line_items") or []
    top_level = [line for line in line_items if not line.get("parent_id")]
    components = [line for line in line_items if line.get("parent_id")]
    checkout_totals = body.get("totals") or []
    checked = False
    if (
      _has_non_zero_total(components, "subtotal")
      and top_level
      and all(
        any(t.get("type") == "subtotal" for t in (line.get("totals") or []))
        for line in top_level
      )
    ):
      checked = True
      expected_subtotal = sum(
        _total_sum(line.get("totals"), "subtotal") for line in top_level
      )
      self.assertEqual(
        _subtotal(body),
        expected_subtotal,
        f"{where} subtotal includes component line items",
      )
    if _has_non_zero_total(components, "items_discount"):
      checked = True
      expected_discount = sum(
        _total_sum(line.get("totals"), "items_discount") for line in top_level
      )
      actual_discount = _total_sum(checkout_totals, "items_discount")
      self.assertEqual(
        actual_discount,
        expected_discount,
        f"{where} items_discount includes component line items",
      )
    if not checked:
      self.skip_not_exercised(
        f"{where} top-level lines omit subtotal and components carry no "
        "non-zero items_discount"
      )

  def _top_level_lines(self, body: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the top-level lines as an update sends them."""
    lines = [
      {
        "id": line["id"],
        "item": {"id": line["item"]["id"]},
        "quantity": line["quantity"],
      }
      for line in body["line_items"]
      if not line.get("parent_id")
    ]
    self.assertTrue(lines, "the checkout has no top-level line item")
    return lines

  def _assert_same_purchase(
    self, before: dict[str, Any], after: dict[str, Any], where: str
  ) -> None:
    self.assertEqual(
      _quantities(after, nested=False),
      _quantities(before, nested=False),
      f"{where} changed the top-level line items",
    )
    self.assertEqual(
      _subtotal(after), _subtotal(before), f"{where} changed the subtotal"
    )
    # A 200 that refuses the lines in messages[] leaves the purchase unchanged.
    new = [
      m for m in _line_item_errors(after) if m not in _line_item_errors(before)
    ]
    self.assertFalse(
      new, f"{where} refused the line items:\n{describe_messages(new)}"
    )

  def _skip_unless_stated(self) -> None:
    """Skip for a server on 2026-08-25 or earlier.

    ucp#976 is in no release yet, so there is no release to give
    `skip_unless_server_implements`.
    """
    gating = str(flag_value("version_gating") or "on").strip().lower()
    advertised = self.advertised_release(_CHECKOUT)
    if (
      gating != "off"
      and advertised
      and VERSION_RE.match(advertised)
      and advertised <= "2026-08-25"
    ):
      self.skip_not_applicable(
        f"the server implements {advertised}; ucp#976 added these rules on "
        "main after v2026-08-25"
      )


if __name__ == "__main__":
  absltest.main()
