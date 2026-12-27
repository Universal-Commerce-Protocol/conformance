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

from absl.testing import flagsaver
from framework.discovery import UcpProfile
from framework.outcomes import CAPABILITY, NO_TRIGGER, NOT_EXERCISED
import httpx
from shopping import base
from shopping.cart import cart_test
from framework.outcomes import NOT_APPLICABLE_PREFIX
from tests.strict_store import ENDPOINT, ORIGIN, _error, failure, skipped


def _profile(
  *,
  version: str = "2026-08-25",
  discount_extends: list[str] | None = None,
  embedded: bool = False,
) -> UcpProfile:
  """Build a discovery profile for cart suite unit tests."""
  services = [{"version": version, "transport": "rest"}]
  if embedded:
    services.append({"version": version, "transport": "embedded"})
  capabilities: dict[str, list[dict[str, Any]]] = {
    "dev.ucp.shopping.checkout": [{"version": version}],
    "dev.ucp.shopping.cart": [{"version": version}],
  }
  if discount_extends is not None:
    capabilities["dev.ucp.shopping.discount"] = [
      {"version": version, "extends": discount_extends}
    ]
  return UcpProfile(
    {
      "ucp": {
        "version": version,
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
    merge_payload_first_name: bool = False,
    empty_cart_lines: bool = False,
    get_cart_error_envelope: bool = False,
    idempotent_convert: bool = True,
    first_checkout_status: str | None = "incomplete",
    cancel_tamper: bool = False,
    apply_discount_on_cart: bool = True,
    carry_discount_mode: str = "applied",
    action_sku: str | None = "warranty_sku",
    block_action_update: bool = False,
    embedded_delegate: list[str] | None = None,
    embedded_without_delegate: bool = False,
    by_reference: str | None = None,
  ) -> None:
    self.use_payload_lines = use_payload_lines
    self.split_and_expand_bundle = split_and_expand_bundle
    self.keep_cart_buyer = keep_cart_buyer
    self.use_payload_buyer = use_payload_buyer
    self.merge_payload_first_name = merge_payload_first_name
    self.empty_cart_lines = empty_cart_lines
    self.get_cart_error_envelope = get_cart_error_envelope
    self.idempotent_convert = idempotent_convert
    self.first_checkout_status = first_checkout_status
    self.cancel_tamper = cancel_tamper
    self.apply_discount_on_cart = apply_discount_on_cart
    self.carry_discount_mode = carry_discount_mode
    self.action_sku = action_sku
    self.block_action_update = block_action_update
    self.embedded_delegate = embedded_delegate
    self.embedded_without_delegate = embedded_without_delegate
    # ucp#1052 conversion: None ignores overlap, else how state is refused.
    self.by_reference = by_reference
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
    if self.embedded_without_delegate:
      ucp["services"] = {
        "dev.ucp.shopping": [
          {"version": "2026-08-25", "transport": "embedded", "config": {}}
        ]
      }
    elif self.embedded_delegate is not None:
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
        if self.get_cart_error_envelope:
          return httpx.Response(
            200,
            json={
              "ucp": {"version": "2026-08-25", "status": "error"},
              "messages": [{"type": "error", "content": "unavailable"}],
            },
          )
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
    lines = (
      []
      if self.empty_cart_lines
      else self._build_lines(body.get("line_items") or [])
    )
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
    refused = [k for k in ("line_items", "buyer", "context") if k in body]
    if self.by_reference == "reject_extras":
      refused += [k for k in ("signals", "attribution") if k in body]
    mode = self.by_reference if refused else None
    if mode in ("reject", "reject_extras"):
      return httpx.Response(
        400, json={"detail": f"{refused[0]} is not allowed with cart_id"}
      )
    if mode == "reject_in_band":
      return httpx.Response(
        200,
        json={
          "ucp": {"version": "2026-08-25", "status": "error"},
          "messages": [
            _error("invalid", f"$.{refused[0]}", "not allowed with cart_id")
          ],
        },
      )
    if self.idempotent_convert and cart_id in self.cart_checkouts:
      return httpx.Response(
        200, json=copy.deepcopy(self.cart_checkouts[cart_id])
      )
    cart = self.carts[cart_id]
    payload_wins = self.use_payload_lines or mode == "create_then_reject"
    if payload_wins and body.get("line_items"):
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
    if (self.use_payload_buyer or mode == "create_then_reject") and body.get(
      "buyer"
    ):
      checkout["buyer"] = dict(body["buyer"])
    elif (
      self.merge_payload_first_name and cart.get("buyer") and body.get("buyer")
    ):
      merged = dict(cart["buyer"])
      merged["first_name"] = body["buyer"]["first_name"]
      checkout["buyer"] = merged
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
    if mode == "create_then_reject":
      return httpx.Response(400, json={"detail": f"{refused[0]} not allowed"})
    if mode == "reject_with_checkout":
      view = copy.deepcopy(checkout)
      view["messages"] = [_error("invalid", f"$.{refused[0]}", "not allowed")]
      return httpx.Response(200, json=view)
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
    self.assertFalse(
      cart_test._discount_applied(
        {
          "discounts": {
            "codes": ["SAVE10"],
            "applied": [{"title": "Storewide 10%", "amount": 100}],
          },
          "totals": [{"type": "discount", "amount": -100}],
        },
        "SAVE10",
      )
    )
    self.assertFalse(
      cart_test._discount_applied(
        {
          "discounts": {"codes": ["SAVE10"]},
          "totals": [{"type": "discount", "amount": -100}],
          "messages": [{"type": "warning", "code": "discount_code_invalid"}],
        },
        "SAVE10",
      )
    )
    self.assertFalse(cart_test._discount_applied({"discounts": "bad"}, "SAVE"))
    self.assertFalse(cart_test._names_code({"discounts": ["bad"]}, "SAVE"))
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
    self.assertTrue(
      cart_test._message_names_code(
        {
          "messages": [
            {
              "type": "warning",
              "code": "discount_code_expired",
              "content": "This promotion has ended",
            }
          ]
        },
        "SAVE10",
      )
    )
    self.assertFalse(
      cart_test._message_names_code(
        {"messages": [{"type": "info", "content": "Save on shipping"}]},
        "SAVE",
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
    self.assertTrue(
      base.outstanding_actions_problems(
        {
          "id": "cart_1",
          "actions": {"com.example.missing_id": [{"description": "No id"}]},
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
        "com.example.age_attestation": [
          {"id": "act_1", "description": "Confirm buyer is 21+"}
        ]
      },
    }
    after_cart = {
      "id": "cart_1",
      "line_items": [
        {"id": "li_1", "item": {"id": "action_sku"}, "quantity": 1},
        {"id": "li_2", "item": {"id": "bouquet_roses"}, "quantity": 1},
      ],
      "actions": {
        "com.example.age_attestation": [
          {"id": "act_1", "description": "Confirm buyer is 21+"}
        ]
      },
    }
    expected_bag = [("action_sku", 1), ("bouquet_roses", 1)]
    self.assertEqual(
      base.cart_action_non_blocking_problems(
        before_cart, after_cart, expected_bag=expected_bag
      ),
      [],
    )
    # A pre-existing recoverable error carried forward while the update applied
    # must not false-positive.
    preexisting = {"type": "error", "code": "needs_attestation"}
    self.assertEqual(
      base.cart_action_non_blocking_problems(
        {**before_cart, "messages": [preexisting]},
        {**after_cart, "messages": [preexisting]},
        expected_bag=expected_bag,
      ),
      [],
    )
    # An explicit ucp.status='error' fails even if line_items match.
    status_err = base.cart_action_non_blocking_problems(
      before_cart,
      {**after_cart, "ucp": {"version": "2026-08-25", "status": "error"}},
      expected_bag=expected_bag,
    )
    self.assertTrue(any("ucp.status" in p for p in status_err))
    blocked = {
      **before_cart,
      "messages": [{"type": "error", "content": "Action required"}],
    }
    problems = base.cart_action_non_blocking_problems(
      before_cart, blocked, expected_bag=expected_bag
    )
    self.assertTrue(any("CART-0010" in p for p in problems))

  def test_update_and_cancel_cart_payload_shapes(self) -> None:
    """update_cart omits `id` on 2026-08-25+ and cancel_cart sends `{}`."""
    for version, expect_id in (("2026-04-08", True), ("2026-08-25", False)):
      with self.subTest(version=version):
        store = _CartStore()
        test = _wired_cart_test(
          "test_cancel_returns_the_cart_state_before_deletion",
          store,
          profile=_profile(version=version),
        )
        cart = test.create_cart()
        resp = test.update_cart(
          cart["id"],
          line_items=[{"item": {"id": "bouquet_roses"}, "quantity": 2}],
        )
        self.assertEqual(resp.status_code, 200)
        put_req = next(r for r in store.requests if r.method == "PUT")
        put_body = json.loads(put_req.content)
        self.assertEqual("id" in put_body, expect_id)
        cancel_resp = test.cancel_cart(cart["id"])
        self.assertEqual(cancel_resp.status_code, 200)
        cancel_req = store.requests[-1]
        self.assertEqual(json.loads(cancel_req.content), {})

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

    empty = _wired_cart_test(
      "test_conversion_uses_cart_contents_over_payload",
      _CartStore(empty_cart_lines=True),
    )
    self.assertIn(
      "non-empty line_items",
      failure(empty.test_conversion_uses_cart_contents_over_payload),
    )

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
    self.assertIn("must be the cart's", message)

    partial_merge = _wired_cart_test(
      "test_conversion_uses_cart_buyer_over_payload",
      _CartStore(merge_payload_first_name=True),
    )
    self.assertIn(
      "buyer.first_name",
      failure(partial_merge.test_conversion_uses_cart_buyer_over_payload),
    )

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

    no_status = _wired_cart_test(
      "test_second_conversion_returns_the_existing_checkout",
      _CartStore(first_checkout_status=None),
    )
    self.assertIn(
      "must return a checkout with a status",
      failure(no_status.test_second_conversion_returns_the_existing_checkout),
    )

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

    same_sku = _wired_cart_test(
      "test_outstanding_action_does_not_block_unrelated_cart_update",
      _CartStore(),
      fixtures={"action_item_sku": "bouquet_roses"},
    )
    self.assertEqual(
      skipped(
        same_sku.test_outstanding_action_does_not_block_unrelated_cart_update
      ),
      (NO_TRIGGER, "action_item_sku distinct from valid_item.sku"),
    )

    # Under the default agent profile, omitting actions skips as NOT_EXERCISED;
    # with an explicit --agent_profile_url, omitting actions fails.
    no_actions_default = _wired_cart_test(
      "test_outstanding_action_does_not_block_unrelated_cart_update",
      _CartStore(action_sku=None),
      fixtures={"action_item_sku": "warranty_sku"},
    )
    with flagsaver.flagsaver(agent_profile_url=""):
      category, _ = skipped(
        no_actions_default.test_outstanding_action_does_not_block_unrelated_cart_update
      )
    self.assertEqual(category, NOT_EXERCISED)

    no_actions_custom = _wired_cart_test(
      "test_outstanding_action_does_not_block_unrelated_cart_update",
      _CartStore(action_sku=None),
      fixtures={"action_item_sku": "warranty_sku"},
    )
    with flagsaver.flagsaver(
      agent_profile_url="https://agent.example/profile.json"
    ):
      self.assertIn(
        "created cart.actions",
        failure(
          no_actions_custom.test_outstanding_action_does_not_block_unrelated_cart_update
        ),
      )

    ok_store = _CartStore()
    ok = _wired_cart_test(
      "test_outstanding_action_does_not_block_unrelated_cart_update",
      ok_store,
      fixtures={"action_item_sku": "warranty_sku"},
    )
    ok.test_outstanding_action_does_not_block_unrelated_cart_update()
    put_body = json.loads(
      next(r for r in ok_store.requests if r.method == "PUT").content
    )
    self.assertEqual(
      put_body["line_items"],
      [
        {"item": {"id": "warranty_sku"}, "quantity": 1},
        {"item": {"id": "bouquet_roses"}, "quantity": 1},
      ],
    )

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

    error_get = _wired_cart_test(
      "test_cancel_returns_the_cart_state_before_deletion",
      _CartStore(get_cart_error_envelope=True),
    )
    self.assertIn(
      "Get Cart must return",
      failure(error_get.test_cancel_returns_the_cart_state_before_deletion),
    )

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

    omitted = _wired_cart_test(
      "test_embedded_cart_response_includes_config_delegate",
      _CartStore(embedded_delegate=None),
      profile=_profile(embedded=True),
    )
    category, _ = skipped(
      omitted.test_embedded_cart_response_includes_config_delegate
    )
    self.assertEqual(category, NOT_EXERCISED)

    missing_delegate = _wired_cart_test(
      "test_embedded_cart_response_includes_config_delegate",
      _CartStore(embedded_without_delegate=True),
      profile=_profile(embedded=True),
    )
    message = failure(
      missing_delegate.test_embedded_cart_response_includes_config_delegate
    )
    self.assertIn("CART-0030", message)


_REJECTS_LINES = "test_conversion_rejects_line_items_beside_cart_id"
_REJECTS_BUYER = "test_conversion_rejects_buyer_beside_cart_id"
_ACCEPTS_EXTRAS = (
  "test_conversion_accepts_signals_and_attribution_beside_cart_id"
)
_IGNORES_LINES = "test_conversion_uses_cart_contents_over_payload"
_IGNORES_BUYER = "test_conversion_uses_cart_buyer_over_payload"
_AFTER_1052 = "2027-01-07"  # any release date after 2026-08-25


class ConversionByReferenceTest(unittest.TestCase):
  """Tests for the ucp#1052 conversion checks and their version gate."""

  def run_on(self, method, store, version=_AFTER_1052):
    """Return the suite test method, wired to the store."""
    case = _wired_cart_test(method, store, profile=_profile(version=version))
    return getattr(case, method)

  def conversions(self, store):
    """Return the Create Checkout bodies the store received."""
    return [
      json.loads(r.content)
      for r in store.requests
      if r.url.path.endswith("/checkout-sessions")
    ]

  def test_helper_sends_cart_id_alone_after_1052(self):
    """Test the conversion body on each side of the gate."""
    new = _CartStore(by_reference="reject")
    self.run_on("test_second_conversion_returns_the_existing_checkout", new)()
    self.assertTrue(all(set(b) == {"cart_id"} for b in self.conversions(new)))
    old = _CartStore()
    self.run_on(
      "test_second_conversion_returns_the_existing_checkout", old, "2026-08-25"
    )()
    self.assertTrue(
      all(b.get("line_items") == [] for b in self.conversions(old))
    )

  def test_conforming_stores_pass(self):
    """Test a store that refuses over 4xx or in band passes every check."""
    for mode in ("reject", "reject_in_band"):
      for method in (_REJECTS_LINES, _REJECTS_BUYER, _ACCEPTS_EXTRAS):
        with self.subTest(mode=mode, method=method):
          self.run_on(method, _CartStore(by_reference=mode))()

  def test_faults_fail(self):
    """Test each way to break the rule fails its check."""
    for method, mode, message in (
      (_REJECTS_LINES, None, "refusal"),
      (_REJECTS_BUYER, None, "refusal"),
      (_REJECTS_LINES, "reject_with_checkout", "must not create a checkout"),
      (_REJECTS_BUYER, "reject_with_checkout", "must not create a checkout"),
      (_REJECTS_LINES, "create_then_reject", "must hold the cart's lines"),
      (_REJECTS_BUYER, "create_then_reject", "buyer reached the checkout"),
      (_ACCEPTS_EXTRAS, "reject_extras", "400"),
    ):
      with self.subTest(method=method, mode=mode):
        self.assertIn(
          message, failure(self.run_on(method, _CartStore(by_reference=mode)))
        )

  def test_new_checks_send_cart_id_alone_on_any_server(self):
    """Test the checks pass a conforming store with gating off or no profile."""
    for method in (_REJECTS_LINES, _REJECTS_BUYER, _ACCEPTS_EXTRAS):
      with self.subTest(method=method, profile="unknown"):
        store = _CartStore(by_reference="reject")
        getattr(_wired_cart_test(method, store), method)()
      with (
        self.subTest(method=method, version="2026-08-25"),
        flagsaver.flagsaver(version_gating="off"),
      ):
        # The store refuses `"line_items": []`, as the reference store does.
        self.run_on(method, _CartStore(by_reference="reject"), "2026-08-25")()

  def test_version_gate(self):
    """Test each side's checks skip on the other side, unless gating is off."""
    for method, version in (
      (_REJECTS_LINES, "2026-08-25"),
      (_REJECTS_BUYER, "2026-08-25"),
      (_ACCEPTS_EXTRAS, "2026-08-25"),
      (_IGNORES_LINES, _AFTER_1052),
      (_IGNORES_BUYER, _AFTER_1052),
    ):
      with (
        self.subTest(method=method),
        self.assertRaisesRegex(unittest.SkipTest, NOT_APPLICABLE_PREFIX),
      ):
        self.run_on(method, _CartStore(), version)()
    with flagsaver.flagsaver(version_gating="off"):
      self.run_on(_IGNORES_LINES, _CartStore())()
      self.assertIn(
        "refusal",
        failure(self.run_on(_REJECTS_LINES, _CartStore(), "2026-08-25")),
      )


if __name__ == "__main__":
  unittest.main()
