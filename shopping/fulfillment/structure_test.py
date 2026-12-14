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

These tests assert two normative invariants of the checkout ``fulfillment``
structure that hold independent of the specific rates or packaging a
business computes, so they are server-agnostic and operate on the raw wire
payload (``response.json()``) rather than the parsed SDK model:

- FUL-001 — Rendering / Business Responsibilities, ``options[].title``:
  "MUST distinguish this option from its siblings." Within a group, every
  option's ``title`` must be a non-empty string and must be distinct from
  its siblings' titles.

- FUL-008 — Business Response Behavior, default (``supports_multi_group``
  absent / ``false``): "Business MUST consolidate all items into a single
  group per method." A method covering several line items must return
  exactly one group, and that group must cover all of the method's items.

The existing ``fulfillment_test.py`` exercises address injection/selection,
geography-driven option generation, free-shipping pricing and totals
roll-up, but asserts none of these two structural invariants. The
requirements the reference does not exercise are recorded but not tested
here: ``options[].description`` (MUST NOT repeat title/total) and
``available_methods[].description`` (MUST be a standalone sentence) — the
reference server emits neither field, so there is nothing to assert; the
``options[].title`` "sufficient for buyer decision" clause is a semantic
judgement no machine check can make; and the platform/consumer MUSTs
(preserve grouping, use per-method availability) bind the client, not the
server under test.
"""

from absl.testing import absltest
from framework.decorators import (
  requires_capability,
  spec_assert,
)
from shopping.base import ShoppingIntegrationTestBase
from ucp_sdk.models.schemas.shopping import checkout as checkout
from ucp_sdk.models.schemas.shopping import checkout_create_request

try:
  from ucp_sdk.models.schemas.shopping import payment_create_request
except ImportError:
  from ucp_sdk.models.schemas.common.types import payment_create_request
from ucp_sdk.models.schemas import payment_handler
from ucp_sdk.models.schemas.shopping.types import item_create_request
from ucp_sdk.models.schemas.shopping.types import line_item_create_request
import uuid

_FULFILLMENT_CAPABILITY = "dev.ucp.shopping.fulfillment"


def _normalize(text: str) -> str:
  """Casefold text and collapse whitespace, for comparing labels."""
  return " ".join(text.split()).casefold()


def _total_texts(option: dict) -> set[str]:
  """Return the ways an option's total may be written as text.

  Amounts are integers in the currency's minor units. A description that
  repeats the total could write the minor-unit integer ("599") or the
  major-unit amount with two decimals ("5.99"), so both are returned.
  """
  texts = set()
  for total in option.get("totals") or []:
    if not isinstance(total, dict) or total.get("type") != "total":
      continue
    amount = total.get("amount")
    if isinstance(amount, bool) or not isinstance(amount, int):
      continue
    texts.add(str(amount))
    texts.add(f"{amount / 100:.2f}")
  return texts


def _methods(response_json: dict) -> list[dict]:
  """Return the fulfillment ``methods[]`` from a raw checkout response.

  Tolerates the SDK's ``RootModel`` wrapping (``fulfillment.root``) that a
  serializer may or may not flatten.
  """
  fulfillment = response_json.get("fulfillment") or {}
  if "methods" not in fulfillment and isinstance(fulfillment.get("root"), dict):
    fulfillment = fulfillment["root"]
  return fulfillment.get("methods") or []


@requires_capability(_FULFILLMENT_CAPABILITY)
class FulfillmentStructureTest(ShoppingIntegrationTestBase):
  """Structural invariants of the checkout fulfillment tree.

  Validated Paths:
  - POST /checkout-sessions
  - PUT /checkout-sessions/{id}
  """

  def _checkout_with_options(self) -> dict:
    """Create a checkout and drive it to a state that carries options.

    Creates a session, then updates it with the configured destination so
    the business generates fulfillment ``options[]``, and returns the raw
    update response JSON.
    """
    response_json = self.create_checkout_session(select_fulfillment=False)
    checkout_obj = checkout.Checkout(**response_json)

    dest = self.fixture_ctx.get_test_destination()
    destination = {
      "id": "dest_1",
      "address_country": dest.get("address_country", dest.get("country", "US")),
      "postal_code": dest.get("postal_code", "94105"),
    }
    fulfillment_payload = {
      "methods": [
        {
          "type": "shipping",
          "id": "method_1",
          "line_item_ids": [checkout_obj.line_items[0].id],
          "destinations": [destination],
          "selected_destination_id": "dest_1",
        }
      ]
    }
    return self.update_checkout_session(
      checkout_obj, fulfillment=fulfillment_payload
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
    Options without a description have nothing to check.
    """
    response_json = self._checkout_with_options()

    options_seen = 0
    for method in _methods(response_json):
      for group in method.get("groups") or []:
        for opt in group.get("options") or []:
          options_seen += 1
          description = opt.get("description")
          if not isinstance(description, str):
            continue
          normalized = _normalize(description)
          if not normalized:
            continue
          title = opt.get("title")
          if isinstance(title, str):
            self.assertNotEqual(
              normalized,
              _normalize(title),
              msg=(
                f"Option {opt.get('id')!r} description repeats its title:"
                f" {description!r}"
              ),
            )
          for total in _total_texts(opt):
            self.assertNotEqual(
              normalized,
              total,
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


if __name__ == "__main__":
  absltest.main()
