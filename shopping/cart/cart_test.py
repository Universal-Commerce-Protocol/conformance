# Copyright 2026 UCP Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Conformance tests for the cart capability (cart.md).

Covers the cart capability's own rules plus the Checkout, Overview, and REST
binding rules that cart.md and cart/rest.md apply by reference:

  * CART-0003 and CART-0004: on conversion the business MUST use the cart
    contents and MUST ignore overlapping fields in the checkout payload.
    Checked for the line items and for the buyer, two of the three cart
    contents the page says initialize the checkout.
  * CART-0005: a second conversion of a cart whose checkout is still
    incomplete MUST return that checkout.
  * CART-0010: an outstanding Action on a cart is non-blocking and MUST NOT
    prevent unrelated Cart operations such as adding items or updating
    quantities.
  * CART-0025: cancel MUST return the cart state before deletion. Compared
    with Get Cart taken just before, on the state a cart carries: lines,
    currency, totals, buyer, context and discounts.
  * CART-0030: when a server advertises an embedded binding on
    ``dev.ucp.shopping`` and includes it on a cart response, that embedded
    service binding MUST carry ``config.delegate`` (omission on a session
    skips as not exercised, since availability is per-session).
  * DISCOUNT-0003: codes applied to a cart MUST carry forward to the
    checkout. The checkout has to name the code: in ``discounts.codes``,
    as an applied discount, or in a ``messages[]`` entry rejecting it (the
    SHOULD that follows the rule). A lower total alone does not show the
    code traveled, so it does not count.
  * Referenced Checkout rules: totals structure (single subtotal/total,
    signed integer amounts, display_text on custom types, sub-lines sum,
    catalog currency, and quantity-scaled line pricing since 2026-08-25),
    full replacement on Update Cart, sale-basis ``quantity_unit`` mismatch
    handling (visible conversion or recoverable rejection, since
    2026-08-25), and out-of-stock / unknown item refusal.
  * Referenced Overview and REST rules: ``ucp`` envelope version and
    response discrimination (``ucp.status``, resourceless ErrorResponse),
    ``not_found`` for unknown cart IDs, ``Idempotency-Key`` replay and
    409 Conflict on Create Cart and Update Cart, protocol version
    negotiation (``version_unsupported``), and request schema rejection.

Not asserted: "subsequent operations return not_found" after cancel is a
SHOULD.
"""

import re
from typing import Any
import uuid

from absl.testing import absltest
from framework.base_test import flag_value, unsupported_version_profile_url
from framework.decorators import (
  VERSION_RE,
  outside_catalog,
  partly,
  requires_capability,
  spec_assert,
)
from framework.outcomes import CAPABILITY, skip_reason
import httpx
from shopping.base import (
  ADDITIVE_TOTAL_TYPES,
  DISCOUNT_TOTAL_TYPES,
  ShoppingIntegrationTestBase,
  _is_int,
  advertises_embedded_shopping,
  describe_messages,
  discount_total_entries,
  error_messages,
  explains,
  snapshot_differences,
  total_sub_lines_problems,
  unknown_total_type_problems,
)

_CART = "dev.ucp.shopping.cart"
_CHECKOUT = "dev.ucp.shopping.checkout"
_DISCOUNT = "dev.ucp.shopping.discount"

_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_CART_RESOURCE_FIELDS = ("id", "line_items", "totals", "currency")

_CART_BUYER = {
  "first_name": "Cart",
  "last_name": "Buyer",
  "email": "cart-buyer@example.com",
}
_PAYLOAD_BUYER = {
  "first_name": "Payload",
  "last_name": "Buyer",
  "email": "payload-buyer@example.com",
}

# The members that make up a cart's state (cart.json), as opposed to the
# envelope and bookkeeping a response may refresh (ucp, messages, links,
# continue_url, expires_at).
_CART_STATE = (
  "line_items",
  "currency",
  "totals",
  "buyer",
  "context",
  "discounts",
)


def _cart_state(cart: dict[str, Any]) -> dict[str, Any]:
  """Return the members of a cart that describe its state."""
  return {key: cart.get(key) for key in _CART_STATE}


def _discount_total(entity: dict[str, Any]) -> int:
  """Return the sum of the negative discount entries in totals[]."""
  return sum(
    t.get("amount") or 0
    for t in discount_total_entries(entity.get("totals"))
    if (t.get("amount") or 0) < 0
  )


def _names_code(entity: dict[str, Any], code: str) -> bool:
  """Whether a cart or checkout lists the code, submitted or applied."""
  discounts = entity.get("discounts")
  if not isinstance(discounts, dict):
    return False
  wanted = code.casefold()
  codes = discounts.get("codes")
  if isinstance(codes, list) and wanted in [str(c).casefold() for c in codes]:
    return True
  applied = discounts.get("applied")
  if not isinstance(applied, list):
    return False
  return any(
    str(entry.get("code") or "").casefold() == wanted
    for entry in applied
    if isinstance(entry, dict)
  )


def _message_names_code(entity: dict[str, Any], code: str) -> bool:
  """Whether a warning/error or discount-path message reports the code.

  Accepts standard `discount_code_*` rejection codes (discount.md) as well
  as warning/error or `$.discounts` messages that mention the code text,
  while ignoring unrelated `type: "info"` banners.
  """
  wanted = code.casefold()
  messages = entity.get("messages")
  if not isinstance(messages, list):
    return False
  for message in messages:
    if not isinstance(message, dict):
      continue
    msg_type = message.get("type")
    path = str(message.get("path") or "")
    if msg_type not in ("warning", "error") and not path.startswith(
      "$.discounts"
    ):
      continue
    msg_code = str(message.get("code") or "").casefold()
    if msg_code.startswith("discount_code_"):
      return True
    text = " ".join(
      str(message.get(key) or "") for key in ("code", "content", "path")
    )
    if wanted in text.casefold():
      return True
  return False


def _discount_applied(entity: dict[str, Any], code: str) -> bool:
  """Whether the discount code visibly took effect on the cart.

  When `discounts.applied` is present as a list, the code must appear in
  it (so an automatic storewide discount does not disguise an unapplied
  echoed code). Otherwise, it counts as applied when named on the cart with
  a negative discount total and no rejection message.
  """
  discounts = entity.get("discounts")
  if not isinstance(discounts, dict):
    return False
  applied = discounts.get("applied")
  wanted = code.casefold()
  if isinstance(applied, list):
    return any(
      str(entry.get("code") or "").casefold() == wanted
      for entry in applied
      if isinstance(entry, dict)
    )
  if _message_names_code(entity, code):
    return False
  return _names_code(entity, code) and _discount_total(entity) < 0


def _totals_list_problems(
  totals: Any,
  *,
  label: str,
  require_subtotal: bool,
  require_total: bool = True,
  allow_empty: bool = False,
) -> list[str]:
  """Validate a totals[] array against the Checkout totals contract."""
  if not isinstance(totals, list) or (not allow_empty and not totals):
    return [f"{label} must be a non-empty list, got {totals!r}"]

  problems: list[str] = []
  valid_entries: list[dict[str, Any]] = []
  for idx, entry in enumerate(totals):
    if not isinstance(entry, dict):
      problems.append(f"{label}[{idx}] must be an object, got {entry!r}")
      continue
    entry_type = entry.get("type")
    amount = entry.get("amount")
    if not isinstance(entry_type, str) or not entry_type:
      problems.append(
        f"{label}[{idx}].type must be a non-empty string, got {entry_type!r}"
      )
      continue
    if not _is_int(amount):
      problems.append(
        f"{label}[{idx}].amount must be an integer, got {amount!r}"
      )
      continue
    valid_entries.append(entry)
    if entry_type in ADDITIVE_TOTAL_TYPES and amount < 0:
      problems.append(
        f"{label}[{idx}] additive '{entry_type}' amount must be >= 0, "
        f"got {amount}"
      )
    elif entry_type in DISCOUNT_TOTAL_TYPES and amount >= 0:
      problems.append(
        f"{label}[{idx}] subtractive '{entry_type}' amount must be < 0, "
        f"got {amount}"
      )

  subtotals = [e for e in valid_entries if e["type"] == "subtotal"]
  if require_subtotal and len(subtotals) != 1:
    problems.append(
      f"{label} must contain exactly one 'subtotal' entry, "
      f"found {len(subtotals)}: {totals!r}"
    )

  grand_totals = [e for e in valid_entries if e["type"] == "total"]
  if require_total and len(grand_totals) != 1:
    problems.append(
      f"{label} must contain exactly one 'total' entry, "
      f"found {len(grand_totals)}: {totals!r}"
    )

  problems.extend(f"{label}: {p}" for p in unknown_total_type_problems(totals))
  problems.extend(f"{label}: {p}" for p in total_sub_lines_problems(totals))
  return problems


def cart_totals_problems(
  cart: dict[str, Any],
  *,
  expected_currency: str | None = None,
  check_line_pricing: bool = True,
) -> list[str]:
  """Check a cart's totals structure, line pricing, and currency.

  Applies the Checkout totals and line-pricing contracts that cart/index.md
  incorporates by reference:
  - Cart totals[] has exactly one subtotal and one total, signed integer
    amounts, display_text on unknown types, and consistent sub-lines.
  - When `check_line_pricing` is True (2026-08-25+, REQ-SHOPPING-CHECKOUT-0016),
    top-level line items whose item.price is an integer on the default
    scale (0) compute line total as price * quantity.
  - Cart currency is an ISO 4217 three-letter code and matches the
    configured catalog currency when declared.
  """
  problems = _totals_list_problems(
    cart.get("totals"), label="cart.totals", require_subtotal=True
  )

  currency = cart.get("currency")
  if not isinstance(currency, str) or not _CURRENCY_RE.match(currency):
    problems.append(
      "cart.currency must be a 3-letter uppercase ISO 4217 code, "
      f"got {currency!r}"
    )
  elif expected_currency and currency != expected_currency:
    problems.append(
      f"cart.currency mismatch: expected catalog currency "
      f"{expected_currency!r}, got {currency!r}"
    )

  lines = cart.get("line_items")
  if not isinstance(lines, list) or not lines:
    problems.append(f"cart.line_items must be a non-empty list, got {lines!r}")
    return problems

  for idx, line in enumerate(lines):
    if not isinstance(line, dict):
      problems.append(f"cart.line_items[{idx}] must be an object, got {line!r}")
      continue
    if line.get("parent_id"):
      continue
    line_totals = line.get("totals")
    if line_totals is None:
      continue
    line_problems = _totals_list_problems(
      line_totals,
      label=f"cart.line_items[{idx}].totals",
      require_subtotal=False,
      require_total=False,
      allow_empty=True,
    )
    problems.extend(line_problems)
    if not check_line_pricing or line_problems:
      continue

    qty = line.get("quantity")
    item = line.get("item") if isinstance(line.get("item"), dict) else {}
    price = item.get("price")
    q_unit = item.get("quantity_unit")
    scale = q_unit.get("scale", 0) if isinstance(q_unit, dict) else 0
    if not (_is_int(qty) and _is_int(price) and scale == 0):
      continue
    expected_amount = price * qty
    line_subtotals = [
      e["amount"] for e in line_totals if e.get("type") == "subtotal"
    ]
    if len(line_subtotals) == 1:
      if line_subtotals[0] != expected_amount:
        problems.append(
          f"cart.line_items[{idx}] subtotal is {line_subtotals[0]}, "
          f"expected price ({price}) * quantity ({qty}) = {expected_amount}"
        )
    elif (
      len(line_totals) == 1
      and line_totals[0].get("type") == "total"
      and line_totals[0]["amount"] != expected_amount
    ):
      problems.append(
        f"cart.line_items[{idx}] total is {line_totals[0]['amount']}, "
        f"expected price ({price}) * quantity ({qty}) = {expected_amount}"
      )

  return problems


def cart_envelope_problems(cart: Any) -> list[str]:
  """Validate the UCP envelope on a resource-bearing cart response."""
  if not isinstance(cart, dict):
    return [f"cart response must be a JSON object, got {cart!r}"]
  ucp = cart.get("ucp")
  if not isinstance(ucp, dict):
    return [f"cart response is missing a 'ucp' envelope object: {cart!r}"]
  problems: list[str] = []
  version = ucp.get("version")
  if not isinstance(version, str) or not VERSION_RE.match(version):
    problems.append(
      f"ucp.version must be a YYYY-MM-DD date string, got {version!r}"
    )
  status = ucp.get("status")
  if status is not None and status != "success":
    problems.append(
      "a resource-bearing cart response must omit ucp.status or set it to "
      f"'success' (overview/index.md, Response Discrimination), got {status!r}"
    )
  return problems


def resourceless_error_problems(data: Any) -> list[str]:
  """Validate a resourceless UCP ErrorResponse (overview/index.md)."""
  if not isinstance(data, dict):
    return [f"error response must be a JSON object, got {data!r}"]
  problems: list[str] = []
  ucp = data.get("ucp")
  if not isinstance(ucp, dict):
    problems.append(
      f"resourceless ErrorResponse is missing 'ucp' object: {data!r}"
    )
  else:
    version = ucp.get("version")
    if not isinstance(version, str) or not VERSION_RE.match(version):
      problems.append(
        "resourceless ErrorResponse ucp.version must be a YYYY-MM-DD date "
        f"string, got {version!r}"
      )
    if ucp.get("status") != "error":
      problems.append(
        "resourceless ErrorResponse must set ucp.status to 'error' "
        f"(overview/index.md, Response Discrimination), got "
        f"{ucp.get('status')!r}"
      )
  leaked = [
    field for field in _CART_RESOURCE_FIELDS if data.get(field) is not None
  ]
  if leaked:
    problems.append(
      "resourceless ErrorResponse must not include cart resource payload "
      f"fields (overview/index.md, Response Discrimination), found {leaked!r}"
    )
  return problems


def _has_quantity_unit_conversion_warning(data: dict[str, Any]) -> bool:
  """Whether a cart response carries a line-level conversion warning.

  The spec mandates a warning entry at the line without fixing a code, so
  any warning pointing into $.line_items (or carrying the example code
  quantity_unit_converted) counts as visible conversion.
  """
  messages = data.get("messages")
  if not isinstance(messages, list):
    return False
  for message in messages:
    if not isinstance(message, dict) or message.get("type") != "warning":
      continue
    if message.get("code") == "quantity_unit_converted":
      return True
    path = str(message.get("path") or "")
    if path.startswith("$.line_items"):
      return True
  return False


def _echoes_quantity_unit(data: dict[str, Any], unit: str) -> bool:
  """Whether any line item in a cart response echoes the given unit."""
  lines = data.get("line_items")
  if not isinstance(lines, list):
    return False
  for line in lines:
    if not isinstance(line, dict):
      continue
    item = line.get("item")
    if not isinstance(item, dict):
      continue
    qu = item.get("quantity_unit")
    if isinstance(qu, dict) and qu.get("unit") == unit:
      return True
  return False


@requires_capability(_CART)
class CartTest(ShoppingIntegrationTestBase):
  """Cart capability conformance (cart.md).

  Validated Paths:
  - POST /carts
  - GET /carts/{id}
  - PUT /carts/{id}
  - POST /carts/{id}/cancel
  - POST /checkout-sessions with cart_id
  """

  def _expected_currency(self) -> str | None:
    """Return the configured catalog currency when declared."""
    currency = self.conformance_config.get("currency")
    return str(currency) if currency else None

  def _assert_cart_business_error(
    self,
    response: httpx.Response,
    *,
    about: str,
    paths: tuple[str, ...] = (),
    codes: frozenset[str] | set[str] = frozenset(),
    words: tuple[str, ...] = (),
    require_resourceless: bool = False,
  ) -> None:
    """Assert a cart business-level refusal in any spec-permitted posture.

    Accepts a structured 4xx, a resourceless HTTP 200 UCP ErrorResponse
    (ucp.status == "error" with no cart resource fields), or — unless
    `require_resourceless` is True — a resource-bearing cart carrying an
    in-band `messages[]` error entry (with ucp.status absent or "success").
    """
    if 400 <= response.status_code < 500:
      self._assert_structured_4xx_error(
        response, about=about, paths=paths, codes=codes, words=words
      )
      try:
        data = response.json()
      except ValueError:
        data = None
      if isinstance(data, dict):
        ucp = data.get("ucp")
        is_error_envelope = (
          isinstance(ucp, dict) and ucp.get("status") == "error"
        )
        if require_resourceless or is_error_envelope:
          leaked = [f for f in _CART_RESOURCE_FIELDS if data.get(f) is not None]
          self.assertFalse(
            leaked,
            f"A 4xx refusal ({about}) must not carry cart resource fields "
            f"{leaked!r}: {response.text[:500]}",
          )
      return

    self.assert_response_status(response, [200, 201])
    try:
      data = response.json()
    except ValueError:
      data = None
    self.assertIsInstance(
      data,
      dict,
      f"A refusal ({about}) answered with {response.status_code} must return "
      f"a JSON object; got: {response.text[:500]}",
    )
    errors = error_messages(data)
    self.assertTrue(
      errors,
      f"A refusal ({about}) answered with {response.status_code} must carry "
      "an in-band messages[] entry of type 'error' (cart/rest.md, Error "
      f"Responses); got: {response.text[:500]}",
    )
    self._assert_error_envelope(errors)
    self.assertTrue(
      any(explains(m, paths=paths, codes=codes, words=words) for m in errors),
      f"Expected an error message about {about} (a path under "
      f"{list(paths) or '-'}, a code in {sorted(codes) or '-'}, or a "
      f"mention of {list(words) or '-'}); got:\n{describe_messages(errors)}",
    )
    if require_resourceless or data.get("id") is None:
      self.assert_no_problems(
        resourceless_error_problems(data),
        f"Resourceless cart ErrorResponse ({about}) violates "
        "overview/index.md Response Discrimination",
      )
      return
    ucp_envelope = data.get("ucp") or {}
    self.assertEqual(
      ucp_envelope.get("status", "success"),
      "success",
      "A response carrying a cart resource must not set ucp.status 'error' "
      "(overview/index.md: an error-status response includes no resource)",
    )

  # ── cart.md, Cart-to-Checkout Conversion ────────────────────────────────
  @spec_assert(
    partly(
      "REQ-SHOPPING-CART-0003",  # the business MUST use the cart contents
      "line_items only; buyer is checked separately and context/other "
      "overlapping fields are not checked",
    ),
    partly(
      "REQ-SHOPPING-CART-0004",  # MUST ignore overlapping fields in the payload
      "line_items only; buyer is checked separately and context/other "
      "overlapping fields are not checked",
    ),
  )
  def test_conversion_uses_cart_contents_over_payload(self) -> None:
    """The checkout's line items are the cart's, not the payload's.

    Given a cart holding two of the item,
    When Create Checkout is called with its cart_id and a line_items array
    asking for nine,
    Then the checkout holds the cart's lines (CART-0003), not the
    payload's (CART-0004).
    """
    sku = self.fixture_ctx.get_test_sku()
    cart = self.create_cart(quantity=2)
    cart_bag = self.line_item_bag(cart)
    self.assertTrue(
      cart_bag,
      f"precondition: created cart must carry non-empty line_items: {cart!r}",
    )
    conflicting = [{"item": {"id": sku}, "quantity": 9}]
    self.assertNotEqual(
      cart_bag,
      [(sku, 9)],
      "precondition: cart line_items must differ from the conflicting "
      f"payload {conflicting!r}",
    )
    checkout = self.convert_cart(cart["id"], line_items=conflicting)
    self.assertEqual(
      self.line_item_bag(checkout),
      cart_bag,
      "the checkout's line items must come from the cart (cart.md: the "
      "business MUST use the cart contents and MUST ignore overlapping "
      f"fields in the checkout payload); the payload asked for {conflicting}",
    )

  @spec_assert(
    partly(
      "REQ-SHOPPING-CART-0003",  # the business MUST use the cart contents
      "buyer only; line_items is checked separately and context/other "
      "overlapping fields are not checked",
    ),
    partly(
      "REQ-SHOPPING-CART-0004",  # MUST ignore overlapping fields in the payload
      "buyer only; line_items is checked separately and context/other "
      "overlapping fields are not checked",
    ),
  )
  def test_conversion_uses_cart_buyer_over_payload(self) -> None:
    """The checkout's buyer is the cart's, not the payload's.

    cart.md: the cart contents (line_items, context, buyer) initialize the
    checkout session. Given a cart created with a buyer, when the
    conversion request names a different buyer, the checkout carries every
    buyer field the cart kept. A server whose cart does not keep the buyer
    it was created with leaves nothing to initialize the checkout with, so
    the test skips as not exercised (no rule makes a cart keep its buyer).
    """
    cart = self.create_cart(buyer=_CART_BUYER)
    cart_buyer = cart.get("buyer")
    if (
      not isinstance(cart_buyer, dict)
      or cart_buyer.get("email") != _CART_BUYER["email"]
    ):
      self.skip_not_exercised(
        "the cart does not carry the buyer it was created with, so there "
        "is no cart buyer to initialize the checkout with: "
        f"{cart_buyer!r}"
      )
    retained = {
      field: value
      for field, value in _CART_BUYER.items()
      if cart_buyer.get(field) == value
    }
    checkout = self.convert_cart(cart["id"], buyer=_PAYLOAD_BUYER)
    checkout_buyer = checkout.get("buyer")
    self.assertIsInstance(
      checkout_buyer,
      dict,
      "the checkout's buyer must be the cart's (cart.md: the cart contents, "
      "buyer included, initialize the checkout; overlapping payload fields "
      f"are ignored); got {checkout_buyer!r}",
    )
    for field, expected in retained.items():
      self.assertEqual(
        checkout_buyer.get(field),
        expected,
        f"the checkout's buyer.{field} must be the cart's (cart.md: the cart "
        "contents, buyer included, initialize the checkout; overlapping "
        f"payload fields are ignored); got {checkout_buyer!r}",
      )

  @spec_assert(
    "REQ-SHOPPING-CART-0005",  # MUST return the existing incomplete checkout
  )
  def test_second_conversion_returns_the_existing_checkout(self) -> None:
    """Converting a cart twice yields the same incomplete checkout.

    Given a cart converted once, while that checkout is still incomplete,
    When Create Checkout is called again with the same cart_id (a new
    request with its own Idempotency-Key, so not a replay),
    Then the response is the existing checkout session, not a new one.
    """
    cart = self.create_cart()
    first = self.convert_cart(cart["id"])
    self.assertTrue(
      first.get("status"),
      "precondition: the first conversion must return a checkout with a "
      f"status: {first!r}",
    )
    self.assertNotIn(
      first.get("status"),
      ("completed", "canceled"),
      "precondition: the first conversion must leave an incomplete checkout",
    )
    second = self.convert_cart(cart["id"])
    self.assertEqual(
      second["id"],
      first["id"],
      "a second conversion must return the existing checkout (cart.md: if an "
      "incomplete checkout already exists for the cart_id, the business MUST "
      "return it rather than creating a new one)",
    )

  # ── cart.md, Overview: Actions ───────────────────────────────────────────
  @spec_assert(
    "REQ-SHOPPING-CART-0010",  # Actions MUST NOT block unrelated Cart updates
  )
  def test_outstanding_action_does_not_block_unrelated_cart_update(
    self,
  ) -> None:
    """An outstanding Action does not block an unrelated Update Cart call.

    cart.md (Actions): Actions are non-blocking in Cart and MUST NOT prevent
    unrelated Cart operations such as adding items or updating quantities.
    Because a business MUST emit an Action type only when an extension that
    declares it is negotiated (overview/index.md, Actions), a cart that
    omits `actions` under the default agent profile skips as not exercised;
    pass `--agent_profile_url` advertising that extension to run it.
    """
    action_sku = self.require_trigger("action_item_sku")
    regular_sku = self.fixture_ctx.get_test_sku()
    if regular_sku == action_sku:
      self.skip_no_trigger("action_item_sku distinct from valid_item.sku")

    cart = self.create_cart(quantity=1, item_id=action_sku)
    if not cart.get("actions") and not flag_value("agent_profile_url"):
      self.skip_not_exercised(
        "cart returned no actions under the default agent profile; pass "
        "--agent_profile_url advertising the extension that declares the "
        "Action for action_item_sku"
      )
    self.assert_outstanding_actions(cart, where="created cart")

    updated_lines = [
      {"item": {"id": action_sku}, "quantity": 1},
      {"item": {"id": regular_sku}, "quantity": 1},
    ]
    expected_bag = sorted(
      (line["item"]["id"], line["quantity"]) for line in updated_lines
    )

    update_resp = self.update_cart(cart["id"], line_items=updated_lines)
    self.assert_response_status(update_resp, 200)
    self.assert_cart_action_non_blocking(
      cart,
      update_resp.json(),
      expected_bag=expected_bag,
      where="PUT /carts/{id} with outstanding Action",
    )

  # ── cart.md, Operations: Cancel Cart ─────────────────────────────────────
  @spec_assert(
    "REQ-SHOPPING-CART-0025",  # MUST return the cart state before deletion
  )
  def test_cancel_returns_the_cart_state_before_deletion(self) -> None:
    """Cancel answers with the cart as it was before deletion.

    Given a cart, read back with Get Cart just before,
    When it is canceled,
    Then the response is that cart: the same id, and the same lines,
    currency, totals, buyer, context and discounts.
    """
    cart = self.create_cart(quantity=3, buyer=_CART_BUYER)
    before_response = self.get_cart(cart["id"])
    self.assert_response_status(before_response, 200)
    before = before_response.json()
    self.assertIsInstance(
      before, dict, f"precondition: Get Cart must return an object: {before!r}"
    )
    self.assertEqual(
      before.get("id"),
      cart["id"],
      f"precondition: Get Cart must return the created cart id {cart['id']!r}",
    )
    self.assertTrue(
      before.get("line_items"),
      f"precondition: Get Cart must return non-empty line_items: {before!r}",
    )

    response = self.cancel_cart(cart["id"])
    self.assert_response_status(response, [200, 201])
    canceled = response.json()
    self.assertEqual(
      canceled.get("id"),
      cart["id"],
      "cancel must return the canceled cart, identified by its own id",
    )
    differences = snapshot_differences(
      _cart_state(before), _cart_state(canceled), reference="Get Cart"
    )
    self.assertFalse(
      differences,
      "cancel must return the cart state before deletion (cart.md Cancel "
      "Cart); differences from the cart read just before:\n  "
      + "\n  ".join(differences),
    )

  # ── discount.md, Operations: Cart-to-checkout continuity ────────────────
  @requires_capability(_DISCOUNT)
  @spec_assert(
    "REQ-SHOPPING-DISCOUNT-0003",  # MUST carry forward codes applied to a cart
  )
  def test_cart_discount_codes_carry_forward_to_checkout(self) -> None:
    """A code applied to a cart is on the checkout it converts into.

    discount.md: when a cart is converted via cart_id, businesses MUST
    carry forward any discount codes applied to the cart; codes no longer
    valid at checkout time SHOULD be reported in messages[]. So the
    checkout must name the code: in discounts.codes, as an applied
    discount, or in a message rejecting it.

    Needs the discount extension advertised for both cart and checkout
    (discount.md: a business MAY extend either or both); otherwise the
    test skips as a capability gap. It skips as not exercised when the
    server does not apply the fixtures' code to the cart in the first
    place, since then no applied code could carry forward.
    """
    profile = self.server_profile
    for capability in (_CART, _CHECKOUT):
      if profile is not None and not profile.extension_extends(
        _DISCOUNT, capability
      ):
        self.skipTest(
          skip_reason(CAPABILITY, f"{_DISCOUNT} extending {capability}")
        )
    code = self.fixture_ctx.get_test_discount_code()
    cart = self.create_cart(discounts={"codes": [code]})
    if not _discount_applied(cart, code):
      self.skip_not_exercised(
        f"the server did not apply discount code {code!r} to the cart, so "
        f"no applied code could carry forward: {cart.get('discounts')!r}"
      )

    checkout = self.convert_cart(cart["id"])
    self.assertTrue(
      _names_code(checkout, code) or _message_names_code(checkout, code),
      f"discount code {code!r} applied to the cart is absent from the "
      "checkout it converted into: not in discounts.codes, not applied, and "
      "no messages[] entry rejects it (discount.md: businesses MUST carry "
      "forward codes applied to the cart); checkout discounts: "
      f"{checkout.get('discounts')!r}, messages: {checkout.get('messages')!r}",
    )

  # ── cart/embedded.md, Discovery: Per-Cart Configuration ─────────────────
  @spec_assert(
    partly(
      "REQ-SHOPPING-CART-0030",  # embedded binding with config.delegate in cart
      "validates embedded binding and config.delegate when present; a cart "
      "that omits the binding skips as not exercised since availability is "
      "per-session",
    ),
  )
  def test_embedded_cart_response_includes_config_delegate(self) -> None:
    """Cart response embedded service binding includes `config.delegate`.

    Per `cart/embedded.md` (Per-Cart Configuration):
    - Service-level discovery does not guarantee Embedded Cart is enabled on
      every session; when a cart response omits the embedded binding, the
      test skips as not exercised.
    - Whenever the embedded binding is present on the cart response, it MUST
      carry a valid `version` and `config.delegate` (`REQ-SHOPPING-CART-0030`).
    """
    self.require_embedded_shopping()
    cart = self.create_cart(quantity=1)
    if not advertises_embedded_shopping(cart):
      self.skip_not_exercised(
        "the cart response omits an embedded service binding on "
        "dev.ucp.shopping; Embedded Cart availability is per-session"
      )
    self.assert_embedded_service_binding(
      cart, rule_id="CART-0030", where="Create Cart"
    )

  # ── cart.md, Referenced Checkout Totals & Pricing Rules ─────────────────
  @outside_catalog(
    "cart/index.md (Total, Quantity and sale basis) applies "
    "checkout/index.md's totals and line-pricing contracts by reference; "
    "the cart catalog holds only cart-page clauses"
  )
  def test_cart_totals_and_pricing_on_create_and_update(self) -> None:
    """Created and updated carts satisfy the Checkout totals contract.

    cart/index.md applies Checkout's totals and line-pricing rules by
    reference. Creating with quantity 2 and updating to quantity 3 checks
    single subtotal/total entries, signed integer amounts, unknown-type
    display_text, sub-lines sum, catalog currency, and (on 2026-08-25+)
    quantity-scaled line pricing on both operations.
    """
    sku = self.fixture_ctx.get_test_sku()
    expected_currency = self._expected_currency()
    check_line_pricing = self.server_implements("2026-08-25", _CART)

    created = self.create_cart(quantity=2)
    self.assert_no_problems(
      cart_totals_problems(
        created,
        expected_currency=expected_currency,
        check_line_pricing=check_line_pricing,
      ),
      "Create Cart totals violate the Checkout totals contract",
    )

    line_update: dict[str, Any] = {"item": {"id": sku}, "quantity": 3}
    created_lines = created.get("line_items") or []
    if (
      created_lines
      and isinstance(created_lines[0], dict)
      and created_lines[0].get("id")
    ):
      line_update["id"] = created_lines[0]["id"]
    update_resp = self.update_cart(created["id"], line_items=[line_update])
    self.assert_response_status(update_resp, 200)
    updated = update_resp.json()
    self.assert_no_problems(
      cart_totals_problems(
        updated,
        expected_currency=expected_currency,
        check_line_pricing=check_line_pricing,
      ),
      "Update Cart totals violate the Checkout totals contract",
    )

  # ── cart.md, Operations: Update Cart Full Replacement ───────────────────
  @outside_catalog(
    "cart/index.md (Update Cart): the provided resource replaces the "
    "existing cart state on the business side"
  )
  def test_update_cart_replaces_line_items(self) -> None:
    """Update Cart replaces line_items rather than appending to them.

    Given a cart created with quantity 2,
    When PUT /carts/{id} submits quantity 1 (and then quantity 4),
    Then each update replaces the cart's line items rather than appending
    to previous lines, and Get Cart reflects the replaced state.
    """
    sku = self.fixture_ctx.get_test_sku()
    cart = self.create_cart(quantity=2)
    self.assertEqual(
      self.line_item_bag(cart),
      [(sku, 2)],
      f"precondition: created cart must hold quantity 2 of {sku!r}: {cart!r}",
    )

    first_line = (cart.get("line_items") or [{}])[0]
    line_req: dict[str, Any] = {"item": {"id": sku}, "quantity": 1}
    if isinstance(first_line, dict) and first_line.get("id"):
      line_req["id"] = first_line["id"]

    resp1 = self.update_cart(cart["id"], line_items=[line_req])
    self.assert_response_status(resp1, 200)
    updated1 = resp1.json()
    self.assertEqual(
      self.line_item_bag(updated1),
      [(sku, 1)],
      "PUT /carts/{id} must perform full replacement of line_items, not "
      f"append to existing lines; got {updated1.get('line_items')!r}",
    )

    get_resp = self.get_cart(cart["id"])
    self.assert_response_status(get_resp, 200)
    self.assertEqual(
      self.line_item_bag(get_resp.json()),
      [(sku, 1)],
      "GET /carts/{id} after update must reflect the replaced line_items",
    )

    second_line = (updated1.get("line_items") or [{}])[0]
    line_req2: dict[str, Any] = {"item": {"id": sku}, "quantity": 4}
    if isinstance(second_line, dict) and second_line.get("id"):
      line_req2["id"] = second_line["id"]

    resp2 = self.update_cart(cart["id"], line_items=[line_req2])
    self.assert_response_status(resp2, 200)
    self.assertEqual(
      self.line_item_bag(resp2.json()),
      [(sku, 4)],
      "a second PUT /carts/{id} must replace line_items again rather than "
      "accumulating prior quantities",
    )

  # ── cart.md, Referenced Checkout Quantity & Sale Basis Rules ────────────
  @requires_capability(_CART, min_version="2026-08-25")
  @outside_catalog(
    "cart/index.md (Quantity and sale basis) applies checkout/index.md's "
    "sale-basis assertion rules by reference: on a mismatching "
    "item.quantity_unit assertion the business MUST either convert visibly "
    "(a line-level warning) or reject (recoverably when a cart is returned) "
    "without "
    "echoing the rejected unit or silently reinterpreting the quantity"
  )
  def test_cart_mismatching_quantity_unit_not_silently_reinterpreted(
    self,
  ) -> None:
    """A mismatching item.quantity_unit is converted visibly or rejected.

    Given an item whose authoritative sale basis is discovered from a
    baseline cart (defaulting to C62 / each),
    When POST /carts asserts a dimensionally incompatible quantity_unit
    (litres for a non-litre item, else kilograms),
    Then the business MUST NOT silently reinterpret the quantity or echo
    the rejected unit: it either converts visibly with a line-level
    warning, or rejects (4xx, resourceless ErrorResponse, or resource-bearing
    in-band error with `severity: "recoverable"`).
    """
    sku = self.fixture_ctx.get_test_sku()
    baseline = self.create_cart(quantity=1, item_id=sku)
    base_lines = baseline.get("line_items") or []
    self.assertTrue(
      base_lines and isinstance(base_lines[0], dict),
      f"precondition: baseline cart must contain a line item: {baseline!r}",
    )
    base_item = base_lines[0].get("item") or {}
    base_qu = base_item.get("quantity_unit")
    authoritative_unit = (
      base_qu.get("unit") if isinstance(base_qu, dict) else None
    ) or "C62"
    incompatible_unit = "LTR" if authoritative_unit != "LTR" else "KGM"

    payload = {
      "line_items": [
        {
          "item": {
            "id": sku,
            "quantity_unit": {"unit": incompatible_unit, "scale": 0},
          },
          "quantity": 2,
        }
      ]
    }
    response = self.client.post(
      self.get_shopping_url("/carts"),
      json=payload,
      headers=self.get_headers(),
    )

    if response.status_code in (200, 201):
      try:
        data = response.json()
      except ValueError:
        data = None
      if isinstance(data, dict):
        self.assertFalse(
          _echoes_quantity_unit(data, incompatible_unit),
          "a cart response must never echo a mismatching asserted "
          f"quantity_unit ({incompatible_unit!r}); got "
          f"{data.get('line_items')!r}",
        )
        if _has_quantity_unit_conversion_warning(data):
          self.assert_no_problems(
            cart_envelope_problems(data),
            "Visible quantity_unit conversion returned an invalid UCP envelope",
          )
          return

    self._assert_cart_business_error(
      response,
      about=(
        f"a mismatching quantity_unit assertion ({incompatible_unit!r} vs "
        f"authoritative {authoritative_unit!r})"
      ),
      paths=("$.line_items",),
      codes={"quantity_unit_mismatch", "invalid_parameter"},
      words=("quantity_unit", "sale basis", "mismatch", "unit"),
    )
    if response.status_code in (200, 201):
      body = response.json()
      if body.get("id") is not None:
        errors = error_messages(body)
        self.assertTrue(
          any(m.get("severity") == "recoverable" for m in errors),
          "a resource-bearing quantity_unit mismatch refusal MUST carry "
          "severity 'recoverable' (checkout/index.md, Quantity and sale "
          f"basis); got:\n{describe_messages(errors)}",
        )

  # ── overview/index.md, Envelope & Response Discrimination ───────────────
  @outside_catalog(
    "overview/index.md (Response Discrimination and UCP envelope): every "
    "resource-bearing cart response must carry a date-based ucp.version "
    "and must omit ucp.status or set it to 'success'"
  )
  def test_cart_envelope_on_create_get_and_update(self) -> None:
    """Create, Get, and Update Cart carry valid success UCP envelopes."""
    sku = self.fixture_ctx.get_test_sku()
    created = self.create_cart(quantity=1)
    self.assert_no_problems(
      cart_envelope_problems(created),
      "Create Cart returned an invalid UCP envelope",
    )

    get_resp = self.get_cart(created["id"])
    self.assert_response_status(get_resp, 200)
    self.assert_no_problems(
      cart_envelope_problems(get_resp.json()),
      "Get Cart returned an invalid UCP envelope",
    )

    update_resp = self.update_cart(
      created["id"], line_items=[{"item": {"id": sku}, "quantity": 2}]
    )
    self.assert_response_status(update_resp, 200)
    self.assert_no_problems(
      cart_envelope_problems(update_resp.json()),
      "Update Cart returned an invalid UCP envelope",
    )

  @outside_catalog(
    "cart/index.md (Get Cart) and overview/index.md (Response "
    "Discrimination): Get Cart returns not_found for an unknown id, and a "
    "resourceless ErrorResponse MUST set ucp.status to 'error' without "
    "carrying cart resource payload fields"
  )
  def test_get_unknown_cart_returns_not_found(self) -> None:
    """GET /carts/{unknown_id} returns a resourceless not_found error."""
    unknown_id = f"nonexistent_cart_{uuid.uuid4().hex}"
    response = self.get_cart(unknown_id)
    self._assert_cart_business_error(
      response,
      about="an unknown cart id",
      codes={"not_found"},
      words=("not found", "unknown", "does not exist", "expired"),
      require_resourceless=True,
    )
    if response.status_code in (200, 201):
      errors = error_messages(response.json())
      self.assertTrue(
        any(m.get("code") == "not_found" for m in errors),
        "Get Cart for an unknown id answered with HTTP 200 must carry an "
        "error message with code 'not_found' (cart/index.md, Get Cart); "
        f"got:\n{describe_messages(errors)}",
      )

  # ── cart.md / checkout.md, Availability & Validation ────────────────────
  @outside_catalog(
    "cart/index.md (Create Cart, Guidelines) and checkout/index.md (Error "
    "Handling): requesting an out-of-stock item on Create Cart should report "
    "unavailability via a 4xx, a resourceless ErrorResponse, or an in-band "
    "error or warning message"
  )
  def test_create_cart_out_of_stock_item_is_refused(self) -> None:
    """Create Cart reports unavailability for an item with zero inventory."""
    out_of_stock_item = self.conformance_config.get(
      "out_of_stock_item",
      {"id": "out_of_stock_item_1", "title": "Out of Stock Item"},
    )
    payload = {
      "line_items": [{"item": {"id": out_of_stock_item["id"]}, "quantity": 1}]
    }
    response = self.client.post(
      self.get_shopping_url("/carts"),
      json=payload,
      headers=self.get_headers(),
    )
    if response.status_code in (200, 201):
      try:
        data = response.json()
      except ValueError:
        data = None
      if isinstance(data, dict) and data.get("id") is not None:
        warnings = [
          m
          for m in (data.get("messages") or [])
          if isinstance(m, dict) and m.get("type") == "warning"
        ]
        if any(
          explains(
            m,
            paths=("$.line_items",),
            codes={"out_of_stock", "item_unavailable"},
            words=("stock", "unavailable"),
          )
          for m in warnings
        ):
          self.assert_no_problems(
            cart_envelope_problems(data),
            "Resource-bearing out-of-stock cart returned an invalid envelope",
          )
          return
    self._assert_cart_business_error(
      response,
      about="the item being out of stock",
      paths=("$.line_items",),
      codes={"out_of_stock", "item_unavailable"},
      words=("stock", "unavailable"),
    )

  @outside_catalog(
    "cart/index.md (Create Cart) and checkout/index.md (Error Handling): "
    "requesting an unknown catalog item on Create Cart must be refused "
    "with a spec-conformant error"
  )
  def test_create_cart_unknown_item_is_refused(self) -> None:
    """Create Cart refuses a product ID that does not exist."""
    non_existent_item = self.conformance_config.get(
      "non_existent_item",
      {"id": "non_existent_item_1", "title": "Non-existent Item"},
    )
    payload = {
      "line_items": [{"item": {"id": non_existent_item["id"]}, "quantity": 1}]
    }
    response = self.client.post(
      self.get_shopping_url("/carts"),
      json=payload,
      headers=self.get_headers(),
    )
    self._assert_cart_business_error(
      response,
      about="the unknown item",
      paths=("$.line_items",),
      codes={"not_found", "item_unavailable"},
      words=("not found", "unknown", "unavailable", "does not exist"),
    )

  @outside_catalog(
    "cart/rest.md (Create Cart input schema) and overview/index.md (Error "
    "Handling): a Create Cart request violating the request schema must be "
    "rejected with a resourceless error"
  )
  def test_create_cart_invalid_request_rejected(self) -> None:
    """Create Cart rejects quantity 0 with a resourceless error."""
    sku = self.fixture_ctx.get_test_sku()
    payload = {"line_items": [{"item": {"id": sku}, "quantity": 0}]}
    response = self.client.post(
      self.get_shopping_url("/carts"),
      json=payload,
      headers=self.get_headers(),
    )
    self._assert_cart_business_error(
      response,
      about="a schema-invalid cart request (quantity 0)",
      paths=("$.line_items",),
      codes={"invalid_parameter"},
      words=("quantity", "minimum", "positive", "greater than"),
      require_resourceless=True,
    )

  # ── cart/rest.md, Specific Header Requirements: Idempotency-Key ─────────
  @outside_catalog(
    "cart/rest.md, Specific Header Requirements (rendered by the "
    "header_requirements macro, so the catalog lacks it): when an "
    "Idempotency-Key is provided the server MUST return the cached result "
    "for a duplicate key with a matching body and 409 Conflict for a "
    "mismatched body"
  )
  def test_cart_idempotency_create(self) -> None:
    """Create Cart replays matching keys and returns 409 on conflict."""
    idem_key = str(uuid.uuid4())
    sku = self.fixture_ctx.get_test_sku()
    payload = {"line_items": [{"item": {"id": sku}, "quantity": 1}]}
    headers = self.get_headers(idempotency_key=idem_key)

    resp1 = self.client.post(
      self.get_shopping_url("/carts"), json=payload, headers=headers
    )
    self.assert_response_status(resp1, [200, 201])

    resp2 = self.client.post(
      self.get_shopping_url("/carts"), json=payload, headers=headers
    )
    self.assertEqual(
      resp2.status_code,
      resp1.status_code,
      "Idempotency replay on Create Cart must return the same status code",
    )
    self.assertEqual(
      resp2.json(),
      resp1.json(),
      "Idempotency replay on Create Cart must return the same response body",
    )

    conflict_payload = {"line_items": [{"item": {"id": sku}, "quantity": 2}]}
    resp3 = self.client.post(
      self.get_shopping_url("/carts"), json=conflict_payload, headers=headers
    )
    self.assert_response_status(resp3, 409)

  @outside_catalog(
    "cart/rest.md, Specific Header Requirements (rendered by the "
    "header_requirements macro, so the catalog lacks it): when an "
    "Idempotency-Key is provided the server MUST return the cached result "
    "for a duplicate key with a matching body and 409 Conflict for a "
    "mismatched body"
  )
  def test_cart_idempotency_update(self) -> None:
    """Update Cart replays matching keys and returns 409 on conflict."""
    sku = self.fixture_ctx.get_test_sku()
    cart = self.create_cart(quantity=1)
    cart_id = cart["id"]

    idem_key = str(uuid.uuid4())
    headers = self.get_headers(idempotency_key=idem_key)
    payload: dict[str, Any] = {
      "line_items": [{"item": {"id": sku}, "quantity": 2}]
    }
    if not self.server_implements("2026-08-25", _CART):
      payload["id"] = cart_id

    resp1 = self.client.put(
      self.get_shopping_url(f"/carts/{cart_id}"), json=payload, headers=headers
    )
    self.assert_response_status(resp1, 200)

    resp2 = self.client.put(
      self.get_shopping_url(f"/carts/{cart_id}"), json=payload, headers=headers
    )
    self.assertEqual(
      resp2.status_code,
      resp1.status_code,
      "Idempotency replay on Update Cart must return the same status code",
    )
    self.assertEqual(
      resp2.json(),
      resp1.json(),
      "Idempotency replay on Update Cart must return the same response body",
    )

    conflict_payload = dict(payload)
    conflict_payload["line_items"] = [{"item": {"id": sku}, "quantity": 3}]
    resp3 = self.client.put(
      self.get_shopping_url(f"/carts/{cart_id}"),
      json=conflict_payload,
      headers=headers,
    )
    self.assert_response_status(resp3, 409)

    after = self.get_cart(cart_id)
    self.assert_response_status(after, 200)
    self.assertEqual(
      self.line_item_bag(after.json()),
      [(sku, 2)],
      "a 409 Conflict idempotency rejection on Update Cart must not mutate "
      "the cart",
    )

  # ── overview/index.md, Request-Time Validation: Version Negotiation ─────
  @outside_catalog(
    "overview/index.md, Request-Time Validation: a cart request whose agent "
    "profile declares a version the business does not support MUST get a "
    "resourceless version_unsupported error"
  )
  def test_cart_version_negotiation_unsupported(self) -> None:
    """Create Cart refuses an agent profile declaring an unsupported version."""
    future_profile = unsupported_version_profile_url()
    if future_profile is None:
      self.skip_environment(
        "the incompatible-version check needs the suite's profile server; "
        "--agent_profile_url names a profile served elsewhere"
      )

    sku = self.fixture_ctx.get_test_sku()
    response = self.client.post(
      self.get_shopping_url("/carts"),
      json={"line_items": [{"item": {"id": sku}, "quantity": 1}]},
      headers=self.get_headers(custom_profile_url=future_profile),
    )
    self.assert_version_unsupported(
      response,
      resource_label="cart",
      resource_fields=_CART_RESOURCE_FIELDS,
    )


if __name__ == "__main__":
  absltest.main()
