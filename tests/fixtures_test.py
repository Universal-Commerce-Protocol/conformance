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

"""Unit tests for the fixture triggers of the shopping tests.

`DynamicFixtureContext.trigger` reads a trigger key, `require_trigger` skips
when a server declares none, and `shopping/fixtures/README.md` documents
every key. The example tests are built inside the test methods and run
offline: no client or agent server is started.
"""

import csv
import io
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

from absl.testing import flagsaver
from framework import base_test
from framework.base_test import BaseIntegrationTest
from framework.outcomes import (
  ERROR,
  NO_TRIGGER,
  PASSED,
  SKIPPED,
  RecordingResult,
)
from shopping.base import (
  DEFAULT_FIXTURE_CONFIG,
  DynamicFixtureContext,
  ShoppingIntegrationTestBase,
)

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "shopping" / "fixtures" / "README.md"
FLOWER_SHOP = json.loads(Path(DEFAULT_FIXTURE_CONFIG).read_text("utf-8"))


UNSUPPORTED_BY_FLOWER_SHOP = frozenset(
  {
    "action_item_sku",
    "bundle_item",
    "catalog_product_with_options",
    "catalog_variant",
    "catalog_unit_price_item_sku",
    "unit_price_item_sku",
    "catalog_search_default_page_size",
    "custom_total_item_sku",
    "total_lines_item_sku",
    "total_lines_destination",
    "disclosure_item_sku",
    "policy_disclosure_item_sku",
  }
)


class TriggerTest(unittest.TestCase):
  """Tests for DynamicFixtureContext.TRIGGERS and trigger()."""

  def test_every_trigger_has_a_getter(self):
    """Test that each entry names a method of the context."""
    for key, getter in DynamicFixtureContext.TRIGGERS.items():
      with self.subTest(key=key):
        self.assertTrue(callable(getattr(DynamicFixtureContext, getter)))

  def test_flower_shop_declares_its_triggers(self):
    """Test that the sample's fixtures give its declared triggers a value."""
    context = DynamicFixtureContext(FLOWER_SHOP)
    declared = set(FLOWER_SHOP.get("test_fixtures", {})) & set(
      DynamicFixtureContext.TRIGGERS
    )
    self.assertEqual(
      declared,
      set(DynamicFixtureContext.TRIGGERS) - UNSUPPORTED_BY_FLOWER_SHOP,
    )
    for key in DynamicFixtureContext.TRIGGERS:
      with self.subTest(key=key):
        if key in declared:
          self.assertIsNotNone(context.trigger(key))
        else:
          self.assertIsNone(context.trigger(key))
    self.assertEqual(context.trigger("valid_discount_code_2"), "WELCOME20")
    self.assertEqual(
      context.trigger("known_customer")["email"], "john.doe@example.com"
    )
    self.assertEqual(context.trigger("free_shipping_min_subtotal"), 10000)
    self.assertEqual(
      context.trigger("order_update_request"),
      {
        "method": "POST",
        "url": "/testing/simulate-shipping/{order_id}",
        "headers": {"Simulation-Secret": "{simulation_secret}"},
      },
    )

  def test_all_registered_triggers_parse_valid_shapes(self):
    """Test that every registered trigger returns a value when well-formed."""
    merged = json.loads(json.dumps(FLOWER_SHOP))
    merged["test_fixtures"].update(
      {
        "action_item_sku": "warranty_registration_bouquet",
        "bundle_item": "gift_basket",
        "catalog_product_with_options": {
          "id": "prod_runner",
          "selected": [{"name": "Color", "label": "Blue"}],
        },
        "catalog_variant": {
          "product_id": "prod_runner",
          "variant_id": "prod_runner_blue_10",
        },
        "catalog_unit_price_item_sku": "cable_50m",
        "unit_price_item_sku": "apples_lb",
        "catalog_search_default_page_size": 10,
        "custom_total_item_sku": "bottle_deposit_bouquet",
        "total_lines_item_sku": "split_tax_bouquet",
        "total_lines_destination": {
          "address_region": "QC",
          "postal_code": "H2Y 1C6",
          "address_country": "CA",
        },
        "disclosure_item_sku": "allergen_bouquet",
        "policy_disclosure_item_sku": "final_sale_bouquet",
      }
    )
    context = DynamicFixtureContext(merged)
    for key in DynamicFixtureContext.TRIGGERS:
      with self.subTest(key=key):
        self.assertIsNotNone(context.trigger(key))

  def test_undeclared_triggers_are_none(self):
    """Test that a server that declares nothing gets None for each."""
    for config in ({}, {"test_fixtures": {}}):
      context = DynamicFixtureContext(config)
      for key in DynamicFixtureContext.TRIGGERS:
        with self.subTest(key=key, config=config):
          self.assertIsNone(context.trigger(key))

  def test_malformed_triggers_are_none(self):
    """Test that a key without the shape its getter needs reads as absent."""
    context = DynamicFixtureContext(
      {
        "test_fixtures": {
          "known_customer": {"full_name": "No Email"},
          "known_customer_without_address": "jane@example.com",
          "dynamic_fulfillment": {
            "domestic": {
              "destination": {"address_country": "US"},
              "expected_option_id": "exp-ship-us",
            }
          },
          "order_update_request": {"method": "POST"},
          "catalog_product_with_options": {"id": "prod_runner"},
          "catalog_variant": {"product_id": "prod_runner"},
          "catalog_search_default_page_size": 0,
        }
      }
    )
    for key in (
      "known_customer",
      "known_customer_without_address",
      "dynamic_fulfillment",
      "order_update_request",
      "catalog_product_with_options",
      "catalog_variant",
      "catalog_search_default_page_size",
    ):
      with self.subTest(key=key):
        self.assertIsNone(context.trigger(key))

    for blank in ("", "   ", 123, True, []):
      for key in (
        "valid_discount_code_2",
        "valid_fixed_discount_code",
        "free_shipping_item_sku",
        "bundle_item",
        "action_item_sku",
        "catalog_unit_price_item_sku",
        "unit_price_item_sku",
        "custom_total_item_sku",
        "total_lines_item_sku",
        "disclosure_item_sku",
        "policy_disclosure_item_sku",
      ):
        with self.subTest(key=key, value=blank):
          ctx = DynamicFixtureContext({"test_fixtures": {key: blank}})
          self.assertIsNone(ctx.trigger(key))
      for legacy_key, trigger_key in (
        ("test_discount_code_2", "valid_discount_code_2"),
        ("test_fixed_discount_code", "valid_fixed_discount_code"),
      ):
        with self.subTest(legacy_key=legacy_key, value=blank):
          ctx = DynamicFixtureContext({legacy_key: blank})
          self.assertIsNone(ctx.trigger(trigger_key))

    for bad_email in ("", "   ", 123, ["a@example.com"]):
      with self.subTest(email=bad_email):
        ctx = DynamicFixtureContext(
          {"test_fixtures": {"known_customer": {"email": bad_email}}}
        )
        self.assertIsNone(ctx.trigger("known_customer"))

    for bad_option in ("", "   ", 42):
      with self.subTest(expected_option_id=bad_option):
        ctx = DynamicFixtureContext(
          {
            "test_fixtures": {
              "dynamic_fulfillment": {
                "domestic": {
                  "destination": {"address_country": "US"},
                  "expected_option_id": bad_option,
                },
                "international": {
                  "destination": {"address_country": "CA"},
                  "expected_option_id": "exp-ship-ca",
                },
              }
            }
          }
        )
        self.assertIsNone(ctx.trigger("dynamic_fulfillment"))

  def test_order_update_request(self):
    """Test how the request that updates an order is read, or refused.

    Only the `url` is needed. The method is POST unless given and comes
    back in upper case; the headers default to none; a body stays out
    unless declared. The placeholders are left for the test to fill in.
    """

    def read(declared):
      return DynamicFixtureContext(
        {"test_fixtures": {"order_update_request": declared}}
      ).trigger("order_update_request")

    self.assertEqual(
      read({"url": "/admin/orders/{order_id}/ship"}),
      {"method": "POST", "url": "/admin/orders/{order_id}/ship", "headers": {}},
    )
    self.assertEqual(
      read(
        {
          "method": "patch",
          "url": "https://admin.example/orders/{order_id}",
          "headers": {"Authorization": "Bearer {simulation_secret}"},
          "body": {"status": "shipped", "tags": ["{order_id}"]},
        }
      ),
      {
        "method": "PATCH",
        "url": "https://admin.example/orders/{order_id}",
        "headers": {"Authorization": "Bearer {simulation_secret}"},
        "body": {"status": "shipped", "tags": ["{order_id}"]},
      },
    )
    self.assertNotIn("body", read({"url": "/ship", "body": None}))
    for malformed in (
      "/testing/simulate-shipping/{order_id}",
      {},
      {"method": "POST"},
      {"url": ""},
      {"url": 7},
      {"url": "testing/simulate-shipping/{order_id}"},
      {"url": "//admin.example/orders/{order_id}"},
      {"url": "https://"},
      {"url": "https://:80/orders/{order_id}"},
      {"url": "https://user@/orders/{order_id}"},
      {"url": "https://[::1/orders/{order_id}"},
      {"url": "ftp://store.example/orders/{order_id}"},
      {"url": "/ship", "method": "SHIP"},
      {"url": "/ship", "method": 1},
      {"url": "/ship", "headers": ["Simulation-Secret: x"]},
      {"url": "/ship", "headers": {"Simulation-Secret": 1}},
      {"url": "/ship", "headers": {"Simulation-Secret": "   "}},
      {"url": "/ship", "headers": {"": "x"}},
    ):
      with self.subTest(malformed=malformed):
        self.assertIsNone(read(malformed))

  def test_total_lines_destination(self):
    """Test that the destination is an address that names its country."""
    address = {
      "street_address": "275 Rue Notre-Dame E",
      "address_locality": "Montreal",
      "address_region": "QC",
      "postal_code": "H2Y 1C6",
      "address_country": "CA",
    }
    for declared in (address, {"address_country": "CA"}):
      with self.subTest(declared=declared):
        context = DynamicFixtureContext(
          {"test_fixtures": {"total_lines_destination": declared}}
        )
        self.assertEqual(context.trigger("total_lines_destination"), declared)
    for malformed in (
      {},
      "CA",
      ["CA"],
      {"address_region": "QC"},
      {"country": "CA"},
      {"address_country": ""},
      {"address_country": "   "},
      {"address_country": None},
      {"address_country": "CA", "postal_code": 12345},
      {"address_country": "CA", "address_region": None},
      {"address_country": "CA", "address_locality": "   "},
      {"": "x", "address_country": "CA"},
      {"   ": "x", "address_country": "CA"},
    ):
      with self.subTest(malformed=malformed):
        context = DynamicFixtureContext(
          {"test_fixtures": {"total_lines_destination": malformed}}
        )
        self.assertIsNone(context.trigger("total_lines_destination"))

  def test_free_shipping_min_subtotal_validation(self):
    """Test valid numbers and malformed values for min subtotal."""
    for raw, expected in (
      (0, 0),
      (100, 10000),
      (49.99, 4999),
      ("25.5", 2550),
    ):
      with self.subTest(valid=raw):
        ctx = DynamicFixtureContext(
          {"test_fixtures": {"free_shipping_min_subtotal": raw}}
        )
        self.assertEqual(ctx.trigger("free_shipping_min_subtotal"), expected)

    for malformed in (
      True,
      False,
      "",
      "   ",
      "not-a-number",
      -1,
      "-5.5",
      float("inf"),
      float("-inf"),
      float("nan"),
      1e308,
      "1e308",
      "inf",
      "nan",
      [],
      {},
    ):
      with self.subTest(malformed=malformed):
        ctx = DynamicFixtureContext(
          {"test_fixtures": {"free_shipping_min_subtotal": malformed}}
        )
        self.assertIsNone(ctx.trigger("free_shipping_min_subtotal"))

  def test_customer_addresses_validation(self):
    """Malformed addresses make a customer fixture read as absent."""
    valid_addr = {"street_address": "1 First St", "address_country": "US"}
    for valid in ([], [valid_addr], [{"id": "a1", "postal_code": "12345"}]):
      with self.subTest(valid=valid):
        ctx = DynamicFixtureContext(
          {
            "test_fixtures": {
              "known_customer": {
                "email": "known@example.com",
                "addresses": valid,
              }
            }
          }
        )
        self.assertEqual(ctx.trigger("known_customer")["addresses"], valid)

    for malformed in (
      "1 First St",
      {"street_address": "1 First St"},
      ["1 First St"],
      [{}],
      [{"id": "a1"}],
      [{"street_address": None}],
      [valid_addr, {}],
    ):
      with self.subTest(malformed=malformed):
        ctx = DynamicFixtureContext(
          {
            "test_fixtures": {
              "known_customer": {
                "email": "known@example.com",
                "addresses": malformed,
              }
            }
          }
        )
        self.assertIsNone(ctx.trigger("known_customer"))

  def test_customer_headers(self):
    """Test that a customer's optional headers are read, or the key refused.

    The headers are the credentials sent for the customer: an object of
    header names and string values. Anything else makes the key malformed,
    so that a mistake there reads as "no trigger declared" instead of
    sending the request without the credential.
    """
    headers = {"Authorization": "Bearer token", "X-User": "u1"}
    for key in ("known_customer", "known_customer_without_address"):
      for declared in (headers, {}):
        with self.subTest(key=key, headers=declared):
          context = DynamicFixtureContext(
            {
              "test_fixtures": {
                key: {"email": "known@example.com", "headers": declared}
              }
            }
          )
          self.assertEqual(context.trigger(key)["headers"], declared)
      for malformed in (
        ["Authorization: Bearer token"],
        "Bearer token",
        {"Authorization": 123},
        {"Authorization": None},
        {"Authorization": ""},
        {"Authorization": "   "},
        {" ": "Bearer token"},
      ):
        with self.subTest(key=key, headers=malformed):
          context = DynamicFixtureContext(
            {
              "test_fixtures": {
                key: {"email": "known@example.com", "headers": malformed}
              }
            }
          )
          self.assertIsNone(context.trigger(key))

  def test_catalog_triggers_validation(self):
    """Test the shapes the catalog triggers take, and those they refuse.

    A product with options needs an `id` and a `selected` list of
    `{"name", "label"}` entries that names each option once, as a Get
    Product request must. A variant needs a `product_id` and a different
    `variant_id`. The default page size is a whole number of at least 1.
    """
    blue = {"name": "Color", "label": "Blue"}
    cases = {
      "catalog_product_with_options": (
        (
          {"id": "prod_runner", "selected": [blue]},
          {
            "id": "prod_runner",
            "selected": [blue, {"name": "Size", "label": "10", "id": "s10"}],
          },
        ),
        (
          "prod_runner",
          {"selected": [blue]},
          {"id": "  ", "selected": [blue]},
          {"id": 7, "selected": [blue]},
          {"id": "prod_runner"},
          {"id": "prod_runner", "selected": []},
          {"id": "prod_runner", "selected": blue},
          {"id": "prod_runner", "selected": ["Color: Blue"]},
          {"id": "prod_runner", "selected": [{"name": "Color"}]},
          {"id": "prod_runner", "selected": [{"label": "Blue"}]},
          {"id": "prod_runner", "selected": [{"name": " ", "label": "Blue"}]},
          {"id": "prod_runner", "selected": [{"name": "Color", "label": 3}]},
          {
            "id": "prod_runner",
            "selected": [{"name": "Color", "label": "Blue", "id": "  "}],
          },
          {
            "id": "prod_runner",
            "selected": [{"name": "Color", "label": "Blue", "id": 123}],
          },
          {
            "id": "prod_runner",
            "selected": [blue, {"name": "Color", "label": "Red"}],
          },
        ),
      ),
      "catalog_variant": (
        ({"product_id": "prod_runner", "variant_id": "prod_runner_blue_10"},),
        (
          "prod_runner",
          ["prod_runner", "prod_runner_blue_10"],
          {"product_id": "prod_runner"},
          {"variant_id": "prod_runner_blue_10"},
          {"product_id": "prod_runner", "variant_id": "  "},
          {"product_id": 1, "variant_id": "prod_runner_blue_10"},
          {"product_id": "prod_runner", "variant_id": "prod_runner"},
        ),
      ),
      "catalog_search_default_page_size": (
        (1, 10, 250),
        (0, -5, True, False, 10.0, 2.5, "10", "", [10], {"limit": 10}),
      ),
    }
    for key, (valid, malformed) in cases.items():
      for value in valid:
        with self.subTest(key=key, valid=value):
          context = DynamicFixtureContext({"test_fixtures": {key: value}})
          self.assertEqual(context.trigger(key), value)
      for value in malformed:
        with self.subTest(key=key, malformed=value):
          context = DynamicFixtureContext({"test_fixtures": {key: value}})
          self.assertIsNone(context.trigger(key))

  def test_fallback_config(self):
    """Test that a trigger declared only in the fallback is found."""
    context = DynamicFixtureContext(
      {}, fallback_config={"test_fixtures": {"free_shipping_item_sku": "sku1"}}
    )
    self.assertEqual(context.trigger("free_shipping_item_sku"), "sku1")

  def test_unknown_name_is_an_error(self):
    """Test that asking for a key that isn't a trigger raises."""
    with self.assertRaises(KeyError):
      DynamicFixtureContext(FLOWER_SHOP).trigger("valid_item")


def run_shopping(case: type[unittest.TestCase], fixtures: dict) -> dict:
  """Run a shopping test class against a fixture file; outcomes by name.

  The server profile is left unset and its fetch fails at once, so no
  capability or version check applies, and the agent server isn't started.
  """
  with tempfile.TemporaryDirectory() as directory:
    config = Path(directory) / "test_fixtures.json"
    config.write_text(json.dumps(fixtures), encoding="utf-8")
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(case)
    with (
      flagsaver.flagsaver(
        server_url="http://127.0.0.1:9", fixture_config=str(config)
      ),
      mock.patch.object(BaseIntegrationTest, "server_profile", None),
      mock.patch.object(BaseIntegrationTest, "_start_agent_server"),
      mock.patch.object(
        base_test, "fetch_server_profile", side_effect=OSError("offline")
      ),
    ):
      result = unittest.TextTestRunner(
        stream=io.StringIO(), resultclass=RecordingResult
      ).run(suite)
  prefix = f"{case.__module__}.{case.__qualname__}."
  return {
    test_id.removeprefix(prefix): outcome
    for test_id, outcome in result.outcomes.items()
  }


class RequireTriggerTest(unittest.TestCase):
  """Tests for ShoppingIntegrationTestBase.require_trigger."""

  def test_returns_a_declared_trigger(self):
    """Test that a declared trigger's value comes back."""

    class Example(ShoppingIntegrationTestBase):
      def test_one(self):
        """Read the known customer."""
        customer = self.require_trigger("known_customer")
        self.assertEqual(customer["email"], "john.doe@example.com")

    outcomes = run_shopping(Example, FLOWER_SHOP)
    self.assertEqual(outcomes["test_one"].status, PASSED)

  def test_skips_naming_the_key(self):
    """Test the skip for a trigger the server doesn't declare."""

    class Example(ShoppingIntegrationTestBase):
      def test_one(self):
        """Never gets past the trigger."""
        self.require_trigger("known_customer")
        self.fail("ran without the trigger")

    outcome = run_shopping(Example, {"test_fixtures": {}})["test_one"]
    self.assertEqual(outcome.status, SKIPPED)
    self.assertEqual(outcome.category, NO_TRIGGER)
    self.assertEqual(outcome.detail, "known_customer")

  def test_unknown_trigger_is_a_test_error(self):
    """Test that a name that isn't a trigger errors rather than skips."""

    class Example(ShoppingIntegrationTestBase):
      def test_one(self):
        """Ask for a key that isn't a trigger."""
        self.require_trigger("valid_item")

    outcome = run_shopping(Example, FLOWER_SHOP)["test_one"]
    self.assertEqual(outcome.status, ERROR)
    self.assertIn("is not a trigger", outcome.detail)


class RequireAnyTriggerTest(unittest.TestCase):
  """Tests for ShoppingIntegrationTestBase.require_any_trigger."""

  ITEM = "total_lines_item_sku"
  DESTINATION = "total_lines_destination"
  QUEBEC = {"address_region": "QC", "address_country": "CA"}

  def _ask(self, declared: dict, *keys: str, expect=None):
    """Run a test that asks for any of `keys`; return its outcome."""

    class Example(ShoppingIntegrationTestBase):
      def test_one(self):
        """Ask for the triggers and compare what comes back."""
        self.assertEqual(self.require_any_trigger(*keys), expect)

    return run_shopping(Example, {"test_fixtures": declared})["test_one"]

  def test_returns_the_first_declared_trigger_with_its_key(self):
    """Test that the order asked decides, not the order declared."""
    both = {self.DESTINATION: self.QUEBEC, self.ITEM: "split_tax_bouquet"}
    for declared, keys, expect in (
      (both, (self.ITEM, self.DESTINATION), (self.ITEM, "split_tax_bouquet")),
      (both, (self.DESTINATION, self.ITEM), (self.DESTINATION, self.QUEBEC)),
      (
        {self.DESTINATION: self.QUEBEC},
        (self.ITEM, self.DESTINATION),
        (self.DESTINATION, self.QUEBEC),
      ),
    ):
      with self.subTest(declared=sorted(declared), keys=keys):
        outcome = self._ask(declared, *keys, expect=expect)
        self.assertEqual(outcome.status, PASSED, outcome.detail)

  def test_a_malformed_trigger_reads_as_absent(self):
    """Test that the next key is used, as if the first were not declared."""
    outcome = self._ask(
      {self.ITEM: "   ", self.DESTINATION: self.QUEBEC},
      self.ITEM,
      self.DESTINATION,
      expect=(self.DESTINATION, self.QUEBEC),
    )
    self.assertEqual(outcome.status, PASSED, outcome.detail)

  def test_skips_naming_every_key(self):
    """Test the skip when the server declares none of the triggers."""
    outcome = self._ask({}, self.ITEM, self.DESTINATION)
    self.assertEqual(outcome.status, SKIPPED)
    self.assertEqual(outcome.category, NO_TRIGGER)
    self.assertEqual(
      outcome.detail, "total_lines_item_sku or total_lines_destination"
    )

  def test_unknown_trigger_is_a_test_error(self):
    """Test that a name that isn't a trigger errors, whatever is declared."""
    outcome = self._ask(
      {self.ITEM: "split_tax_bouquet"}, self.ITEM, "valid_item"
    )
    self.assertEqual(outcome.status, ERROR)
    self.assertIn("is not a trigger", outcome.detail)


class ReadmeTest(unittest.TestCase):
  """Tests that the fixtures README and the code agree."""

  def test_readme_lists_every_trigger(self):
    """Test that each trigger key has a row in the README."""
    text = README.read_text(encoding="utf-8")
    for key in DynamicFixtureContext.TRIGGERS:
      with self.subTest(key=key):
        self.assertIn(f"| `{key}`", text)

  def test_tests_ask_only_for_registered_triggers(self):
    """Test that every require_trigger call in the suites names a trigger.

    So does every name given to require_any_trigger, which takes several.
    """
    asked = set()
    either = set()
    for path in (ROOT / "shopping").rglob("*_test.py"):
      source = path.read_text("utf-8")
      asked.update(re.findall(r'require_trigger\("([^"]+)"\)', source))
      for names in re.findall(r"require_any_trigger\(([^)]*)\)", source):
        either.update(re.findall(r'"([^"]+)"', names))
    self.assertTrue(asked)
    self.assertTrue(either)
    self.assertLessEqual(asked | either, set(DynamicFixtureContext.TRIGGERS))

  def test_readme_names_existing_tests(self):
    """Test that the tests the trigger table names exist."""
    text = README.read_text(encoding="utf-8")
    table = text.split("## Triggers")[1].split("## Keys every server")[0]
    named = set(re.findall(r"`(\w+_test)\.(test_\w+)`", table))
    self.assertTrue(named)
    for module, method in sorted(named):
      with self.subTest(test=f"{module}.{method}"):
        matches = list((ROOT / "shopping").rglob(f"{module}.py"))
        self.assertEqual(len(matches), 1, module)
        self.assertIn(f"def {method}(", matches[0].read_text("utf-8"))


class FreeShippingFixtureIndependence(unittest.TestCase):
  """The two free-shipping rules must be separable in the shipped fixtures.

  The reference server ORs the subtotal rule with the item rule, so an item
  promotion covering `valid_item.sku` makes shipping free for the cart the
  threshold test builds, at any order value. The threshold test then holds
  whatever the subtotal rule does.
  """

  PROMOTIONS = ROOT / "shopping" / "fixtures" / "flower_shop" / "promotions.csv"
  PRODUCTS = ROOT / "shopping" / "fixtures" / "flower_shop" / "products.csv"
  RATES = ROOT / "shopping" / "fixtures" / "flower_shop" / "shipping_rates.csv"

  def test_free_shipping_item_differs_from_the_default_item(self):
    """The item promotion must not cover the item the threshold test orders."""
    fixtures = FLOWER_SHOP["test_fixtures"]
    self.assertNotEqual(
      fixtures["free_shipping_item_sku"],
      fixtures["valid_item"]["sku"],
      "the free-shipping item is the item every test orders by default, so"
      " the item rule makes shipping free for the threshold test's cart and"
      " that test can no longer fail when the subtotal rule is removed",
    )

  def test_no_item_promotion_covers_the_default_item(self):
    """Same invariant, read from the promotion data the server loads."""
    sku = FLOWER_SHOP["test_fixtures"]["valid_item"]["sku"]
    rows = list(
      csv.DictReader(io.StringIO(self.PROMOTIONS.read_text(encoding="utf-8")))
    )
    self.assertTrue(rows, "no promotions declared")
    for row in rows:
      if row.get("type") != "free_shipping":
        continue
      eligible = (row.get("eligible_item_ids") or "").strip()
      if not eligible:
        continue
      with self.subTest(promotion=row.get("id")):
        self.assertNotIn(
          sku,
          json.loads(eligible),
          f"promotion {row.get('id')!r} gives free shipping on {sku!r}, the"
          " default ordered item, which masks the subtotal threshold rule",
        )

  def test_no_order_value_promotion_covers_a_single_item_order(self):
    """Every declared order-value threshold must exceed a one-item order.

    Read from `promotions.csv`, the data the server loads, rather than from
    the declared fixture value: a promotion the fixtures never mention still
    makes shipping free, and then neither free-shipping test can attribute a
    zero-cost option to the rule it names.
    """
    fixtures = FLOWER_SHOP["test_fixtures"]
    sku_by_key = {
      "valid_item.sku": fixtures["valid_item"]["sku"],
      "free_shipping_item_sku": fixtures["free_shipping_item_sku"],
    }
    products = {
      row["id"]: int(row["price"])
      for row in csv.DictReader(
        io.StringIO(self.PRODUCTS.read_text(encoding="utf-8"))
      )
    }
    rows = list(
      csv.DictReader(io.StringIO(self.PROMOTIONS.read_text(encoding="utf-8")))
    )
    self.assertTrue(rows, "no promotions declared")
    for row in rows:
      if row.get("type") != "free_shipping":
        continue
      declared = (row.get("min_subtotal") or "").strip()
      if not declared:
        continue
      for key, sku in sku_by_key.items():
        with self.subTest(promotion=row.get("id"), sku=key):
          self.assertIn(sku, products, f"{sku!r} is not a declared product")
          self.assertLess(
            products[sku],
            int(declared),
            f"promotion {row.get('id')!r} gives free shipping at"
            f" {declared} minor units and one {sku!r} already costs"
            f" {products[sku]}, so a single-item order qualifies on order"
            " value and the free-shipping tests cannot tell the two rules"
            " apart",
          )

  def test_no_promotion_undercuts_the_declared_threshold(self):
    """No order-value promotion may fire below the declared threshold.

    The threshold test probes the largest order strictly below the declared
    threshold, not a single item, so a second promotion anywhere under it
    makes that probe see free shipping and the test skip.
    """
    declared = round(
      FLOWER_SHOP["test_fixtures"]["free_shipping_min_subtotal"] * 100
    )
    rows = list(
      csv.DictReader(io.StringIO(self.PROMOTIONS.read_text(encoding="utf-8")))
    )
    for row in rows:
      if row.get("type") != "free_shipping":
        continue
      amount = (row.get("min_subtotal") or "").strip()
      if not amount:
        continue
      with self.subTest(promotion=row.get("id")):
        self.assertGreaterEqual(
          int(amount),
          declared,
          f"promotion {row.get('id')!r} gives free shipping from"
          f" {amount} minor units, below the declared threshold of"
          f" {declared}, so the below-threshold probe sees a free option"
          " and the threshold test skips instead of checking the rule",
        )

  def test_no_shipping_rate_is_free(self):
    """No declared rate may cost nothing.

    A single free rate is enough to break attribution: the suite reads the
    cheapest option, so a zero-cost one appears whatever the promotions say,
    and both free-shipping tests skip. Requiring that some rate be priced is
    not enough, because the free one is the one they would find.
    """
    rows = list(
      csv.DictReader(io.StringIO(self.RATES.read_text(encoding="utf-8")))
    )
    self.assertTrue(rows, "no shipping rates declared")
    for row in rows:
      with self.subTest(rate=row.get("id")):
        self.assertGreater(
          int(row.get("price") or 0),
          0,
          f"rate {row.get('id')!r} is free, so a zero-cost option is offered"
          " whatever the promotions say and neither free-shipping rule can"
          " be attributed",
        )

  def test_no_declared_threshold_covers_a_single_item_order(self):
    """Both ordered items must sit below the declared threshold.

    Each free-shipping test orders one item: the threshold test orders
    `valid_item` and the item test orders `free_shipping_item_sku`. A
    declared threshold that one unit of either already meets puts the
    order-value rule over that cart, and the test that orders it skips
    instead of checking the rule it names. Both READMEs state the
    requirement for both items, so this guard reads both.

    `test_no_order_value_promotion_covers_a_single_item_order` checks the
    same invariant against the thresholds in `promotions.csv`, the data the
    server loads. This one checks the threshold the fixtures declare, which
    the server never sees and which the suite does its own arithmetic
    against.
    """
    fixtures = FLOWER_SHOP["test_fixtures"]
    threshold = round(fixtures["free_shipping_min_subtotal"] * 100)
    sku_by_key = {
      "valid_item.sku": fixtures["valid_item"]["sku"],
      "free_shipping_item_sku": fixtures["free_shipping_item_sku"],
    }
    rows = {
      row["id"]: row
      for row in csv.DictReader(
        io.StringIO(self.PRODUCTS.read_text(encoding="utf-8"))
      )
    }
    for key, sku in sku_by_key.items():
      with self.subTest(sku=key):
        self.assertIn(sku, rows, f"{sku!r} is not a declared product")
        price = int(rows[sku]["price"])
        self.assertLess(
          price,
          threshold,
          f"{key} is {sku!r}, which costs {price} minor units, and the"
          f" declared free-shipping threshold is {threshold}, so one unit"
          " already qualifies on order value and the test that orders it"
          " skips instead of checking the rule it names",
        )


if __name__ == "__main__":
  unittest.main()
