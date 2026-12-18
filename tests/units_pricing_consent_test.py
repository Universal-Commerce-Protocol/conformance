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

"""Unit tests for quantity units, pricing basis, settlement, and consent deps.

Covers:
- `REQ-SHOPPING-CHECKOUT-0003` & `REQ-SHOPPING-CHECKOUT-0005`
- `REQ-SHOPPING-CHECKOUT-0015`
- `REQ-SHOPPING-CHECKOUT-0019`
- `REQ-SHOPPING-ORDER-0006` & `REQ-SHOPPING-ORDER-0007`
- `REQ-SHOPPING-BUYER-CONSENT-0003` & `REQ-SHOPPING-BUYER-CONSENT-0004`
"""

import json
from typing import Any
import unittest
from unittest import mock

from absl.testing import flagsaver
from framework import base_test
from framework import discovery
import httpx
from shopping.base import (
  build_consent_confirmation,
  consent_unmet_dependency_completion_problems,
  DynamicFixtureContext,
  line_pricing_basis_unit_price_problems,
  non_default_quantity_unit_problems,
  order_measurement_settlement_problems,
  quantity_unit_comparison_problems,
  quantity_unit_machine_identity,
)
from shopping.checkout import business_logic_test
from shopping.checkout import buyer_consent_test
from shopping.order import order_test

ENDPOINT = "https://merchant.example/ucp/v1"


def _mock_profile() -> discovery.UcpProfile:
  return discovery.UcpProfile(
    {
      "ucp": {
        "version": "2026-08-25",
        "services": {
          "dev.ucp.shopping": [
            {"version": "2026-08-25", "transport": "rest", "endpoint": ENDPOINT}
          ]
        },
        "capabilities": {
          "dev.ucp.shopping.checkout": [{"version": "2026-08-25"}],
          "dev.ucp.shopping.order": [{"version": "2026-08-25"}],
          "dev.ucp.shopping.fulfillment": [{"version": "2026-08-25"}],
          "dev.ucp.shopping.buyer_consent": [{"version": "2026-08-25"}],
        },
      }
    }
  )


def _base_checkout(
  *,
  checkout_id: str = "chk_1",
  sku: str = "ribbon_meter",
  quantity: int = 1,
  quantity_unit: dict[str, Any] | None = None,
  unit_price: dict[str, Any] | None = None,
  buyer: dict[str, Any] | None = None,
  status: str = "ready_for_complete",
  messages: list[dict[str, Any]] | None = None,
  order: dict[str, Any] | None = None,
  include_fulfillment: bool = False,
) -> dict[str, Any]:
  item: dict[str, Any] = {
    "id": sku,
    "title": "Test Item",
    "price": 1200,
  }
  if quantity_unit is not None:
    item["quantity_unit"] = quantity_unit
  if unit_price is not None:
    item["unit_price"] = unit_price

  body: dict[str, Any] = {
    "ucp": {
      "version": "2026-08-25",
      "capabilities": {
        "dev.ucp.shopping.checkout": [{"version": "2026-08-25"}]
      },
    },
    "id": checkout_id,
    "status": status,
    "currency": "USD",
    "line_items": [
      {
        "id": "li_1",
        "item": item,
        "quantity": quantity,
        "totals": [
          {"type": "subtotal", "amount": 1200 * quantity},
          {"type": "total", "amount": 1200 * quantity},
        ],
      }
    ],
    "totals": [
      {"type": "subtotal", "amount": 1200 * quantity},
      {"type": "total", "amount": 1200 * quantity},
    ],
    "links": [],
    "payment": {"instruments": [], "handlers": []},
  }
  if buyer is not None:
    body["buyer"] = buyer
  if messages is not None:
    body["messages"] = messages
  if order is not None:
    body["order"] = order
  if include_fulfillment:
    body["fulfillment"] = {
      "methods": [
        {
          "id": "m_1",
          "type": "shipping",
          "line_item_ids": ["li_1"],
          "destinations": [
            {
              "id": "dest_1",
              "type": "shipping_address",
              "street_address": "123 Market St",
              "address_locality": "San Francisco",
              "address_region": "CA",
              "postal_code": "94105",
              "address_country": "US",
            }
          ],
          "selected_destination_id": "dest_1",
          "groups": [
            {
              "id": "g_1",
              "line_item_ids": ["li_1"],
              "options": [{"id": "opt_1", "title": "Standard"}],
              "selected_option_id": "opt_1",
            }
          ],
        }
      ]
    }
  return body


def _make_suite_instance(
  cls: type[unittest.TestCase],
  method_name: str,
  handler: Any,
  fixtures: dict[str, Any],
) -> unittest.TestCase:
  test = cls(method_name)
  test.server_profile = _mock_profile()
  test.agent_profile_url = "https://platform.example/profile.json"
  test.conformance_config = {"ucp_version": "2026-08-25"}
  test.client = httpx.Client(transport=httpx.MockTransport(handler))
  test._shopping_service_endpoint = ENDPOINT
  test.fixture_ctx = DynamicFixtureContext({"test_fixtures": fixtures})
  return test


class QuantityUnitHelpersTest(unittest.TestCase):
  """Pure helper tests for quantity units and pricing basis."""

  def test_quantity_unit_machine_identity(self):
    """Identity defaults to ('C62', 0) and rejects invalid scale/unit."""
    self.assertEqual(quantity_unit_machine_identity(None), ("C62", 0))
    self.assertEqual(
      quantity_unit_machine_identity({"unit": "MTR"}), ("MTR", 0)
    )
    self.assertEqual(
      quantity_unit_machine_identity({"unit": "KGM", "scale": 2}), ("KGM", 2)
    )
    self.assertIsNone(quantity_unit_machine_identity("KGM"))
    self.assertIsNone(quantity_unit_machine_identity({"unit": "  "}))
    self.assertIsNone(
      quantity_unit_machine_identity({"unit": "KGM", "scale": None})
    )
    self.assertIsNone(
      quantity_unit_machine_identity({"unit": "KGM", "scale": True})
    )
    self.assertIsNone(
      quantity_unit_machine_identity({"unit": "KGM", "scale": -1})
    )
    self.assertIsNone(
      quantity_unit_machine_identity({"unit": "KGM", "scale": 16})
    )

  def test_non_default_quantity_unit_problems(self):
    """Measured line must carry valid non-('C62', 0) unit and display_text."""
    valid_line = {
      "item": {
        "id": "ribbon_meter",
        "quantity_unit": {"unit": "MTR", "scale": 1, "display_text": "0.1 m"},
      }
    }
    self.assertEqual(non_default_quantity_unit_problems(valid_line), [])

    self.assertTrue(
      non_default_quantity_unit_problems({"item": {"id": "ribbon_meter"}})
    )
    self.assertTrue(
      non_default_quantity_unit_problems(
        {
          "item": {
            "quantity_unit": {"unit": "C62", "scale": 0, "display_text": "each"}
          }
        }
      )
    )
    self.assertTrue(
      non_default_quantity_unit_problems(
        {
          "item": {
            "quantity_unit": {"unit": "C62", "scale": 2, "display_text": "each"}
          }
        }
      )
    )
    self.assertTrue(
      non_default_quantity_unit_problems(
        {"item": {"quantity_unit": {"unit": "MTR", "display_text": "   "}}}
      )
    )

  def test_quantity_unit_comparison_problems_baseline_diff_and_postures(self):
    """Matching update ignores pre-existing errors; mismatch accepts 200/4xx."""
    before_line = {
      "id": "li_1",
      "quantity": 1,
      "item": {
        "id": "ribbon_meter",
        "quantity_unit": {"unit": "MTR", "scale": 1, "display_text": "0.1 m"},
      },
    }
    baseline_err = {
      "type": "error",
      "code": "missing",
      "path": "$.buyer.email",
      "content": "Buyer email is required.",
      "severity": "recoverable",
    }
    matching = _base_checkout(
      quantity=2,
      quantity_unit={"unit": "MTR", "scale": 1, "display_text": "0.1 m"},
      messages=[baseline_err],
    )
    mismatch_200 = _base_checkout(
      quantity=2,
      quantity_unit={"unit": "MTR", "scale": 1, "display_text": "0.1 m"},
      messages=[
        {
          "type": "error",
          "code": "unit_mismatch",
          "content": "Expected unit MTR scale 1.",
          "severity": "recoverable",
        }
      ],
    )
    self.assertEqual(
      quantity_unit_comparison_problems(
        before_line,
        matching,
        mismatch_200,
        baseline_messages=[baseline_err],
      ),
      [],
    )

    # New error on matching update fails CHECKOUT-0003.
    matching_with_new_err = _base_checkout(
      quantity=2,
      quantity_unit={"unit": "MTR", "scale": 1, "display_text": "0.1 m"},
      messages=[
        baseline_err,
        {
          "type": "error",
          "code": "bad_display_text",
          "content": "display_text mismatch",
          "severity": "recoverable",
        },
      ],
    )
    self.assertTrue(
      quantity_unit_comparison_problems(
        before_line,
        matching_with_new_err,
        mismatch_200,
        baseline_messages=[baseline_err],
      )
    )

    # Resourceless 4xx with recoverable messages[] + unchanged GET passes.
    mismatch_4xx = {
      "ucp": {"status": "error"},
      "messages": [
        {
          "type": "error",
          "code": "unit_mismatch",
          "content": "Authoritative unit is MTR scale 1.",
          "severity": "recoverable",
        }
      ],
    }
    self.assertEqual(
      quantity_unit_comparison_problems(
        before_line,
        matching,
        mismatch_4xx,
        baseline_messages=[baseline_err],
        after_mismatch_checkout=matching,
      ),
      [],
    )

    # Mismatch that mutated quantity to 3 fails CHECKOUT-0005.
    mismatch_mutated = _base_checkout(
      quantity=3,
      quantity_unit={"unit": "MTR", "scale": 1, "display_text": "0.1 m"},
      messages=mismatch_200["messages"],
    )
    self.assertTrue(
      quantity_unit_comparison_problems(
        before_line,
        matching,
        mismatch_mutated,
        baseline_messages=[baseline_err],
      )
    )

  def test_line_pricing_basis_unit_price_problems_catch_weight(self):
    """Catch-weight estimate passes without ratio check; same basis fails."""
    catch_weight_line = {
      "item": {
        "id": "apples_bag",
        "price": 650,
        "unit_price": {
          "amount": 299,
          "currency": "USD",
          "measure": {"value": 1, "unit": "LBR", "display_text": "1 lb"},
          "reference": {"value": 1, "unit": "LBR", "display_text": "1 lb"},
        },
      }
    }
    self.assertEqual(
      line_pricing_basis_unit_price_problems(catch_weight_line, "USD"), []
    )

    # Pricing basis identical to default sale basis ('C62', 0) fails.
    same_basis = {
      "item": {
        "id": "apples_bag",
        "price": 650,
        "unit_price": {
          "amount": 650,
          "currency": "USD",
          "measure": {"value": 1, "unit": "C62", "display_text": "1 each"},
          "reference": {"value": 1, "unit": "C62", "display_text": "1 each"},
        },
      }
    }
    self.assertTrue(line_pricing_basis_unit_price_problems(same_basis, "USD"))

    # Currency mismatch fails.
    self.assertTrue(
      line_pricing_basis_unit_price_problems(catch_weight_line, "EUR")
    )

  def test_order_measurement_settlement_problems(self):
    """Valid pure price settlement passes; wrong unit or non-zero qty fails."""
    valid_order = {
      "id": "ord_1",
      "line_items": [
        {
          "id": "li_1",
          "quantity": {"original": 1, "total": 1, "fulfilled": 1},
          "item": {
            "id": "cheese_wheel",
            "unit_price": {
              "amount": 1200,
              "currency": "USD",
              "measure": {
                "value": 100,
                "unit": "KGM",
                "scale": 2,
                "display_text": "1.00 kg",
              },
              "reference": {
                "value": 100,
                "unit": "KGM",
                "scale": 2,
                "display_text": "1.00 kg",
              },
            },
          },
        }
      ],
      "adjustments": [
        {
          "id": "adj_1",
          "type": "price_adjustment",
          "line_items": [
            {
              "id": "li_1",
              "quantity": 0,
              "measure": {
                "value": 115,
                "unit": "KGM",
                "scale": 2,
                "display_text": "1.15 kg",
              },
            }
          ],
        }
      ],
    }
    self.assertEqual(order_measurement_settlement_problems(valid_order), [])

    # Converted unit ('GRM' instead of 'KGM' scale 2) fails ORDER-0007.
    converted = json.loads(json.dumps(valid_order))
    converted["adjustments"][0]["line_items"][0]["measure"] = {
      "value": 1150,
      "unit": "GRM",
      "scale": 0,
      "display_text": "1150 g",
    }
    self.assertTrue(order_measurement_settlement_problems(converted))

    # Non-zero quantity (or boolean False) on pure price settlement fails.
    nonzero_qty = json.loads(json.dumps(valid_order))
    nonzero_qty["adjustments"][0]["line_items"][0]["quantity"] = 1
    self.assertTrue(order_measurement_settlement_problems(nonzero_qty))

    bool_qty = json.loads(json.dumps(valid_order))
    bool_qty["adjustments"][0]["line_items"][0]["quantity"] = False
    self.assertTrue(order_measurement_settlement_problems(bool_qty))

    # Missing measure fails ORDER-0006.
    no_measure = json.loads(json.dumps(valid_order))
    del no_measure["adjustments"][0]["line_items"][0]["measure"]
    self.assertTrue(order_measurement_settlement_problems(no_measure))

  def test_build_consent_confirmation_and_unmet_dependency_problems(self):
    """Consent helper echoes advertised keys and checks error postures."""
    advertised = {
      "com.example.marketing": {
        "granted": False,
        "source": "business",
        "description": "Marketing",
        "segments": {
          "com.example.sms": {
            "granted": False,
            "source": "business",
            "description": "SMS updates",
          }
        },
      }
    }
    confirm = build_consent_confirmation(
      advertised,
      grant_purpose="com.example.marketing",
      grant_segment="com.example.sms",
    )
    self.assertEqual(
      confirm,
      {
        "com.example.marketing": {
          "granted": False,
          "source": "business",
          "segments": {
            "com.example.sms": {"granted": True, "source": "platform"}
          },
        }
      },
    )

    # HTTP 200 incomplete checkout with error message passes.
    resp_200 = httpx.Response(
      200,
      json={
        "id": "chk_1",
        "status": "incomplete",
        "messages": [
          {
            "type": "error",
            "code": "missing",
            "path": "$.buyer.phone_number",
            "content": "Phone number required for SMS consent.",
            "severity": "recoverable",
          }
        ],
      },
    )
    self.assertEqual(
      consent_unmet_dependency_completion_problems(
        resp_200, after_checkout={"id": "chk_1", "status": "incomplete"}
      ),
      [],
    )

    # HTTP 422 protocol error object + non-completed GET passes.
    resp_422 = httpx.Response(
      422,
      json={
        "code": "missing_consent_dependency",
        "content": "Phone number is required for SMS consent.",
      },
    )
    self.assertEqual(
      consent_unmet_dependency_completion_problems(
        resp_422, after_checkout={"id": "chk_1", "status": "incomplete"}
      ),
      [],
    )

    # Completed checkout fails BUYER-CONSENT-0003.
    resp_completed = httpx.Response(
      200,
      json={
        "id": "chk_1",
        "status": "completed",
        "order": {"id": "ord_1"},
        "messages": [],
      },
    )
    problems = consent_unmet_dependency_completion_problems(resp_completed)
    self.assertTrue(any("BUYER-CONSENT-0003" in p for p in problems))
    self.assertTrue(any("BUYER-CONSENT-0004" in p for p in problems))


class OfflineSuiteTests(unittest.TestCase):
  """End-to-end offline suite tests using httpx.MockTransport."""

  def test_quantity_unit_comparison_passes_and_fails(self):
    """Suite test passes for compliant server and fails if mismatch mutates."""
    state = {"qty": 1}

    def ok_handler(request: httpx.Request) -> httpx.Response:
      if request.method == "POST":
        return httpx.Response(
          200,
          json=_base_checkout(
            quantity=1,
            quantity_unit={
              "unit": "MTR",
              "scale": 1,
              "display_text": "0.1 m",
            },
          ),
        )
      body = json.loads(request.content)
      qu = body["line_items"][0]["item"]["quantity_unit"]
      if (qu["unit"], qu.get("scale", 0)) == ("MTR", 1):
        state["qty"] = body["line_items"][0]["quantity"]
        return httpx.Response(
          200,
          json=_base_checkout(
            quantity=state["qty"],
            quantity_unit={
              "unit": "MTR",
              "scale": 1,
              "display_text": "0.1 m",
            },
          ),
        )
      return httpx.Response(
        200,
        json=_base_checkout(
          quantity=state["qty"],
          quantity_unit={
            "unit": "MTR",
            "scale": 1,
            "display_text": "0.1 m",
          },
          messages=[
            {
              "type": "error",
              "code": "unit_mismatch",
              "content": "Authoritative unit is MTR scale 1.",
              "severity": "recoverable",
            }
          ],
        ),
      )

    method = (
      "test_quantity_unit_machine_identity_comparison_and_mismatch_rejection"
    )
    ok_test = _make_suite_instance(
      business_logic_test.BusinessLogicTest,
      method,
      ok_handler,
      {"measured_item_sku": "ribbon_meter"},
    )
    getattr(ok_test, method)()

    def bad_handler(request: httpx.Request) -> httpx.Response:
      if request.method == "POST":
        return httpx.Response(200, json=_base_checkout(quantity=1))
      body = json.loads(request.content)
      return httpx.Response(
        200, json=_base_checkout(quantity=body["line_items"][0]["quantity"])
      )

    bad_test = _make_suite_instance(
      business_logic_test.BusinessLogicTest, method, bad_handler, {}
    )
    with self.assertRaises(AssertionError):
      getattr(bad_test, method)()

  def test_measured_item_and_unit_price_suite_tests(self):
    """Measured item and pricing-basis unit_price tests pass and skip."""

    def handler(_request: httpx.Request) -> httpx.Response:
      return httpx.Response(
        200,
        json=_base_checkout(
          sku="apples_bag",
          quantity_unit={
            "unit": "KGM",
            "scale": 2,
            "display_text": "0.01 kg",
          },
          unit_price={
            "amount": 299,
            "currency": "USD",
            "measure": {"value": 1, "unit": "LBR", "display_text": "1 lb"},
            "reference": {"value": 1, "unit": "LBR", "display_text": "1 lb"},
          },
        ),
      )

    measured = _make_suite_instance(
      business_logic_test.BusinessLogicTest,
      "test_measured_item_echoes_non_default_quantity_unit",
      handler,
      {"measured_item_sku": "apples_bag"},
    )
    measured.test_measured_item_echoes_non_default_quantity_unit()

    pricing = _make_suite_instance(
      business_logic_test.BusinessLogicTest,
      "test_line_item_includes_unit_price_when_pricing_basis_differs",
      handler,
      {"unit_price_item_sku": "apples_bag"},
    )
    pricing.test_line_item_includes_unit_price_when_pricing_basis_differs()

    missing_trigger = _make_suite_instance(
      business_logic_test.BusinessLogicTest,
      "test_measured_item_echoes_non_default_quantity_unit",
      handler,
      {},
    )
    with self.assertRaises(unittest.SkipTest):
      missing_trigger.test_measured_item_echoes_non_default_quantity_unit()

  def test_order_measurement_settlement_suite_test(self):
    """Order settlement test passes on valid order and skips without trigger."""

    def handler(request: httpx.Request) -> httpx.Response:
      path = request.url.path
      if request.method == "POST" and path.endswith("/checkout-sessions"):
        return httpx.Response(
          200,
          json=_base_checkout(
            sku="cheese_wheel",
            buyer={"email": "buyer@example.com"},
            include_fulfillment=True,
          ),
        )
      if request.method == "GET" and path.endswith("/checkout-sessions/chk_1"):
        return httpx.Response(
          200,
          json=_base_checkout(
            sku="cheese_wheel",
            buyer={"email": "buyer@example.com"},
            include_fulfillment=True,
          ),
        )
      if request.method == "POST" and path.endswith("/complete"):
        return httpx.Response(
          200,
          json=_base_checkout(
            sku="cheese_wheel",
            status="completed",
            order={"id": "ord_1"},
          ),
        )
      if request.method == "GET" and path.endswith("/orders/ord_1"):
        return httpx.Response(
          200,
          json={
            "id": "ord_1",
            "checkout_id": "chk_1",
            "line_items": [
              {
                "id": "li_1",
                "quantity": {"original": 1, "total": 1, "fulfilled": 1},
                "item": {
                  "id": "cheese_wheel",
                  "unit_price": {
                    "amount": 1200,
                    "currency": "USD",
                    "measure": {
                      "value": 100,
                      "unit": "KGM",
                      "scale": 2,
                      "display_text": "1.00 kg",
                    },
                    "reference": {
                      "value": 100,
                      "unit": "KGM",
                      "scale": 2,
                      "display_text": "1.00 kg",
                    },
                  },
                },
              }
            ],
            "adjustments": [
              {
                "id": "adj_1",
                "type": "price_adjustment",
                "line_items": [
                  {
                    "id": "li_1",
                    "quantity": 0,
                    "measure": {
                      "value": 110,
                      "unit": "KGM",
                      "scale": 2,
                      "display_text": "1.10 kg",
                    },
                  }
                ],
              }
            ],
          },
        )
      return httpx.Response(404)

    method = (
      "test_measurement_price_settlement_adjustment_carries_settled_measure"
    )
    with (
      flagsaver.flagsaver(server_url="https://merchant.example"),
      mock.patch.object(base_test, "fetch_server_profile"),
    ):
      ok_test = _make_suite_instance(
        order_test.OrderTest,
        method,
        handler,
        {"settlement_item_sku": "cheese_wheel"},
      )
      getattr(ok_test, method)()

      skip_test = _make_suite_instance(
        order_test.OrderTest, method, handler, {}
      )
      with self.assertRaises(unittest.SkipTest):
        getattr(skip_test, method)()

  def test_consent_unmet_dependency_suite_test(self):
    """Consent dependency test sends confirmed consent and checks refusal."""
    seen_put_buyers: list[dict[str, Any]] = []
    advertised_consent = {
      "com.example.marketing": {
        "granted": False,
        "source": "business",
        "description": "Marketing messages",
        "segments": {
          "com.example.sms": {
            "granted": False,
            "source": "business",
            "description": "SMS updates",
          }
        },
      }
    }

    def handler(request: httpx.Request) -> httpx.Response:
      path = request.url.path
      if request.method == "POST" and path.endswith("/checkout-sessions"):
        return httpx.Response(
          200,
          json=_base_checkout(
            buyer={
              "first_name": "Consent",
              "last_name": "Tester",
              "email": "consent@example.com",
              "consent": advertised_consent,
            },
            include_fulfillment=True,
          ),
        )
      if request.method == "PUT" and path.endswith("/checkout-sessions/chk_1"):
        payload = json.loads(request.content)
        seen_put_buyers.append(payload.get("buyer") or {})
        return httpx.Response(
          200,
          json=_base_checkout(
            buyer=payload.get("buyer"),
            include_fulfillment=True,
          ),
        )
      if request.method == "POST" and path.endswith("/complete"):
        return httpx.Response(
          200,
          json=_base_checkout(
            status="incomplete",
            messages=[
              {
                "type": "error",
                "code": "missing",
                "path": "$.buyer.phone_number",
                "content": "Phone number required for SMS consent.",
                "severity": "recoverable",
              }
            ],
          ),
        )
      if request.method == "GET" and path.endswith("/checkout-sessions/chk_1"):
        return httpx.Response(
          200,
          json=_base_checkout(
            status="incomplete",
            buyer={
              "first_name": "Consent",
              "last_name": "Tester",
              "email": "consent@example.com",
              "consent": advertised_consent,
            },
            include_fulfillment=True,
          ),
        )
      return httpx.Response(404)

    method = "test_consent_unmet_dependency_blocks_completion_with_error"
    ok_test = _make_suite_instance(
      buyer_consent_test.BuyerConsentDependencyTest,
      method,
      handler,
      {
        "consent_with_dependency": {
          "purpose": "com.example.marketing",
          "segment": "com.example.sms",
          "missing_buyer_field": "phone_number",
        }
      },
    )
    getattr(ok_test, method)()
    self.assertEqual(len(seen_put_buyers), 1)
    self.assertNotIn("phone_number", seen_put_buyers[0])
    self.assertTrue(
      seen_put_buyers[0]["consent"]["com.example.marketing"]["segments"][
        "com.example.sms"
      ]["granted"]
    )

    skip_test = _make_suite_instance(
      buyer_consent_test.BuyerConsentDependencyTest, method, handler, {}
    )
    with self.assertRaises(unittest.SkipTest):
      getattr(skip_test, method)()


if __name__ == "__main__":
  unittest.main()
