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

"""Unit tests for the catalog tests that take fixture triggers.

The sample server advertises no catalog capability, so a run against it
skips every test of `shopping/catalog/catalog_test.py`. Here the tests that
read a fixture trigger, and the helpers they use, run against a scripted
business served through `httpx.MockTransport`: one that follows the rule a
test checks, and ones that break it, each in its own way. No server, socket
or fixture file of the repository is needed.
"""

import copy
import io
import json
from pathlib import Path
import tempfile
from typing import Any
import unittest
from unittest import mock

from absl.testing import flagsaver
from framework import marker_check
from framework.base_test import BaseIntegrationTest
from framework.discovery import UcpProfile
from framework.outcomes import (
  CAPABILITY,
  FAILED,
  NO_TRIGGER,
  NOT_APPLICABLE,
  NOT_APPLICABLE_PREFIX,
  NOT_EXERCISED,
  PASSED,
  SKIPPED,
  Outcome,
  RecordingResult,
  skip_category,
)
import httpx
from shopping import base
from shopping.catalog import catalog_test
from tests.strict_store import failure

SEARCH = catalog_test.SEARCH
LOOKUP = catalog_test.LOOKUP
CHECKOUT = "dev.ucp.shopping.checkout"

ORIGIN = "https://store.example"
ENDPOINT = f"{ORIGIN}/ucp"
RELEASE = "2026-08-25"

# A product with two options and three variants; the first is featured.
RUNNER = "prod_runner"
BLUE_10 = "prod_runner_blue_10"
BLUE_12 = "prod_runner_blue_12"
RED_10 = "prod_runner_red_10"
RUNNER_VARIANTS = {
  BLUE_10: ("Blue", "10"),
  BLUE_12: ("Blue", "12"),
  RED_10: ("Red", "10"),
}
BLUE = {"name": "Color", "label": "Blue"}
RED = {"name": "Color", "label": "Red"}

# A 50 m cable spool at 25.00, with the price per metre as its unit price:
# the example of catalog/index.md, Distinction from unit price. The business
# also knows the spool by a SKU, a secondary identifier.
CABLE = "prod_cable"
SPOOL = "var_cable_50m"
SPOOL_SKU = "CBL-50"
SPOOL_PRICE = {"amount": 2500, "currency": "USD"}
UNIT_PRICE = {
  "amount": 50,
  "currency": "USD",
  "measure": {"value": 5000, "unit": "MTR", "scale": 2, "display_text": "m"},
  "reference": {"value": 1, "unit": "MTR", "display_text": "m"},
}

# Catch-weight produce priced per pound ($2.99/lb) and sold each at an
# estimated $0.80: checkout/index.md's Pricing basis example.
APPLES_PRODUCT = "prod_apples"
APPLES = "var_apples_lb"
APPLES_ESTIMATE = {"amount": 80, "currency": "USD"}
APPLES_UNIT_PRICE = {
  "amount": 299,
  "currency": "USD",
  "measure": {"value": 1, "unit": "LBR", "display_text": "lb"},
  "reference": {"value": 1, "unit": "LBR", "display_text": "lb"},
}

# The five triggers, as a server with this catalog declares them.
VARIANT = {"catalog_variant": {"product_id": RUNNER, "variant_id": BLUE_10}}
OPTIONS = {"catalog_product_with_options": {"id": RUNNER, "selected": [RED]}}
CATALOG_PRICED = {"catalog_unit_price_item_sku": SPOOL}
PRICED = {"unit_price_item_sku": APPLES}
PAGE = {"catalog_search_default_page_size": 10}

# Stands for "what the lookup returns" where get product may differ.
SAME = object()


def unit_price(**changes: Any) -> dict[str, Any]:
  """Return the spool's unit price with some members replaced.

  `measure` and `reference` take the members to replace within them.
  """
  changed = copy.deepcopy(UNIT_PRICE)
  for name, value in changes.items():
    if name in ("measure", "reference"):
      changed[name].update(value)
    else:
      changed[name] = value
  return changed


def profile(*capabilities: str, release: str = RELEASE) -> UcpProfile:
  """Return the profile of a business with a REST endpoint and capabilities."""
  return UcpProfile(Business.discovery(capabilities, release))


class Business:
  """A scripted catalog, with a checkout for one item, behind MockTransport.

  As built without options it follows every rule the tests below check. Each
  option makes it break one, or follow it in another way the rule allows.
  """

  def __init__(
    self,
    *,
    matches: int = 25,
    page_size: int | None = 10,
    page_fill: int | None = None,
    has_next_page_override: Any = None,
    search_unit_price: Any = None,
    empty_search: str = "400",
    missing: tuple[str, ...] = (),
    resolves_variant_ids: bool = True,
    repeats_product: bool = False,
    selected: str = "anchored",
    lookup_unit_price: Any = UNIT_PRICE,
    detail_unit_price: Any = SAME,
    lookup_status: int = 200,
    sells: bool = True,
    checkout_status: int = 201,
    checkout_raw_response: httpx.Response | None = None,
    echoes_unit_price: bool = True,
    line_unit_price_override: Any = None,
    prepend_bonus_line: bool = False,
    line_unit: str = "LBR",
  ) -> None:
    """Configure the business.

    Args:
      matches: How many products a search finds, whatever the query.
      page_size: The page size it applies to a search without `limit`. None:
        it applies none and returns every match.
      page_fill: How many products it puts on a page, when fewer than the
        page size: a Business MAY return fewer.
      has_next_page_override: Explicit `pagination.has_next_page` value.
      search_unit_price: Optional `unit_price` attached to search variants.
      empty_search: How it answers a search without a query or filters.
        "400" and "422": that status. "error_response": HTTP 200 with
        `ucp.status` "error". "error_message": HTTP 200 with an error
        message and no products. "served": it lists products. "no_results":
        an empty `products` and no message. "404" and "500": that status.
      missing: The catalog paths it answers 404, such as "/catalog/product".
      resolves_variant_ids: Whether a lookup resolves a variant ID.
      repeats_product: Whether a lookup returns a product once for each
        identifier that resolves to it.
      selected: What `product.selected` holds. "anchored": the featured
        variant's options, or the selections requested. "partial": one of
        the featured variant's options. "omitted": nothing, the member is
        absent. "empty": an empty list. "not_featured": the options of a
        variant that isn't the featured one. "ignores_request": the featured
        variant's options, whatever was requested. "strings": text.
      lookup_unit_price: The spool's `unit_price` in a lookup; None for none.
      detail_unit_price: Its `unit_price` in get product; `SAME` for the
        lookup's.
      lookup_status: The status of a lookup, when not 200.
      sells: Whether a checkout can be created; if not, Create Checkout
        answers with an error response and no line.
      echoes_unit_price: Whether a checkout line carries `item.unit_price`.
      checkout_status: HTTP status returned by `POST /checkout-sessions`.
      checkout_raw_response: Explicit response returned by Create Checkout.
      line_unit_price_override: Explicit `item.unit_price` on the checkout line.
      prepend_bonus_line: Prepend an unrelated line before the requested item.
      line_unit: The unit that line's `unit_price` is quoted per.

    """
    self.matches = matches
    self.page_size = page_size
    self.page_fill = page_fill
    self.has_next_page_override = has_next_page_override
    self.search_unit_price = search_unit_price
    self.empty_search = empty_search
    self.missing = missing
    self.resolves_variant_ids = resolves_variant_ids
    self.repeats_product = repeats_product
    self.selected = selected
    self.lookup_unit_price = lookup_unit_price
    self.detail_unit_price = (
      lookup_unit_price if detail_unit_price is SAME else detail_unit_price
    )
    self.lookup_status = lookup_status
    self.sells = sells
    self.checkout_status = checkout_status
    self.checkout_raw_response = checkout_raw_response
    self.echoes_unit_price = echoes_unit_price
    self.line_unit_price_override = line_unit_price_override
    self.prepend_bonus_line = prepend_bonus_line
    self.line_unit = line_unit
    # Every request received: its path below the endpoint, and its body.
    self.requests: list[tuple[str, dict[str, Any]]] = []

  # -- httpx plumbing -------------------------------------------------------

  def client(self) -> httpx.Client:
    """Return a client whose every request lands in this business."""
    return httpx.Client(transport=httpx.MockTransport(self.handle))

  def bodies(self, path: str) -> list[dict[str, Any]]:
    """Return the bodies of the requests a path received, in order."""
    return [body for sent, body in self.requests if sent == path]

  def handle(self, request: httpx.Request) -> httpx.Response:
    """Route one request."""
    if request.url.path == "/.well-known/ucp":
      return httpx.Response(
        200, json=self.discovery((SEARCH, LOOKUP, CHECKOUT), RELEASE)
      )
    prefix = httpx.URL(ENDPOINT).path
    assert request.url.path.startswith(prefix), request.url.path
    path = request.url.path[len(prefix) :]
    body = json.loads(request.content) if request.content else {}
    self.requests.append((path, body))
    if path in self.missing or request.method != "POST":
      return httpx.Response(404, json={"detail": f"no route {path}"})
    if path == "/catalog/search":
      return self._search(body)
    if path == "/catalog/lookup":
      return self._lookup(body)
    if path == "/catalog/product":
      return self._get_product(body)
    if path == "/checkout-sessions":
      return self._create_checkout(body)
    return httpx.Response(404, json={"detail": f"no route {path}"})

  @staticmethod
  def discovery(capabilities: tuple[str, ...], release: str) -> dict[str, Any]:
    """Return a discovery profile with a REST endpoint and capabilities."""
    return {
      "ucp": {
        "version": release,
        "services": {
          "dev.ucp.shopping": [
            {"version": release, "transport": "rest", "endpoint": ENDPOINT}
          ]
        },
        "capabilities": {name: [{"version": release}] for name in capabilities},
      }
    }

  @staticmethod
  def _ok(capability: str, **members: Any) -> httpx.Response:
    envelope = {
      "version": RELEASE,
      "capabilities": {capability: [{"version": RELEASE}]},
    }
    return httpx.Response(200, json={"ucp": envelope, **members})

  @staticmethod
  def _error(capability: str, code: str, content: str) -> dict[str, Any]:
    """Return the body of an error response: no resource, `ucp.status` error."""
    return {
      "ucp": {
        "version": RELEASE,
        "status": "error",
        "capabilities": {capability: [{"version": RELEASE}]},
      },
      "messages": [
        {
          "type": "error",
          "code": code,
          "content": content,
          "severity": "unrecoverable",
        }
      ],
    }

  # -- search ---------------------------------------------------------------

  def _search(self, body: dict[str, Any]) -> httpx.Response:
    if not body.get("query") and not body.get("filters"):
      return self._search_without_input()
    limit = (body.get("pagination") or {}).get("limit")
    size = self.page_size if limit is None else limit
    found = [
      {
        "id": f"prod_cable_{number}",
        "title": f"Cable {number}",
        "description": {"plain": f"Cable number {number}."},
        "price_range": {"min": SPOOL_PRICE, "max": SPOOL_PRICE},
        "variants": [
          {
            "id": f"var_cable_{number}",
            "title": f"Cable {number}",
            "description": {"plain": f"Cable number {number}."},
            "price": SPOOL_PRICE,
            **(
              {"unit_price": self.search_unit_price}
              if self.search_unit_price is not None
              else {}
            ),
          }
        ],
      }
      for number in range(self.matches)
    ]
    if size is None:
      return self._ok(SEARCH, products=found)
    more = len(found) > size
    pagination: dict[str, Any] = {
      "has_next_page": (
        self.has_next_page_override
        if self.has_next_page_override is not None
        else more
      )
    }
    if more:
      pagination["cursor"] = "page-2"
    fill = size if self.page_fill is None else self.page_fill
    page = found[: min(size, fill)]
    return self._ok(SEARCH, products=page, pagination=pagination)

  def _search_without_input(self) -> httpx.Response:
    content = "A search needs a query or a filter."
    answer = self.empty_search
    if answer.isdigit():
      return httpx.Response(
        int(answer), json={"code": "invalid_request", "content": content}
      )
    if answer == "error_response":
      return httpx.Response(
        200, json=self._error(SEARCH, "invalid_request", content)
      )
    if answer == "error_message":
      message = {"type": "error", "code": "invalid_request", "content": content}
      return self._ok(SEARCH, products=[], messages=[message])
    if answer == "no_results":
      return self._ok(SEARCH, products=[])
    return self._search({"query": "anything"})

  # -- lookup ---------------------------------------------------------------

  def _resolve(self, identifier: str) -> tuple[str, str, str] | None:
    """Return the product, variant and match of an identifier, if known."""
    if identifier == RUNNER:
      return RUNNER, BLUE_10, "featured"
    if identifier == CABLE:
      return CABLE, SPOOL, "featured"
    if identifier == SPOOL_SKU:
      return CABLE, SPOOL, "exact"
    if not self.resolves_variant_ids:
      return None
    if identifier in RUNNER_VARIANTS:
      return RUNNER, identifier, "exact"
    if identifier == SPOOL:
      return CABLE, SPOOL, "exact"
    if identifier == APPLES:
      return APPLES_PRODUCT, APPLES, "exact"
    return None

  def _lookup(self, body: dict[str, Any]) -> httpx.Response:
    if self.lookup_status != 200:
      return httpx.Response(
        self.lookup_status, json={"code": "identity_required"}
      )
    listed: list[dict[str, Any]] = []
    for identifier in dict.fromkeys(body.get("ids") or []):
      resolved = self._resolve(identifier)
      if resolved is None:
        continue
      product_id, variant_id, match = resolved
      product = next((p for p in listed if p["id"] == product_id), None)
      if product is None or self.repeats_product:
        product = self._product(product_id, [], self.lookup_unit_price)
        listed.append(product)
      variant = next(
        (v for v in product["variants"] if v["id"] == variant_id), None
      )
      if variant is None:
        variant = self._variant(variant_id, self.lookup_unit_price)
        product["variants"].append(variant)
      variant.setdefault("inputs", []).append(
        {"id": identifier, "match": match}
      )
    return self._ok(LOOKUP, products=listed)

  def _variant(self, variant_id: str, spool_unit_price: Any) -> dict[str, Any]:
    if variant_id == APPLES:
      variant: dict[str, Any] = {
        "id": APPLES,
        "title": "Organic Apples",
        "description": {"plain": "Priced per pound, sold each."},
        "price": dict(APPLES_ESTIMATE),
      }
      up = (
        APPLES_UNIT_PRICE
        if self.lookup_unit_price is UNIT_PRICE
        else self.lookup_unit_price
      )
      if up is not None:
        variant["unit_price"] = copy.deepcopy(up)
      return variant
    if variant_id == SPOOL:
      variant = {
        "id": SPOOL,
        "sku": SPOOL_SKU,
        "title": "Cable, 50 m",
        "description": {"plain": "A 50 m spool of cable."},
        "price": dict(SPOOL_PRICE),
      }
      if spool_unit_price is not None:
        variant["unit_price"] = copy.deepcopy(spool_unit_price)
      return variant
    color, size = RUNNER_VARIANTS[variant_id]
    return {
      "id": variant_id,
      "title": f"{color}, Size {size}",
      "description": {"plain": f"{color}, Size {size}"},
      "price": {"amount": 12000, "currency": "USD"},
      "options": [
        {"name": "Color", "label": color},
        {"name": "Size", "label": size},
      ],
    }

  def _product(
    self, product_id: str, variant_ids: list[str], spool_unit_price: Any
  ) -> dict[str, Any]:
    title = "Cable" if product_id == CABLE else "Runner"
    amount = SPOOL_PRICE if product_id == CABLE else {"amount": 12000}
    price = {"amount": amount["amount"], "currency": "USD"}
    return {
      "id": product_id,
      "title": title,
      "description": {"plain": f"{title}."},
      "price_range": {"min": price, "max": price},
      "variants": [
        self._variant(variant_id, spool_unit_price)
        for variant_id in variant_ids
      ],
    }

  # -- get product ----------------------------------------------------------

  def _get_product(self, body: dict[str, Any]) -> httpx.Response:
    identifier = body.get("id")
    if identifier in (CABLE, SPOOL):
      product = self._product(CABLE, [SPOOL], self.detail_unit_price)
      return self._ok(LOOKUP, product=product)
    if identifier == RUNNER:
      requested = body.get("selected")
      featured = BLUE_10
    elif identifier in RUNNER_VARIANTS:
      # A variant ID decides the selection; `selected` is ignored.
      requested = None
      featured = identifier
    else:
      return httpx.Response(
        200,
        json=self._error(
          LOOKUP, "not_found", f"Product not found: {identifier}"
        ),
      )

    own = [dict(BLUE, label=RUNNER_VARIANTS[featured][0])]
    own.append({"name": "Size", "label": RUNNER_VARIANTS[featured][1]})
    chosen = own
    variant_ids = [featured]
    if requested and self.selected != "ignores_request":
      wanted = catalog_test.selections(requested)
      matching = [
        variant_id
        for variant_id in RUNNER_VARIANTS
        if wanted
        <= catalog_test.selections(self._variant(variant_id, None)["options"])
      ]
      if matching:
        chosen, variant_ids = requested, matching
    elif self.selected == "partial":
      chosen = own[:1]
      variant_ids = [
        variant_id
        for variant_id, (color, _) in RUNNER_VARIANTS.items()
        if color == own[0]["label"]
      ]
    product = self._product(RUNNER, variant_ids, None)
    product["options"] = [
      {"name": "Color", "values": [{"label": "Blue"}, {"label": "Red"}]},
      {"name": "Size", "values": [{"label": "10"}, {"label": "12"}]},
    ]
    if self.selected == "empty":
      product["selected"] = []
    elif self.selected == "strings":
      product["selected"] = [f"{s['name']}: {s['label']}" for s in chosen]
    elif self.selected == "not_featured":
      product["selected"] = [RED, {"name": "Size", "label": "10"}]
    elif self.selected == "duplicate_axis":
      product["selected"] = [BLUE, RED]
    elif self.selected != "omitted":
      product["selected"] = chosen
    return self._ok(LOOKUP, product=product)

  # -- checkout -------------------------------------------------------------

  def _create_checkout(self, body: dict[str, Any]) -> httpx.Response:
    if self.checkout_raw_response is not None:
      return self.checkout_raw_response
    if self.checkout_status != 201:
      return httpx.Response(
        self.checkout_status,
        json={"code": "invalid_item", "content": "Item unavailable"},
      )
    if not self.sells:
      return httpx.Response(
        200, json=self._error(CHECKOUT, "not_found", "No such item.")
      )
    requested_id = body["line_items"][0]["item"]["id"]
    item: dict[str, Any] = {
      "id": requested_id,
      "title": "Organic Apples",
      "price": APPLES_ESTIMATE["amount"],
    }
    if self.line_unit_price_override is not None:
      item["unit_price"] = self.line_unit_price_override
    elif self.echoes_unit_price:
      up = copy.deepcopy(APPLES_UNIT_PRICE)
      up["measure"]["unit"] = self.line_unit
      up["reference"]["unit"] = self.line_unit
      item["unit_price"] = up
    totals = [
      {"type": "subtotal", "amount": APPLES_ESTIMATE["amount"]},
      {"type": "total", "amount": APPLES_ESTIMATE["amount"]},
    ]
    line_items = [{"id": "li_1", "item": item, "quantity": 1, "totals": totals}]
    if self.prepend_bonus_line:
      line_items.insert(
        0,
        {
          "id": "li_bonus",
          "item": {"id": "bonus_bag", "title": "Free Bag", "price": 0},
          "quantity": 1,
          "totals": [{"type": "total", "amount": 0}],
        },
      )
    checkout = {
      "ucp": {"version": RELEASE},
      "id": "chk_1",
      "status": "incomplete",
      "currency": "USD",
      "line_items": line_items,
      "totals": totals,
      "links": [],
    }
    return httpx.Response(201, json=checkout)


def wired(
  case: type[BaseIntegrationTest],
  method: str,
  business: Business,
  fixtures: dict[str, Any] | None = None,
  query: str | None = "cable",
) -> BaseIntegrationTest:
  """Return a catalog test whose requests land in a business.

  The test's `setUp` is not run: it would look for a server. The caller
  calls the test method itself.

  Args:
    case: The suite's test class.
    method: The name of the test method the instance is for.
    business: The scripted business that answers its requests.
    fixtures: What `test_fixtures` declares, such as `catalog_variant`.
    query: The `catalog.search_query` of the conformance input, if any.

  """
  test = case(method)
  test.client = business.client()
  test.endpoint = ENDPOINT
  test._shopping_service_endpoint = ENDPOINT
  test.conformance_config = {}
  test.catalog_config = {"search_query": query} if query else {}
  test.fixture_ctx = base.DynamicFixtureContext(
    {"test_fixtures": fixtures or {}}
  )
  return test


def run(
  case: type[BaseIntegrationTest],
  method: str,
  server_profile: UcpProfile,
  business: Business,
  fixtures: dict[str, Any],
) -> Outcome:
  """Run one catalog test from its `setUp` on; return its outcome.

  The run takes the fixtures and the conformance input from files, as a run
  against a server does. The profile is the one given, the agent server
  isn't started, and the client the test builds lands in the business.
  """
  real_client = httpx.Client

  def client(**options: Any) -> httpx.Client:
    return real_client(
      transport=httpx.MockTransport(business.handle), **options
    )

  with tempfile.TemporaryDirectory() as directory:
    fixture_config = Path(directory) / "test_fixtures.json"
    fixture_config.write_text(
      json.dumps({"test_fixtures": fixtures}), encoding="utf-8"
    )
    conformance_input = Path(directory) / "conformance_input.json"
    conformance_input.write_text(
      json.dumps({"ucp_version": RELEASE, "catalog": {"search_query": "c"}}),
      encoding="utf-8",
    )
    with (
      flagsaver.flagsaver(
        server_url=ORIGIN,
        fixture_config=str(fixture_config),
        conformance_input=str(conformance_input),
      ),
      mock.patch.object(BaseIntegrationTest, "server_profile", server_profile),
      mock.patch.object(BaseIntegrationTest, "_start_agent_server"),
      mock.patch.object(httpx, "Client", client),
    ):
      result = unittest.TextTestRunner(
        stream=io.StringIO(), resultclass=RecordingResult
      ).run(unittest.TestSuite([case(method)]))
  (outcome,) = result.outcomes.values()
  return outcome


class CatalogCase(unittest.TestCase):
  """What the tests below share: how a skip is read."""

  def skip_of(self, call: Any) -> tuple[str, str]:
    """Call what must skip the test; return the skip's category and detail."""
    with self.assertRaises(unittest.SkipTest) as skipped:
      call()
    return skip_category(str(skipped.exception))


class UnitPriceProblemsTest(unittest.TestCase):
  """Tests for `unit_price_problems`, the rules CATALOG-0003 to -0009."""

  def problems(self, declared: dict[str, Any], price: Any = None) -> list[str]:
    """Return the problems of a unit price beside the spool's price."""
    return base.unit_price_problems(
      declared, SPOOL_PRICE if price is None else price
    )

  def test_the_specification_example_holds(self) -> None:
    """A 50 m spool at 25.00 costs 0.50 per metre."""
    self.assertEqual(self.problems(UNIT_PRICE), [])

  def test_either_rounding_of_a_fraction_is_accepted(self) -> None:
    """The Business rounds once by its own rules: 133.33 is 133 or 134."""
    price = {"amount": 1000, "currency": "USD"}
    bottle = {"measure": {"value": 750, "unit": "MLT", "scale": 0}}
    bottle["reference"] = {"value": 100, "unit": "MLT"}
    for amount in (133, 134):
      with self.subTest(amount=amount):
        declared = unit_price(amount=amount, **bottle)
        self.assertEqual(self.problems(declared, price), [])
    for amount in (132, 135, 1333):
      with self.subTest(amount=amount):
        declared = unit_price(amount=amount, **bottle)
        (problem,) = self.problems(declared, price)
        self.assertIn("expected 133 or 134", problem)
        self.assertIn(f"got {amount}", problem)
        self.assertIn("CATALOG-0008", problem)

  def test_each_measure_counts_in_its_own_scale(self) -> None:
    """1.25 kg at 12.99 is 1.04 per 0.1 kg: both scales take part."""
    price = {"amount": 1299, "currency": "USD"}
    pack = {"measure": {"value": 125, "unit": "KGM", "scale": 2}}
    pack["reference"] = {"value": 1, "unit": "KGM", "scale": 1}
    self.assertEqual(self.problems(unit_price(amount=104, **pack), price), [])
    self.assertEqual(self.problems(unit_price(amount=103, **pack), price), [])
    # With a scale left out of the sum the result is ten times off.
    for amount in (10, 1039, 1040):
      with self.subTest(amount=amount):
        (problem,) = self.problems(unit_price(amount=amount, **pack), price)
        self.assertIn("expected 103 or 104", problem)

  def test_a_free_item_has_a_comparator_of_zero(self) -> None:
    """A price of 0 gives 0, and nothing else."""
    free = {"amount": 0, "currency": "USD"}
    self.assertEqual(self.problems(unit_price(amount=0), free), [])
    self.assertIn("expected 0", self.problems(UNIT_PRICE, free)[0])

  def test_measure_values_are_positive_integers(self) -> None:
    """CATALOG-0003: a value of zero, a fraction or a boolean is refused."""
    for name in ("measure", "reference"):
      for value in (0, -1, 1.5, True, "1", None):
        with self.subTest(name=name, value=value):
          problems = self.problems(unit_price(**{name: {"value": value}}))
          self.assertEqual(len(problems), 1, problems)
          self.assertIn(
            f"{name}.value: expected a positive integer", problems[0]
          )
          self.assertIn(f"got {value!r}", problems[0])
          self.assertIn("CATALOG-0003", problems[0])

  def test_the_currency_is_the_price_currency(self) -> None:
    """CATALOG-0004 and -0007: another currency, blank, or none is refused."""
    for currency in ("EUR", "usd", "", "   ", None, 840):
      with self.subTest(currency=currency):
        (problem,) = self.problems(unit_price(currency=currency))
        self.assertIn("expected `price.currency` 'USD'", problem)
        self.assertIn(f"got {currency!r}", problem)
        self.assertIn("CATALOG-0004", problem)
        self.assertIn("CATALOG-0007", problem)

  def test_both_measures_use_one_unit(self) -> None:
    """CATALOG-0005 and -0007: meters are not compared with centimeters."""
    for unit in ("CMT", "", "   ", None):
      with self.subTest(unit=unit):
        problems = self.problems(unit_price(reference={"unit": unit}))
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("identical", problems[0])
        self.assertIn(f"got 'MTR' and {unit!r}", problems[0])
        self.assertIn("CATALOG-0005", problems[0])
        self.assertIn("CATALOG-0007", problems[0])
    self.assertTrue(
      self.problems(
        unit_price(measure={"unit": "  "}, reference={"unit": "  "})
      )
    )

  def test_the_amount_is_an_integer_of_minor_units(self) -> None:
    """CATALOG-0009: text, fraction, negative, or nothing is not an amount."""
    for amount in ("50", 50.5, -50, None, True):
      with self.subTest(amount=amount):
        (problem,) = self.problems(unit_price(amount=amount))
        self.assertIn(
          "amount: expected a non-negative integer of minor units", problem
        )
        self.assertIn("CATALOG-0009", problem)
    (problem,) = self.problems(
      unit_price(amount=50), {"amount": -2500, "currency": "USD"}
    )
    self.assertIn("non-negative integer of minor units", problem)

  def test_a_number_without_a_fraction_is_an_integer(self) -> None:
    """JSON Schema counts 5000.0 as an integer, so it is no problem."""
    declared = unit_price(
      amount=50.0,
      measure={"value": 5000.0, "scale": 2.0},
      reference={"value": 1.0},
    )
    price = {"amount": 2500.0, "currency": "USD"}
    self.assertEqual(self.problems(declared, price), [])

  def test_scale_is_optional_and_bounded(self) -> None:
    """An omitted scale is 0; null or out-of-range scales are rejected."""
    for scale in (None, -1, 16, 0.5, "2", True):
      with self.subTest(scale=scale):
        (problem,) = self.problems(unit_price(measure={"scale": scale}))
        self.assertIn(
          "measure.scale: expected an integer from 0 to 15", problem
        )
        self.assertIn(f"got {scale!r}", problem)

  def test_huge_price_amount_formats_without_overflow(self) -> None:
    """An arbitrarily large JSON integer does not raise OverflowError."""
    huge_price = {"amount": 10**400, "currency": "USD"}
    (problem,) = self.problems(unit_price(amount=0), huge_price)
    self.assertIn("CATALOG-0008", problem)

  def test_line_unit_price_problems_checks_required_fields(self) -> None:
    """line_unit_price_problems validates shape without ratio-checking price."""
    self.assertEqual(
      base.line_unit_price_problems(APPLES_UNIT_PRICE, currency="USD"), []
    )
    self.assertTrue(base.line_unit_price_problems({}, currency="USD"))
    self.assertTrue(
      base.line_unit_price_problems(
        {"reference": {"unit": "LBR"}}, currency="USD"
      )
    )
    self.assertTrue(
      base.line_unit_price_problems(APPLES_UNIT_PRICE, currency="EUR")
    )

  def test_a_malformed_object_is_one_problem(self) -> None:
    """What isn't an object is reported once, without its members."""
    self.assertEqual(
      base.unit_price_problems(50, SPOOL_PRICE, where="variant v1 unit_price"),
      ["variant v1 unit_price: expected an object, got 50"],
    )
    self.assertEqual(
      self.problems(UNIT_PRICE, 2500),
      ["unit_price: the `price` beside it is not an object: 2500"],
    )
    declared = copy.deepcopy(UNIT_PRICE)
    declared["measure"] = "50 m"
    del declared["reference"]
    self.assertEqual(
      self.problems(declared),
      [
        "unit_price.measure: expected an object, got '50 m'",
        "unit_price.reference: expected an object, got None",
      ],
    )

  def test_a_price_without_an_amount_leaves_no_result(self) -> None:
    """The comparator is derived from `price.amount`, which must be there."""
    (problem,) = self.problems(UNIT_PRICE, {"currency": "USD"})
    self.assertIn("`price.amount` is None", problem)

  def test_every_problem_is_reported(self) -> None:
    """A unit price that breaks each rule gets a line for each."""
    declared = unit_price(
      amount=5000,
      currency="EUR",
      measure={"value": 0},
      reference={"unit": "CMT"},
    )
    problems = "\n".join(self.problems(declared))
    for rule in ("CATALOG-0003", "CATALOG-0004", "CATALOG-0005"):
      self.assertIn(rule, problems)
    # Without a measure value there is no result to compare the amount with.
    self.assertNotIn("CATALOG-0008", problems)


class ResponseHelpersTest(unittest.TestCase):
  """Tests for the module's helpers that read a response."""

  def test_refused_reads_every_error_posture(self) -> None:
    """A 400, a 422, an error response and an error message all refuse."""
    error = {"type": "error", "code": "invalid_request", "content": "No input."}
    refusals = (
      httpx.Response(400, json={"code": "invalid_request"}),
      httpx.Response(400, text="Bad Request"),
      httpx.Response(422, json={"detail": "query is required"}),
      httpx.Response(200, json={"ucp": {"status": "error"}, "messages": []}),
      httpx.Response(200, json={"products": [], "messages": [error]}),
      httpx.Response(200, json={"messages": [error]}),
    )
    for response in refusals:
      with self.subTest(status=response.status_code, body=response.text):
        self.assertTrue(catalog_test.refused(response))

  def test_refused_is_false_for_a_served_request_and_other_statuses(
    self,
  ) -> None:
    """Products, an empty result, or a status that says something else."""
    error = {"type": "error", "code": "invalid_request", "content": "No input."}
    warning = dict(error, type="warning")
    product = {"id": "prod_cable"}
    answers = (
      httpx.Response(200, json={"products": [product]}),
      httpx.Response(200, json={"products": []}),
      httpx.Response(200, json={"products": [product], "messages": [error]}),
      httpx.Response(200, json={"products": [], "messages": [warning]}),
      httpx.Response(200, json={"ucp": {"status": "success"}, "products": []}),
      httpx.Response(200, json=[]),
      httpx.Response(200, text="OK"),
      httpx.Response(201, json={"ucp": {"status": "error"}}),
      httpx.Response(401, json={"code": "identity_required"}),
      httpx.Response(404, json={"detail": "Not Found"}),
      httpx.Response(429),
      httpx.Response(500),
    )
    for response in answers:
      with self.subTest(status=response.status_code, body=response.text):
        self.assertFalse(catalog_test.refused(response))

  def test_selections_are_name_and_label_pairs(self) -> None:
    """Entries without both, and anything that isn't a list, give nothing."""
    self.assertEqual(
      catalog_test.selections(
        [
          BLUE,
          {"name": "Size", "label": "10", "id": "size_10"},
          {"name": "Width"},
          {"label": "Wide"},
          {"name": "Fit", "label": 3},
          "Color: Blue",
        ]
      ),
      {("Color", "Blue"), ("Size", "10")},
    )
    for nothing in (None, {}, "Color: Blue", BLUE):
      with self.subTest(options=nothing):
        self.assertEqual(catalog_test.selections(nothing), set())

  def test_resolved_variant_follows_inputs_then_ids(self) -> None:
    """The variant is the one whose `inputs` names the identifier."""
    first = {"id": "v1", "inputs": [{"id": "p1", "match": "featured"}]}
    second = {"id": "v2", "inputs": [{"id": "SKU-2", "match": "exact"}]}
    products = [{"id": "p1", "variants": [first, second]}]
    self.assertIs(catalog_test.resolved_variant(products, "p1"), first)
    self.assertIs(catalog_test.resolved_variant(products, "SKU-2"), second)
    # Without `inputs`: the variant's own ID, then the product's.
    bare = [{"id": "p1", "variants": [{"id": "v1"}, {"id": "v2"}]}]
    self.assertEqual(catalog_test.resolved_variant(bare, "v2"), {"id": "v2"})
    self.assertEqual(catalog_test.resolved_variant(bare, "p1"), {"id": "v1"})
    self.assertIsNone(catalog_test.resolved_variant(bare, "SKU-2"))
    # `inputs` wins over an ID, wherever in the response it is.
    mixed = [
      {"id": "p1", "variants": [{"id": "x"}]},
      {"id": "p2", "variants": [{"id": "y", "inputs": [{"id": "p1"}]}]},
    ]
    self.assertEqual(catalog_test.resolved_variant(mixed, "p1")["id"], "y")

  def test_resolved_variant_reads_any_json(self) -> None:
    """A response of another shape resolves nothing, without an error."""
    for products in (
      None,
      {},
      "products",
      ["prod_cable"],
      [{"id": "p1"}],
      [{"id": "p1", "variants": None}],
      [{"id": "p1", "variants": "v1"}],
      [{"id": "p1", "variants": ["v1", None]}],
      [{"id": "p1", "variants": [{"id": "v1", "inputs": "p9"}]}],
      [{"id": "p1", "variants": [{"id": "v1", "inputs": ["p9", None]}]}],
    ):
      with self.subTest(products=products):
        self.assertIsNone(catalog_test.resolved_variant(products, "p9"))

  def test_reference_unit(self) -> None:
    """The unit a unit price is quoted per, or None when it names none."""
    self.assertEqual(catalog_test.reference_unit(UNIT_PRICE), "MTR")
    for nothing in (
      None,
      50,
      {},
      {"reference": "m"},
      {"reference": {}},
      {"reference": {"unit": "   "}},
    ):
      with self.subTest(unit_price=nothing):
        self.assertIsNone(catalog_test.reference_unit(nothing))
    self.assertIsNone(catalog_test.reference_unit({"reference": {"unit": 1}}))


class TriggersTest(CatalogCase):
  """Tests that a catalog test reads the fixture triggers, without checkout."""

  def test_require_trigger_returns_the_value_or_skips(self) -> None:
    """A declared trigger comes back; an undeclared one skips, by its name."""
    test = wired(catalog_test.CatalogLookupTest, "runTest", Business(), VARIANT)
    self.assertEqual(
      test.require_trigger("catalog_variant"),
      {"product_id": RUNNER, "variant_id": BLUE_10},
    )
    self.assertEqual(
      self.skip_of(lambda: test.require_trigger("unit_price_item_sku")),
      (NO_TRIGGER, "unit_price_item_sku"),
    )
    # A name that isn't a trigger is a mistake in a test, not a skip.
    with self.assertRaises(KeyError):
      test.require_trigger("search_query")

  def test_the_catalog_classes_require_no_checkout(self) -> None:
    """Search and lookup tests run on their capability alone."""
    for case, capabilities in (
      (catalog_test.CatalogSearchTest, {SEARCH}),
      (catalog_test.CatalogLookupTest, {LOOKUP}),
      (catalog_test.CatalogLineItemTest, {LOOKUP, CHECKOUT}),
    ):
      with self.subTest(case=case.__name__):
        self.assertEqual(
          marker_check.required_capabilities(case, None), capabilities
        )

  def test_the_line_item_test_builds_on_the_checkout_base_alone(self) -> None:
    """One `setUp` chain: the checkout tests' base, not the catalog's too."""
    self.assertEqual(
      catalog_test.CatalogLineItemTest.__mro__[1:3],
      (base.ShoppingIntegrationTestBase, BaseIntegrationTest),
    )
    self.assertNotIn(
      catalog_test.CatalogTestBase, catalog_test.CatalogLineItemTest.__mro__
    )

  def test_setup_reads_the_fixture_file_on_a_catalog_only_business(
    self,
  ) -> None:
    """A business with a catalog and no checkout runs the trigger tests."""
    outcome = run(
      catalog_test.CatalogLookupTest,
      "test_lookup_supports_product_and_variant_ids",
      profile(SEARCH, LOOKUP),
      Business(),
      VARIANT,
    )
    self.assertEqual(outcome.status, PASSED, outcome.detail)

    outcome = run(
      catalog_test.CatalogLookupTest,
      "test_lookup_supports_product_and_variant_ids",
      profile(SEARCH, LOOKUP),
      Business(),
      {},
    )
    self.assertEqual(outcome, Outcome(SKIPPED, "catalog_variant", NO_TRIGGER))

  def test_setup_gates_the_line_item_test_on_both_capabilities(self) -> None:
    """Without a checkout it is not run; with both it runs, and passes."""
    method = "test_line_item_echoes_unit_price_when_pricing_basis_differs"
    business = Business()
    outcome = run(
      catalog_test.CatalogLineItemTest,
      method,
      profile(SEARCH, LOOKUP),
      business,
      PRICED,
    )
    self.assertEqual(
      outcome,
      Outcome(SKIPPED, f"'{CHECKOUT}' (min_version: any)", CAPABILITY),
    )
    self.assertEqual(business.requests, [])

    outcome = run(
      catalog_test.CatalogLineItemTest,
      method,
      profile(CHECKOUT),
      business,
      PRICED,
    )
    self.assertEqual(
      outcome, Outcome(SKIPPED, f"'{LOOKUP}' (min_version: any)", CAPABILITY)
    )
    self.assertEqual(business.requests, [])

    outcome = run(
      catalog_test.CatalogLineItemTest,
      method,
      profile(LOOKUP, CHECKOUT),
      business,
      PRICED,
    )
    self.assertEqual(outcome.status, PASSED, outcome.detail)
    self.assertEqual(
      [path for path, _ in business.requests],
      ["/checkout-sessions", "/catalog/lookup"],
    )

  def test_rules_of_2026_08_25_do_not_apply_to_an_older_business(self) -> None:
    """The unit-price and page-size tests are not applicable before it."""
    older = profile(SEARCH, LOOKUP, CHECKOUT, release="2026-04-08")
    declared = {**VARIANT, **OPTIONS, **PRICED, **PAGE}
    for case, method in (
      (catalog_test.CatalogLookupTest, "test_variant_unit_price_invariants"),
      (
        catalog_test.CatalogSearchTest,
        "test_search_variant_unit_price_invariants",
      ),
      (
        catalog_test.CatalogLineItemTest,
        "test_line_item_echoes_unit_price_when_pricing_basis_differs",
      ),
      (
        catalog_test.CatalogSearchTest,
        "test_search_without_limit_applies_default_page_size",
      ),
    ):
      with self.subTest(test=method):
        business = Business()
        outcome = run(case, method, older, business, declared)
        self.assertEqual(outcome.status, NOT_APPLICABLE, outcome)
        self.assertEqual(business.requests, [])
    for case, method in (
      (catalog_test.CatalogSearchTest, "test_empty_search_request_is_rejected"),
      (
        catalog_test.CatalogLookupTest,
        "test_lookup_and_product_endpoints_are_available",
      ),
      (
        catalog_test.CatalogLookupTest,
        "test_lookup_returns_product_once_for_multiple_identifiers",
      ),
      (
        catalog_test.CatalogLookupTest,
        "test_get_product_includes_effective_selected_options",
      ),
    ):
      with self.subTest(test=method):
        outcome = run(case, method, older, Business(), declared)
        self.assertEqual(outcome.status, PASSED, outcome)


class SearchTestsTest(CatalogCase):
  """The two search tests, against businesses that follow the rule or don't."""

  EMPTY = "test_empty_search_request_is_rejected"
  PAGE_SIZE = "test_search_without_limit_applies_default_page_size"

  def search_test(self, method: str, business: Business, **options: Any):
    """Return a search test wired to a business."""
    return wired(catalog_test.CatalogSearchTest, method, business, **options)

  def test_a_refused_empty_search_passes_in_every_posture(self) -> None:
    """A 400, a 422, an error response and an error message all pass."""
    for answer in ("400", "422", "error_response", "error_message"):
      with self.subTest(empty_search=answer):
        business = Business(empty_search=answer)
        self.search_test(
          self.EMPTY, business
        ).test_empty_search_request_is_rejected()
        # Both requests went out: no input at all, and `context` alone.
        self.assertEqual(
          business.bodies("/catalog/search"),
          [{}, {"context": {"address_country": "US"}}],
        )

  def test_a_served_empty_search_fails(self) -> None:
    """Products, an empty result, or an unrelated status is not a refusal."""
    for answer, sent in (
      ("served", "HTTP 200"),
      ("no_results", 'HTTP 200 {"ucp"'),
      ("404", "HTTP 404"),
      ("500", "HTTP 500"),
    ):
      with self.subTest(empty_search=answer):
        test = self.search_test(self.EMPTY, Business(empty_search=answer))
        message = failure(test.test_empty_search_request_is_rejected)
        self.assertIn("MUST be refused (400 or 422, or an error", message)
        # Each request the server served is named, with what it answered.
        self.assertIn(f"an empty body: {sent}", message)
        self.assertIn(f"a body with only `context`: {sent}", message)

  def test_the_page_size_test_needs_its_trigger_and_a_query(self) -> None:
    """It skips, without a request, when either is not declared."""
    business = Business()
    test = self.search_test(self.PAGE_SIZE, business)
    self.assertEqual(
      self.skip_of(test.test_search_without_limit_applies_default_page_size),
      (NO_TRIGGER, "catalog_search_default_page_size"),
    )
    test = self.search_test(self.PAGE_SIZE, business, fixtures=PAGE, query=None)
    self.assertEqual(
      self.skip_of(test.test_search_without_limit_applies_default_page_size),
      (NO_TRIGGER, "catalog.search_query in the conformance input"),
    )
    self.assertEqual(business.requests, [])

  def test_a_page_cut_at_the_default_passes(self) -> None:
    """25 matches and a default of 10: ten come back, with a next page."""
    business = Business(matches=25, page_size=10)
    test = self.search_test(self.PAGE_SIZE, business, fixtures=PAGE)
    test.test_search_without_limit_applies_default_page_size()
    # The request names no limit: that is the case the rule speaks of.
    self.assertEqual(business.bodies("/catalog/search"), [{"query": "cable"}])

  def test_fewer_results_than_the_default_pass(self) -> None:
    """A Business MAY return fewer than the default; the count isn't it."""
    for fill in (1, 7, 9):
      with self.subTest(page_fill=fill):
        business = Business(matches=25, page_size=10, page_fill=fill)
        test = self.search_test(self.PAGE_SIZE, business, fixtures=PAGE)
        test.test_search_without_limit_applies_default_page_size()
    # A default smaller than the one declared is the Business's to choose.
    business = Business(matches=25, page_size=5)
    test = self.search_test(self.PAGE_SIZE, business, fixtures=PAGE)
    test.test_search_without_limit_applies_default_page_size()

  def test_an_unbounded_answer_fails(self) -> None:
    """Every match at once, more than the default, applied no page size."""
    for business in (
      Business(matches=25, page_size=None),
      Business(matches=11, page_size=None),
      Business(matches=25, page_size=20),
    ):
      with self.subTest(matches=business.matches, page=business.page_size):
        test = self.search_test(self.PAGE_SIZE, business, fixtures=PAGE)
        message = failure(
          test.test_search_without_limit_applies_default_page_size
        )
        returned = business.page_size or business.matches
        self.assertIn("MUST apply the default page size, 10", message)
        self.assertIn(f"it returned {returned} products", message)

  def test_a_query_that_fits_on_a_page_shows_nothing(self) -> None:
    """With no more matches than the default, the test skips, saying why."""
    for business in (
      Business(matches=10, page_size=10),
      Business(matches=3, page_size=10),
      Business(matches=3, page_size=None),
      Business(matches=0, page_size=10),
      Business(matches=8, page_size=10, has_next_page_override="false"),
    ):
      with self.subTest(matches=business.matches, page=business.page_size):
        test = self.search_test(self.PAGE_SIZE, business, fixtures=PAGE)
        category, detail = self.skip_of(
          test.test_search_without_limit_applies_default_page_size
        )
        self.assertEqual(category, NO_TRIGGER)
        self.assertEqual(
          detail,
          "a catalog.search_query that matches more products than "
          "catalog_search_default_page_size (10): the search returned "
          f"{business.matches} and reports no next page",
        )

  def test_empty_page_claiming_next_page_fails(self) -> None:
    """Returning 0 products while claiming has_next_page=True fails."""
    business = Business(matches=25, page_size=10, page_fill=0)
    test = self.search_test(self.PAGE_SIZE, business, fixtures=PAGE)
    self.assertIn(
      "non-empty default page",
      failure(test.test_search_without_limit_applies_default_page_size),
    )

  def test_search_unit_price_invariants_pass_skip_and_fail(self) -> None:
    """Search-only unit_price check skips if absent, passes valid, fails bad."""
    method = "test_search_variant_unit_price_invariants"
    skip_test = self.search_test(method, Business(search_unit_price=None))
    self.assertEqual(
      self.skip_of(getattr(skip_test, method)),
      (
        NOT_EXERCISED,
        "no variant returned by /catalog/search carries `unit_price`",
      ),
    )
    ok_test = self.search_test(method, Business(search_unit_price=UNIT_PRICE))
    getattr(ok_test, method)()
    bad_test = self.search_test(
      method, Business(search_unit_price=unit_price(amount=99))
    )
    self.assertIn("CATALOG-0008", failure(getattr(bad_test, method)))

  def test_search_unit_price_skips_distinct_catch_weight_trigger(self) -> None:
    """A catch-weight `unit_price_item_sku` is excluded from search check."""
    method = "test_search_variant_unit_price_invariants"
    for trigger_id in ("var_cable_0", "prod_cable_0"):
      with self.subTest(trigger_id=trigger_id):
        test = self.search_test(
          method,
          Business(matches=1, search_unit_price=unit_price(amount=99)),
          fixtures={"unit_price_item_sku": trigger_id},
        )
        self.assertEqual(self.skip_of(getattr(test, method))[0], NOT_EXERCISED)
    # When catalog_unit_price_item_sku names the same SKU, it is still checked.
    same_test = self.search_test(
      method,
      Business(matches=1, search_unit_price=unit_price(amount=99)),
      fixtures={
        "unit_price_item_sku": "var_cable_0",
        "catalog_unit_price_item_sku": "var_cable_0",
      },
    )
    self.assertIn("CATALOG-0008", failure(getattr(same_test, method)))


class ConditionBusiness(Business):
  """A catalog whose variants state `condition`, behind MockTransport.

  Three products: a phone sold new and refurbished, a case sold new, and a
  gift card with no stated condition. As built it follows ucp#1070; each
  fault breaks one rule.
  """

  def __init__(self, fault: str | None = None, **options: Any) -> None:
    """Configure the business.

    Args:
      fault: None follows the rules. "empty": the case's condition is [].
        "duplicate": it is ["new", "new"]. "no_labels": no variant states
        a condition. "ignores_filter": a filtered search returns every
        product. "unstated_matches": the gift card, with no condition,
        matches every filter. "reports_drop": it ignores the filter and
        says so in an info message. "refuses": it answers the filter 400.
        "keeps_variants": a matching product keeps its other variants,
        which the specification allows. "notes_a_variant": it ignores the
        filter and sends a message about one variant's `condition`.
        "negotiates_back": it ignores the filter and answers on 2026-08-25.
      **options: What `Business` takes.

    """
    super().__init__(**options)
    self.fault = fault

  def catalog(self) -> list[dict[str, Any]]:
    """Return the products, each with the variants it sells."""
    case = {"empty": [], "duplicate": ["new", "new"]}.get(self.fault, ["new"])
    stated = {
      "var_phone_new": ["new"],
      "var_phone_refurbished": ["used", "refurbished"],
      "var_case": case,
    }
    if self.fault == "no_labels":
      stated = {}
    products = []
    for product_id, variant_ids in (
      ("prod_phone", ["var_phone_new", "var_phone_refurbished"]),
      ("prod_case", ["var_case"]),
      ("prod_gift_card", ["var_gift_card"]),
    ):
      variants = [
        {
          "id": variant_id,
          "title": variant_id,
          "description": {"plain": variant_id},
          "price": dict(SPOOL_PRICE),
          **({"condition": stated[variant_id]} if variant_id in stated else {}),
        }
        for variant_id in variant_ids
      ]
      products.append(
        {
          "id": product_id,
          "title": product_id,
          "description": {"plain": product_id},
          "price_range": {"min": SPOOL_PRICE, "max": SPOOL_PRICE},
          "variants": variants,
        }
      )
    return products

  def _ok(self, capability: str, **members: Any) -> httpx.Response:
    # Answers on a release after 2026-08-25 unless it negotiates back.
    version = RELEASE if self.fault == "negotiates_back" else "2026-12-22"
    envelope = {
      "version": version,
      "capabilities": {capability: [{"version": version}]},
    }
    return httpx.Response(200, json={"ucp": envelope, **members})

  def _search(self, body: dict[str, Any]) -> httpx.Response:
    wanted = (body.get("filters") or {}).get("condition")
    products = self.catalog()
    if self.fault == "notes_a_variant":
      message = {
        "type": "info",
        "code": "condition_estimated",
        "path": "$.products[1].variants[0].condition",
        "content": "This condition is the seller's estimate.",
      }
      return self._ok(SEARCH, products=products, messages=[message])
    if wanted is None or self.fault in ("ignores_filter", "negotiates_back"):
      return self._ok(SEARCH, products=products)
    if self.fault == "refuses":
      return httpx.Response(400, json={"code": "invalid_request"})
    if self.fault == "reports_drop":
      message = {
        "type": "info",
        "code": "unsupported_filter",
        "path": '$.filters["condition"]',
        "content": "The condition filter was not applied.",
      }
      return self._ok(SEARCH, products=products, messages=[message])

    def matches(variant: dict[str, Any]) -> bool:
      if "condition" not in variant:
        return self.fault == "unstated_matches"
      return not set(wanted).isdisjoint(variant["condition"])

    found = []
    for product in products:
      kept = [v for v in product["variants"] if matches(v)]
      if kept:
        if self.fault != "keeps_variants":
          product["variants"] = kept
        found.append(product)
    return self._ok(SEARCH, products=found)


class ConditionTestsTest(CatalogCase):
  """The variant condition tests of ucp#1070."""

  SHAPE = "test_search_variant_condition_is_distinct_labels"
  FILTER = "test_search_condition_filter_matches_a_labeled_variant"

  def check(self, method: str, business: Business) -> Any:
    """Return a condition test method wired to a business."""
    test = wired(catalog_test.CatalogSearchTest, method, business)
    return getattr(test, method)

  def test_a_conforming_business_passes(self) -> None:
    """Both tests pass, also when a match keeps its other variants."""
    for fault in (None, "keeps_variants"):
      with self.subTest(fault=fault):
        business = ConditionBusiness(fault)
        self.check(self.SHAPE, business)()
        self.check(self.FILTER, business)()
    # The label carried by the fewest products is the one filtered on.
    self.assertEqual(
      business.bodies("/catalog/search")[-1],
      {"query": "cable", "filters": {"condition": ["refurbished"]}},
    )

  def test_an_empty_or_repeated_condition_fails(self) -> None:
    """[] and ["new", "new"] are not condition arrays."""
    for fault, problem in (
      ("empty", "expected a non-empty array, got []"),
      ("duplicate", "expected distinct labels, got ['new', 'new']"),
    ):
      with self.subTest(fault=fault):
        message = failure(self.check(self.SHAPE, ConditionBusiness(fault)))
        self.assertIn(f"variant 'var_case': {problem}", message)

  def test_condition_problem_reads_any_json(self) -> None:
    """Only a non-empty array of distinct non-empty strings has no problem."""
    self.assertIsNone(catalog_test.condition_problem(["new", "secondhand"]))
    self.assertIsNone(catalog_test.condition_problem(["mint"]))
    for value in ([], None, "new", {"new": 1}, [""], [1], ["a", "a"]):
      with self.subTest(value=value):
        self.assertIsNotNone(catalog_test.condition_problem(value))

  def test_an_ignored_filter_fails(self) -> None:
    """Products without the label come back as if no filter was sent."""
    message = failure(
      self.check(self.FILTER, ConditionBusiness("ignores_filter"))
    )
    self.assertIn("filters.condition ['refurbished']", message)
    self.assertIn("product 'prod_case'", message)
    self.assertIn("product 'prod_gift_card'", message)

  def test_a_message_about_a_variant_does_not_skip(self) -> None:
    """Only a message on `filters.condition` reads as a dropped filter."""
    message = failure(
      self.check(self.FILTER, ConditionBusiness("notes_a_variant"))
    )
    self.assertIn("product 'prod_gift_card'", message)
    for path in (
      "$.filters.condition",
      '$.filters["condition"]',
      "$.filters.condition[0]",
    ):
      self.assertTrue(catalog_test.names_condition_filter(path), path)
    for path in (
      None,
      "$.products[0].variants[0].condition",
      "$.filters",
      "$.filters.condition_other",
      "$.filters.condition.value",
    ):
      self.assertFalse(catalog_test.names_condition_filter(path), path)

  def test_a_response_negotiated_back_is_not_applicable(self) -> None:
    """A newer profile that answers on 2026-08-25 is not graded."""
    for method in (self.SHAPE, self.FILTER):
      with self.subTest(method=method):
        with self.assertRaises(unittest.SkipTest) as skipped:
          self.check(method, ConditionBusiness("negotiates_back"))()
        self.assertTrue(
          str(skipped.exception).startswith(NOT_APPLICABLE_PREFIX),
          skipped.exception,
        )

  def test_a_variant_without_condition_does_not_match(self) -> None:
    """The gift card states no condition, so no filter returns it."""
    message = failure(
      self.check(self.FILTER, ConditionBusiness("unstated_matches"))
    )
    self.assertIn(
      "product 'prod_gift_card': variant conditions [None]", message
    )
    self.assertNotIn("prod_phone", message)

  def test_no_labels_a_reported_drop_or_a_refusal_is_not_exercised(
    self,
  ) -> None:
    """Without a label, or with the filter not applied, nothing is checked."""
    for method, fault in (
      (self.SHAPE, "no_labels"),
      (self.FILTER, "no_labels"),
      (self.FILTER, "reports_drop"),
      (self.FILTER, "refuses"),
    ):
      with self.subTest(method=method, fault=fault):
        category, _ = self.skip_of(self.check(method, ConditionBusiness(fault)))
        self.assertEqual(category, NOT_EXERCISED)

  def test_only_a_server_newer_than_2026_08_25_is_graded(self) -> None:
    """Older servers skip as not applicable unless version gating is off."""
    for method in (self.SHAPE, self.FILTER):
      for release in ("2026-04-08", RELEASE):
        with self.subTest(method=method, release=release):
          business = ConditionBusiness("ignores_filter")
          outcome = run(
            catalog_test.CatalogSearchTest,
            method,
            profile(SEARCH, release=release),
            business,
            {},
          )
          self.assertEqual(outcome.status, NOT_APPLICABLE, outcome)
          self.assertEqual(business.requests, [])
      with self.subTest(method=method, release="2026-12-22"):
        outcome = run(
          catalog_test.CatalogSearchTest,
          method,
          profile(SEARCH, release="2026-12-22"),
          ConditionBusiness(),
          {},
        )
        self.assertEqual(outcome.status, PASSED, outcome)
    with flagsaver.flagsaver(version_gating="off"):
      outcome = run(
        catalog_test.CatalogSearchTest,
        self.FILTER,
        profile(SEARCH, release="2026-04-08"),
        ConditionBusiness("ignores_filter"),
        {},
      )
    self.assertEqual(outcome.status, FAILED, outcome)


class LookupTestsTest(CatalogCase):
  """The lookup tests, against businesses that follow the rule or don't."""

  AVAILABLE = "test_lookup_and_product_endpoints_are_available"
  BY_ID = "test_lookup_supports_product_and_variant_ids"
  ONCE = "test_lookup_returns_product_once_for_multiple_identifiers"
  SELECTED = "test_get_product_includes_effective_selected_options"
  UNIT_PRICE = "test_variant_unit_price_invariants"

  def lookup_test(self, method: str, business: Business, fixtures=None):
    """Return a bound lookup test method, wired to a business."""
    test = wired(catalog_test.CatalogLookupTest, method, business, fixtures)
    return getattr(test, method)

  def test_each_test_skips_without_its_trigger(self) -> None:
    """No trigger, no request: the skip names the key to declare."""
    business = Business()
    for method, key in (
      (self.AVAILABLE, "catalog_variant"),
      (self.BY_ID, "catalog_variant"),
      (self.ONCE, "catalog_variant"),
      (self.SELECTED, "catalog_product_with_options"),
      (self.UNIT_PRICE, "catalog_unit_price_item_sku"),
    ):
      with self.subTest(test=method):
        self.assertEqual(
          self.skip_of(self.lookup_test(method, business)), (NO_TRIGGER, key)
        )
    self.assertEqual(business.requests, [])

  def test_both_endpoints_available_passes(self) -> None:
    """Each endpoint is asked for the declared product, and answers 200."""
    business = Business()
    self.lookup_test(self.AVAILABLE, business, VARIANT)()
    self.assertEqual(
      business.requests,
      [
        ("/catalog/lookup", {"ids": [RUNNER]}),
        ("/catalog/product", {"id": RUNNER}),
      ],
    )

  def test_a_missing_endpoint_fails(self) -> None:
    """A 404 from either endpoint, or no product, is not available."""
    for path in ("/catalog/lookup", "/catalog/product"):
      with self.subTest(missing=path):
        business = Business(missing=(path,))
        message = failure(self.lookup_test(self.AVAILABLE, business, VARIANT))
        self.assertIn("Expected status [200], got 404", message)
        self.assertIn(path, message)
    unknown = {
      "catalog_variant": {"product_id": "prod_gone", "variant_id": "v"}
    }
    message = failure(self.lookup_test(self.AVAILABLE, Business(), unknown))
    self.assertIn(
      "/catalog/lookup returned no product for 'prod_gone'", message
    )

  def test_lookup_by_product_and_variant_id_passes(self) -> None:
    """The product ID and the variant ID are each looked up on their own."""
    business = Business()
    self.lookup_test(self.BY_ID, business, VARIANT)()
    self.assertEqual(
      business.bodies("/catalog/lookup"),
      [{"ids": [RUNNER]}, {"ids": [BLUE_10]}],
    )
    # Any variant of the product will do, not only the featured one.
    other = {"catalog_variant": {"product_id": RUNNER, "variant_id": RED_10}}
    self.lookup_test(self.BY_ID, Business(), other)()

  def test_a_variant_id_that_does_not_resolve_fails(self) -> None:
    """A lookup that knows product IDs alone supports half the rule."""
    business = Business(resolves_variant_ids=False)
    message = failure(self.lookup_test(self.BY_ID, business, VARIANT))
    self.assertIn(f"A lookup by variant ID {BLUE_10!r} MUST return", message)
    self.assertIn("it returned []", message)
    # A product ID the server doesn't know fails the other half.
    unknown = {
      "catalog_variant": {"product_id": "prod_gone", "variant_id": "v"}
    }
    message = failure(self.lookup_test(self.BY_ID, Business(), unknown))
    self.assertIn("A lookup by product ID 'prod_gone' MUST return", message)
    # And a variant of another product is not this product's.
    other = {"catalog_variant": {"product_id": RUNNER, "variant_id": SPOOL}}
    message = failure(self.lookup_test(self.BY_ID, Business(), other))
    self.assertIn(f"it returned ['{CABLE}']", message)

  def test_a_product_returned_once_passes_and_twice_fails(self) -> None:
    """Its ID and a variant's ID resolve to one product, returned once."""
    business = Business()
    self.lookup_test(self.ONCE, business, VARIANT)()
    self.assertEqual(
      business.bodies("/catalog/lookup"), [{"ids": [RUNNER, BLUE_10]}]
    )

    twice = Business(repeats_product=True)
    message = failure(self.lookup_test(self.ONCE, twice, VARIANT))
    self.assertIn("MUST return the product once", message)
    self.assertIn(f"it returned ['{RUNNER}', '{RUNNER}']", message)

    dropped_variant = Business(resolves_variant_ids=False)
    self.assertIn(
      BLUE_10,
      failure(self.lookup_test(self.ONCE, dropped_variant, VARIANT)),
    )

    absent = Business(missing=("/catalog/lookup",))
    self.assertIn(
      "got 404", failure(self.lookup_test(self.ONCE, absent, VARIANT))
    )

  def test_selected_passes_for_the_default_and_the_requested(self) -> None:
    """Asked without and then with `selected`, both answers carry it."""
    for mode in ("anchored", "partial"):
      with self.subTest(selected=mode):
        business = Business(selected=mode)
        self.lookup_test(self.SELECTED, business, OPTIONS)()
        self.assertEqual(
          business.bodies("/catalog/product"),
          [{"id": RUNNER}, {"id": RUNNER, "selected": [RED]}],
        )
    # A selection of both options, and one the featured variant lacks.
    for wanted in ([BLUE, {"name": "Size", "label": "12"}], [RED]):
      with self.subTest(requested=wanted):
        declared = {"id": RUNNER, "selected": wanted}
        fixtures = {"catalog_product_with_options": declared}
        self.lookup_test(self.SELECTED, Business(), fixtures)()

  def test_a_missing_or_wrong_selected_fails(self) -> None:
    """Absent, empty, not selections, or not the featured variant's."""
    for mode, expected in (
      ("omitted", "MUST include a non-empty `product.selected`"),
      ("empty", "MUST include a non-empty `product.selected`"),
      ("strings", "are not distinct `{name, label}` selections"),
      ("not_featured", "MUST reflect the featured variant's selections"),
      ("duplicate_axis", "duplicate option names"),
    ):
      with self.subTest(selected=mode):
        business = Business(selected=mode)
        message = failure(self.lookup_test(self.SELECTED, business, OPTIONS))
        self.assertIn(expected, message)
        self.assertIn("without `selected` in the request", message.lower())

  def test_a_selection_that_is_not_reflected_fails(self) -> None:
    """A business that answers with its default ignored the request."""
    declared = {"id": RUNNER, "selected": [RED]}
    fixtures = {"catalog_product_with_options": declared}
    business = Business(selected="ignores_request")
    message = failure(self.lookup_test(self.SELECTED, business, fixtures))
    self.assertIn("MUST reflect the selections sent", message)
    self.assertIn("('Color', 'Blue')", message)
    # A selection no variant matches is not what the trigger declares.
    declared = {"id": RUNNER, "selected": [{"name": "Color", "label": "Green"}]}
    fixtures = {"catalog_product_with_options": declared}
    message = failure(self.lookup_test(self.SELECTED, Business(), fixtures))
    self.assertIn("MUST reflect the selections sent", message)

  def test_a_unit_price_that_follows_the_rules_passes(self) -> None:
    """Catalog unit-price trigger passes when valid, without falling back."""
    business = Business()
    self.lookup_test(self.UNIT_PRICE, business, CATALOG_PRICED)()
    self.assertEqual(
      business.requests,
      [
        ("/catalog/lookup", {"ids": [SPOOL]}),
        ("/catalog/product", {"id": SPOOL}),
      ],
    )
    # An item named by its product ID or by a SKU resolves to the variant,
    # and get product is asked for the variant, which is what it takes.
    for fixtures in (
      {"catalog_unit_price_item_sku": CABLE},
      {"catalog_unit_price_item_sku": SPOOL_SKU},
    ):
      with self.subTest(fixtures=fixtures):
        business = Business()
        self.lookup_test(self.UNIT_PRICE, business, fixtures)()
        self.assertEqual(business.bodies("/catalog/product"), [{"id": SPOOL}])
    # Catch-weight unit_price_item_sku alone does not trigger lookup invariants.
    self.assertEqual(
      self.skip_of(self.lookup_test(self.UNIT_PRICE, Business(), PRICED)),
      (NO_TRIGGER, "catalog_unit_price_item_sku"),
    )
    # Get product may leave the unit price out: a variant MAY carry none.
    self.lookup_test(
      self.UNIT_PRICE, Business(detail_unit_price=None), CATALOG_PRICED
    )()

  def test_a_unit_price_that_breaks_a_rule_fails(self) -> None:
    """Each rule broken in the lookup is named, with what was sent."""
    for broken, rule, sent in (
      (unit_price(measure={"value": 0}), "CATALOG-0003", "got 0"),
      (unit_price(currency="EUR"), "CATALOG-0004", "got 'EUR'"),
      (unit_price(reference={"unit": "CMT"}), "CATALOG-0005", "'CMT'"),
      (unit_price(amount=2500), "CATALOG-0008", "got 2500"),
      (unit_price(amount=49), "CATALOG-0009", "expected 50"),
      (50, "expected an object", "got 50"),
    ):
      with self.subTest(rule=rule):
        business = Business(lookup_unit_price=broken)
        message = failure(
          self.lookup_test(self.UNIT_PRICE, business, CATALOG_PRICED)
        )
        self.assertIn(f"/catalog/lookup: variant {SPOOL!r} unit_price", message)
        self.assertIn(rule, message)
        self.assertIn(sent, message)

  def test_a_unit_price_broken_in_get_product_alone_fails(self) -> None:
    """The lookup's is right and get product's is not: it is still caught."""
    business = Business(detail_unit_price=unit_price(currency="EUR"))
    message = failure(
      self.lookup_test(self.UNIT_PRICE, business, CATALOG_PRICED)
    )
    self.assertIn(f"/catalog/product: variant {SPOOL!r} unit_price", message)
    self.assertNotIn("/catalog/lookup", message)
    self.assertIn("CATALOG-0004", message)

  def test_an_item_without_a_unit_price_skips(self) -> None:
    """A variant MAY carry none, so there is nothing to hold to the rules."""
    needed = (
      "catalog_unit_price_item_sku naming an item whose catalog variant "
      "carries unit_price"
    )
    for business, item in (
      (Business(lookup_unit_price=None), SPOOL),
      (Business(), BLUE_10),
      (Business(), "var_gone"),
    ):
      with self.subTest(item=item):
        fixtures = {"catalog_unit_price_item_sku": item}
        self.assertEqual(
          self.skip_of(self.lookup_test(self.UNIT_PRICE, business, fixtures)),
          (NO_TRIGGER, needed),
        )
        self.assertEqual(business.bodies("/catalog/product"), [])


class LineItemTestTest(CatalogCase):
  """The checkout-line test, against businesses that echo the rate or don't."""

  METHOD = "test_line_item_echoes_unit_price_when_pricing_basis_differs"

  def line_test(self, business: Business, fixtures=None):
    """Return the bound test method, wired to a business."""
    test = wired(
      catalog_test.CatalogLineItemTest, self.METHOD, business, fixtures
    )
    return getattr(test, self.METHOD)

  def test_it_skips_without_its_trigger(self) -> None:
    """No item declared, no checkout created."""
    business = Business()
    self.assertEqual(
      self.skip_of(self.line_test(business)),
      (NO_TRIGGER, "unit_price_item_sku"),
    )
    self.assertEqual(business.requests, [])

  def test_a_line_that_echoes_the_unit_price_passes(self) -> None:
    """The checkout is created with the item, then the catalog is read."""
    for bonus in (False, True):
      with self.subTest(bonus=bonus):
        business = Business(prepend_bonus_line=bonus)
        self.line_test(business, PRICED)()
        (created,) = business.bodies("/checkout-sessions")
        self.assertEqual(created["line_items"][0]["item"], {"id": APPLES})
        self.assertNotIn("fulfillment", created)
        self.assertEqual(
          business.bodies("/catalog/lookup"), [{"ids": [APPLES]}]
        )

  def test_malformed_checkout_json_fails_cleanly(self) -> None:
    """A non-JSON or non-object 200/201 checkout response fails cleanly."""
    for label, response, expected in (
      ("non-JSON", httpx.Response(201, text="not json"), "non-JSON body"),
      ("non-object", httpx.Response(201, json=["bad"]), "non-object JSON body"),
    ):
      with self.subTest(response=label):
        business = Business(checkout_raw_response=response)
        self.assertIn(expected, failure(self.line_test(business, PRICED)))

  def test_fallback_picks_single_top_level_line_not_bundle_or_promo(
    self,
  ) -> None:
    """Fallback ignores bundle children and skips ambiguous multi-line carts."""
    normalized_line = {
      "id": "li_1",
      "item": {
        "id": "normalized_apples",
        "title": "Organic Apples",
        "price": APPLES_ESTIMATE["amount"],
        "unit_price": copy.deepcopy(APPLES_UNIT_PRICE),
      },
      "quantity": 1,
    }
    child_line = {
      "id": "li_child",
      "parent_id": "li_1",
      "item": {"id": "bundle_wrap", "title": "Wrap", "price": 0},
      "quantity": 1,
    }
    promo_line = {
      "id": "li_promo",
      "item": {"id": "bonus_bag", "title": "Free Bag", "price": 0},
      "quantity": 1,
    }
    # Prepended bundle child + single normalized top-level line passes.
    with_child = httpx.Response(
      201,
      json={
        "id": "chk_1",
        "currency": "USD",
        "line_items": [child_line, normalized_line],
      },
    )
    self.line_test(Business(checkout_raw_response=with_child), PRICED)()
    # Two top-level lines with neither matching item_id skips cleanly.
    ambiguous = httpx.Response(
      201,
      json={
        "id": "chk_1",
        "currency": "USD",
        "line_items": [promo_line, normalized_line],
      },
    )
    self.assertEqual(
      self.skip_of(
        self.line_test(Business(checkout_raw_response=ambiguous), PRICED)
      )[0],
      NO_TRIGGER,
    )

  def test_a_line_without_the_unit_price_fails(self) -> None:
    """The item is declared as priced on another basis: the line must say so."""
    business = Business(echoes_unit_price=False)
    message = failure(self.line_test(business, PRICED))
    self.assertIn("its checkout line MUST carry `item.unit_price`", message)
    self.assertIn(f"declares {APPLES!r}", message)
    self.assertIn("'title': 'Organic Apples'", message)
    # The line decides; the catalog is not asked.
    self.assertEqual(business.bodies("/catalog/lookup"), [])

  def test_a_line_with_malformed_unit_price_fails(self) -> None:
    """Empty or partial `item.unit_price` objects fail shape validation."""
    for bad in (
      {},
      {"reference": {"unit": "LBR"}},
      {**APPLES_UNIT_PRICE, "currency": "EUR"},
    ):
      with self.subTest(unit_price=bad):
        business = Business(line_unit_price_override=bad)
        self.assertIn(
          "item.unit_price", failure(self.line_test(business, PRICED))
        )

  def test_an_item_no_checkout_takes_skips(self) -> None:
    """Without a line or on a 4xx create refusal, the test skips."""
    business = Business(sells=False)
    self.assertEqual(
      self.skip_of(self.line_test(business, PRICED)),
      (
        NO_TRIGGER,
        "unit_price_item_sku naming an item a checkout can be created with: "
        f"Create Checkout returned no line item for {APPLES!r}",
      ),
    )
    self.assertEqual(business.bodies("/catalog/lookup"), [])

    for status in (400, 404, 422):
      with self.subTest(status=status):
        refusing = Business(checkout_status=status)
        self.assertEqual(
          self.skip_of(self.line_test(refusing, PRICED)),
          (
            NO_TRIGGER,
            "unit_price_item_sku naming an item a checkout can be created "
            f"with: Create Checkout returned HTTP {status} for {APPLES!r}",
          ),
        )

  def test_a_line_quoted_per_another_unit_than_the_catalog_fails(self) -> None:
    """The catalog quotes per pound; a line per kilogram is not its echo."""
    business = Business(line_unit="KGM")
    message = failure(self.line_test(business, PRICED))
    self.assertIn("MUST echo the catalog's, which is per 'LBR'", message)
    self.assertIn("the line's is per 'KGM'", message)

  def test_a_catalog_that_quotes_none_leaves_the_line_to_check(self) -> None:
    """Without a unit price to compare with, the line's presence decides."""
    for label, business in (
      ("no unit price", Business(lookup_unit_price=None, line_unit="KGM")),
      ("not an object", Business(lookup_unit_price=50, line_unit="KGM")),
      ("lookup refused", Business(lookup_status=401, line_unit="KGM")),
      ("no lookup", Business(missing=("/catalog/lookup",), line_unit="KGM")),
    ):
      with self.subTest(catalog=label):
        self.line_test(business, PRICED)()
        self.assertEqual(len(business.bodies("/catalog/lookup")), 1)
    business = Business(lookup_unit_price=None, echoes_unit_price=False)
    self.assertIn("MUST carry", failure(self.line_test(business, PRICED)))

  def test_scope_gated_lookup_is_not_called(self) -> None:
    """When LOOKUP is scope-gated, quoted_unit skips /catalog/lookup."""
    business = Business(line_unit="KGM")
    test = wired(
      catalog_test.CatalogLineItemTest, self.METHOD, business, PRICED
    )
    raw = Business.discovery((LOOKUP, CHECKOUT), RELEASE)
    raw["ucp"]["capabilities"]["dev.ucp.common.identity_linking"] = [
      {"version": RELEASE, "config": {"scopes": {f"{LOOKUP}:read": {}}}}
    ]
    test.server_profile = UcpProfile(raw)
    getattr(test, self.METHOD)()
    self.assertEqual(business.bodies("/catalog/lookup"), [])


if __name__ == "__main__":
  unittest.main()
