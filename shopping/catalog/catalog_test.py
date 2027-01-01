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

"""Catalog tests: search, lookup and get product over the REST binding.

Each test checks a MUST of the catalog specification, an item of the REST
binding's Conformance list, or a constraint of the catalog schemas. The pages
are specification/shopping/catalog/ in the 2026-08-25 release and
specification/catalog/ in 2026-04-08, and the rules tested are the same in
both, except the unit-price and default page size rules, which 2026-08-25
introduced. The variant condition tests check ucp#1070, which is on main after
v2026-08-25, so they apply only to a server that advertises a newer version.

The merchant names a query that returns at least one product under
`catalog.search_query` in its conformance input. Tests that need a product
skip without it, and the lookup tests that find their product by search also
need the search capability. Every test skips on a server that does not
advertise the capability it covers. A search or lookup test also skips on one
that lists a scope for that capability in identity linking `config.scopes`:
these tests send no user token.

A test that needs a particular product takes it from a fixture trigger
(`shopping/fixtures/README.md`): `catalog_variant`,
`catalog_product_with_options`, `catalog_unit_price_item_sku`,
`unit_price_item_sku` or `catalog_search_default_page_size`. It skips,
naming the key, on a server that declares none. `CatalogLineItemTest` checks
the one catalog rule about transaction lines: it creates a checkout, so it
builds on the checkout tests' base and needs that capability too.
"""

import re
import uuid
from absl.testing import absltest
from framework.base_test import BaseIntegrationTest, flag_value
from framework.decorators import VERSION_RE
from framework.decorators import no_rule
from framework.decorators import partly
from framework.decorators import requires_capability
from framework.decorators import spec_assert
from framework.services import gated_scopes, rest_endpoint
import httpx
from shopping.base import (
  DynamicFixtureContext,
  ShoppingIntegrationTestBase,
  fixture_paths,
  line_unit_price_problems,
  unit_price_problems,
)

SEARCH = "dev.ucp.shopping.catalog.search"
LOOKUP = "dev.ucp.shopping.catalog.lookup"
CURRENCY_CODE = re.compile(r"^[A-Z]{3}$")
# The statuses that refuse a request body: the 400 the REST binding names for
# missing parameters, and the 422 of a body that fails validation.
REFUSAL_STATUSES = (400, 422)


def unknown_id() -> str:
  """Return an identifier no catalog is expected to hold."""
  return f"ucp-conformance-unknown-{uuid.uuid4().hex}"


def is_integer(value) -> bool:
  """Return whether a JSON number is an integer, as JSON Schema counts it."""
  if isinstance(value, bool):
    return False
  return isinstance(value, int) or (
    isinstance(value, float) and value.is_integer()
  )


def refused(response: httpx.Response) -> bool:
  """Return whether a response refuses its request instead of serving it.

  REST binding, Error Handling: a refusal is a transport error, one of
  `REFUSAL_STATUSES`, or a business outcome, HTTP 200 with the error in the
  body: `ucp.status` "error", or an error message and no products.
  """
  if response.status_code in REFUSAL_STATUSES:
    return True
  if response.status_code != 200:
    return False
  try:
    body = response.json()
  except ValueError:
    return False
  if not isinstance(body, dict):
    return False
  ucp = body.get("ucp")
  if isinstance(ucp, dict) and ucp.get("status") == "error":
    return True
  messages = body.get("messages")
  errors = isinstance(messages, list) and any(
    isinstance(m, dict) and m.get("type") == "error" for m in messages
  )
  return errors and not body.get("products")


def selections(options) -> set[tuple[str, str]]:
  """Return option selections, such as Color: Blue, as (name, label) pairs."""
  if not isinstance(options, list):
    return set()
  return {
    (option["name"], option["label"])
    for option in options
    if isinstance(option, dict)
    and isinstance(option.get("name"), str)
    and isinstance(option.get("label"), str)
  }


def resolved_variant(products, identifier: str) -> dict | None:
  """Return the variant a response resolved an identifier to, if it has one.

  Lookup, Client Correlation: each variant's `inputs` names the request
  identifiers that resolved to it. Failing that, a variant whose own `id` is
  the identifier, or the first variant of the product with that `id`: get
  product returns no `inputs`, and a lookup response without them is for the
  correlation test to report.
  """
  by_id = None
  for product in products if isinstance(products, list) else []:
    if not isinstance(product, dict):
      continue
    variants = product.get("variants")
    variants = (
      [v for v in variants if isinstance(v, dict)]
      if isinstance(variants, list)
      else []
    )
    for variant in variants:
      inputs = variant.get("inputs")
      if isinstance(inputs, list) and any(
        isinstance(entry, dict) and entry.get("id") == identifier
        for entry in inputs
      ):
        return variant
      if by_id is None and variant.get("id") == identifier:
        by_id = variant
    if by_id is None and product.get("id") == identifier and variants:
      by_id = variants[0]
  return by_id


def condition_problem(condition) -> str | None:
  """Return what is wrong with a variant's `condition`, or None.

  ucp#1070, variant.json: a non-empty array of distinct, non-empty strings.
  """
  if not isinstance(condition, list) or not condition:
    return "expected a non-empty array"
  if not all(isinstance(label, str) and label for label in condition):
    return "expected every label to be a non-empty string"
  if len(set(condition)) != len(condition):
    return "expected distinct labels"
  return None


def negotiated(body) -> str | None:
  """Return the `ucp.version` a response body negotiated, if it states one."""
  ucp = body.get("ucp") if isinstance(body, dict) else None
  version = ucp.get("version") if isinstance(ucp, dict) else None
  return version if isinstance(version, str) else None


# `$.filters.condition` (any quoting) or one element, e.g. `[0]`.
CONDITION_FILTER_PATH = re.compile(
  r"^\$\.filters(\.condition|\[[\"']condition[\"']\])($|\[[0-9]+\]$)"
)


def names_condition_filter(path) -> bool:
  """Return whether a message `path` points at `filters.condition`."""
  return isinstance(path, str) and bool(CONDITION_FILTER_PATH.match(path))


def reference_unit(unit_price) -> str | None:
  """Return the non-blank unit a `unit_price` is quoted per, if it names one."""
  reference = (
    unit_price.get("reference") if isinstance(unit_price, dict) else None
  )
  unit = reference.get("unit") if isinstance(reference, dict) else None
  return unit if isinstance(unit, str) and unit.strip() else None


class CatalogTestBase(BaseIntegrationTest):
  """Shared setup: the REST endpoint, the merchant's query and the triggers."""

  def setUp(self) -> None:
    """Resolve the shopping REST endpoint and skip gated capabilities."""
    super().setUp()
    if self.server_profile is None:
      self.skipTest("Could not fetch the discovery profile")
    endpoint = rest_endpoint(self.server_profile, "dev.ucp.shopping")
    if endpoint is None:
      self.skipTest("The profile lists no REST endpoint for dev.ucp.shopping")
    self.endpoint = endpoint.rstrip("/")
    self.catalog_config = self.conformance_config.get("catalog") or {}
    # The fixture triggers, from the file the checkout tests read them from.
    self.fixture_ctx = DynamicFixtureContext(
      fixture_paths()["fixture_config"],
      fallback_config=self.conformance_config,
    )

    # Identity linking, Scopes: a scope listed in `config.scopes` gates its
    # capability's operations, and scope tokens are `{capability}:{scope}`.
    required = set(getattr(self, "_required_capabilities", set()))
    method = getattr(self, self._testMethodName, None)
    required |= set(getattr(method, "_required_capabilities", set()))
    gated = gated_scopes(self.server_profile)
    for name in sorted({name for name, _ in required}):
      if any(scope.startswith(f"{name}:") for scope in gated):
        self.skipTest(f"{name} is gated by a scope in config.scopes")

  def require_trigger(self, name: str):
    """Return what the fixtures declare for a trigger, or skip the test.

    The skip reads "no trigger declared: <name>", as it does for the
    checkout tests (`ShoppingIntegrationTestBase.require_trigger`). This
    base doesn't derive from theirs, which requires the checkout
    capability: a business may offer a catalog without a checkout.
    """
    value = self.fixture_ctx.trigger(name)
    if value is None:
      self.skip_no_trigger(name)
    return value

  def post(self, path: str, body: dict) -> httpx.Response:
    """POST a catalog request with the standard UCP headers."""
    return self.client.post(
      self.endpoint + path, json=body, headers=self.get_headers()
    )

  def json_body(self, response: httpx.Response) -> dict:
    """Return the response body, failing unless it is a JSON object."""
    try:
      body = response.json()
    except ValueError:
      self.fail(f"Response is not JSON: {response.text[:200]}")
    self.assertIsInstance(body, dict, msg="Response body is not an object")
    return body

  def products_of(self, body: dict) -> list[dict]:
    """Return `products`, failing unless it is an array of objects."""
    products = body.get("products")
    self.assertIsInstance(products, list, msg="`products` is not an array")
    for product in products:
      self.assertIsInstance(product, dict, msg="A product is not an object")
    return products

  def variants_of(self, product: dict) -> list[dict]:
    """Return a product's `variants` that are objects."""
    variants = product.get("variants")
    if not isinstance(variants, list):
      return []
    return [v for v in variants if isinstance(v, dict)]

  def search(self, **fields) -> dict:
    """Run the merchant's search query and return the 200 response body."""
    query = self.catalog_config.get("search_query")
    if not query:
      self.skip_no_trigger("catalog.search_query in the conformance input")
    response = self.post("/catalog/search", {"query": query, **fields})
    self.assert_response_status(response, 200)
    return self.json_body(response)

  def known_product(self) -> dict:
    """Return the first product the merchant's query finds."""
    products = self.products_of(self.search(pagination={"limit": 1}))
    if not products:
      self.skipTest("catalog.search_query returned no products")
    product = products[0]
    product_id = product.get("id")
    self.assertTrue(
      isinstance(product_id, str) and product_id,
      msg=f"Search returned a product without a string `id`: {product_id!r}",
    )
    return product

  def assert_ucp_envelope(self, body: dict, capability: str) -> None:
    """Check the `ucp` field of a successful response.

    Overview, Business Requirements 4: businesses MUST include the `ucp`
    field in every response, with `version` and the capabilities active
    for the response.
    """
    ucp = body.get("ucp")
    self.assertIsInstance(ucp, dict, msg="Response has no `ucp` object")
    self.assertIsInstance(ucp.get("version"), str, msg="`ucp.version`")
    capabilities = ucp.get("capabilities")
    self.assertIsInstance(
      capabilities, dict, msg="`ucp.capabilities` is missing"
    )
    self.assertIn(
      capability,
      capabilities,
      msg=f"`ucp.capabilities` does not list {capability}",
    )

  def lookup(self, ids: list[str]) -> list[dict]:
    """Look identifiers up and return the `products` of the 200 response."""
    response = self.post("/catalog/lookup", {"ids": ids})
    self.assert_response_status(response, 200)
    return self.products_of(self.json_body(response))

  def get_product(self, product_id: str, **fields) -> dict:
    """Get a product and return the `product` of the 200 response."""
    response = self.post("/catalog/product", {"id": product_id, **fields})
    self.assert_response_status(response, 200)
    product = self.json_body(response).get("product")
    self.assertIsInstance(
      product,
      dict,
      msg=f"/catalog/product returned no `product` object for {product_id!r}:"
      f" {response.text[:200]}",
    )
    return product

  def selected_of(self, product: dict, request: str) -> set[tuple[str, str]]:
    """Return `product.selected` as (name, label) pairs, failing without it."""
    selected = product.get("selected")
    self.assertTrue(
      isinstance(selected, list) and selected,
      msg=f"Get product {request} MUST include a non-empty `product.selected` "
      f"for a product with configurable options; got {selected!r}",
    )
    pairs = selections(selected)
    names = {name for name, _ in pairs}
    self.assertEqual(
      len(pairs),
      len(selected),
      msg=f"Get product {request} returned a `product.selected` whose entries"
      f" are not distinct `{{name, label}}` selections: {selected!r}",
    )
    self.assertEqual(
      len(names),
      len(selected),
      msg=f"Get product {request} returned duplicate option names in "
      f"`product.selected`: {selected!r}",
    )
    return pairs


@requires_capability(SEARCH)
class CatalogSearchTest(CatalogTestBase):
  """POST /catalog/search."""

  @no_rule(
    "rest.md Conformance item 1: implement an endpoint for each advertised "
    "catalog capability; its MUST is on the list's lead-in, which the "
    "catalog records as no rule"
  )
  def test_search_returns_products_in_ucp_envelope(self) -> None:
    """A search answers 200 with `ucp` and a `products` array.

    REST Conformance 1: implement an endpoint for each advertised catalog
    capability. The search response schema requires `ucp` and `products`.
    """
    body = self.search()
    self.assert_ucp_envelope(body, SEARCH)
    self.products_of(body)

  @no_rule(
    "rest.md Conformance item 3 and search.md Pagination: support cursor "
    "pagination; the cursor-when-has_next_page rule is in the pagination "
    "schema, and the item has no keyword of its own"
  )
  def test_search_cursor_returns_next_page(self) -> None:
    """A page with more results names a cursor, and the cursor is accepted.

    REST Conformance 3: support cursor-based pagination. Pagination schema:
    `cursor` MUST be present when `has_next_page` is true.
    """
    first = self.search(pagination={"limit": 1})
    pagination = first.get("pagination")
    if not isinstance(pagination, dict) or not pagination.get("has_next_page"):
      self.skipTest("The first page reports no next page")
    cursor = pagination.get("cursor")
    self.assertIsInstance(
      cursor, str, msg="`cursor` MUST be present when `has_next_page` is true"
    )
    self.assertTrue(cursor, msg="`cursor` is empty")
    second = self.search(pagination={"limit": 1, "cursor": cursor})
    self.assert_ucp_envelope(second, SEARCH)
    self.products_of(second)

  @no_rule(
    "rest.md Conformance item 2: return products with valid Price objects "
    "(amount + currency); the item has no keyword of its own"
  )
  def test_search_variants_carry_valid_prices(self) -> None:
    """Every returned product has variants, and each has a valid Price.

    REST Conformance 2: return products with valid Price objects (amount +
    currency). Schemas: a product requires at least one variant, a variant
    requires `price`, and a Price requires an integer `amount` of at least 0
    and a `currency` matching ^[A-Z]{3}$.
    """
    products = self.products_of(self.search())
    if not products:
      self.skipTest("catalog.search_query returned no products")
    invalid = []
    for product in products:
      variants = self.variants_of(product)
      if not variants:
        invalid.append(f"{product.get('id')}: no variants")
      for variant in variants:
        price = variant.get("price")
        amount = price.get("amount") if isinstance(price, dict) else None
        currency = price.get("currency") if isinstance(price, dict) else None
        if not (
          is_integer(amount)
          and amount >= 0
          and isinstance(currency, str)
          and CURRENCY_CODE.match(currency)
        ):
          invalid.append(f"{variant.get('id')}: {price!r}")
    # One failure for the whole page, so the summary counts this rule once.
    self.assertFalse(
      invalid, msg="Variants without a valid `price`:\n" + "\n".join(invalid)
    )

  @spec_assert(
    "REQ-SHOPPING-CATALOG-SEARCH-0003",  # validate at least one input
  )
  def test_empty_search_request_is_rejected(self) -> None:
    """A search with no recognized input is refused, not served.

    Search Inputs: a valid request includes a `query`, one or more
    `filters`, or an extension-defined input, and implementations MUST
    validate that a request contains at least one. `context` is not one.
    The specification fixes no error for the refusal, so each posture the
    REST binding has for an error is accepted (see `refused`). A 200 that
    lists products, or none without an error, served the request.
    """
    served = []
    for label, body in (
      ("an empty body", {}),
      ("a body with only `context`", {"context": {"address_country": "US"}}),
    ):
      response = self.post("/catalog/search", body)
      if not refused(response):
        served.append(
          f"{label}: HTTP {response.status_code} {response.text[:200]}"
        )
    # One failure for both requests, so the summary counts this rule once.
    self.assertFalse(
      served,
      msg="A search without a `query`, `filters` or an extension input MUST "
      f"be refused ({' or '.join(map(str, REFUSAL_STATUSES))}, or an error "
      "in the body); the server answered\n" + "\n".join(served),
    )

  @spec_assert(
    "REQ-SHOPPING-CATALOG-SEARCH-0007",  # default page size without `limit`
  )
  def test_search_without_limit_applies_default_page_size(self) -> None:
    """A search without `limit` returns no more than the default page.

    Pagination, Page Size: when `limit` is omitted, the Business MUST apply
    a default page size. The Business chooses the size, so the server
    states it under `catalog_search_default_page_size`. It MAY return fewer
    results than that, and the count is not assumed to equal it: the page
    must hold no more than the default while reporting a next page, which
    shows the results were cut. A query that matches no more products than
    the default shows nothing either way, and the test skips.
    """
    default = self.require_trigger("catalog_search_default_page_size")
    body = self.search()
    count = len(self.products_of(body))
    self.assertLessEqual(
      count,
      default,
      msg="A search without `limit` MUST apply the default page size, "
      f"{default} (catalog_search_default_page_size); it returned {count} "
      "products",
    )
    pagination = body.get("pagination")
    if not (
      isinstance(pagination, dict) and pagination.get("has_next_page") is True
    ):
      self.skip_no_trigger(
        "a catalog.search_query that matches more products than "
        f"catalog_search_default_page_size ({default}): the search returned "
        f"{count} and reports no next page"
      )
    if not body.get("actions"):
      self.assertGreater(
        count,
        0,
        msg="A search without `limit` that reports `has_next_page: true` "
        "without `actions` must return a non-empty default page; got 0 "
        "products",
      )

  @spec_assert(
    "REQ-SHOPPING-CATALOG-0003",  # positive integer measure values
    "REQ-SHOPPING-CATALOG-0004",  # same currency as `price`
    "REQ-SHOPPING-CATALOG-0005",  # same unit for measure and reference
    "REQ-SHOPPING-CATALOG-0007",  # no cross-unit or currency conversion
    "REQ-SHOPPING-CATALOG-0008",  # comparator computed from `price.amount`
    "REQ-SHOPPING-CATALOG-0009",  # rounded once to minor units
  )
  def test_search_variant_unit_price_invariants(self) -> None:
    """Any variant with `unit_price` in search results satisfies the rules.

    Search and Lookup may be adopted independently (`catalog/rest.md`), so
    this validates `unit_price` on variants returned by `/catalog/search`
    even when Lookup is not advertised. Skips variants matching a distinct
    `unit_price_item_sku` catch-weight fixture so `unit_price_problems()`
    does not false-fail estimate-based pricing. Skips as not exercised when
    no eligible returned variant carries `unit_price`.
    """
    body = self.search()
    catch_weight_sku = self.fixture_ctx.get_unit_price_item_sku()
    catalog_sku = self.fixture_ctx.get_catalog_unit_price_item_sku()
    skip_sku = (
      catch_weight_sku
      if catch_weight_sku and catch_weight_sku != catalog_sku
      else None
    )
    checked = 0
    problems: list[str] = []
    for product in self.products_of(body):
      product_id = product.get("id")
      for variant in self.variants_of(product):
        if variant.get("unit_price") is None:
          continue
        variant_id = variant.get("id")
        if skip_sku is not None and skip_sku in (variant_id, product_id):
          continue
        checked += 1
        problems += unit_price_problems(
          variant["unit_price"],
          variant.get("price"),
          where=f"/catalog/search: variant {variant_id!r} unit_price",
        )
    if not checked:
      self.skip_not_exercised(
        "no variant returned by /catalog/search carries `unit_price`"
      )
    self.assertFalse(problems, msg="\n".join(problems))

  @no_rule(
    "catalog/index.md, Variant, and variant.json (ucp#1070, on main after "
    "v2026-08-25): `condition` is a non-empty array of distinct labels; "
    "the schema states it with minItems and uniqueItems, not a keyword"
  )
  def test_search_variant_condition_is_distinct_labels(self) -> None:
    """Any `condition` on a returned variant is a set of labels, not empty.

    variant.json: `condition` is an array of non-empty strings with
    minItems 1 and uniqueItems. An unstated condition is omitted, not sent
    as an empty array (catalog/index.md, Variant). Skips as not exercised
    when no returned variant carries `condition`.
    """
    self._skip_unless_condition_stated()
    body = self.search()
    self._skip_unless_condition_stated(negotiated(body))
    problems, checked = [], 0
    for product in self.products_of(body):
      for variant in self.variants_of(product):
        if "condition" not in variant:
          continue
        checked += 1
        problem = condition_problem(variant["condition"])
        if problem:
          problems.append(
            f"variant {variant.get('id')!r}: {problem}, got "
            f"{variant['condition']!r}"
          )
    if not checked:
      self.skip_not_exercised(
        "no variant returned by /catalog/search carries `condition`"
      )
    # One failure for the whole page, so the summary counts this rule once.
    self.assertFalse(
      problems,
      msg="`condition` MUST be a non-empty array of distinct non-empty "
      "strings (variant.json):\n" + "\n".join(problems),
    )

  @no_rule(
    "search.md, Condition Filter (ucp#1070, on main after v2026-08-25): "
    "filters.condition matches a variant whose `condition` contains any "
    "requested label, and a variant with no stated condition does not "
    "match; the section states it without a keyword"
  )
  def test_search_condition_filter_matches_a_labeled_variant(self) -> None:
    """Each product a condition filter returns has a variant with the label.

    search.md, Condition Filter: a variant matches if its `condition`
    contains any requested label; one with no stated condition doesn't.
    The label is one the merchant's own query returns, preferring one that
    not every product carries, so an ignored filter shows. Only the product
    is checked: the specification doesn't say a matching product must drop
    its other variants. A filter the server reports it didn't apply, in a
    message whose `path` names it, or refuses, is not exercised.
    """
    self._skip_unless_condition_stated()
    query = self.catalog_config.get("search_query")
    if not query:
      self.skip_no_trigger("catalog.search_query in the conformance input")
    carried: dict[str, int] = {}
    for product in self.products_of(self.search()):
      labels = set()
      for variant in self.variants_of(product):
        condition = variant.get("condition")
        if condition_problem(condition) is None:
          labels.update(condition)
      for label in labels:
        carried[label] = carried.get(label, 0) + 1
    if not carried:
      self.skip_not_exercised(
        "no variant returned by /catalog/search carries a `condition` label"
      )
    label = min(sorted(carried), key=carried.get)
    response = self.post(
      "/catalog/search", {"query": query, "filters": {"condition": [label]}}
    )
    if refused(response):
      self.skip_not_exercised(
        f"the server refused filters.condition {[label]!r}: "
        f"HTTP {response.status_code} {response.text[:200]}"
      )
    self.assert_response_status(response, 200)
    body = self.json_body(response)
    self._skip_unless_condition_stated(negotiated(body))
    messages = body.get("messages")
    if isinstance(messages, list) and any(
      isinstance(m, dict) and names_condition_filter(m.get("path"))
      for m in messages
    ):
      self.skip_not_exercised(
        "the server reported in `messages` that it did not apply "
        "filters.condition"
      )
    products = self.products_of(body)
    if not products:
      self.skip_not_exercised(
        f"the search with filters.condition {[label]!r} returned no products"
      )
    unmatched = [
      f"product {product.get('id')!r}: variant conditions "
      f"{[v.get('condition') for v in self.variants_of(product)]!r}"
      for product in products
      if not any(
        isinstance(v.get("condition"), list) and label in v["condition"]
        for v in self.variants_of(product)
      )
    ]
    self.assertFalse(
      unmatched,
      msg=f"filters.condition {[label]!r} matches only a variant whose "
      "`condition` contains the label, never one without `condition` "
      "(search.md, Condition Filter); these products have no such "
      "variant:\n" + "\n".join(unmatched),
    )

  def _skip_unless_condition_stated(self, version: str | None = None) -> None:
    """Skip for a server on 2026-08-25 or earlier.

    Checks the advertised release, or `version` when given: the one a
    response negotiated, which can be older than the profile. ucp#1070 is in
    no release yet, so there is no release to give
    `skip_unless_server_implements`.
    """
    gating = str(flag_value("version_gating") or "on").strip().lower()
    release = (
      version if version is not None else self.advertised_release(SEARCH)
    )
    if (
      gating != "off"
      and release
      and VERSION_RE.match(release)
      and release <= "2026-08-25"
    ):
      self.skip_not_applicable(
        f"the server implements {release}; ucp#1070 added variant "
        "condition on main after v2026-08-25"
      )


@requires_capability(LOOKUP)
class CatalogLookupTest(CatalogTestBase):
  """POST /catalog/lookup and POST /catalog/product."""

  @spec_assert(
    "REQ-SHOPPING-CATALOG-0046",  # 200, fewer products for unknown ids
  )
  def test_lookup_unknown_id_returns_no_product(self) -> None:
    """An identifier that resolves to nothing still answers 200.

    REST Conformance 4: return HTTP 200 for lookup requests; unknown
    identifiers result in fewer products returned. Lookup: variants without
    an `inputs` entry MUST NOT appear, so nothing can come back here.
    """
    response = self.post("/catalog/lookup", {"ids": [unknown_id()]})
    self.assert_response_status(response, 200)
    body = self.json_body(response)
    self.assert_ucp_envelope(body, LOOKUP)
    self.assertEqual(self.products_of(body), [], msg="`products`")

  @requires_capability(SEARCH)
  @spec_assert(
    "REQ-SHOPPING-CATALOG-LOOKUP-0004",  # duplicate ids deduplicated
    "REQ-SHOPPING-CATALOG-LOOKUP-0007",  # every variant has `inputs`
    partly(
      "REQ-SHOPPING-CATALOG-LOOKUP-0002",  # lookup by product and variant id
      "variant id only when the product has a variant id of its own",
    ),
    partly(
      "REQ-SHOPPING-CATALOG-LOOKUP-0006",  # several ids, product returned once
      "distinct ids only when the product has a variant id of its own",
    ),
  )
  def test_lookup_dedupes_ids_and_correlates_inputs(self) -> None:
    """Each product comes back once, and each variant names its inputs.

    Lookup: implementations MUST support lookup by product ID and variant
    ID. Duplicate identifiers MUST be deduplicated, and a product that
    several identifiers resolve to MUST be returned once. Variants without
    an `inputs` entry MUST NOT appear. So the requested variant ID must
    resolve to the variant with that ID, and nothing may resolve the
    unknown ID.
    """
    product = self.known_product()
    product_id = product["id"]
    variant_ids = [v.get("id") for v in self.variants_of(product)]
    variant_id = next(
      (v for v in variant_ids if isinstance(v, str) and v != product_id), None
    )
    missing = unknown_id()
    ids = [product_id, product_id, missing]
    if variant_id:
      ids.insert(2, variant_id)

    response = self.post("/catalog/lookup", {"ids": ids})
    self.assert_response_status(response, 200)
    body = self.json_body(response)
    self.assert_ucp_envelope(body, LOOKUP)
    products = self.products_of(body)
    returned = [p.get("id") for p in products]
    self.assertEqual(
      returned.count(product_id),
      1,
      msg=f"Product {product_id} MUST be returned exactly once: {returned}",
    )

    resolved_on: dict[str, set] = {}
    problems = []
    for item in products:
      for variant in self.variants_of(item):
        inputs = variant.get("inputs")
        if not isinstance(inputs, list) or not inputs:
          problems.append(f"{variant.get('id')}: no `inputs` entry")
          continue
        entry_ids = [
          e.get("id") if isinstance(e, dict) else None for e in inputs
        ]
        if not all(isinstance(e, str) for e in entry_ids):
          problems.append(f"{variant.get('id')}: `inputs` ids {entry_ids!r}")
          continue
        if len(entry_ids) != len(set(entry_ids)):
          problems.append(f"{variant.get('id')}: repeated `inputs` {entry_ids}")
        for entry_id in entry_ids:
          if entry_id not in ids:
            problems.append(f"{variant.get('id')}: input {entry_id!r} not sent")
          resolved_on.setdefault(entry_id, set()).add(variant.get("id"))
    self.assertFalse(problems, msg="\n".join(problems))
    self.assertNotIn(missing, resolved_on, msg="The unknown id resolved")
    self.assertIn(product_id, resolved_on, msg="The product id did not resolve")
    if variant_id:
      self.assertEqual(
        resolved_on.get(variant_id),
        {variant_id},
        msg="The variant id did not resolve to that variant",
      )

  @spec_assert(
    partly(
      "REQ-SHOPPING-CATALOG-LOOKUP-0010",  # over the limit is rejected
      "REST only; the MCP -32602 error is not checked",
    ),
  )
  def test_lookup_over_batch_limit_returns_request_too_large(self) -> None:
    """A batch over the server's limit answers 400 `request_too_large`.

    REST Conformance 5. The merchant states its limit under
    `catalog.max_lookup_ids`; the test skips without it. The specification
    does not define the 400 body, so the code is accepted at the top level
    or in `messages`.
    """
    limit = self.catalog_config.get("max_lookup_ids")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
      self.skipTest("Set catalog.max_lookup_ids in the conformance input")
    ids = [unknown_id() for _ in range(limit + 1)]
    response = self.post("/catalog/lookup", {"ids": ids})
    self.assert_response_status(response, 400)
    body = self.json_body(response)
    messages = body.get("messages")
    codes = [body.get("code")] + [
      m.get("code") for m in messages or [] if isinstance(m, dict)
    ]
    self.assertIn("request_too_large", codes, msg="No `request_too_large`")

  @requires_capability(SEARCH)
  @spec_assert(
    partly(
      "REQ-SHOPPING-CATALOG-0045",  # both lookup endpoints are available
      "/catalog/product only; the other lookup tests call /catalog/lookup",
    ),
  )
  def test_get_product_endpoint_is_available(self) -> None:
    """Get product answers 200 with a `product` for a known product ID.

    REST Conformance 1: when Lookup is advertised, both /catalog/lookup and
    /catalog/product MUST be available. The get product response schema
    requires `ucp` and `product`.
    """
    product_id = self.known_product()["id"]
    response = self.post("/catalog/product", {"id": product_id})
    self.assert_response_status(response, 200)
    body = self.json_body(response)
    self.assert_ucp_envelope(body, LOOKUP)
    self.assertIsInstance(body.get("product"), dict, msg="`product`")

  @requires_capability(SEARCH)
  @spec_assert(
    "REQ-SHOPPING-CATALOG-LOOKUP-0012",  # requested variant comes first
  )
  def test_get_product_by_variant_id_features_that_variant(self) -> None:
    """Get product by a variant ID returns that variant first.

    Lookup, Get Product: for a variant ID, the requested variant MUST be
    the first element.
    """
    product = self.known_product()
    variant_ids = [v.get("id") for v in self.variants_of(product)]
    variant_id = next(
      (
        v
        for v in reversed(variant_ids)
        if isinstance(v, str) and v != product["id"]
      ),
      None,
    )
    if not variant_id:
      self.skipTest("The product found has no variant id of its own")
    response = self.post("/catalog/product", {"id": variant_id})
    self.assert_response_status(response, 200)
    body = self.json_body(response)
    self.assert_ucp_envelope(body, LOOKUP)
    found = body.get("product")
    self.assertIsInstance(found, dict, msg="`product`")
    returned = self.variants_of(found)
    self.assertTrue(returned, msg="`product.variants` is empty")
    self.assertEqual(
      returned[0].get("id"), variant_id, msg="First variant is not the one"
    )

  @spec_assert(
    "REQ-SHOPPING-CATALOG-0045",  # both lookup endpoints are available
  )
  def test_lookup_and_product_endpoints_are_available(self) -> None:
    """Both lookup endpoints answer 200 for a product the server names.

    REST Conformance 1: when the Lookup capability is advertised, both
    /catalog/lookup and /catalog/product MUST be available. The product is
    the `catalog_variant` trigger's, so the test needs no search.
    """
    product_id = self.require_trigger("catalog_variant")["product_id"]

    response = self.post("/catalog/lookup", {"ids": [product_id]})
    self.assert_response_status(response, 200)
    body = self.json_body(response)
    self.assert_ucp_envelope(body, LOOKUP)
    self.assertTrue(
      self.products_of(body),
      msg=f"/catalog/lookup returned no product for {product_id!r}",
    )

    response = self.post("/catalog/product", {"id": product_id})
    self.assert_response_status(response, 200)
    body = self.json_body(response)
    self.assert_ucp_envelope(body, LOOKUP)
    self.assertIsInstance(
      body.get("product"),
      dict,
      msg=f"/catalog/product returned no `product` object for {product_id!r}",
    )

  @spec_assert(
    "REQ-SHOPPING-CATALOG-LOOKUP-0002",  # lookup by product and variant id
  )
  def test_lookup_supports_product_and_variant_ids(self) -> None:
    """A product ID and a variant ID each resolve to their product.

    Lookup, Supported Identifiers: implementations MUST support lookup by
    product ID and variant ID. The server names a product and one of its
    variants under `catalog_variant`, so both are looked up whatever a
    search returns, and the lookup by variant ID must return that variant.
    """
    pair = self.require_trigger("catalog_variant")
    product_id, variant_id = pair["product_id"], pair["variant_id"]

    returned = [p.get("id") for p in self.lookup([product_id])]
    self.assertEqual(
      returned,
      [product_id],
      msg=f"A lookup by product ID {product_id!r} MUST return that product; "
      f"it returned {returned}",
    )

    products = self.lookup([variant_id])
    returned = [p.get("id") for p in products]
    self.assertEqual(
      returned,
      [product_id],
      msg=f"A lookup by variant ID {variant_id!r} MUST return its product, "
      f"{product_id!r}; it returned {returned}",
    )
    variant_ids = [v.get("id") for v in self.variants_of(products[0])]
    self.assertIn(
      variant_id,
      variant_ids,
      msg=f"A lookup by variant ID {variant_id!r} MUST return that variant; "
      f"the product's variants are {variant_ids}",
    )

  @spec_assert(
    "REQ-SHOPPING-CATALOG-LOOKUP-0006",  # several ids, product returned once
  )
  def test_lookup_returns_product_once_for_multiple_identifiers(self) -> None:
    """A product looked up by its ID and a variant's ID comes back once.

    Lookup, Supported Identifiers: when multiple identifiers resolve to the
    same product, it MUST be returned once. The two identifiers are the
    `catalog_variant` trigger's, which differ, so nothing here rests on the
    deduplication of a repeated identifier.
    """
    pair = self.require_trigger("catalog_variant")
    product_id, variant_id = pair["product_id"], pair["variant_id"]

    products = self.lookup([product_id, variant_id])
    returned = [p.get("id") for p in products]
    self.assertEqual(
      returned.count(product_id),
      1,
      msg=f"A lookup by {product_id!r} and its variant {variant_id!r} MUST "
      f"return the product once; it returned {returned}",
    )
    matched = next(p for p in products if p.get("id") == product_id)
    variants = self.variants_of(matched)
    variant_ids = [v.get("id") for v in variants]
    self.assertIn(
      variant_id,
      variant_ids,
      msg=f"A lookup by {product_id!r} and {variant_id!r} MUST return variant "
      f"{variant_id!r}; the product's variants are {variant_ids}",
    )
    correlated = {
      entry.get("id")
      for variant in variants
      for entry in (
        variant.get("inputs") if isinstance(variant.get("inputs"), list) else []
      )
      if isinstance(entry, dict)
    }
    for wanted in (product_id, variant_id):
      self.assertIn(
        wanted,
        correlated,
        msg=f"A lookup by {product_id!r} and {variant_id!r} MUST resolve both "
        f"identifiers in `variants[*].inputs[*].id`; missing {wanted!r} in "
        f"{sorted(str(c) for c in correlated)}",
      )

  @spec_assert(
    partly(
      "REQ-SHOPPING-CATALOG-LOOKUP-0014",  # `product.selected` with options
      "a selection that a variant matches, so no relaxation is exercised",
    ),
  )
  def test_get_product_includes_effective_selected_options(self) -> None:
    """Get product returns `selected` for a product with options.

    Lookup, Option Selection: the response MUST include `product.selected`
    when the product has configurable options, reflecting the featured
    variant's default selections, or the effective selections when the
    request includes `selected`. The server names such a product under
    `catalog_product_with_options`, with a selection at least one of its
    variants matches: nothing is relaxed, so every selection sent must come
    back. Without `selected` in the request, each selection returned must be
    an option of the featured variant, the first one: the schema has
    `selected` anchor the featured variant.
    """
    declared = self.require_trigger("catalog_product_with_options")
    product_id, requested = declared["id"], declared["selected"]

    product = self.get_product(product_id)
    defaults = self.selected_of(product, "without `selected` in the request")
    featured = self.variants_of(product)[:1]
    options = selections(featured[0].get("options")) if featured else set()
    if options:
      self.assertLessEqual(
        defaults,
        options,
        msg="Without `selected` in the request, `product.selected` MUST "
        f"reflect the featured variant's selections, {sorted(options)}; "
        f"got {sorted(defaults)}",
      )

    product = self.get_product(product_id, selected=requested)
    effective = self.selected_of(product, f"with `selected` {requested}")
    self.assertLessEqual(
      selections(requested),
      effective,
      msg=f"`product.selected` MUST reflect the selections sent, {requested}"
      ", which catalog_product_with_options declares a variant matches; got "
      f"{sorted(effective)}",
    )

  @spec_assert(
    "REQ-SHOPPING-CATALOG-0003",  # positive integer measure values
    "REQ-SHOPPING-CATALOG-0004",  # same currency as `price`
    "REQ-SHOPPING-CATALOG-0005",  # same unit for measure and reference
    "REQ-SHOPPING-CATALOG-0007",  # no cross-unit or currency conversion
    "REQ-SHOPPING-CATALOG-0008",  # comparator computed from `price.amount`
    "REQ-SHOPPING-CATALOG-0009",  # rounded once to minor units
  )
  def test_variant_unit_price_invariants(self) -> None:
    """A variant's `unit_price` is the comparator its `price` defines.

    Catalog, Distinction from unit price: `measure.value` and
    `reference.value` are positive integers, the currency is the price's,
    both measures use one unit, and the amount is the formula's result
    rounded once, with no conversion on the way (see `unit_price_problems`).
    The server names an item whose variant carries `unit_price` under
    `catalog_unit_price_item_sku`. A variant MAY carry none, so an item
    without one gives nothing to check and the test skips. The variant is
    read from lookup and again from get product, by its own ID.
    """
    item_id = self.require_trigger("catalog_unit_price_item_sku")
    variant = resolved_variant(self.lookup([item_id]), item_id)
    if variant is None or variant.get("unit_price") is None:
      self.skip_no_trigger(
        "catalog_unit_price_item_sku naming an item whose catalog variant "
        "carries unit_price"
      )
    variant_id = variant.get("id")
    problems = unit_price_problems(
      variant["unit_price"],
      variant.get("price"),
      where=f"/catalog/lookup: variant {variant_id!r} unit_price",
    )
    if isinstance(variant_id, str) and variant_id:
      detail = resolved_variant([self.get_product(variant_id)], variant_id)
      if detail is not None and detail.get("unit_price") is not None:
        problems += unit_price_problems(
          detail["unit_price"],
          detail.get("price"),
          where=f"/catalog/product: variant {variant_id!r} unit_price",
        )
    # One failure for every problem, so the summary counts each rule once.
    self.assertFalse(problems, msg="\n".join(problems))


@requires_capability(LOOKUP)
class CatalogLineItemTest(ShoppingIntegrationTestBase):
  """The catalog's rule for transaction lines, checked on a checkout.

  The test creates a checkout, so it builds on the checkout tests' base and
  needs the checkout capability as well as Lookup (a Search + Checkout
  server without Lookup is currently skipped).
  """

  @spec_assert(
    partly(
      "REQ-SHOPPING-CATALOG-0011",  # `unit_price` echoed on transaction lines
      "Create Checkout only (cart and order lines are not checked) and "
      "requires catalog.lookup (Search-only servers are skipped)",
    ),
  )
  def test_line_item_echoes_unit_price_when_pricing_basis_differs(self) -> None:
    """A line priced on another basis than its sale basis has `unit_price`.

    Catalog, Distinction from unit price: on transaction lines the Business
    MUST echo `unit_price` on any line whose pricing basis differs from its
    sale basis. The server names such an item under `unit_price_item_sku`,
    so a checkout line for it must carry a valid `item.unit_price`. When the
    catalog quotes a `unit_price` for the item too, the line's must be per
    the same unit. The lookup is read for that comparison alone: a response
    that gives none leaves only the line to check.
    """
    item_id = self.require_trigger("unit_price_item_sku")
    request = self.create_checkout_payload(
      item_id=item_id, include_fulfillment=False
    )
    response = self.client.post(
      self.get_shopping_url("/checkout-sessions"),
      json=request.model_dump(mode="json", by_alias=True, exclude_none=True),
      headers=self.get_headers(),
    )
    if response.status_code in (400, 404, 422):
      self.skip_no_trigger(
        "unit_price_item_sku naming an item a checkout can be created with: "
        f"Create Checkout returned HTTP {response.status_code} for {item_id!r}"
      )
    self.assert_response_status(response, [200, 201])
    try:
      checkout = response.json()
    except ValueError:
      self.fail(
        "Create Checkout returned a non-JSON body with HTTP "
        f"{response.status_code}: {response.text!r}"
      )
    self.assertIsInstance(
      checkout,
      dict,
      f"Create Checkout returned a non-object JSON body: {checkout!r}",
    )
    lines = checkout.get("line_items")
    line = None
    if isinstance(lines, list) and lines:
      line = next(
        (
          entry
          for entry in lines
          if isinstance(entry, dict)
          and isinstance(entry.get("item"), dict)
          and entry["item"].get("id") == item_id
        ),
        None,
      )
      if line is None:
        top_level = [
          entry
          for entry in lines
          if isinstance(entry, dict) and not entry.get("parent_id")
        ]
        if len(top_level) == 1:
          line = top_level[0]
    item = line.get("item") if isinstance(line, dict) else None
    if not isinstance(item, dict):
      self.skip_no_trigger(
        "unit_price_item_sku naming an item a checkout can be created with: "
        f"Create Checkout returned no line item for {item_id!r}"
      )
    echoed = item.get("unit_price")
    self.assertIsInstance(
      echoed,
      dict,
      msg=f"unit_price_item_sku declares {item_id!r} as priced on a basis "
      "other than its sale basis, so its checkout line MUST carry "
      f"`item.unit_price`; the line's item is {item!r}",
    )
    problems = line_unit_price_problems(
      echoed, currency=checkout.get("currency"), where="item.unit_price"
    )
    self.assertFalse(problems, msg="\n".join(problems))
    quoted = self.quoted_unit(item_id)
    if quoted is not None:
      self.assertEqual(
        reference_unit(echoed),
        quoted,
        msg="The line's `item.unit_price` MUST echo the catalog's, which is "
        f"per {quoted!r}; the line's is per {reference_unit(echoed)!r}",
      )

  def quoted_unit(self, item_id: str) -> str | None:
    """Return the unit the catalog quotes an item's `unit_price` per.

    None when Lookup is scope-gated, when a lookup answers another status
    than 200, when it resolves the item to no variant, or when the variant
    has no `unit_price` that names a non-blank unit.
    """
    if self.server_profile is not None and any(
      scope.startswith(f"{LOOKUP}:")
      for scope in gated_scopes(self.server_profile)
    ):
      return None
    response = self.client.post(
      self.get_shopping_url("/catalog/lookup"),
      json={"ids": [item_id]},
      headers=self.get_headers(),
    )
    if response.status_code != 200:
      return None
    try:
      products = response.json().get("products")
    except (ValueError, AttributeError):
      return None
    variant = resolved_variant(products, item_id) or {}
    return reference_unit(variant.get("unit_price"))


if __name__ == "__main__":
  absltest.main()
