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
import unittest.mock

from absl.testing import flagsaver
from framework.discovery import UcpProfile
from framework.outcomes import CAPABILITY, NO_TRIGGER, NOT_EXERCISED
import httpx
from shopping import base
from shopping.cart import cart_test
from tests.strict_store import ENDPOINT, ORIGIN, failure, skipped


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
    return httpx.Response(201, json=copy.deepcopy(checkout))


def _wired_cart_test(
  method: str,
  store: _CartStore,
  *,
  profile: UcpProfile | None = None,
  fixtures: dict[str, Any] | None = None,
  config: dict[str, Any] | None = None,
) -> cart_test.CartTest:
  """Return a CartTest wired to `_CartStore` without network I/O."""
  test = cart_test.CartTest(method)
  test.client = store.client()
  test._shopping_service_endpoint = ENDPOINT
  test.conformance_config = dict(config or {})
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


class _RulesCartStore(_CartStore):
  """Configurable cart server exercising referenced Checkout/Overview rules."""

  def __init__(
    self,
    *,
    currency: str = "USD",
    drop_total_entry: bool = False,
    ignore_line_quantity: bool = False,
    bad_update_totals: bool = False,
    append_on_update: bool = False,
    missing_ucp_version: bool = False,
    error_status_on_success: bool = False,
    unknown_cart_mode: str = "404",
    out_of_stock_mode: str = "200_resourceless",
    unknown_item_mode: str = "404",
    invalid_request_mode: str = "422",
    quantity_unit_mode: str = "200_recoverable",
    idempotency_conflict_mode: str = "409",
    version_unsupported_mode: str = "422",
  ) -> None:
    super().__init__()
    self.currency = currency
    self.drop_total_entry = drop_total_entry
    self.ignore_line_quantity = ignore_line_quantity
    self.bad_update_totals = bad_update_totals
    self.append_on_update = append_on_update
    self.missing_ucp_version = missing_ucp_version
    self.error_status_on_success = error_status_on_success
    self.unknown_cart_mode = unknown_cart_mode
    self.out_of_stock_mode = out_of_stock_mode
    self.unknown_item_mode = unknown_item_mode
    self.invalid_request_mode = invalid_request_mode
    self.quantity_unit_mode = quantity_unit_mode
    self.idempotency_conflict_mode = idempotency_conflict_mode
    self.version_unsupported_mode = version_unsupported_mode
    self._idem: dict[tuple[str, str], tuple[str, int, dict[str, Any]]] = {}

  def _ucp_envelope(self) -> dict[str, Any]:
    ucp: dict[str, Any] = {}
    if not self.missing_ucp_version:
      ucp["version"] = "2026-08-25"
    if self.error_status_on_success:
      ucp["status"] = "error"
    return ucp

  def _build_lines(self, raw_lines: list[dict[str, Any]]) -> list[dict]:
    built = []
    for line in raw_lines:
      sku = line["item"]["id"]
      qty = line["quantity"]
      amount = 1000 if self.ignore_line_quantity else 1000 * qty
      built.append(
        {
          "id": line.get("id") or self._next_id("li"),
          "item": {"id": sku, "title": sku, "price": 1000},
          "quantity": qty,
          "totals": [
            {"type": "subtotal", "amount": amount},
            {"type": "total", "amount": amount},
          ],
        }
      )
    return built

  def _totals_for(
    self, lines: list[dict[str, Any]], discount: int = 0
  ) -> list[dict[str, Any]]:
    subtotal = sum(1000 * li["quantity"] for li in lines)
    totals: list[dict[str, Any]] = [{"type": "subtotal", "amount": subtotal}]
    if discount:
      totals.append({"type": "discount", "amount": -discount})
    if not self.drop_total_entry:
      totals.append({"type": "total", "amount": subtotal - discount})
    return totals

  def _error_response(
    self,
    *,
    code: str,
    content: str,
    severity: str = "unrecoverable",
    path: str | None = None,
    leak_resource: bool = False,
  ) -> dict[str, Any]:
    msg: dict[str, Any] = {
      "type": "error",
      "code": code,
      "content": content,
      "severity": severity,
    }
    if path:
      msg["path"] = path
    body: dict[str, Any] = {
      "ucp": {"version": "2026-08-25", "status": "error"},
      "messages": [msg],
    }
    if leak_resource:
      body["id"] = "cart_leaked"
      body["line_items"] = []
    return body

  def handle(self, request: httpx.Request) -> httpx.Response:
    """Route cart requests with idempotency, version, and validation checks."""
    self.requests.append(request)
    prefix = httpx.URL(ENDPOINT).path
    route = request.url.path[len(prefix) :].strip("/").split("/")
    raw_body = request.content.decode("utf-8") if request.content else ""
    body = json.loads(raw_body) if raw_body else {}

    agent_hdr = request.headers.get("ucp-agent", "")
    if "unsupported" in agent_hdr and route == ["carts"]:
      if self.version_unsupported_mode == "422":
        return httpx.Response(
          422,
          json={
            "code": "version_unsupported",
            "content": "Protocol version 2099-01-01 is not supported",
          },
        )
      if self.version_unsupported_mode == "200_error":
        return httpx.Response(
          200,
          json=self._error_response(
            code="version_unsupported",
            content="Protocol version 2099-01-01 is not supported",
          ),
        )

    idem_key = request.headers.get("idempotency-key")
    if idem_key and request.method in ("POST", "PUT"):
      cache_key = (request.method, f"{request.url.path}:{idem_key}")
      if cache_key in self._idem:
        prev_body, prev_status, prev_json = self._idem[cache_key]
        if prev_body == raw_body:
          return httpx.Response(prev_status, json=copy.deepcopy(prev_json))
        if self.idempotency_conflict_mode == "409":
          return httpx.Response(
            409,
            json={
              "code": "idempotency_conflict",
              "content": "Idempotency-Key reused with a different body",
            },
          )

    if route == ["carts"] and request.method == "POST":
      resp = self._handle_create(body)
    elif len(route) == 2 and route[0] == "carts":
      cart = self.carts.get(route[1])
      if cart is None and request.method == "GET":
        return self._handle_unknown_get(route[1])
      if cart is None:
        return httpx.Response(404, json={"detail": "not found"})
      if request.method == "GET":
        return httpx.Response(200, json=copy.deepcopy(cart))
      if request.method == "PUT":
        resp = self._handle_update(cart, body)
      else:
        return httpx.Response(405)
    else:
      return super().handle(request)

    if (
      idem_key and request.method in ("POST", "PUT") and resp.status_code < 400
    ):
      cache_key = (request.method, f"{request.url.path}:{idem_key}")
      self._idem[cache_key] = (raw_body, resp.status_code, resp.json())
    return resp

  def _handle_unknown_get(self, cart_id: str) -> httpx.Response:
    if self.unknown_cart_mode == "404":
      return httpx.Response(
        404, json={"code": "not_found", "content": f"Cart {cart_id} not found"}
      )
    if self.unknown_cart_mode == "200_not_found":
      return httpx.Response(
        200,
        json=self._error_response(
          code="not_found", content=f"Cart {cart_id} not found"
        ),
      )
    if self.unknown_cart_mode == "200_leaks_resource":
      return httpx.Response(
        200,
        json=self._error_response(
          code="not_found",
          content=f"Cart {cart_id} not found",
          leak_resource=True,
        ),
      )
    if self.unknown_cart_mode == "200_wrong_code":
      return httpx.Response(
        200,
        json=self._error_response(
          code="other_error", content=f"Cart {cart_id} not found"
        ),
      )
    return httpx.Response(
      200,
      json={
        "ucp": self._ucp_envelope(),
        "id": cart_id,
        "currency": self.currency,
        "line_items": [],
        "totals": [
          {"type": "subtotal", "amount": 0},
          {"type": "total", "amount": 0},
        ],
      },
    )

  def _handle_create(self, body: dict[str, Any]) -> httpx.Response:
    raw_lines = body.get("line_items") or []
    for line in raw_lines:
      sku = (line.get("item") or {}).get("id")
      qty = line.get("quantity", 1)
      if qty <= 0 and self.invalid_request_mode != "accept":
        if self.invalid_request_mode == "422":
          return httpx.Response(
            422,
            json={
              "code": "invalid_parameter",
              "content": "quantity must be >= 1",
            },
          )
        return httpx.Response(
          200,
          json=self._error_response(
            code="invalid_parameter",
            content="quantity must be >= 1",
            path="$.line_items[0].quantity",
          ),
        )
      if sku == "gardenias" and self.out_of_stock_mode != "accept":
        if self.out_of_stock_mode == "400":
          return httpx.Response(
            400,
            json={"code": "out_of_stock", "content": "Item out of stock"},
          )
        if self.out_of_stock_mode in ("200_resource", "200_resource_warning"):
          cart_id = self._next_id("cart")
          msg: dict[str, Any] = {
            "type": (
              "warning"
              if self.out_of_stock_mode == "200_resource_warning"
              else "error"
            ),
            "code": "out_of_stock",
            "content": "Item out of stock",
            "path": "$.line_items[0]",
          }
          if msg["type"] == "error":
            msg["severity"] = "recoverable"
          return httpx.Response(
            200,
            json={
              "ucp": self._ucp_envelope(),
              "id": cart_id,
              "currency": self.currency,
              "line_items": [],
              "totals": [
                {"type": "subtotal", "amount": 0},
                {"type": "total", "amount": 0},
              ],
              "messages": [msg],
            },
          )
        return httpx.Response(
          200,
          json=self._error_response(
            code="out_of_stock",
            content="Item out of stock",
            path="$.line_items[0]",
            leak_resource=(self.out_of_stock_mode == "200_leaks_resource"),
          ),
        )
      if sku == "pink_wumpus" and self.unknown_item_mode != "accept":
        if self.unknown_item_mode == "404":
          return httpx.Response(
            404,
            json={"code": "not_found", "content": "Unknown catalog item"},
          )
        return httpx.Response(
          200,
          json=self._error_response(
            code="not_found",
            content="Unknown catalog item",
            path="$.line_items[0]",
          ),
        )
      qu = (line.get("item") or {}).get("quantity_unit")
      if (
        isinstance(qu, dict)
        and qu.get("unit") not in (None, "C62")
        and self.quantity_unit_mode != "accept"
      ):
        if self.quantity_unit_mode == "400":
          return httpx.Response(
            400,
            json={
              "code": "quantity_unit_mismatch",
              "content": "quantity_unit does not match sale basis",
            },
          )
        if self.quantity_unit_mode in (
          "200_convert",
          "200_convert_custom_code",
        ):
          cart_id = self._next_id("cart")
          lines = self._build_lines(raw_lines)
          warn_code = (
            "unit_converted"
            if self.quantity_unit_mode == "200_convert_custom_code"
            else "quantity_unit_converted"
          )
          return httpx.Response(
            201,
            json={
              "ucp": self._ucp_envelope(),
              "id": cart_id,
              "currency": self.currency,
              "line_items": lines,
              "totals": self._totals_for(lines),
              "messages": [
                {
                  "type": "warning",
                  "code": warn_code,
                  "content": "Converted quantity_unit to authoritative basis",
                  "path": "$.line_items[0].item.quantity_unit",
                }
              ],
            },
          )
        if self.quantity_unit_mode == "200_resource_unrecoverable":
          cart_id = self._next_id("cart")
          lines = self._build_lines(raw_lines)
          return httpx.Response(
            200,
            json={
              "ucp": self._ucp_envelope(),
              "id": cart_id,
              "currency": self.currency,
              "line_items": lines,
              "totals": self._totals_for(lines),
              "messages": [
                {
                  "type": "error",
                  "code": "quantity_unit_mismatch",
                  "content": "quantity_unit does not match sale basis",
                  "severity": "unrecoverable",
                  "path": "$.line_items[0].item.quantity_unit",
                }
              ],
            },
          )
        if self.quantity_unit_mode == "200_echoes_unit":
          cart_id = self._next_id("cart")
          lines = self._build_lines(raw_lines)
          lines[0]["item"]["quantity_unit"] = dict(qu)
          return httpx.Response(
            200,
            json={
              "ucp": self._ucp_envelope(),
              "id": cart_id,
              "currency": self.currency,
              "line_items": lines,
              "totals": self._totals_for(lines),
              "messages": [
                {
                  "type": "error",
                  "code": "quantity_unit_mismatch",
                  "content": "quantity_unit mismatch",
                  "severity": "recoverable",
                  "path": "$.line_items[0]",
                }
              ],
            },
          )
        sev = (
          "unrecoverable"
          if self.quantity_unit_mode == "200_unrecoverable"
          else "recoverable"
        )
        return httpx.Response(
          200,
          json=self._error_response(
            code="quantity_unit_mismatch",
            content="quantity_unit does not match sale basis",
            severity=sev,
            path="$.line_items[0].item.quantity_unit",
          ),
        )

    cart_id = self._next_id("cart")
    lines = self._build_lines(raw_lines)
    cart: dict[str, Any] = {
      "ucp": self._ucp_envelope(),
      "id": cart_id,
      "currency": self.currency,
      "line_items": lines,
      "totals": self._totals_for(lines),
    }
    self.carts[cart_id] = cart
    return httpx.Response(201, json=copy.deepcopy(cart))

  def _handle_update(
    self, cart: dict[str, Any], body: dict[str, Any]
  ) -> httpx.Response:
    new_lines = self._build_lines(body.get("line_items") or [])
    if self.append_on_update:
      cart["line_items"] = list(cart["line_items"]) + new_lines
    else:
      cart["line_items"] = new_lines
    cart["totals"] = self._totals_for(cart["line_items"])
    if self.bad_update_totals:
      cart["totals"] = [{"type": "subtotal", "amount": 9999}]
    return httpx.Response(200, json=copy.deepcopy(cart))


_DEFAULT_RULES_CONFIG = {
  "currency": "USD",
  "out_of_stock_item": {"id": "gardenias", "title": "Gardenias"},
  "non_existent_item": {"id": "pink_wumpus", "title": "Pink Wumpus"},
}


class CartReferencedRulesHelpersTest(unittest.TestCase):
  """Unit tests for cart_totals_problems, cart_envelope_problems, etc."""

  def test_cart_totals_problems_valid_and_mutants(self) -> None:
    """cart_totals_problems passes valid carts and catches each mutant."""
    valid = {
      "currency": "USD",
      "line_items": [
        {
          "id": "li_1",
          "item": {"id": "bouquet_roses", "price": 3500},
          "quantity": 2,
          "totals": [
            {"type": "subtotal", "amount": 7000},
            {"type": "total", "amount": 7000},
          ],
        }
      ],
      "totals": [
        {"type": "subtotal", "amount": 7000},
        {"type": "discount", "amount": -500},
        {"type": "total", "amount": 6500},
      ],
    }
    self.assertEqual(
      cart_test.cart_totals_problems(valid, expected_currency="USD"), []
    )

    no_total = copy.deepcopy(valid)
    no_total["totals"] = [{"type": "subtotal", "amount": 7000}]
    self.assertTrue(
      any(
        "exactly one 'total'" in p
        for p in cart_test.cart_totals_problems(no_total)
      )
    )

    wrong_currency = copy.deepcopy(valid)
    wrong_currency["currency"] = "EUR"
    self.assertTrue(
      any(
        "currency mismatch" in p
        for p in cart_test.cart_totals_problems(
          wrong_currency, expected_currency="USD"
        )
      )
    )

    bad_line_qty = copy.deepcopy(valid)
    bad_line_qty["line_items"][0]["totals"] = [
      {"type": "subtotal", "amount": 3500},
      {"type": "total", "amount": 3500},
    ]
    self.assertTrue(
      any(
        "expected price (3500) * quantity (2)" in p
        for p in cart_test.cart_totals_problems(bad_line_qty)
      )
    )
    self.assertEqual(
      cart_test.cart_totals_problems(bad_line_qty, check_line_pricing=False),
      [],
    )

    empty_line_totals = copy.deepcopy(valid)
    empty_line_totals["line_items"][0]["totals"] = []
    self.assertEqual(cart_test.cart_totals_problems(empty_line_totals), [])

    bad_line_custom = copy.deepcopy(valid)
    bad_line_custom["line_items"][0]["totals"].append(
      {"type": "handling_custom", "amount": 100}
    )
    self.assertTrue(
      any(
        "cart.line_items[0].totals:" in p
        for p in cart_test.cart_totals_problems(bad_line_custom)
      )
    )

  def test_cart_envelope_and_resourceless_error_problems(self) -> None:
    """Envelope helpers catch missing version, error status, and leaks."""
    self.assertEqual(
      cart_test.cart_envelope_problems({"ucp": {"version": "2026-08-25"}}),
      [],
    )
    bad_env = cart_test.cart_envelope_problems({"ucp": {"status": "error"}})
    self.assertTrue(any("ucp.version" in p for p in bad_env))
    self.assertTrue(any("ucp.status" in p for p in bad_env))
    self.assertEqual(
      cart_test.resourceless_error_problems(
        {"ucp": {"version": "2026-08-25", "status": "error"}, "messages": []}
      ),
      [],
    )
    leaked = cart_test.resourceless_error_problems(
      {
        "ucp": {"version": "2026-08-25", "status": "error"},
        "id": "cart_1",
        "line_items": [],
      }
    )
    self.assertTrue(any("resource payload fields" in p for p in leaked))


class CartReferencedRulesSuiteTest(unittest.TestCase):
  """Drive the referenced Checkout/Overview cart tests against mutants."""

  def _wired(
    self,
    method: str,
    store: _RulesCartStore,
    *,
    profile: UcpProfile | None = None,
  ) -> cart_test.CartTest:
    return _wired_cart_test(
      method,
      store,
      profile=profile or _profile(),
      config=_DEFAULT_RULES_CONFIG,
    )

  def test_cart_totals_and_pricing_catches_mutants(self) -> None:
    """Totals test passes conformant server and catches all pricing mutants."""
    self._wired(
      "test_cart_totals_and_pricing_on_create_and_update", _RulesCartStore()
    ).test_cart_totals_and_pricing_on_create_and_update()

    # On 2026-04-08, per-line price * quantity is not asserted.
    self._wired(
      "test_cart_totals_and_pricing_on_create_and_update",
      _RulesCartStore(ignore_line_quantity=True),
      profile=_profile(version="2026-04-08"),
    ).test_cart_totals_and_pricing_on_create_and_update()

    for label, kwargs, expected in (
      ("no_total", {"drop_total_entry": True}, "exactly one 'total'"),
      ("ignore_qty", {"ignore_line_quantity": True}, "quantity (2)"),
      ("wrong_currency", {"currency": "EUR"}, "currency mismatch"),
      ("bad_update", {"bad_update_totals": True}, "Update Cart totals"),
    ):
      with self.subTest(mutant=label):
        test = self._wired(
          "test_cart_totals_and_pricing_on_create_and_update",
          _RulesCartStore(**kwargs),
        )
        msg = failure(test.test_cart_totals_and_pricing_on_create_and_update)
        self.assertIn(expected, msg)

  def test_update_cart_replacement_mutants(self) -> None:
    """Replacement test passes clean servers and catches appending servers."""
    self._wired(
      "test_update_cart_replaces_line_items", _RulesCartStore()
    ).test_update_cart_replaces_line_items()

    appending = self._wired(
      "test_update_cart_replaces_line_items",
      _RulesCartStore(append_on_update=True),
    )
    self.assertIn(
      "full replacement",
      failure(appending.test_update_cart_replaces_line_items),
    )

  def test_quantity_unit_mismatch_pass_and_mutants(self) -> None:
    """quantity_unit passes convert/400/recoverable and catches bad postures."""
    for mode in (
      "400",
      "200_recoverable",
      "200_unrecoverable",
      "200_convert",
      "200_convert_custom_code",
    ):
      with self.subTest(ok_mode=mode):
        self._wired(
          "test_cart_mismatching_quantity_unit_not_silently_reinterpreted",
          _RulesCartStore(quantity_unit_mode=mode),
        ).test_cart_mismatching_quantity_unit_not_silently_reinterpreted()

    for mode, expected in (
      ("accept", "messages[] entry of type 'error'"),
      ("200_resource_unrecoverable", "severity 'recoverable'"),
      ("200_echoes_unit", "must never echo"),
    ):
      with self.subTest(bad_mode=mode):
        bad = self._wired(
          "test_cart_mismatching_quantity_unit_not_silently_reinterpreted",
          _RulesCartStore(quantity_unit_mode=mode),
        )
        msg = failure(
          bad.test_cart_mismatching_quantity_unit_not_silently_reinterpreted
        )
        self.assertIn(expected, msg)

  def test_envelope_and_unknown_cart_not_found_mutants(self) -> None:
    """Envelope and unknown-cart tests catch version, status, and leaks."""
    self._wired(
      "test_cart_envelope_on_create_get_and_update", _RulesCartStore()
    ).test_cart_envelope_on_create_get_and_update()

    for label, kwargs, expected in (
      ("missing_version", {"missing_ucp_version": True}, "ucp.version"),
      ("error_status", {"error_status_on_success": True}, "ucp.status"),
    ):
      with self.subTest(envelope_mutant=label):
        bad = self._wired(
          "test_cart_envelope_on_create_get_and_update",
          _RulesCartStore(**kwargs),
        )
        self.assertIn(
          expected, failure(bad.test_cart_envelope_on_create_get_and_update)
        )

    for mode in ("404", "200_not_found"):
      with self.subTest(unknown_ok=mode):
        self._wired(
          "test_get_unknown_cart_returns_not_found",
          _RulesCartStore(unknown_cart_mode=mode),
        ).test_get_unknown_cart_returns_not_found()

    for mode, expected in (
      ("empty_cart", "messages[] entry of type 'error'"),
      ("200_leaks_resource", "resource payload fields"),
      ("200_wrong_code", "code 'not_found'"),
    ):
      with self.subTest(unknown_bad=mode):
        bad = self._wired(
          "test_get_unknown_cart_returns_not_found",
          _RulesCartStore(unknown_cart_mode=mode),
        )
        self.assertIn(
          expected, failure(bad.test_get_unknown_cart_returns_not_found)
        )

  def test_availability_and_invalid_request_mutants(self) -> None:
    """Out-of-stock, unknown item, and schema validation catch mutants."""
    for mode in (
      "400",
      "200_resourceless",
      "200_resource",
      "200_resource_warning",
    ):
      with self.subTest(oos_ok=mode):
        self._wired(
          "test_create_cart_out_of_stock_item_is_refused",
          _RulesCartStore(out_of_stock_mode=mode),
        ).test_create_cart_out_of_stock_item_is_refused()

    for mode, expected in (
      ("accept", "messages[] entry of type 'error'"),
      ("200_leaks_resource", "must not set ucp.status 'error'"),
    ):
      with self.subTest(oos_bad=mode):
        bad = self._wired(
          "test_create_cart_out_of_stock_item_is_refused",
          _RulesCartStore(out_of_stock_mode=mode),
        )
        self.assertIn(
          expected, failure(bad.test_create_cart_out_of_stock_item_is_refused)
        )

    for mode in ("404", "200_resourceless"):
      with self.subTest(unknown_item_ok=mode):
        self._wired(
          "test_create_cart_unknown_item_is_refused",
          _RulesCartStore(unknown_item_mode=mode),
        ).test_create_cart_unknown_item_is_refused()

    bad_item = self._wired(
      "test_create_cart_unknown_item_is_refused",
      _RulesCartStore(unknown_item_mode="accept"),
    )
    self.assertIn(
      "messages[] entry of type 'error'",
      failure(bad_item.test_create_cart_unknown_item_is_refused),
    )

    for mode in ("422", "200_error"):
      with self.subTest(invalid_ok=mode):
        self._wired(
          "test_create_cart_invalid_request_rejected",
          _RulesCartStore(invalid_request_mode=mode),
        ).test_create_cart_invalid_request_rejected()

    bad_req = self._wired(
      "test_create_cart_invalid_request_rejected",
      _RulesCartStore(invalid_request_mode="accept"),
    )
    self.assertIn(
      "messages[] entry of type 'error'",
      failure(bad_req.test_create_cart_invalid_request_rejected),
    )

  def test_cart_idempotency_create_and_update_mutants(self) -> None:
    """Idempotency tests pass replay+409 and fail when conflict re-executes."""
    self._wired(
      "test_cart_idempotency_create", _RulesCartStore()
    ).test_cart_idempotency_create()
    bad_create = self._wired(
      "test_cart_idempotency_create",
      _RulesCartStore(idempotency_conflict_mode="reexecute"),
    )
    self.assertIn("409", failure(bad_create.test_cart_idempotency_create))

    self._wired(
      "test_cart_idempotency_update", _RulesCartStore()
    ).test_cart_idempotency_update()
    bad_update = self._wired(
      "test_cart_idempotency_update",
      _RulesCartStore(idempotency_conflict_mode="reexecute"),
    )
    self.assertIn("409", failure(bad_update.test_cart_idempotency_update))

  def test_cart_version_negotiation_unsupported_pass_skip_and_fail(
    self,
  ) -> None:
    """Version negotiation passes 422/200, skips external, fails accept."""
    with unittest.mock.patch(
      "shopping.cart.cart_test.unsupported_version_profile_url",
      return_value="http://localhost:8285/profiles/unsupported.json",
    ):
      for mode in ("422", "200_error"):
        with self.subTest(mode=mode):
          self._wired(
            "test_cart_version_negotiation_unsupported",
            _RulesCartStore(version_unsupported_mode=mode),
          ).test_cart_version_negotiation_unsupported()

      bad = self._wired(
        "test_cart_version_negotiation_unsupported",
        _RulesCartStore(version_unsupported_mode="accept"),
      )
      self.assertIn(
        "version_unsupported",
        failure(bad.test_cart_version_negotiation_unsupported),
      )

    with unittest.mock.patch(
      "shopping.cart.cart_test.unsupported_version_profile_url",
      return_value=None,
    ):
      ext = self._wired(
        "test_cart_version_negotiation_unsupported", _RulesCartStore()
      )
      category, _ = skipped(ext.test_cart_version_negotiation_unsupported)
      self.assertEqual(category, "environment")


if __name__ == "__main__":
  unittest.main()
