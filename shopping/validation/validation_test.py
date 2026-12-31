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

"""Validation tests for the UCP SDK Server."""

import re
from typing import Any

from absl.testing import absltest
from framework.decorators import (
  partly,
  requires_capability,
  spec_assert,
)
import httpx
from shopping.base import _is_int
from shopping.base import explains
from shopping.base import get_valid_payment_payload
from shopping.base import message_text
from shopping.base import rfc9535_jsonpath_problems
from shopping.base import ShoppingIntegrationTestBase
from ucp_sdk.models.schemas.shopping import checkout as checkout

try:
  from ucp_sdk.models.schemas.shopping.payment import (
    Payment,
  )
except ImportError:
  from ucp_sdk.models.schemas.common.types.payment import (
    Payment,
  )
from ucp_sdk.models.schemas.shopping.types import item_update_request
from ucp_sdk.models.schemas.shopping.types import line_item_update_request


# Rebuild models to resolve forward references
checkout.Checkout.model_rebuild(_types_namespace={"Payment": Payment})


def _new_messages(baseline: Any, after: Any) -> list[dict[str, Any]]:
  """Return `messages[]` entries newly introduced in `after` vs `baseline`."""
  after_list = [
    m for m in (after if isinstance(after, list) else []) if isinstance(m, dict)
  ]
  remaining = [
    m
    for m in (baseline if isinstance(baseline, list) else [])
    if isinstance(m, dict)
  ]
  added: list[dict[str, Any]] = []
  for msg in after_list:
    if msg in remaining:
      remaining.remove(msg)
    else:
      added.append(msg)
  return added


def _explains_line(
  message: Any, *, asked: int | None = None, quantity: int | None = None
) -> bool:
  """Return whether a `messages[]` entry speaks of a line or its quantity.

  The spec asks for "an explanatory `messages[]` entry" with a revised
  quantity and fixes neither its type, code, nor path. An entry counts
  when its `path` points into `line_items`, or when its code or content
  mentions quantity, stock, inventory, availability, limit, adjustment,
  increment, or quotes the requested or revised quantity.
  """
  if not isinstance(message, dict):
    return False
  path = str(message.get("path") or "")
  if "line_items" in path:
    return True
  if explains(
    message,
    words=(
      "quantity",
      "stock",
      "inventory",
      "available",
      "availability",
      "limit",
      "adjust",
      "increment",
    ),
  ):
    return True
  numbers = [n for n in (asked, quantity) if n is not None]
  if not numbers:
    return False
  text = message_text(message)
  return any(re.search(rf"\b{re.escape(str(n))}\b", text) for n in numbers)


def _is_new_pathless_warning(message: dict[str, Any]) -> bool:
  """Return whether a newly added warning without `path` has non-blank text."""
  content = message.get("content")
  return (
    not message.get("path")
    and message.get("type") == "warning"
    and message.get("presentation") != "disclosure"
    and isinstance(content, str)
    and bool(content.strip())
  )


def _disclosure_warnings(body: Any) -> list[dict[str, Any]]:
  """Return the warnings of a response that are disclosures."""
  messages = body.get("messages") if isinstance(body, dict) else None
  return [
    message
    for message in (messages if isinstance(messages, list) else [])
    if isinstance(message, dict)
    and message.get("type") == "warning"
    and message.get("presentation") == "disclosure"
  ]


def _policy_types(body: Any) -> list[str]:
  """Return the `type` of each `policies[]` entry of a response."""
  policies = body.get("policies") if isinstance(body, dict) else None
  return [
    policy["type"]
    for policy in (policies if isinstance(policies, list) else [])
    if (
      isinstance(policy, dict)
      and isinstance(policy.get("type"), str)
      and policy["type"].strip()
    )
  ]


@requires_capability("dev.ucp.shopping.checkout")
class ValidationTest(ShoppingIntegrationTestBase):
  """Tests for input validation and error handling.

  Validated Paths:
  - POST /checkout-sessions
  - PUT /checkout-sessions/{id}
  - POST /checkout-sessions/{id}/complete
  """

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0105",  # SHOULD provide accurate error messages
  )
  def test_out_of_stock(self) -> None:
    """Test validation for out-of-stock items.

    Given a product with 0 inventory,
    When a checkout creation request is made for this item,
    Then the server either rejects with a 4xx describing the stock problem,
    or answers in-band per the spec's error model with a typed
    'out_of_stock' error message.
    """
    # Get out of stock item from config
    out_of_stock_item = self.conformance_config.get(
      "out_of_stock_item",
      {"id": "out_of_stock_item_1", "title": "Out of Stock Item"},
    )

    create_payload = self.create_checkout_payload(
      item_id=out_of_stock_item["id"],
    )

    response = self.client.post(
      self.get_shopping_url("/checkout-sessions"),
      json=create_payload.model_dump(
        mode="json", by_alias=True, exclude_none=True
      ),
      headers=self.get_headers(),
    )

    self.assert_business_error(
      response,
      about="the item being out of stock",
      paths=("$.line_items",),
      codes={"out_of_stock", "item_unavailable"},
      words=("stock", "unavailable"),
    )

  # More units than a store stocks, to see what a business does about it.
  _EXCESSIVE_QUANTITY = 10001

  def _request_line_quantity(
    self, checkout_obj: checkout.Checkout, quantity: int
  ):
    """PUT the checkout with its first line's quantity set to `quantity`.

    Args:
      checkout_obj: The checkout as created.
      quantity: The quantity to ask for on its first line item.

    Returns:
      The raw response, whichever posture the server takes.

    """
    line = checkout_obj.line_items[0]
    line_item_update = line_item_update_request.LineItemUpdateRequest(
      id=line.id,
      item=item_update_request.ItemUpdateRequest(id=line.item.id),
      quantity=quantity,
    )
    return self.client.put(
      self.get_shopping_url(f"/checkout-sessions/{checkout_obj.id}"),
      json=self.checkout_update_payload(
        checkout_obj, line_items=[line_item_update]
      ),
      headers=self.get_headers(),
    )

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0105",  # SHOULD provide accurate error messages
  )
  def test_update_inventory_validation(self) -> None:
    """Test that inventory validation is enforced on update.

    Given an existing checkout session with a valid quantity,
    When the line item quantity is updated to exceed available stock,
    Then the server either rejects with a 4xx describing the stock
    problem, answers in-band per the spec's error model with a typed
    'out_of_stock'/'item_unavailable' error message, or clamps the
    quantity and reports a 'quantity_adjusted' warning (checkout-rest.md
    "Business Outcomes" — the spec's canonical answer to requesting more
    units than are in stock).
    """
    response_json = self.create_checkout_session()
    checkout_obj = checkout.Checkout(**response_json)
    response = self._request_line_quantity(
      checkout_obj, self._EXCESSIVE_QUANTITY
    )

    if response.status_code in (200, 201):
      data = response.json()
      messages = data.get("messages", [])
      adjusted = [
        m
        for m in messages
        if m.get("type") == "warning" and m.get("code") == "quantity_adjusted"
      ]
      if adjusted and not any(m.get("type") == "error" for m in messages):
        # Clamp-and-warn posture (checkout-rest.md "Business Outcomes"):
        # the server fulfills what it can and reports the adjustment. The
        # returned quantity must actually be clamped below the requested
        # amount — silently accepting the excess would be a real failure.
        quantities = [li.get("quantity") for li in data.get("line_items", [])]
        self.assertTrue(
          quantities
          and all(
            isinstance(q, int) and q < self._EXCESSIVE_QUANTITY
            for q in quantities
          ),
          "A quantity_adjusted warning must come with the line-item "
          "quantity actually clamped below the requested amount, got "
          f"{quantities}",
        )
        return

    self.assert_business_error(
      response,
      about="the item being out of stock",
      paths=("$.line_items",),
      codes={"out_of_stock", "item_unavailable"},
      words=("stock", "unavailable"),
    )

  @spec_assert(
    partly(
      "REQ-SHOPPING-CHECKOUT-0010",  # a revision MUST come with a message
      "excessive-quantity PUT updates only; POST creation and "
      "ordering-increment revisions are not checked",
    ),
    partly(
      "REQ-SHOPPING-CHECKOUT-0011",  # MUST NOT silently reinterpret quantity
      "excessive-quantity PUT updates that change line.quantity only; "
      "silent pricing/fulfillment reinterpretation, POST creation, and "
      "ordering-increment requests are not checked",
    ),
  )
  def test_quantity_revision_is_explained(self) -> None:
    """Test that a revised line quantity comes with a message explaining it.

    Given an existing checkout session,
    When its line is updated to more units than a store stocks,
    Then a server that answers with another quantity on that line, lower or
    higher, also returns a newly introduced `messages[]` entry explaining
    the revision: "A revision MUST be returned as a revised line `quantity`
    with an explanatory `messages[]` entry; the Business MUST NOT silently
    reinterpret the requested quantity" (checkout/index.md, Quantity and
    sale basis).

    A server that refuses the request (HTTP non-2xx or an in-band `error`
    keeping the initial quantity), or keeps the quantity it was asked for,
    has revised nothing, and the test is skipped.
    """
    initial = self.create_checkout_session()
    baseline_messages = initial.get("messages")
    checkout_obj = checkout.Checkout(**initial)
    asked_line = checkout_obj.line_items[0]
    asked = self._EXCESSIVE_QUANTITY
    response = self._request_line_quantity(checkout_obj, asked)
    if response.status_code not in (200, 201):
      self.skip_not_exercised(
        f"the server answered a quantity of {asked} with HTTP "
        f"{response.status_code}, not with the checkout, so it made no "
        "revision to explain"
      )
    try:
      data = response.json()
    except ValueError:
      data = None
    line_items = data.get("line_items") if isinstance(data, dict) else None
    lines = [
      line
      for line in (line_items if isinstance(line_items, list) else [])
      if isinstance(line, dict)
    ]
    # The line by its ID, or else by its item, for a server that gives the
    # lines of an updated checkout new IDs.
    same = [line for line in lines if line.get("id") == asked_line.id] or [
      line
      for line in lines
      if isinstance(line.get("item"), dict)
      and line["item"].get("id") == asked_line.item.id
    ]
    if len(same) != 1:
      self.skip_not_exercised(
        f"the server's answer to a quantity of {asked} has no one line for "
        "the item, so it shows no revised quantity to explain"
      )
    quantity = same[0].get("quantity")
    self.assertTrue(
      _is_int(quantity),
      f"Expected the line's quantity as an integer after asking for {asked}"
      f" units; got {quantity!r} in {same[0]!r}",
    )
    if quantity == asked:
      self.skip_not_exercised(
        f"the server kept the quantity of {asked} it was asked for, so it "
        "made no revision to explain"
      )
    messages = data.get("messages")
    added = _new_messages(baseline_messages, messages)
    if quantity == asked_line.quantity and any(
      m.get("type") == "error" for m in added
    ):
      self.skip_not_exercised(
        f"the server rejected a quantity of {asked} in-band with an error "
        f"while keeping the original quantity ({quantity}), so it made no "
        "revision to explain"
      )
    self.assertTrue(
      any(
        _explains_line(m, asked=asked, quantity=quantity)
        or _is_new_pathless_warning(m)
        for m in added
      ),
      f"The server was asked for {asked} units of line {asked_line.id!r} and"
      f" returned {quantity} with no messages[] entry that explains it. A"
      " revision MUST come with an explanatory message, and a business MUST"
      " NOT silently reinterpret the requested quantity (checkout/index.md,"
      f" Quantity and sale basis); got messages: {messages!r}"
      f" (new messages: {added!r})",
    )

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0105",  # SHOULD provide accurate error messages
  )
  def test_product_not_found(self) -> None:
    """Test validation for non-existent products.

    Given a request for a product ID that does not exist in the catalog,
    When a checkout creation request is made,
    Then the server either rejects with a 4xx indicating the product was not
    found, or answers in-band per the spec's error model with a typed error
    message.
    """
    non_existent_item = self.conformance_config.get(
      "non_existent_item",
      {"id": "non_existent_item_1", "title": "Non-existent Item"},
    )

    create_payload = self.create_checkout_payload(
      item_id=non_existent_item["id"],
    )

    response = self.client.post(
      self.get_shopping_url("/checkout-sessions"),
      json=create_payload.model_dump(
        mode="json", by_alias=True, exclude_none=True
      ),
      headers=self.get_headers(),
    )

    self.assert_business_error(
      response,
      about="the unknown item",
      paths=("$.line_items",),
      codes={"not_found", "item_unavailable"},
      words=("not found", "unknown", "unavailable", "does not exist"),
    )

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0105",  # SHOULD provide accurate error messages
  )
  def test_payment_failure(self) -> None:
    """Test handling of payment failures.

    Given a checkout session ready for completion,
    When a payment instrument with a known failing token ('fail_token') is
    submitted,
    Then the server refuses it via any spec-permitted posture (a 4xx, an
    in-band Error Response, or the checkout carrying a typed error message)
    describing the payment failure by path ($.payment), code, or wording.
    """
    # With a buyer, so that a business which needs one to place an order
    # gets as far as the payment and reports that, not the missing buyer.
    response_json = self.create_checkout_session(
      handlers=[], buyer=self.DEFAULT_BUYER
    )
    checkout_id = checkout.Checkout(**response_json).id

    # Use the helper to get valid structure, but request the failing instrument
    # 'instr_fail' is loaded from payment_instruments.csv
    payment_payload = get_valid_payment_payload(instrument_id="instr_fail")

    response = self.client.post(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}/complete"),
      json=payment_payload,
      headers=self.get_headers(),
    )

    if response.status_code == 200:
      try:
        body = response.json()
      except ValueError:
        body = None
      if (
        isinstance(body, dict) and body.get("status") == "complete_in_progress"
      ):
        settled = self.settle_completion(checkout_id, body)
        response = httpx.Response(200, json=settled, request=response.request)

    self.assert_business_error(
      response,
      about="the failed payment",
      paths=("$.payment",),
      codes={"payment_failed", "payment_declined"},
      words=("payment", "declined", "card"),
    )

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0105",  # SHOULD provide accurate error messages
  )
  @requires_capability("dev.ucp.shopping.fulfillment")
  def test_complete_without_fulfillment(self) -> None:
    """Test completion rejection when fulfillment is missing.

    Given a newly created checkout session without fulfillment details,
    When a completion request is submitted,
    Then the server refuses it via any spec-permitted posture (a 4xx, an
    in-band Error Response, or the checkout carrying a typed error message)
    describing the missing fulfillment by path ($.fulfillment), code, or
    wording.
    """
    response_json = self.create_checkout_session(
      select_fulfillment=False, buyer=self.DEFAULT_BUYER
    )
    checkout_id = response_json["id"]

    payment_payload = get_valid_payment_payload()

    response = self.client.post(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}/complete"),
      json=payment_payload,
      headers=self.get_headers(),
    )

    self.assert_business_error(
      response,
      about="the missing fulfillment",
      paths=("$.fulfillment",),
      codes={"missing", "field_required"},
      words=("fulfillment", "shipping", "address", "delivery"),
    )

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0105",  # SHOULD provide accurate error messages
  )
  def test_structured_error_messages(self) -> None:
    """Test that error responses carry structured, machine-readable detail.

    Given a request that triggers an error (e.g., out of stock),
    Then the server refuses it with structured detail describing the stock
    problem — a 4xx error (with messages[], protocol-error code/content,
    or detail/text), an in-band Error Response, or the checkout carrying a
    full message envelope (type, code, content, severity).
    """
    # Get out of stock item from config
    out_of_stock_item = self.conformance_config.get(
      "out_of_stock_item",
      {"id": "out_of_stock_item_1", "title": "Out of Stock Item"},
    )

    create_payload = self.create_checkout_payload(
      item_id=out_of_stock_item["id"],
    )

    response = self.client.post(
      self.get_shopping_url("/checkout-sessions"),
      json=create_payload.model_dump(
        mode="json", by_alias=True, exclude_none=True
      ),
      headers=self.get_headers(),
    )

    self.assert_business_error(
      response,
      about="the item being out of stock",
      paths=("$.line_items",),
      codes={"out_of_stock", "item_unavailable"},
      words=("stock", "unavailable"),
    )

  def _judge_message_paths(self, label: str, response: Any) -> int:
    """Fail on a `path` among a response's messages that is no JSONPath.

    Args:
      label: What the response answers, for the failure message.
      response: The response, or its body when already read.

    Returns:
      How many of its messages carry a `path`.

    """
    body = response
    if isinstance(response, httpx.Response):
      try:
        body = response.json()
      except ValueError:
        body = None
    messages = body.get("messages") if isinstance(body, dict) else None
    paths = [
      (index, message["path"])
      for index, message in enumerate(
        messages if isinstance(messages, list) else []
      )
      if isinstance(message, dict) and message.get("path") is not None
    ]
    self.assert_no_problems(
      [
        problem
        for index, message_path in paths
        for problem in rfc9535_jsonpath_problems(
          message_path, body, where=f"messages[{index}].path"
        )
      ],
      f"A message path of {label} is not an RFC 9535 JSONPath expression "
      "relative to the root of the response",
    )
    return len(paths)

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0044",  # path MUST be an RFC 9535 JSONPath
  )
  def test_message_paths_are_rfc9535_jsonpath(self) -> None:
    """Test that the `path` of every message is an RFC 9535 JSONPath.

    Given three responses that are likely to carry messages: a checkout
    created without a fulfillment selection, an update of it to more units
    than a store stocks, and the creation of a checkout for an out-of-stock
    item,
    When any of their messages has a `path`,
    Then each is an RFC 9535 JSONPath expression relative to the root of
    the response that carries it (`rfc9535_jsonpath_problems` says how far
    the second half can be told from outside). `path` is optional, so a
    server whose messages have none gives the rule nothing to check and the
    test is skipped.

    Each response is judged before the next request is made: the update is
    built from the created checkout through the SDK's model, which would
    refuse a `path` that is no string before this test could report it.
    """
    created = self.create_checkout_session(select_fulfillment=False)
    checked = self._judge_message_paths("Create Checkout", created)
    checked += self._judge_message_paths(
      "Update Checkout with an excessive quantity",
      self._request_line_quantity(
        checkout.Checkout(**created), self._EXCESSIVE_QUANTITY
      ),
    )
    out_of_stock_item = self.conformance_config.get(
      "out_of_stock_item",
      {"id": "out_of_stock_item_1", "title": "Out of Stock Item"},
    )
    checked += self._judge_message_paths(
      "Create Checkout for an out-of-stock item",
      self.client.post(
        self.get_shopping_url("/checkout-sessions"),
        json=self.create_checkout_payload(
          item_id=out_of_stock_item["id"]
        ).model_dump(mode="json", by_alias=True, exclude_none=True),
        headers=self.get_headers(),
      ),
    )
    if not checked:
      self.skip_not_exercised(
        "no message carries a path in the responses to Create Checkout, to "
        "an update with an excessive quantity and to Create Checkout for "
        "an out-of-stock item"
      )

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0083",  # MUST set presentation: "disclosure"
  )
  def test_disclosure_item_emits_disclosure_warning(self) -> None:
    """Test that a warning that must stay in view is marked a disclosure.

    Given an item the fixtures declare (`disclosure_item_sku`) as one whose
    warning has to be displayed with it and not hidden or dismissed, such
    as an allergen declaration,
    When a checkout is created for it,
    Then a warning of the checkout has `presentation: "disclosure"`, which
    is what binds a platform to that rendering; without it the warning is
    a notice, which a platform may show anywhere and let the buyer dismiss.
    """
    item_id = self.require_trigger("disclosure_item_sku")
    body = self.create_checkout_session(
      item_id=item_id, select_fulfillment=False
    )
    self.assertTrue(
      _disclosure_warnings(body),
      f"The fixtures declare {item_id!r} (disclosure_item_sku) as an item"
      " whose warning must be displayed with it and not hidden. A business"
      ' MUST set presentation "disclosure" on such a warning'
      " (checkout/index.md, Warning Presentation), and no warning of the"
      f" checkout has it; got messages: {body.get('messages')!r}",
    )

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0086",  # disclosure code MUST equal policy type
  )
  def test_policy_disclosure_code_matches_policy_type(self) -> None:
    """Test that a disclosure that renders a policy carries its type as code.

    Given an item the fixtures declare (`policy_disclosure_item_sku`) as one
    with a policy the business requires shown to the buyer, such as a
    final-sale item,
    When a checkout is created for it,
    Then one of its disclosure warnings has, for `code`, the `type` of one
    of its `policies[]` entries, which is what links the notice to the
    policy behind it.

    Whether a disclosure renders a policy is the business's intent, and a
    response does not show it: a disclosure may be about something else, an
    allergen for one, beside policies that need no notice. So the item is
    one the fixtures name, and a checkout of it that carries no policy, or
    no disclosure, is not the situation the key stands for: the test is
    skipped, naming what the key needs.
    """
    item_id = self.require_trigger("policy_disclosure_item_sku")
    body = self.create_checkout_session(
      item_id=item_id, select_fulfillment=False
    )
    policy_types = _policy_types(body)
    disclosures = _disclosure_warnings(body)
    for found, what in (
      (policy_types, "a policies[] entry"),
      (disclosures, "a disclosure warning"),
    ):
      if not found:
        self.skip_no_trigger(
          f"a policy_disclosure_item_sku whose checkout carries {what} "
          f"(that of {item_id!r} carries none)"
        )
    codes = [message.get("code") for message in disclosures]
    self.assertTrue(
      any(code in policy_types for code in codes),
      f"The fixtures declare {item_id!r} (policy_disclosure_item_sku) as an"
      " item with a policy the business requires shown. The code of the"
      " disclosure that renders a policies[] entry MUST equal that policy's"
      " type (checkout/index.md, Warning Presentation); got disclosures"
      f" with the codes {codes!r} and policies of the types"
      f" {policy_types!r}",
    )


if __name__ == "__main__":
  absltest.main()
