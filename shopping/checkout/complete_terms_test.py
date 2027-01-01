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

"""Conformance tests for the purchase terms a completed checkout keeps."""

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
  completion_problem,
)

_CHECKOUT = "dev.ucp.shopping.checkout"


def _purchase_terms(body: dict[str, Any]) -> dict[str, Any]:
  """Return the currency, the total and the top-level lines of a checkout.

  Other totals entries (discounts, fulfillment, tax) and the lines that carry
  `parent_id` are left out. A change to them shows only if it moves the total.
  """
  return {
    "currency": body.get("currency"),
    "total": [
      t.get("amount")
      for t in body.get("totals") or []
      if t.get("type") == "total"
    ],
    "line_items": sorted(
      (line["item"]["id"], line["quantity"], line["item"].get("price"))
      for line in body.get("line_items") or []
      if not line.get("parent_id")
    ),
  }


@requires_capability(_CHECKOUT)
class CompleteTermsTest(ShoppingIntegrationTestBase):
  """Tests for what Complete Checkout leaves unchanged.

  Validated Paths:
  - POST /checkout-sessions
  - GET /checkout-sessions/{id}
  - POST /checkout-sessions/{id}/complete
  """

  @outside_catalog(
    "checkout/index.md, Complete Checkout (added by ucp#1057, after the "
    "catalog's commit): it finalizes the checkout without changing its "
    "purchase terms; changes to those terms MUST happen through Update "
    "Checkout before completion"
  )
  def test_complete_keeps_the_purchase_terms(self) -> None:
    """Test that a buyer gets the terms they reviewed.

    Given a checkout that Get Checkout reports as ready_for_complete,
    When it is completed,
    Then the completed checkout, in the response and on Get Checkout, has
    the same currency, total and top-level line items.

    A business may refuse to complete, with a 4xx or in-band, so the test
    skips when no order is placed. Any other non-200 status fails.
    """
    self._skip_unless_stated()
    created = self.create_checkout_session(buyer=self.DEFAULT_BUYER)
    checkout_id = created["id"]
    self.ensure_fulfillment_ready(checkout_id)
    reviewed = self._get_checkout(checkout_id)
    if reviewed.get("status") != "ready_for_complete":
      self.skip_not_exercised(
        f"the checkout is {reviewed.get('status')!r}, not 'ready_for_complete'"
      )
    terms = _purchase_terms(reviewed)

    response = self.attempt_complete_checkout(checkout_id)
    if 400 <= response.status_code < 500:
      self.skip_not_exercised(
        f"Complete Checkout was refused with HTTP {response.status_code}:"
        f" {response.text[:500]}"
      )
    self.assert_response_status(response, 200)
    completed = self.settle_completion(checkout_id, response.json())
    problem = completion_problem(completed)
    if problem:
      self.skip_not_exercised(problem)

    for where, body in (
      ("Complete Checkout", completed),
      ("Get Checkout after completion", self._get_checkout(checkout_id)),
    ):
      for term, value in _purchase_terms(body).items():
        self.assertEqual(
          value, terms[term], f"{where} changed the reviewed {term}"
        )

  def _get_checkout(self, checkout_id: str) -> dict[str, Any]:
    response = self.client.get(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      headers=self.get_headers(),
    )
    self.assert_response_status(response, 200)
    return self.checkout_from(response, "Get Checkout")

  def _skip_unless_stated(self) -> None:
    """Skip for a server on 2026-08-25 or earlier.

    ucp#1057 is in no release yet, so there is no release to give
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
        f"the server implements {advertised}; ucp#1057 added this rule on "
        "main after v2026-08-25"
      )


if __name__ == "__main__":
  absltest.main()
