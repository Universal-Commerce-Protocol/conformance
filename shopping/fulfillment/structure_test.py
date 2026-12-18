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

"""Structural conformance tests for the fulfillment extension (fulfillment.md).

These tests assert normative invariants of the checkout ``fulfillment``
structure that hold independent of the specific rates or packaging a
business computes, so they are server-agnostic and operate on the raw wire
payload (``response.json()``) rather than the parsed SDK model:

- FUL-001 — Rendering / Business Responsibilities, ``options[].title``:
  "MUST distinguish this option from its siblings." Within a group, every
  option's ``title`` must be a non-empty string and must be distinct from
  its siblings' titles.

- Rendering / Business Responsibilities, ``options[].description``:
  "MUST NOT repeat `title` or `total`." A description that is nothing but
  the option's title, or nothing but its total, fails. Descriptions are
  plain strings up to 2026-04-08 and ``Description`` objects
  (``plain`` / ``markdown`` / ``html``) from 2026-08-25; every text form is
  checked. A server that emits no option descriptions skips the check as
  not exercised.

- FUL-008 — Business Response Behavior, default (``supports_multi_group``
  absent / ``false``): "Business MUST consolidate all items into a single
  group per method." A method covering several line items must return
  exactly one group, and that group must cover all of the method's items.

The existing ``fulfillment_test.py`` exercises address injection/selection,
geography-driven option generation, free-shipping pricing and totals
roll-up, but asserts none of these structural invariants. Recorded but not
tested here: ``available_methods[].description`` (MUST be a standalone
sentence), a semantic judgement no machine check can make, as is the
``options[].title`` "sufficient for buyer decision" clause; and the
platform/consumer MUSTs (preserve grouping, use per-method availability)
bind the client, not the server under test.
"""

import re
from typing import Any
import uuid

from absl.testing import absltest
from framework.decorators import (
  requires_capability,
  spec_assert,
)
from shopping.base import ShoppingIntegrationTestBase
from shopping.catalog.catalog_test import (
  CatalogTestBase,
  LOOKUP as _CATALOG_LOOKUP_CAPABILITY,
  resolved_variant,
)
from ucp_sdk.models.schemas.shopping import checkout as checkout
from ucp_sdk.models.schemas.shopping import checkout_create_request

try:
  from ucp_sdk.models.schemas.shopping import payment_create_request
except ImportError:
  from ucp_sdk.models.schemas.common.types import payment_create_request
from ucp_sdk.models.schemas import payment_handler
from ucp_sdk.models.schemas.shopping.types import item_create_request
from ucp_sdk.models.schemas.shopping.types import line_item_create_request

_FULFILLMENT_CAPABILITY = "dev.ucp.shopping.fulfillment"


def _normalize(text: str) -> str:
  """Casefold text and collapse whitespace, for comparing labels."""
  return " ".join(text.split()).casefold()


_HTML_TAG = re.compile(r"<[^>]*>")


def _description_texts(description: object) -> list[str]:
  """Return the text forms of an option description.

  Up to 2026-04-08 a description is a plain string. From 2026-08-25 it is
  a ``Description`` object (common/types/description.json) with ``plain``,
  ``markdown`` and/or ``html``; each string form is returned, with HTML
  tags removed so ``<p>Ground</p>`` compares as ``Ground``.
  """
  if isinstance(description, str):
    return [description]
  if not isinstance(description, dict):
    return []
  texts = []
  for key in ("plain", "markdown", "html"):
    value = description.get(key)
    if not isinstance(value, str):
      continue
    if key == "html":
      value = _HTML_TAG.sub(" ", value)
    texts.append(value)
  return texts


# ISO 4217 minor-unit exponents that differ from the default of 2. Amounts
# are integers in minor units (signed_amount.json).
_CURRENCY_EXPONENTS = {
  "BHD": 3,
  "BIF": 0,
  "CLP": 0,
  "DJF": 0,
  "GNF": 0,
  "IQD": 3,
  "ISK": 0,
  "JOD": 3,
  "JPY": 0,
  "KMF": 0,
  "KRW": 0,
  "KWD": 3,
  "LYD": 3,
  "OMR": 3,
  "PYG": 0,
  "RWF": 0,
  "TND": 3,
  "UGX": 0,
  "UYI": 0,
  "VND": 0,
  "VUV": 0,
  "XAF": 0,
  "XOF": 0,
  "XPF": 0,
}

_CURRENCY_SYMBOLS = {
  "AUD": ("$", "A$"),
  "CAD": ("$", "C$", "CA$"),
  "CNY": ("¥",),
  "EUR": ("€",),
  "GBP": ("£",),
  "INR": ("₹",),
  "JPY": ("¥", "￥"),
  "KRW": ("₩",),
  "NZD": ("$", "NZ$"),
  "SGD": ("$", "S$"),
  "THB": ("฿",),
  "USD": ("$", "US$"),
}


def _total_texts(option: dict, currency: object = None) -> set[str]:
  """Return the ways an option's total may be written as text.

  Amounts are integers in the currency's minor units. A description that
  repeats the total could write the minor-unit integer ("599"), the
  major-unit amount ("5.99", "5,99", "1,599.00"), or that amount with the
  currency's symbol or ISO code ("$5.99", "USD 5.99", "5.99 USD"). The texts
  are normalized like a description, so only a description that is nothing
  but the total matches; "$5.99 via USPS" adds detail and does not.
  """
  code = currency.upper() if isinstance(currency, str) else ""
  exponent = _CURRENCY_EXPONENTS.get(code, 2)
  wrappers = [*_CURRENCY_SYMBOLS.get(code, ()), "$"] if code else ["$"]
  texts = set()
  for total in option.get("totals") or []:
    if not isinstance(total, dict) or total.get("type") != "total":
      continue
    amount = total.get("amount")
    if isinstance(amount, bool) or not isinstance(amount, int):
      continue
    texts.add(str(amount))
    major = amount / 10**exponent
    amounts = {f"{major:.{exponent}f}", f"{major:,.{exponent}f}"}
    if exponent:
      amounts.add(f"{major:.{exponent}f}".replace(".", ","))
    for written in amounts:
      texts.add(written)
      for symbol in wrappers:
        texts.add(f"{symbol}{written}")
        texts.add(f"{written}{symbol}")
        texts.add(f"{written} {symbol}")
      if code:
        texts.update(
          (f"{code} {written}", f"{code}{written}", f"{written} {code}")
        )
  return {_normalize(text) for text in texts}


def _methods(response_json: dict) -> list[dict]:
  """Return the fulfillment ``methods[]`` from a raw checkout response.

  Tolerates the SDK's ``RootModel`` wrapping (``fulfillment.root``) that a
  serializer may or may not flatten.
  """
  fulfillment = response_json.get("fulfillment") or {}
  if "methods" not in fulfillment and isinstance(fulfillment.get("root"), dict):
    fulfillment = fulfillment["root"]
  return [m for m in (fulfillment.get("methods") or []) if isinstance(m, dict)]


def _option_total_amount(option: dict[str, Any]) -> Any:
  """Return the `total` amount of an option, or None when absent."""
  for entry in option.get("totals") or []:
    if isinstance(entry, dict) and entry.get("type") == "total":
      return entry.get("amount")
  return None


def _method_options_signature(
  method: dict[str, Any],
) -> list[tuple[Any, Any, Any]]:
  """Return sorted `(id, title, total)` tuples across a method's groups."""
  entries: list[tuple[Any, Any, Any]] = []
  for group in method.get("groups") or []:
    if not isinstance(group, dict):
      continue
    for opt in group.get("options") or []:
      if isinstance(opt, dict):
        entries.append(
          (opt.get("id"), opt.get("title"), _option_total_amount(opt))
        )
  return sorted(entries, key=lambda item: (str(item[0]), str(item[1])))


def _variant_fulfillment_scope(
  products: Any, item_id: str
) -> list[tuple[Any, Any, Any]]:
  """Return `(type, location, availability)` tuples for a resolved variant."""
  variant = resolved_variant(products, item_id)
  if variant is None:
    return []
  fulfillment = variant.get("fulfillment")
  if not isinstance(fulfillment, dict):
    return []
  methods = fulfillment.get("methods")
  if not isinstance(methods, list):
    return []
  return [
    (m.get("type"), m.get("location"), m.get("availability"))
    for m in methods
    if isinstance(m, dict)
  ]


@requires_capability(_FULFILLMENT_CAPABILITY)
class FulfillmentStructureTest(ShoppingIntegrationTestBase):
  """Structural invariants of the checkout fulfillment tree.

  Validated Paths:
  - POST /checkout-sessions
  - PUT /checkout-sessions/{id}
  """

  def _shipping_fulfillment_payload(
    self, line_item_ids: list[str]
  ) -> dict[str, Any]:
    """Build a shipping fulfillment payload selecting `dest_1`."""
    dest = self.fixture_ctx.get_test_destination()
    destination = {
      "id": "dest_1",
      "address_country": dest.get("address_country", dest.get("country", "US")),
      "postal_code": dest.get("postal_code", "94105"),
    }
    return {
      "methods": [
        {
          "type": "shipping",
          "id": "method_1",
          "line_item_ids": line_item_ids,
          "destinations": [destination],
          "selected_destination_id": "dest_1",
        }
      ]
    }

  def _checkout_with_options(self) -> dict:
    """Create a checkout and drive it to a state that carries options.

    Creates a session, then updates it with the configured destination so
    the business generates fulfillment ``options[]``, and returns the raw
    update response JSON.
    """
    response_json = self.create_checkout_session(select_fulfillment=False)
    checkout_obj = checkout.Checkout(**response_json)
    return self.update_checkout_session(
      checkout_obj,
      fulfillment=self._shipping_fulfillment_payload(
        [checkout_obj.line_items[0].id]
      ),
    )

  @spec_assert(
    "REQ-SHOPPING-FULFILLMENT-0018",  # option title MUST distinguish siblings
  )
  def test_option_titles_distinguish_siblings(self) -> None:
    """FUL-001: sibling ``options[].title`` are non-empty and distinct.

    Given a checkout whose business has generated fulfillment options,
    When a group carries options,
    Then each option's ``title`` is a non-empty string and no two siblings
    in the same group share a title (fulfillment.md: ``options[].title``
    "MUST distinguish this option from its siblings").
    """
    response_json = self._checkout_with_options()

    groups_with_options = 0
    for method in _methods(response_json):
      for group in method.get("groups") or []:
        options = group.get("options") or []
        if not options:
          continue
        groups_with_options += 1
        titles = []
        for opt in options:
          title = opt.get("title")
          self.assertIsInstance(
            title,
            str,
            msg=f"Option {opt.get('id')!r} title must be a string: {opt}",
          )
          self.assertTrue(
            title.strip(),
            msg=f"Option {opt.get('id')!r} title must be non-empty: {opt}",
          )
          titles.append(title)
        self.assertEqual(
          len(titles),
          len(set(titles)),
          msg=(
            "Sibling option titles must be distinct within a group; got"
            f" duplicates in {titles}"
          ),
        )

    if groups_with_options == 0:
      self.skip_no_trigger(
        "a shipping_locations.domestic_destination the server generates "
        "fulfillment options for"
      )

  @spec_assert(
    "REQ-SHOPPING-FULFILLMENT-0021",  # description MUST NOT repeat title/total
  )
  def test_option_descriptions_do_not_repeat_title_or_total(self) -> None:
    """FUL: ``options[].description`` adds to the title and total.

    Given a checkout whose business has generated fulfillment options,
    When an option carries a ``description``,
    Then the description is not just the option's ``title`` again, and not
    just its total, compared without regard to case, surrounding
    whitespace, or repeated spaces (fulfillment.md, ``options[].description``:
    "MUST NOT repeat `title` or `total`").

    Only a description that is nothing but the title or the total is
    treated as a repeat. A description that mentions the title and adds
    detail, such as a delivery window, is supplementary context and passes.
    Every text form of a ``Description`` object is checked. Options without
    a description have nothing to check; when no option has one, the test
    skips as not exercised rather than passing.
    """
    response_json = self._checkout_with_options()
    currency = response_json.get("currency")

    options_seen = 0
    descriptions_seen = 0
    for method in _methods(response_json):
      for group in method.get("groups") or []:
        for opt in group.get("options") or []:
          options_seen += 1
          title = opt.get("title")
          totals = _total_texts(opt, currency)
          for description in _description_texts(opt.get("description")):
            normalized = _normalize(description)
            if not normalized:
              continue
            descriptions_seen += 1
            if isinstance(title, str):
              self.assertNotEqual(
                normalized,
                _normalize(title),
                msg=(
                  f"Option {opt.get('id')!r} description repeats its title:"
                  f" {description!r}"
                ),
              )
            self.assertNotIn(
              normalized,
              totals,
              msg=(
                f"Option {opt.get('id')!r} description repeats its total:"
                f" {description!r}"
              ),
            )

    if options_seen == 0:
      self.skip_no_trigger(
        "a shipping_locations.domestic_destination the server generates "
        "fulfillment options for"
      )
    if descriptions_seen == 0:
      self.skip_not_exercised(
        "the server emits no fulfillment option descriptions"
      )

  @spec_assert(
    "REQ-SHOPPING-FULFILLMENT-0048",  # single group per method by default
  )
  def test_default_config_single_group_per_method(self) -> None:
    """FUL-008: under default config a method has one consolidating group.

    Given a cart with several line items assigned to one shipping method,
    When the platform declares no ``supports_multi_group`` (the default),
    Then each returned method carries exactly one group, and that group
    covers all of the method's line items (fulfillment.md, Business
    Response Behavior: "Business MUST consolidate all items into a single
    group per method").
    """
    item_id = self.fixture_ctx.get_test_sku()
    price = self.fixture_ctx.get_test_price()
    currency = self.conformance_config.get("currency", "USD")
    version = self.conformance_config.get("ucp_version", "2026-04-08")

    handlers = [
      payment_handler.Base(
        id="google_pay",
        name="google.pay",
        version=version,
        spec="https://example.com/spec",
        config_schema="https://example.com/schema",
        instrument_schemas=["https://example.com/instrument_schema"],
        config={},
      )
    ]

    line_item_ids = ["li_1", "li_2"]
    line_items = []
    for li_id in line_item_ids:
      li = line_item_create_request.LineItemCreateRequest(
        quantity=1,
        item=item_create_request.ItemCreateRequest(id=item_id),
      )
      li.id = li_id
      li.item.price = price
      li.totals = []
      line_items.append(li)

    payment = payment_create_request.PaymentCreateRequest(
      instruments=[],
      handlers=[h.model_dump(mode="json", exclude_none=True) for h in handlers],
    )

    dest = self.fixture_ctx.get_test_destination()
    create_req = checkout_create_request.CheckoutCreateRequest(
      id=str(uuid.uuid4()),
      currency=currency,
      line_items=line_items,
      payment=payment,
      fulfillment={
        "methods": [
          {
            "id": "method_1",
            "type": "shipping",
            "line_item_ids": line_item_ids,
            "destinations": [
              {
                "id": "dest_1",
                "address_country": dest.get(
                  "address_country", dest.get("country", "US")
                ),
                "postal_code": dest.get("postal_code", "94105"),
              }
            ],
            "selected_destination_id": "dest_1",
          }
        ]
      },
    )
    create_req.status = "incomplete"
    create_req.ucp = {"version": version}
    create_req.totals = []
    create_req.links = []

    response = self.client.post(
      self.get_shopping_url("/checkout-sessions"),
      json=create_req.model_dump(mode="json", by_alias=True, exclude_none=True),
      headers=self.get_headers(),
    )
    self.assert_response_status(response, [200, 201])
    response_json = response.json()

    methods = _methods(response_json)
    self.assertTrue(
      methods, msg=f"No fulfillment methods returned: {response_json}"
    )

    methods_with_groups = 0
    for method in methods:
      groups = method.get("groups")
      if not groups:
        # A server MAY defer group generation; only assert when present.
        continue
      methods_with_groups += 1
      self.assertEqual(
        len(groups),
        1,
        msg=(
          "Default config (no supports_multi_group) requires exactly one"
          f" group per method; method {method.get('id')!r} returned"
          f" {len(groups)} groups: {groups}"
        ),
      )
      method_items = set(method.get("line_item_ids") or [])
      group_items = set(groups[0].get("line_item_ids") or [])
      self.assertEqual(
        group_items,
        method_items,
        msg=(
          "The single group must consolidate all of the method's line"
          f" items; method {method.get('id')!r} items {method_items} vs"
          f" group items {group_items}"
        ),
      )

    if methods_with_groups == 0:
      self.skip_no_trigger(
        "a shipping_locations.domestic_destination the server returns "
        "fulfillment groups for"
      )

  @spec_assert(
    "REQ-SHOPPING-FULFILLMENT-0002",  # selected_destination_id over context
  )
  def test_selected_destination_id_takes_precedence_over_context_location(
    self,
  ) -> None:
    """`selected_destination_id` takes precedence over `context.location`.

    extensions/fulfillment.md (Location Context): once a Platform sets
    `selected_destination_id` on a Checkout method, a Business MUST use the
    referenced destination rather than `context.location` for that method's
    fulfillment scope.
    """
    baseline_json = self._checkout_with_options()
    baseline_methods = _methods(baseline_json)
    baseline_method = next(
      (
        m
        for m in baseline_methods
        if m.get("selected_destination_id") == "dest_1"
      ),
      None,
    )
    if baseline_method is None or not _method_options_signature(
      baseline_method
    ):
      self.skip_no_trigger(
        "a shipping_locations.domestic_destination the server generates "
        "fulfillment options for"
      )

    baseline_obj = checkout.Checkout(**baseline_json)
    with_context_json = self.update_checkout_session(
      baseline_obj,
      fulfillment=self._shipping_fulfillment_payload(
        [baseline_obj.line_items[0].id]
      ),
      context={"location": "loc_conflicting_override"},
    )
    context_methods = _methods(with_context_json)
    self.assertTrue(
      context_methods,
      msg=f"No fulfillment methods with context.location: {with_context_json}",
    )
    context_method = next(
      (m for m in context_methods if m.get("type") == "shipping"),
      context_methods[0],
    )
    self.assertEqual(
      context_method.get("selected_destination_id"),
      "dest_1",
      msg=(
        "selected_destination_id on method was overridden by context.location "
        "(FULFILLMENT-0002)"
      ),
    )
    self.assertEqual(
      _method_options_signature(context_method),
      _method_options_signature(baseline_method),
      msg=(
        "Method fulfillment options changed when context.location was added "
        "despite selected_destination_id being set on the method "
        "(FULFILLMENT-0002)"
      ),
    )

  @spec_assert(
    "REQ-SHOPPING-FULFILLMENT-0035",  # pickup location ID accepted in checkout
  )
  def test_pickup_location_id_accepted_as_selected_destination_id(self) -> None:
    """An advertised pickup `location` ID is accepted in Checkout.

    extensions/fulfillment.md (Catalog Discovery, Methods): a Business that
    advertises pickup at a `location` MUST accept that same ID as
    `selected_destination_id` for that method in Checkout.
    """
    location_id = self.require_trigger("pickup_location_id")
    response_json = self.create_checkout_session(select_fulfillment=False)
    checkout_obj = checkout.Checkout(**response_json)

    pickup_fulfillment = {
      "methods": [
        {
          "id": "method_pickup_1",
          "type": "pickup",
          "line_item_ids": [checkout_obj.line_items[0].id],
          "selected_destination_id": location_id,
        }
      ]
    }
    updated_json = self.update_checkout_session(
      checkout_obj, fulfillment=pickup_fulfillment
    )
    methods = _methods(updated_json)
    pickup_method = next(
      (m for m in methods if m.get("type") == "pickup"),
      None,
    )
    self.assertIsNotNone(
      pickup_method,
      msg=f"No pickup method returned in checkout response: {updated_json}",
    )
    self.assertEqual(
      pickup_method.get("selected_destination_id"),
      location_id,
      msg=(
        f"Business MUST accept advertised pickup location {location_id!r} as "
        f"selected_destination_id (FULFILLMENT-0035); got "
        f"{pickup_method.get('selected_destination_id')!r}"
      ),
    )
    destinations = [
      d
      for d in (pickup_method.get("destinations") or [])
      if isinstance(d, dict)
    ]
    self.assertTrue(
      any(d.get("id") == location_id for d in destinations),
      msg=(
        f"Pickup method did not retain selected location {location_id!r} in "
        f"destinations[] (FULFILLMENT-0035); got {destinations!r}"
      ),
    )


@requires_capability(_CATALOG_LOOKUP_CAPABILITY)
@requires_capability(_FULFILLMENT_CAPABILITY)
class CatalogFulfillmentPrecedenceTest(CatalogTestBase):
  """Catalog fulfillment scope precedence (`filters.fulfills_to` vs `context`).

  Inherits from `CatalogTestBase` so catalog-only businesses that advertise
  Lookup and Fulfillment can run this check without Checkout.
  """

  @spec_assert(
    "REQ-SHOPPING-FULFILLMENT-0001",  # filters.fulfills_to overrides context
  )
  def test_catalog_fulfills_to_takes_precedence_over_context_location(
    self,
  ) -> None:
    """Catalog `filters.fulfills_to` takes precedence over `context`.

    extensions/fulfillment.md (Location Context): when Catalog
    `filters.fulfills_to` is present, a Business MUST resolve the
    fulfillment destination and method `availability` from it rather than
    from `context`.
    """
    cfg = self.require_trigger("catalog_fulfills_to")
    item_id = cfg["item_id"]
    fulfills_to = cfg["fulfills_to"]
    conflicting_location = cfg["conflicting_location"]

    baseline_resp = self.post(
      "/catalog/lookup",
      {"ids": [item_id], "filters": {"fulfills_to": fulfills_to}},
    )
    self.assert_response_status(baseline_resp, 200)
    baseline_scope = _variant_fulfillment_scope(
      self.products_of(self.json_body(baseline_resp)), item_id
    )
    if not baseline_scope:
      self.skip_no_trigger(
        "catalog_fulfills_to naming an item whose /catalog/lookup variant "
        f"returns fulfillment.methods for {item_id!r}"
      )

    combined_resp = self.post(
      "/catalog/lookup",
      {
        "ids": [item_id],
        "filters": {"fulfills_to": fulfills_to},
        "context": {"location": conflicting_location},
      },
    )
    self.assert_response_status(combined_resp, 200)
    combined_scope = _variant_fulfillment_scope(
      self.products_of(self.json_body(combined_resp)), item_id
    )
    self.assertEqual(
      combined_scope,
      baseline_scope,
      msg=(
        "Catalog variant fulfillment destination or availability differed "
        "when context.location was passed alongside filters.fulfills_to "
        "(FULFILLMENT-0001)"
      ),
    )


if __name__ == "__main__":
  absltest.main()
