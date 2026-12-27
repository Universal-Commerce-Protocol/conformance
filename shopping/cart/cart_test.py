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

Builds on conformance PR #108's four assertions with shared cart helpers,
coverage for overlapping fields, cancel state, and discount continuity, plus
non-blocking Cart Actions and embedded service binding delegation:

  * CART-0003 and CART-0004: on conversion the business MUST use the cart
    contents and MUST ignore overlapping fields in the checkout payload.
    Checked for the line items and for the buyer, two of the three cart
    contents the page says initialize the checkout.
    Both checks apply up to 2026-08-25: ucp#1052 replaced the rule.
  * After ucp#1052 (outside the catalog until it is refreshed): conversion
    by reference sends `cart_id` alone. The business MUST reject a request
    that adds `line_items` or `buyer`, without creating a checkout, and
    accepts request-scoped `signals` and `attribution`.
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

Not asserted: the full replacement rule in "Update Cart" binds the platform
rather than the business, and "subsequent operations return not_found" after
cancel is a SHOULD.
"""

from typing import Any

from absl.testing import absltest
from framework.base_test import flag_value
from framework.decorators import (
  outside_catalog,
  partly,
  requires_capability,
  spec_assert,
)
from framework.outcomes import CAPABILITY, skip_reason
from shopping.base import (
  ShoppingIntegrationTestBase,
  advertises_embedded_shopping,
  discount_total_entries,
  snapshot_differences,
)

_CART = "dev.ucp.shopping.cart"
_CHECKOUT = "dev.ucp.shopping.checkout"
_DISCOUNT = "dev.ucp.shopping.discount"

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
    self._skip_if_by_reference()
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
    self._skip_if_by_reference()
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

  @outside_catalog(
    "cart.md, Cart-to-Checkout Conversion (changed by ucp#1052, after the "
    "catalog's commit): the business MUST reject as invalid, without "
    "creating a checkout, a request that supplies line_items alongside "
    "cart_id"
  )
  def test_conversion_rejects_line_items_beside_cart_id(self) -> None:
    """Line items sent with cart_id are refused and create no checkout.

    Given a cart holding two of the item,
    When Create Checkout carries its cart_id and line_items asking for nine,
    Then the request is refused with no checkout in the response, and a
    clean conversion afterwards holds the cart's lines.
    """
    self._skip_unless_by_reference()
    sku = self.fixture_ctx.get_test_sku()
    cart = self.create_cart(quantity=2)
    self._assert_refused_beside_cart_id(
      cart, "line_items", [{"item": {"id": sku}, "quantity": 9}]
    )

  @outside_catalog(
    "cart.md, Cart-to-Checkout Conversion (changed by ucp#1052, after the "
    "catalog's commit): the business MUST reject as invalid, without "
    "creating a checkout, a request that supplies buyer alongside cart_id"
  )
  def test_conversion_rejects_buyer_beside_cart_id(self) -> None:
    """A buyer sent with cart_id is refused and creates no checkout.

    Given a cart,
    When Create Checkout carries its cart_id and a buyer,
    Then the request is refused with no checkout in the response, and a
    clean conversion afterwards does not carry that buyer.
    """
    self._skip_unless_by_reference()
    cart = self.create_cart(buyer=_CART_BUYER)
    checkout = self._assert_refused_beside_cart_id(
      cart, "buyer", _PAYLOAD_BUYER
    )
    self.assertNotEqual(
      (checkout.get("buyer") or {}).get("email"),
      _PAYLOAD_BUYER["email"],
      "the refused request's buyer reached the checkout a clean conversion "
      f"returned: {checkout.get('buyer')!r}",
    )

  @outside_catalog(
    "cart.md, Cart-to-Checkout Conversion (changed by ucp#1052, after the "
    "catalog's commit): the platform MAY include request-scoped signals and "
    "attribution alongside cart_id"
  )
  def test_conversion_accepts_signals_and_attribution_beside_cart_id(
    self,
  ) -> None:
    """Signals and attribution may travel with cart_id.

    Given a cart,
    When Create Checkout carries its cart_id, signals and attribution,
    Then a checkout is created and holds the cart's lines.
    """
    self._skip_unless_by_reference()
    cart = self.create_cart(quantity=2)
    checkout = self.convert_cart(
      cart["id"],
      by_reference=True,
      signals={"dev.ucp.user_agent": "ucp-conformance"},
      attribution={"utm_source": "ucp-conformance"},
    )
    self.assertEqual(
      self.line_item_bag(checkout),
      self.line_item_bag(cart),
      "a conversion with signals and attribution must hold the cart's lines",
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

  def _assert_refused_beside_cart_id(
    self, cart: dict[str, Any], field: str, value: Any
  ) -> dict[str, Any]:
    """Assert a conversion adding `field` is refused; return a clean one."""
    response = self.client.post(
      self.get_shopping_url("/checkout-sessions"),
      json={"cart_id": cart["id"], field: value},
      headers=self.get_headers(),
    )
    about = f"{field} alongside cart_id (cart.md, after ucp#1052)"
    self.assert_business_error(
      response,
      about=about,
      paths=(f"$.{field}", "$.cart_id"),
      words=(field, "cart_id"),
    )
    if response.status_code < 400:
      self.assertNotIn(
        "id",
        response.json(),
        f"a refusal of {about} must not create a checkout; the response "
        "carries one",
      )
    # A checkout the refused request left behind would come back here.
    checkout = self.convert_cart(cart["id"], by_reference=True)
    self.assertEqual(
      self.line_item_bag(checkout),
      self.line_item_bag(cart),
      f"after refusing {about}, a clean conversion must hold the cart's lines",
    )
    return checkout

  def _skip_if_by_reference(self) -> None:
    """Skip for a server that implements ucp#1052, which replaced the rule."""
    gating = str(flag_value("version_gating") or "on").strip().lower()
    if gating != "off" and self.converts_by_reference():
      self.skip_not_applicable(
        "the server implements the specification after v2026-08-25, where "
        "ucp#1052 replaced ignoring overlapping fields with refusing them"
      )

  def _skip_unless_by_reference(self) -> None:
    """Skip for a server on 2026-08-25 or earlier.

    ucp#1052 is in no release yet, so there is no release to give
    `skip_unless_server_implements`.
    """
    gating = str(flag_value("version_gating") or "on").strip().lower()
    if (
      gating != "off"
      and self.server_profile is not None
      and not self.converts_by_reference()
    ):
      self.skip_not_applicable(
        f"the server implements {self.advertised_release(_CART, _CHECKOUT)}; "
        "ucp#1052 added these rules on main after v2026-08-25"
      )


if __name__ == "__main__":
  absltest.main()
