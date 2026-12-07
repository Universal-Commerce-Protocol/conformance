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

"""Unit tests for the cart capability helpers and suite tests."""

import copy
import json
from typing import Any
import unittest

from framework.discovery import UcpProfile
from framework.outcomes import CAPABILITY, NO_TRIGGER, NOT_EXERCISED
import httpx
from shopping import base
from shopping.cart import cart_test
from tests.strict_store import ENDPOINT, ORIGIN, failure, skipped


def _profile(
  *,
  discount_extends: list[str] | None = None,
  embedded: bool = False,
) -> UcpProfile:
  """Build a discovery profile for cart suite unit tests."""
  services = [{"version": "2026-08-25", "transport": "rest"}]
  if embedded:
    services.append({"version": "2026-08-25", "transport": "embedded"})
  capabilities: dict[str, list[dict[str, Any]]] = {
    "dev.ucp.shopping.checkout": [{"version": "2026-08-25"}],
    "dev.ucp.shopping.cart": [{"version": "2026-08-25"}],
  }
  if discount_extends is not None:
    capabilities["dev.ucp.shopping.discount"] = [
      {"version": "2026-08-25", "extends": discount_extends}
    ]
  return UcpProfile(
    {
      "ucp": {
        "version": "2026-08-25",
        "services": {"dev.ucp.shopping": services},
        "capabilities": capabilities,
      }
    }
  )


class _CartStore:
  """Scripted cart & checkout server served through httpx.MockTransport."""

  def __init__(
    self,
    *,
    use_payload_lines: bool = False,
    split_and_expand_bundle: bool = False,
    keep_cart_buyer: bool = True,
    use_payload_buyer: bool = False,
    idempotent_convert: bool = True,
    first_checkout_status: str = "incomplete",
    cancel_tamper: bool = False,
    apply_discount_on_cart: bool = True,
    carry_discount_mode: str = "applied",
    action_sku: str | None = "warranty_sku",
    block_action_update: bool = False,
    embedded_delegate: list[str] | None = None,
  ) -> None:
    self.use_payload_lines = use_payload_lines
    self.split_and_expand_bundle = split_and_expand_bundle
    self.keep_cart_buyer = keep_cart_buyer
    self.use_payload_buyer = use_payload_buyer
    self.idempotent_convert = idempotent_convert
    self.first_checkout_status = first_checkout_status
    self.cancel_tamper = cancel_tamper
    self.apply_discount_on_cart = apply_discount_on_cart
    self.carry_discount_mode = carry_discount_mode
    self.action_sku = action_sku
    self.block_action_update = block_action_update
    self.embedded_delegate = embedded_delegate
    self.carts: dict[str, dict[str, Any]] = {}
    self.cart_checkouts: dict[str, dict[str, Any]] = {}
    self.requests: list[httpx.Request] = []
    self._counter = 0

  def client(self) -> httpx.Client:
    """Return an httpx client routed to this store."""
    return httpx.Client(
      base_url=ORIGIN, transport=httpx.MockTransport(self.handle)
    )

  def _next_id(self, prefix: str) -> str:
    self._counter += 1
    return f"{prefix}_{self._counter}"

  def _ucp_envelope(self) -> dict[str, Any]:
    ucp: dict[str, Any] = {"version": "2026-08-25"}
    if self.embedded_delegate is not None:
      ucp["services"] = {
        "dev.ucp.shopping": [
          {
            "version": "2026-08-25",
            "transport": "embedded",
            "config": {"delegate": list(self.embedded_delegate)},
          }
        ]
      }
    return ucp

  def _build_lines(self, raw_lines: list[dict[str, Any]]) -> list[dict]:
    built = []
    for line in raw_lines:
      sku = line["item"]["id"]
      qty = line["quantity"]
      built.append(
        {
          "id": self._next_id("li"),
          "item": {"id": sku, "title": sku, "price": 1000},
          "quantity": qty,
          "totals": [{"type": "total", "amount": 1000 * qty}],
        }
      )
    return built

  def _totals_for(
    self, lines: list[dict[str, Any]], discount: int = 0
  ) -> list[dict[str, Any]]:
    subtotal = sum(1000 * li["quantity"] for li in lines)
    totals = [{"type": "subtotal", "amount": subtotal}]
    if discount:
      totals.append({"type": "discount", "amount": -discount})
    totals.append({"type": "total", "amount": subtotal - discount})
    return totals

  def handle(self, request: httpx.Request) -> httpx.Response:
    """Route a cart or checkout-conversion request."""
    self.requests.append(request)
    prefix = httpx.URL(ENDPOINT).path
    route = request.url.path[len(prefix) :].strip("/").split("/")
    body = json.loads(request.content) if request.content else {}

    if route == ["carts"] and request.method == "POST":
      return self._create_cart(body)
    if len(route) == 2 and route[0] == "carts":
      cart = self.carts.get(route[1])
      if cart is None:
        return httpx.Response(404, json={"detail": "not found"})
      if request.method == "GET":
        view = copy.deepcopy(cart)
        view["expires_at"] = "2026-12-31T00:00:00Z"
        return httpx.Response(200, json=view)
      if request.method == "PUT":
        return self._update_cart(cart, body)
    if (
      len(route) == 3
      and route[0] == "carts"
      and route[2] == "cancel"
      and request.method == "POST"
    ):
      cart = self.carts.pop(route[1], None)
      if cart is None:
        return httpx.Response(404, json={"detail": "not found"})
      canceled = copy.deepcopy(cart)
      canceled["expires_at"] = "2026-12-31T01:00:00Z"
      if self.cancel_tamper:
        canceled["totals"] = [{"type": "total", "amount": 0}]
      return httpx.Response(200, json=canceled)
    if route == ["checkout-sessions"] and request.method == "POST":
      return self._convert_cart(body)
    return httpx.Response(404, json={"detail": f"no route {request.url.path}"})

  def _create_cart(self, body: dict[str, Any]) -> httpx.Response:
    cart_id = self._next_id("cart")
    lines = self._build_lines(body.get("line_items") or [])
    cart: dict[str, Any] = {
      "ucp": self._ucp_envelope(),
      "id": cart_id,
      "currency": "USD",
      "line_items": lines,
      "totals": self._totals_for(lines),
    }
    if self.keep_cart_buyer and body.get("buyer"):
      cart["buyer"] = dict(body["buyer"])
    codes = (body.get("discounts") or {}).get("codes") or []
    if codes:
      if self.apply_discount_on_cart:
        cart["discounts"] = {
          "codes": list(codes),
          "applied": [{"code": codes[0], "amount": 200}],
        }
        cart["totals"] = self._totals_for(lines, discount=200)
      else:
        cart["discounts"] = {"codes": list(codes), "applied": []}
    if self.action_sku and any(
      li["item"]["id"] == self.action_sku for li in lines
    ):
      cart["actions"] = {
        "com.example.warranty_registration": [
          {"id": "act_1", "description": "Register product serial"}
        ]
      }
    self.carts[cart_id] = cart
    return httpx.Response(201, json=copy.deepcopy(cart))

  def _update_cart(
    self, cart: dict[str, Any], body: dict[str, Any]
  ) -> httpx.Response:
    if self.block_action_update and cart.get("actions"):
      blocked = copy.deepcopy(cart)
      blocked["messages"] = [
        {
          "type": "error",
          "code": "action_required",
          "content": "Complete action before updating cart",
        }
      ]
      return httpx.Response(200, json=blocked)
    lines = self._build_lines(body.get("line_items") or [])
    cart["line_items"] = lines
    cart["totals"] = self._totals_for(lines)
    return httpx.Response(200, json=copy.deepcopy(cart))

  def _convert_cart(self, body: dict[str, Any]) -> httpx.Response:
    cart_id = body["cart_id"]
    if self.idempotent_convert and cart_id in self.cart_checkouts:
      return httpx.Response(
        200, json=copy.deepcopy(self.cart_checkouts[cart_id])
      )
    cart = self.carts[cart_id]
    if self.use_payload_lines and body.get("line_items"):
      lines = self._build_lines(body["line_items"])
    elif self.split_and_expand_bundle:
      sku = cart["line_items"][0]["item"]["id"]
      lines = [
        {"id": self._next_id("li"), "item": {"id": sku}, "quantity": 1},
        {"id": self._next_id("li"), "item": {"id": sku}, "quantity": 1},
        {
          "id": self._next_id("li"),
          "parent_id": "li_parent",
          "item": {"id": "gift_box"},
          "quantity": 1,
        },
      ]
    else:
      lines = copy.deepcopy(cart["line_items"])
    checkout: dict[str, Any] = {
      "ucp": {"version": "2026-08-25"},
      "id": self._next_id("chk"),
      "status": self.first_checkout_status,
      "currency": cart["currency"],
      "line_items": lines,
      "totals": copy.deepcopy(cart["totals"]),
    }
    if self.use_payload_buyer and body.get("buyer"):
      checkout["buyer"] = dict(body["buyer"])
    elif cart.get("buyer"):
      checkout["buyer"] = dict(cart["buyer"])
    if cart.get("discounts"):
      code = (cart["discounts"].get("codes") or [""])[0]
      if self.carry_discount_mode == "applied":
        checkout["discounts"] = copy.deepcopy(cart["discounts"])
      elif self.carry_discount_mode == "codes":
        checkout["discounts"] = {"codes": [code]}
      elif self.carry_discount_mode == "rejected":
        checkout["messages"] = [
          {
            "type": "warning",
            "code": "discount_code_expired",
            "content": f"Code {code} is no longer valid at checkout",
          }
        ]
      elif self.carry_discount_mode == "auto_total_only":
        checkout["totals"] = self._totals_for(lines, discount=200)
    self.cart_checkouts[cart_id] = checkout
    return httpx.Response(201, json=copy.deepcopy(checkout))


def _wired_cart_test(
  method: str,
  store: _CartStore,
  *,
  profile: UcpProfile | None = None,
  fixtures: dict[str, Any] | None = None,
) -> cart_test.CartTest:
  """Return a CartTest wired to `_CartStore` without network I/O."""
  test = cart_test.CartTest(method)
  test.client = store.client()
  test._shopping_service_endpoint = ENDPOINT
  test.conformance_config = {}
  test.server_profile = profile
  test.fixture_ctx = base.DynamicFixtureContext(
    {
      "test_fixtures": {
        "valid_item": {"sku": "bouquet_roses", "expected_price": 35.0},
        "valid_discount_code": "SAVE10",
        **(fixtures or {}),
      }
    }
  )
  return test


class CartHelpersTest(unittest.TestCase):
  """Tests for shared cart helpers and assertion functions."""

  def test_line_item_bag_sums_quantities_and_skips_bundle_children(
    self,
  ) -> None:
    """Split lines sum per item id and bundle children are omitted."""
    cart = {
      "line_items": [
        {"id": "c1", "item": {"id": "roses"}, "quantity": 2},
        {"id": "c2", "item": {"id": "lilies"}, "quantity": 1},
      ]
    }
    checkout = {
      "line_items": [
        {"id": "x1", "item": {"id": "lilies"}, "quantity": 1},
        {"id": "x2", "item": {"id": "roses"}, "quantity": 1},
        {"id": "x3", "item": {"id": "roses"}, "quantity": 1},
        {
          "id": "x4",
          "parent_id": "x2",
          "item": {"id": "ribbon"},
          "quantity": 1,
        },
      ]
    }
    self.assertEqual(base.line_item_bag(cart), base.line_item_bag(checkout))
    self.assertEqual(
      base.line_item_bag(
        {
          "line_items": [
            {"item": {}, "quantity": 1},
            {"item": {"id": "roses"}, "quantity": 2},
          ]
        }
      ),
      [("roses", 2), (None, 1)],
    )

  def test_cart_state_keeps_only_state_members(self) -> None:
    """Envelope and bookkeeping members are left out of the state."""
    state = cart_test._cart_state(
      {
        "ucp": {"version": "x"},
        "id": "cart_1",
        "line_items": [],
        "currency": "USD",
        "totals": [],
        "messages": [{"type": "info"}],
        "expires_at": "2026-01-01T00:00:00Z",
      }
    )
    self.assertEqual(
      set(state),
      {"line_items", "currency", "totals", "buyer", "context", "discounts"},
    )
    self.assertNotIn("messages", state)

  def test_discount_code_helpers(self) -> None:
    """Submitted, applied, and message codes match case-insensitively."""
    self.assertTrue(
      cart_test._names_code({"discounts": {"codes": ["save10"]}}, "SAVE10")
    )
    self.assertTrue(
      cart_test._discount_applied(
        {"discounts": {"applied": [{"code": "SAVE10", "amount": 100}]}},
        "save10",
      )
    )
    self.assertFalse(
      cart_test._discount_applied(
        {"discounts": {"codes": ["SAVE10"], "applied": []}},
        "SAVE10",
      )
    )
    self.assertFalse(
      cart_test._discount_applied(
        {"totals": [{"type": "discount", "amount": -100}]},
        "SAVE10",
      )
    )
    self.assertTrue(
      cart_test._discount_applied(
        {
          "discounts": {"codes": ["SAVE10"]},
          "totals": [{"type": "items_discount", "amount": -100}],
        },
        "SAVE10",
      )
    )
    self.assertTrue(
      cart_test._message_names_code(
        {
          "messages": [
            {
              "type": "warning",
              "code": "discount_code_invalid",
              "content": "Code SAVE10 has expired",
            }
          ]
        },
        "save10",
      )
    )
    self.assertFalse(
      cart_test._message_names_code(
        {"messages": [{"type": "info", "content": "Free shipping"}]}, "SAVE10"
      )
    )

  def test_outstanding_actions_problems(self) -> None:
    """outstanding_actions_problems validates reverse-domain action maps."""
    valid_entity = {
      "id": "cart_1",
      "actions": {
        "com.example.warranty_registration": [
          {
            "id": "act_1",
            "targets": ["$.line_items[0]"],
            "description": "Provide serial number",
          }
        ]
      },
    }
    self.assertEqual(base.outstanding_actions_problems(valid_entity), [])
    self.assertTrue(base.outstanding_actions_problems({"id": "cart_1"}))
    self.assertTrue(
      base.outstanding_actions_problems(
        {"id": "cart_1", "actions": {"not_reverse_domain": [{}]}}
      )
    )
    self.assertTrue(
      base.outstanding_actions_problems(
        {"id": "cart_1", "actions": {"com.example.empty": []}}
      )
    )
    self.assertTrue(
      base.outstanding_actions_problems(
        {
          "id": "cart_1",
          "actions": {"com.example.dup": [{"id": "a"}, {"id": "a"}]},
        }
      )
    )

  def test_cart_action_non_blocking_problems(self) -> None:
    """cart_action_non_blocking_problems checks unrelated Cart updates."""
    before_cart = {
      "id": "cart_1",
      "line_items": [
        {"id": "li_1", "item": {"id": "action_sku"}, "quantity": 1}
      ],
      "actions": {
        "com.example.age_attestation": [{"description": "Confirm buyer is 21+"}]
      },
    }
    after_cart = {
      "id": "cart_1",
      "line_items": [
        {"id": "li_1", "item": {"id": "action_sku"}, "quantity": 1},
        {"id": "li_2", "item": {"id": "bouquet_roses"}, "quantity": 2},
      ],
      "actions": {
        "com.example.age_attestation": [{"description": "Confirm buyer is 21+"}]
      },
    }
    expected_bag = [("action_sku", 1), ("bouquet_roses", 2)]
    self.assertEqual(
      base.cart_action_non_blocking_problems(
        before_cart, after_cart, expected_bag=expected_bag
      ),
      [],
    )
    blocked = {
      **before_cart,
      "messages": [{"type": "error", "content": "Action required"}],
    }
    problems = base.cart_action_non_blocking_problems(
      before_cart, blocked, expected_bag=expected_bag
    )
    self.assertTrue(any("CART-0010" in p for p in problems))

  def test_embedded_service_binding_helpers(self) -> None:
    """Embedded transport detection and `config.delegate` validation."""
    self.assertFalse(
      base.advertises_embedded_shopping(_profile(embedded=False))
    )
    self.assertTrue(base.advertises_embedded_shopping(_profile(embedded=True)))
    valid_cart = {
      "id": "cart_1",
      "ucp": {
        "version": "2026-08-25",
        "services": {
          "dev.ucp.shopping": [
            {
              "version": "2026-08-25",
              "transport": "embedded",
              "config": {"delegate": ["payment.credential"]},
            }
          ]
        },
      },
    }
    self.assertEqual(
      base.embedded_service_binding_problems(valid_cart, rule_id="CART-0030"),
      [],
    )
    missing_delegate = {
      "id": "cart_1",
      "ucp": {
        "version": "2026-08-25",
        "services": {
          "dev.ucp.shopping": [
            {
              "version": "2026-08-25",
              "transport": "embedded",
              "config": {},
            }
          ]
        },
      },
    }
    problems = base.embedded_service_binding_problems(
      missing_delegate, rule_id="CART-0030"
    )
    self.assertTrue(any("config.delegate" in p for p in problems))
    self.assertTrue(any("CART-0030" in p for p in problems))


class CartSuiteTestsTest(unittest.TestCase):
  """Drive every CartTest method offline against scripted stores."""

  def test_conversion_line_items_passes_and_catches_payload_override(
    self,
  ) -> None:
    """CART-0003/0004 pass on cart contents and fail on payload override."""
    for split in (False, True):
      with self.subTest(split=split):
        store = _CartStore(split_and_expand_bundle=split)
        test = _wired_cart_test(
          "test_conversion_uses_cart_contents_over_payload", store
        )
        test.test_conversion_uses_cart_contents_over_payload()

    bad = _CartStore(use_payload_lines=True)
    test = _wired_cart_test(
      "test_conversion_uses_cart_contents_over_payload", bad
    )
    message = failure(test.test_conversion_uses_cart_contents_over_payload)
    self.assertIn("must come from the cart", message)

  def test_conversion_buyer_pass_skip_and_fail(self) -> None:
    """CART-0003/0004 buyer check passes, skips if unstored, or fails."""
    test = _wired_cart_test(
      "test_conversion_uses_cart_buyer_over_payload", _CartStore()
    )
    test.test_conversion_uses_cart_buyer_over_payload()

    no_buyer = _wired_cart_test(
      "test_conversion_uses_cart_buyer_over_payload",
      _CartStore(keep_cart_buyer=False),
    )
    category, _ = skipped(no_buyer.test_conversion_uses_cart_buyer_over_payload)
    self.assertEqual(category, NOT_EXERCISED)

    wrong_buyer = _wired_cart_test(
      "test_conversion_uses_cart_buyer_over_payload",
      _CartStore(use_payload_buyer=True),
    )
    message = failure(wrong_buyer.test_conversion_uses_cart_buyer_over_payload)
    self.assertIn("checkout's buyer must be the cart's", message)

  def test_second_conversion_idempotency_and_fresh_keys(self) -> None:
    """CART-0005 passes on reused id with distinct keys and fails on new id."""
    store = _CartStore()
    test = _wired_cart_test(
      "test_second_conversion_returns_the_existing_checkout", store
    )
    test.test_second_conversion_returns_the_existing_checkout()
    converts = [
      r for r in store.requests if r.url.path.endswith("/checkout-sessions")
    ]
    self.assertEqual(len(converts), 2)
    self.assertNotEqual(
      converts[0].headers["idempotency-key"],
      converts[1].headers["idempotency-key"],
    )
    self.assertEqual(json.loads(converts[0].content)["line_items"], [])

    non_idempotent = _wired_cart_test(
      "test_second_conversion_returns_the_existing_checkout",
      _CartStore(idempotent_convert=False),
    )
    message = failure(
      non_idempotent.test_second_conversion_returns_the_existing_checkout
    )
    self.assertIn("must return the existing checkout", message)

  def test_cart_action_non_blocking_pass_skip_and_fail(self) -> None:
    """CART-0010 skips without trigger, passes on update, fails when blocked."""
    no_trigger = _wired_cart_test(
      "test_outstanding_action_does_not_block_unrelated_cart_update",
      _CartStore(),
    )
    self.assertEqual(
      skipped(
        no_trigger.test_outstanding_action_does_not_block_unrelated_cart_update
      ),
      (NO_TRIGGER, "action_item_sku"),
    )

    ok = _wired_cart_test(
      "test_outstanding_action_does_not_block_unrelated_cart_update",
      _CartStore(),
      fixtures={"action_item_sku": "warranty_sku"},
    )
    ok.test_outstanding_action_does_not_block_unrelated_cart_update()

    blocked = _wired_cart_test(
      "test_outstanding_action_does_not_block_unrelated_cart_update",
      _CartStore(block_action_update=True),
      fixtures={"action_item_sku": "warranty_sku"},
    )
    message = failure(
      blocked.test_outstanding_action_does_not_block_unrelated_cart_update
    )
    self.assertIn("CART-0010", message)

  def test_cancel_returns_cart_state_before_deletion(self) -> None:
    """CART-0025 compares full state to Get Cart and catches tampering."""
    ok = _wired_cart_test(
      "test_cancel_returns_the_cart_state_before_deletion", _CartStore()
    )
    ok.test_cancel_returns_the_cart_state_before_deletion()

    tampered = _wired_cart_test(
      "test_cancel_returns_the_cart_state_before_deletion",
      _CartStore(cancel_tamper=True),
    )
    message = failure(
      tampered.test_cancel_returns_the_cart_state_before_deletion
    )
    self.assertIn("differences from the cart read just before", message)
    self.assertIn("Get Cart", message)

  def test_discount_continuity_pass_skip_and_fail(self) -> None:
    """DISCOUNT-0003 checks extends, cart application, and carried code."""
    both_ext = _profile(
      discount_extends=["dev.ucp.shopping.cart", "dev.ucp.shopping.checkout"]
    )
    for mode in ("applied", "codes", "rejected"):
      with self.subTest(mode=mode):
        ok = _wired_cart_test(
          "test_cart_discount_codes_carry_forward_to_checkout",
          _CartStore(carry_discount_mode=mode),
          profile=both_ext,
        )
        ok.test_cart_discount_codes_carry_forward_to_checkout()

    # An automatic discount total without naming the code must fail.
    auto_only = _wired_cart_test(
      "test_cart_discount_codes_carry_forward_to_checkout",
      _CartStore(carry_discount_mode="auto_total_only"),
      profile=both_ext,
    )
    message = failure(
      auto_only.test_cart_discount_codes_carry_forward_to_checkout
    )
    self.assertIn("absent from the checkout", message)

    # Discount not extending cart skips as CAPABILITY.
    checkout_only = _profile(discount_extends=["dev.ucp.shopping.checkout"])
    no_ext = _wired_cart_test(
      "test_cart_discount_codes_carry_forward_to_checkout",
      _CartStore(),
      profile=checkout_only,
    )
    category, _ = skipped(
      no_ext.test_cart_discount_codes_carry_forward_to_checkout
    )
    self.assertEqual(category, CAPABILITY)

    # Code not applied to cart skips as NOT_EXERCISED.
    not_applied = _wired_cart_test(
      "test_cart_discount_codes_carry_forward_to_checkout",
      _CartStore(apply_discount_on_cart=False),
      profile=both_ext,
    )
    category, _ = skipped(
      not_applied.test_cart_discount_codes_carry_forward_to_checkout
    )
    self.assertEqual(category, NOT_EXERCISED)

  def test_embedded_cart_response_pass_skip_and_fail(self) -> None:
    """CART-0030 skips on REST-only, passes with delegate, fails without."""
    rest_only = _wired_cart_test(
      "test_embedded_cart_response_includes_config_delegate",
      _CartStore(),
      profile=_profile(embedded=False),
    )
    category, _ = skipped(
      rest_only.test_embedded_cart_response_includes_config_delegate
    )
    self.assertEqual(category, CAPABILITY)

    ok = _wired_cart_test(
      "test_embedded_cart_response_includes_config_delegate",
      _CartStore(embedded_delegate=["payment.credential"]),
      profile=_profile(embedded=True),
    )
    ok.test_embedded_cart_response_includes_config_delegate()

    missing = _wired_cart_test(
      "test_embedded_cart_response_includes_config_delegate",
      _CartStore(embedded_delegate=None),
      profile=_profile(embedded=True),
    )
    message = failure(
      missing.test_embedded_cart_response_includes_config_delegate
    )
    self.assertIn("CART-0030", message)


if __name__ == "__main__":
  unittest.main()
