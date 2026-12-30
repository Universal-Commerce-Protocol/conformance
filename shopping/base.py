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

"""Base integration test and payload helpers for the UCP shopping vertical.

Built on `framework.base_test.BaseIntegrationTest`, which owns the HTTP
client, the command-line flags, discovery and the mock agent profile server.
This module adds everything specific to the shopping vertical: fixtures,
checkout payload builders and the checkout/order helpers the tests call.
"""

from collections.abc import Callable
import csv
from fractions import Fraction
import json
import logging
import math
from pathlib import Path
import re
import time
from typing import Any, TypedDict
from urllib.parse import urlsplit
from framework import jsonpath
from framework.agent_profile_server import AgentProfileServer
from framework.base_test import (
  FLAGS,
  BaseIntegrationTest,
  flag_value,
  is_local_http_url,
  merged_headers,
  redact_secrets,
)
from framework.decorators import requires_capability
from framework.outcomes import CAPABILITY, skip_reason
import httpx
from ucp_sdk.models.schemas import payment_handler
from ucp_sdk.models.schemas.shopping import checkout as f_models
from ucp_sdk.models.schemas.shopping import checkout_create_request
from ucp_sdk.models.schemas.shopping.checkout_update_request import (
  CheckoutUpdateRequest,
)
from ucp_sdk.models.schemas.shopping.types import (
  fulfillment_method_create_request,
  item_create_request,
  item_update_request,
  line_item_create_request,
  line_item_update_request,
  shipping_destination_create_request,
)

try:
  from ucp_sdk.models.schemas.shopping import (
    payment_create_request,
    payment_update_request,
  )
except ImportError:
  from ucp_sdk.models.schemas.common.types import (
    payment_create_request,
    payment_update_request,
  )

try:
  from ucp_sdk.models.schemas.shopping.payment import (
    Payment,
  )
except ImportError:
  from ucp_sdk.models.schemas.common.types.payment import (
    Payment,
  )

# Rebuild models to resolve forward references
f_models.Checkout.model_rebuild(_types_namespace={"Payment": Payment})

# The `totals[]` types a discount is reported under (extensions/discount.md,
# Impact on Line Items and Totals): "If a discount has `allocations`
# pointing to line items, it contributes to `items_discount`. Discounts
# without allocations, or with allocations to shipping/fees, contribute to
# `discount`."
DISCOUNT_TOTAL_TYPES = frozenset({"discount", "items_discount"})

# Entry types whose amount is an additive charge and MUST be non-negative
# (total.json: minimum 0 for these types).
ADDITIVE_TOTAL_TYPES = frozenset({"subtotal", "fulfillment", "tax", "fee"})


def discount_total_entries(totals: Any) -> list[dict[str, Any]]:
  """Return the `totals[]` entries that report a discount, of either type.

  A business reports a discount as `items_discount`, as `discount`, or as
  both when it has several (see `DISCOUNT_TOTAL_TYPES`), so a check of
  "the discount total" reads both types.
  """
  if not isinstance(totals, list):
    return []
  return [
    entry
    for entry in totals
    if isinstance(entry, dict) and entry.get("type") in DISCOUNT_TOTAL_TYPES
  ]


def discount_amounts(totals: Any) -> list[tuple[str, Any]]:
  """Return the discount entries of `totals[]` as sorted (type, amount) pairs.

  For comparing the discounts of two responses: what a code added to a
  checkout, and that nothing of it is left once the code is cleared. A
  checkout may carry a discount of the business's own, which no code put
  there, so a test compares with what the checkout carried before, not
  with nothing.
  """
  return sorted(
    (
      (entry["type"], entry.get("amount"))
      for entry in discount_total_entries(totals)
    ),
    key=lambda pair: (pair[0], str(pair[1])),
  )


# The `totals[]` types the spec gives a default label and a sign
# (checkout/index.md, Well-Known Types). `type` is an open string, and any
# other value is the business's own.
WELL_KNOWN_TOTAL_TYPES = frozenset(
  {
    "subtotal",
    "discount",
    "items_discount",
    "fulfillment",
    "tax",
    "fee",
    "total",
  }
)


def _is_int(value: Any) -> bool:
  """Return whether a JSON value is an integer; `true` and `false` aren't."""
  return isinstance(value, int) and not isinstance(value, bool)


def unknown_total_entries(totals: Any) -> list[tuple[int, dict[str, Any]]]:
  """Return the `totals[]` entries of a type that isn't well known.

  Each comes with its index in `totals[]`. A value that is no object, or
  has no string `type`, is of no type at all and is left out.
  """
  if not isinstance(totals, list):
    return []
  return [
    (index, entry)
    for index, entry in enumerate(totals)
    if isinstance(entry, dict)
    and isinstance(entry.get("type"), str)
    and entry["type"] not in WELL_KNOWN_TOTAL_TYPES
  ]


def unknown_total_type_problems(
  totals: Any, *, where: str = "totals"
) -> list[str]:
  """Return the entries of an unknown type that lack their display text.

  "Well-known types have default display labels as fallback; unknown types
  MUST include `display_text`" (checkout/index.md, Totals, and again under
  Well-Known Types). A platform renders an entry by its `display_text` and
  has a label of its own for the well-known types only, so a blank text
  leaves it nothing to show.

  Totals without an entry of an unknown type have nothing to report: a
  caller that expects one looks for it with `unknown_total_entries`.
  """
  problems = []
  for index, entry in unknown_total_entries(totals):
    display_text = entry.get("display_text")
    if not (isinstance(display_text, str) and display_text.strip()):
      problems.append(
        f"{where}[{index}]: an entry of the unknown type {entry['type']!r}"
        " MUST include display_text (checkout/index.md, Well-Known Types);"
        f" got display_text {display_text!r} in {entry!r}"
      )
  return problems


def itemized_total_entries(totals: Any) -> list[tuple[int, dict[str, Any]]]:
  """Return the `totals[]` entries that carry a non-empty `lines` breakdown.

  Each comes with its index in `totals[]`. An empty `"lines": []` on a
  zero-amount total does not count as exercising a breakdown (while
  `total_sub_lines_problems` still validates all non-`None` `lines`).
  """
  if not isinstance(totals, list):
    return []
  return [
    (index, entry)
    for index, entry in enumerate(totals)
    if isinstance(entry, dict)
    and isinstance(entry.get("lines"), list)
    and len(entry["lines"]) > 0
  ]


def total_sub_lines_problems(
  totals: Any, *, where: str = "totals"
) -> list[str]:
  """Return the `lines` breakdowns of `totals[]` that don't add up.

  "Invariant: `sum(lines[].amount)` MUST equal the parent entry's `amount`"
  (checkout/index.md, Sub-Lines). The sum of no lines is 0. A breakdown
  that can't be summed, for a `lines` that is no list or an amount that is
  no integer, is reported as well: nothing in it equals anything.

  Totals without a breakdown have nothing to report: a caller that expects
  one looks for it with `itemized_total_entries`.
  """
  if not isinstance(totals, list):
    return []
  problems = []
  for index, entry in enumerate(totals):
    if not isinstance(entry, dict) or entry.get("lines") is None:
      continue
    lines = entry["lines"]
    amounts = [entry.get("amount")]
    if isinstance(lines, list):
      amounts += [
        line.get("amount") if isinstance(line, dict) else None for line in lines
      ]
    if not isinstance(lines, list) or not all(map(_is_int, amounts)):
      problems.append(
        f"{where}[{index}]: expected an integer amount and a lines[] list"
        " whose entries each have an integer amount, to sum them; got"
        f" {entry!r}"
      )
    elif sum(amounts[1:]) != amounts[0]:
      problems.append(
        f"{where}[{index}]: sum(lines[].amount) MUST equal the entry's"
        " amount (checkout/index.md, Sub-Lines); the lines add up to"
        f" {sum(amounts[1:])} and the amount is {amounts[0]} in {entry!r}"
      )
  return problems


# Statuses a server that follows the spec returns for `PUT /orders/{id}`,
# which no spec version defines (404 for an unknown route, 405 for a known
# path without that method).
ORDER_UPDATE_UNSUPPORTED_STATUSES = frozenset({404, 405})


class UnifiedUpdate(CheckoutUpdateRequest):
  """Client-side unified update model to support extensions."""


DEFAULT_SHOPPING_FIXTURES = str(
  Path(__file__).resolve().parent / "fixtures" / "flower_shop"
)
# Used when --conformance_input / --fixture_config / --test_data_dir are not
# given. The flags themselves live in framework.base_test.
DEFAULT_CONFORMANCE_INPUT = str(
  Path(DEFAULT_SHOPPING_FIXTURES) / "conformance_input.json"
)
DEFAULT_FIXTURE_CONFIG = str(
  Path(DEFAULT_SHOPPING_FIXTURES) / "test_fixtures.json"
)

# Capabilities a shopping merchant is expected to declare when its
# conformance input does not override `required_capabilities`.
DEFAULT_REQUIRED_CAPABILITIES = [
  "dev.ucp.shopping.checkout",
  "dev.ucp.shopping.order",
  "dev.ucp.shopping.discount",
  "dev.ucp.shopping.fulfillment",
  "dev.ucp.shopping.buyer_consent",
]


class FixturePaths(TypedDict):
  """The fixture files the shopping tests use."""

  conformance_input: str
  fixture_config: str
  data_dir: str


def fixture_paths() -> FixturePaths:
  """Return the fixture files to use: those configured, else the defaults.

  Each value comes from a flag or its FLAGS_<name> environment variable
  (see flag_value); the flower shop's files are the fallback.
  """
  return FixturePaths(
    conformance_input=flag_value("conformance_input")
    or DEFAULT_CONFORMANCE_INPUT,
    fixture_config=flag_value("fixture_config") or DEFAULT_FIXTURE_CONFIG,
    data_dir=flag_value("test_data_dir") or DEFAULT_SHOPPING_FIXTURES,
  )


class ShoppingTestData:
  """Holder for loaded retail test data."""

  def __init__(self) -> None:
    """Initialize ShoppingTestData container."""
    self.payment_instruments: list[dict[str, Any]] = []
    self.addresses: list[dict[str, Any]] = []

  def load(self, data_dir: str | Path) -> None:
    """Load data from CSV files in the given directory."""
    pi_path = Path(data_dir) / "payment_instruments.csv"
    if pi_path.exists():
      with pi_path.open(encoding="utf-8") as f:
        self.payment_instruments = list(csv.DictReader(f))

    addr_path = Path(data_dir) / "addresses.csv"
    if addr_path.exists():
      with addr_path.open(encoding="utf-8") as f:
        self.addresses = list(csv.DictReader(f))


shopping_test_data = ShoppingTestData()


def get_valid_payment_payload(
  instrument_id: str = "instr_1", address_id: str = "addr_1"
) -> dict[str, Any]:
  """Return a valid payment payload using loaded test data."""
  instr_data = next(
    (
      pi
      for pi in shopping_test_data.payment_instruments
      if pi["id"] == instrument_id
    ),
    None,
  )
  if not instr_data:
    instr_data = {
      "id": "instr_1",
      "type": "card",
      "brand": "Visa",
      "last_digits": "1234",
      "token": "success_token",
      "handler_id": "mock_payment_handler",
    }

  addr_data = next(
    (a for a in shopping_test_data.addresses if a["id"] == address_id),
    None,
  )
  if not addr_data:
    addr_data = {
      "street_address": "123 Main St",
      "city": "Anytown",
      "state": "CA",
      "postal_code": "12345",
      "country": "US",
    }

  billing_address = {
    "street_address": addr_data.get("street_address"),
    "address_locality": addr_data.get("city"),
    "address_region": addr_data.get("state"),
    "address_country": addr_data.get("country"),
    "postal_code": addr_data.get("postal_code"),
  }

  payment_instrument = {
    "id": instr_data["id"],
    "handler_id": instr_data["handler_id"],
    "type": instr_data["type"],
    "display": {
      "brand": instr_data["brand"],
      "last_digits": instr_data["last_digits"],
    },
    "credential": {"type": "token", "token": instr_data["token"]},
    "billing_address": billing_address,
  }

  return {
    "payment": {"instruments": [payment_instrument]},
    "risk_signals": {},
  }


def first_non_none(mapping: dict[str, Any], *keys: str) -> Any:
  """Return the first value under keys that is neither null nor empty.

  Address fixtures spell the same field with the canonical UCP name
  (`address_locality`), the legacy `locality`, or a plain `city`. A key that
  is explicitly null must not shadow a later populated key.
  """
  for key in keys:
    value = mapping.get(key)
    if value is not None and value != "":
      return value
  return None


class AddressFixture(TypedDict, total=False):
  """A stored address fixture, keyed with response-schema field names."""

  street_address: str
  address_locality: str
  address_region: str
  postal_code: str
  address_country: str


class CustomerFixture(TypedDict, total=False):
  """A buyer the server under test knows, with any stored addresses.

  `headers`, when declared, are the credentials that make a request
  user-authenticated for this buyer, such as `Authorization: Bearer ...`.
  """

  full_name: str
  email: str
  addresses: list[AddressFixture]
  headers: dict[str, str]


class DynamicFulfillmentCaseFixture(TypedDict):
  """A destination and fulfillment option expected for dynamic options."""

  destination: AddressFixture
  expected_option_id: str


class DynamicFulfillmentFixture(TypedDict):
  """Dynamic fulfillment cases declared by the server under test."""

  domestic: DynamicFulfillmentCaseFixture
  international: DynamicFulfillmentCaseFixture


class CatalogOptionSelectionFixture(TypedDict):
  """One option selection of a catalog product, such as Color: Blue."""

  name: str
  label: str


class CatalogProductWithOptionsFixture(TypedDict):
  """A catalog product with configurable options, and a selection of them."""

  id: str
  selected: list[CatalogOptionSelectionFixture]


class CatalogVariantFixture(TypedDict):
  """A catalog product and one of its variants, each by its ID."""

  product_id: str
  variant_id: str


class OrderUpdateRequestFixture(TypedDict, total=False):
  """A request that makes the server under test update a completed order.

  `url` is a full URL, or a path on the server's own address; `method` is
  POST unless given. `headers` are sent with the suite's usual ones, and a
  `body` is sent as JSON. The placeholders `{order_id}` and
  `{simulation_secret}` are filled in wherever they appear in the three.
  """

  method: str
  url: str
  headers: dict[str, str]
  body: Any


# The methods an `order_update_request` may name.
ORDER_UPDATE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE", "GET"})
# What the suite fills in an `order_update_request`: the order to update,
# and the secret given with --simulation_secret.
ORDER_ID_PLACEHOLDER = "{order_id}"
SIMULATION_SECRET_PLACEHOLDER = "{simulation_secret}"


def _is_header_map(value: Any) -> bool:
  """Return whether a fixture value is an object of header names and values."""
  return isinstance(value, dict) and all(
    isinstance(name, str)
    and name.strip()
    and isinstance(content, str)
    and content.strip()
    for name, content in value.items()
  )


def _strings(value: Any) -> list[str]:
  """Return the strings of a JSON value: itself, or its members' values."""
  if isinstance(value, str):
    return [value]
  if isinstance(value, dict):
    value = list(value.values())
  if isinstance(value, list):
    return [text for member in value for text in _strings(member)]
  return []


def _filled(value: Any, replacements: dict[str, str]) -> Any:
  """Return a JSON value with the placeholders in its strings replaced."""
  if isinstance(value, str):
    if not replacements:
      return value
    pattern = re.compile("|".join(re.escape(key) for key in replacements))
    return pattern.sub(lambda match: replacements[match.group(0)], value)
  if isinstance(value, dict):
    return {key: _filled(member, replacements) for key, member in value.items()}
  if isinstance(value, list):
    return [_filled(member, replacements) for member in value]
  return value


def uses_simulation_secret(declared: OrderUpdateRequestFixture) -> bool:
  """Return whether an order update request carries `{simulation_secret}`."""
  return any(
    SIMULATION_SECRET_PLACEHOLDER in text
    for text in _strings(
      [declared.get("url"), declared.get("headers"), declared.get("body")]
    )
  )


def describe_order_update_request(declared: OrderUpdateRequestFixture) -> str:
  """Return a declared order update request as `METHOD url`, unfilled.

  The placeholders stay as declared, so a skip or failure message that
  quotes the request never shows the secret.
  """
  return f"{declared.get('method', 'POST')} {declared['url']}"


def fill_order_update_request(
  declared: OrderUpdateRequestFixture, order_id: str, secret: str | None
) -> OrderUpdateRequestFixture:
  """Return a declared order update request, filled in for one order.

  The placeholders are replaced as plain text in the URL, the header
  values and the strings of the body.

  Args:
    declared: The fixtures' `order_update_request`.
    order_id: What `{order_id}` becomes.
    secret: What `{simulation_secret}` becomes. None builds the request
      without its secret: a header whose value carries the placeholder is
      left out, and anywhere else the placeholder becomes nothing.

  Returns:
    The request to send: `method`, `url`, `headers`, and `body` when one
    is declared.

  """
  headers = dict(declared.get("headers") or {})
  if secret is None:
    headers = {
      name: content
      for name, content in headers.items()
      if SIMULATION_SECRET_PLACEHOLDER not in content
    }
  replacements = {
    ORDER_ID_PLACEHOLDER: order_id,
    SIMULATION_SECRET_PLACEHOLDER: secret or "",
  }
  filled = OrderUpdateRequestFixture(
    method=declared.get("method", "POST"),
    url=_filled(declared["url"], replacements),
    headers=_filled(headers, replacements),
  )
  if "body" in declared:
    filled["body"] = _filled(declared["body"], replacements)
  return filled


def _without_empties(value: Any) -> Any:
  """Return a JSON value with its null and empty members left out.

  An omitted `messages` and `"messages": []` say the same thing; comparing
  snapshots shouldn't tell them apart. A member that is empty once its own
  empties are left out (`{"events": []}`) goes the same way.
  """
  if isinstance(value, dict):
    kept = {}
    for key, member in value.items():
      cleaned = _without_empties(member)
      if cleaned is None or cleaned == [] or cleaned == {}:
        continue
      kept[key] = cleaned
    return kept
  if isinstance(value, list):
    return [_without_empties(member) for member in value]
  return value


def snapshot_differences(
  expected: Any, actual: Any, path: str = "$", reference: str = "Get Order"
) -> list[str]:
  """Return where two entity snapshots differ, as JSON paths with the values.

  Args:
    expected: The authoritative entity, as the reference operation returns
      it.
    actual: The entity another response or delivery carried.
    path: The JSON path of the values compared, for the messages.
    reference: What returned `expected`, named in the messages.

  Returns:
    One line per difference; none when the snapshots are the same once
    null and empty members are left out of both. Values are compared as
    JSON has them, so `0` and `false` differ, as do `1` and `true`.

  """
  return _differences(
    _without_empties(expected), _without_empties(actual), path, reference
  )


def _differences(
  expected: Any, actual: Any, path: str, reference: str
) -> list[str]:
  """Return where two JSON values differ, their empties already left out."""
  if isinstance(expected, dict) and isinstance(actual, dict):
    found = []
    for key in sorted(set(expected) | set(actual)):
      member = f"{path}.{key}"
      if key not in actual:
        found.append(f"{member}: missing ({reference} has {expected[key]!r})")
      elif key not in expected:
        found.append(f"{member}: extra ({actual[key]!r}; {reference} has none)")
      else:
        found += _differences(expected[key], actual[key], member, reference)
    return found
  if isinstance(expected, list) and isinstance(actual, list):
    if len(expected) != len(actual):
      return [f"{path}: {len(actual)} entries, {reference} has {len(expected)}"]
    return [
      line
      for index, (want, got) in enumerate(zip(expected, actual, strict=True))
      for line in _differences(want, got, f"{path}[{index}]", reference)
    ]
  # In Python `0 == False` and `1 == True`; in JSON a number is no boolean.
  if isinstance(expected, bool) != isinstance(actual, bool) or (
    expected != actual
  ):
    return [f"{path}: {actual!r}, {reference} has {expected!r}"]
  return []


def _is_reverse_domain_name(value: Any) -> bool:
  """Return whether `value` is a reverse-domain identifier string."""
  if not isinstance(value, str):
    return False
  stripped = value.strip()
  if not stripped or stripped != value or any(ch.isspace() for ch in stripped):
    return False
  parts = stripped.split(".")
  return len(parts) >= 2 and all(parts)


def line_item_bag(entity: dict[str, Any]) -> list[tuple[Any, int]]:
  """Return the quantity per item id, summed across top-level lines.

  Carts and checkouts assign their own line IDs, may split the same item
  across multiple lines, and may expand bundle children (`parent_id`) only
  at checkout, so quantities are summed per item id and child lines are
  left out.
  """
  totals: dict[Any, int] = {}
  for line in entity.get("line_items") or []:
    if not isinstance(line, dict) or line.get("parent_id"):
      continue
    item = line.get("item")
    item_id = item.get("id") if isinstance(item, dict) else None
    quantity = line.get("quantity")
    totals[item_id] = totals.get(item_id, 0) + (
      quantity
      if isinstance(quantity, int) and not isinstance(quantity, bool)
      else 0
    )
  return sorted(
    totals.items(), key=lambda pair: (pair[0] is None, str(pair[0]))
  )


def outstanding_actions_problems(
  body: Any, where: str = "response"
) -> list[str]:
  """Return problems when `body.actions` does not hold a valid Action."""
  if not isinstance(body, dict):
    return [f"{where} must be a JSON object, got {type(body).__name__}"]
  actions = body.get("actions")
  if not isinstance(actions, dict) or not actions:
    return [
      f"{where}.actions: expected a non-empty map of reverse-domain Action "
      f"types to instance arrays, got {actions!r}"
    ]

  problems: list[str] = []
  seen_ids: set[str] = set()
  for action_type, instances in actions.items():
    if not _is_reverse_domain_name(action_type):
      problems.append(
        f"{where}.actions[{action_type!r}]: Action type key must be a "
        f"reverse-domain name"
      )
    if not isinstance(instances, list) or not instances:
      problems.append(
        f"{where}.actions[{action_type!r}]: must be a non-empty array of "
        f"Action instances, got {instances!r}"
      )
      continue
    for idx, inst in enumerate(instances):
      label = f"{where}.actions[{action_type!r}][{idx}]"
      if not isinstance(inst, dict):
        problems.append(f"{label}: must be a JSON object, got {inst!r}")
        continue
      inst_id = inst.get("id")
      if not isinstance(inst_id, str) or not inst_id.strip():
        problems.append(
          f"{label}.id: must be a non-empty string, got {inst_id!r}"
        )
      elif inst_id in seen_ids:
        problems.append(
          f"{label}.id: duplicate Action instance id {inst_id!r} in response"
        )
      else:
        seen_ids.add(inst_id)
  return problems


def cart_action_non_blocking_problems(
  before_cart: Any,
  after_cart: Any,
  expected_bag: list[tuple[Any, int]],
  where: str = "PUT /carts/{id}",
) -> list[str]:
  """Return problems for `CART-0010` when updating a cart with an Action.

  Checks:
  - `REQ-SHOPPING-CART-0010`: the Business MUST NOT treat an outstanding Action
    as a reason to reject an unrelated cart operation.
  """
  problems = outstanding_actions_problems(before_cart, where="initial cart")
  if not isinstance(after_cart, dict):
    problems.append(
      f"{where} must return a JSON object, got {type(after_cart).__name__} "
      f"(CART-0010)"
    )
    return problems

  if isinstance(before_cart, dict) and after_cart.get("id") != before_cart.get(
    "id"
  ):
    problems.append(
      f"{where}.id: expected {before_cart.get('id')!r}, got "
      f"{after_cart.get('id')!r} (CART-0010)"
    )

  actual_bag = line_item_bag(after_cart)
  expected_sorted = sorted(
    expected_bag, key=lambda pair: (pair[0] is None, str(pair[0]))
  )
  if actual_bag != expected_sorted:
    problems.append(
      f"{where}.line_items: unrelated cart update was not applied while an "
      f"Action was outstanding; expected items {expected_sorted!r}, got "
      f"{actual_bag!r} (CART-0010)"
    )

  after_ucp = after_cart.get("ucp")
  if isinstance(after_ucp, dict) and after_ucp.get("status") == "error":
    problems.append(
      f"{where}.ucp.status: MUST NOT reject an unrelated cart operation "
      "because of an outstanding Action, got status='error' (CART-0010)"
    )

  before_errors = [
    m
    for m in (
      before_cart.get("messages") if isinstance(before_cart, dict) else None
    )
    or []
    if isinstance(m, dict) and m.get("type") == "error"
  ]
  remaining = list(before_errors)
  new_errors = []
  for m in after_cart.get("messages") or []:
    if isinstance(m, dict) and m.get("type") == "error":
      if m in remaining:
        remaining.remove(m)
      else:
        new_errors.append(m)
  if new_errors:
    problems.append(
      f"{where}.messages: MUST NOT reject an unrelated cart operation because "
      f"of an outstanding Action, got error messages {new_errors!r} (CART-0010)"
    )

  return problems


def embedded_entry(entries: Any) -> dict[str, Any] | None:
  """Return the embedded (`transport == 'embedded'`) service entry, if any."""
  items = entries if isinstance(entries, list) else [entries]
  return next(
    (
      item
      for item in items
      if isinstance(item, dict) and item.get("transport") == "embedded"
    ),
    None,
  )


def advertises_embedded_shopping(profile_or_body: Any) -> bool:
  """Return whether a `UcpProfile` or UCP JSON dict advertises `embedded`."""
  if profile_or_body is None:
    return False
  services = getattr(profile_or_body, "services", None)
  if isinstance(services, dict):
    return embedded_entry(services.get("dev.ucp.shopping", [])) is not None
  if isinstance(profile_or_body, dict):
    ucp_section = (
      profile_or_body.get("ucp")
      if isinstance(profile_or_body.get("ucp"), dict)
      else profile_or_body
    )
    svc_map = ucp_section.get("services")
    if isinstance(svc_map, dict):
      return embedded_entry(svc_map.get("dev.ucp.shopping", [])) is not None
  return False


def embedded_service_binding_problems(
  response_body: Any,
  *,
  rule_id: str = "CART-0030",
  where: str = "response",
) -> list[str]:
  """Check that a Cart/Checkout response carries an embedded `config.delegate`.

  Per `cart/embedded.md` (`REQ-SHOPPING-CART-0030`) and `checkout/embedded.md`
  (`REQ-SHOPPING-CHECKOUT-0152`):
  - Businesses MUST include an embedded service binding
    (`transport: "embedded"`) with `config.delegate` in cart/checkout
    responses to indicate embedded availability and allowed delegations for a
    specific session.
  """
  if not isinstance(response_body, dict):
    return [f"{where}: response is not a JSON object ({rule_id})"]

  ucp_meta = response_body.get("ucp")
  if not isinstance(ucp_meta, dict):
    return [
      f"{where}.ucp: missing or not a JSON object: {ucp_meta!r} ({rule_id})"
    ]

  services = ucp_meta.get("services")
  if not isinstance(services, dict):
    return [
      f"{where}.ucp.services: expected object containing 'dev.ucp.shopping' "
      f"embedded binding, got {services!r} ({rule_id})"
    ]

  shopping_entries = services.get("dev.ucp.shopping")
  items = (
    shopping_entries
    if isinstance(shopping_entries, list)
    else ([shopping_entries] if isinstance(shopping_entries, dict) else [])
  )
  embedded_entries = [
    item
    for item in items
    if isinstance(item, dict) and item.get("transport") == "embedded"
  ]
  if not embedded_entries:
    return [
      f"{where}.ucp.services['dev.ucp.shopping']: missing embedded service "
      f"binding (transport='embedded') with config.delegate ({rule_id})"
    ]

  problems: list[str] = []
  for idx, entry in enumerate(embedded_entries):
    prefix = f"{where}.ucp.services['dev.ucp.shopping'][embedded:{idx}]"
    version = entry.get("version")
    if not isinstance(version, str) or not version.strip():
      problems.append(
        f"{prefix}.version: expected non-empty version string, got "
        f"{version!r} ({rule_id})"
      )
    config = entry.get("config")
    if not isinstance(config, dict):
      problems.append(
        f"{prefix}.config: expected object with 'delegate' array, got "
        f"{config!r} ({rule_id})"
      )
      continue
    delegate = config.get("delegate")
    if not isinstance(delegate, list) or not all(
      isinstance(d, str) and bool(d.strip()) for d in delegate
    ):
      problems.append(
        f"{prefix}.config.delegate: expected array of delegation strings, got "
        f"{delegate!r} ({rule_id})"
      )

  return problems


class DynamicFixtureContext:
  """Context for loading dynamic test fixtures from configuration.

  The keys a server may leave out of `test_fixtures` are its *triggers*:
  each names a situation a test needs the server to be able to produce, such
  as a known customer with stored addresses. `TRIGGERS` lists them with the
  getter that reads each; a getter returns None when the key is absent or
  malformed, and `ShoppingIntegrationTestBase.require_trigger` turns that
  into a skip that names the key. The keys are described in
  `shopping/fixtures/README.md`.
  """

  # Each trigger key and the getter that reads it, in the README's order.
  TRIGGERS = {
    "valid_discount_code_2": "get_test_discount_code_2",
    "valid_fixed_discount_code": "get_test_fixed_discount_code",
    "known_customer": "get_known_customer",
    "known_customer_without_address": "get_known_customer_without_address",
    "free_shipping_min_subtotal": "get_free_shipping_min_subtotal",
    "free_shipping_item_sku": "get_free_shipping_item_sku",
    "dynamic_fulfillment": "get_dynamic_fulfillment",
    "action_item_sku": "get_action_item_sku",
    "order_update_request": "get_order_update_request",
    "bundle_item": "get_bundle_item",
    "catalog_product_with_options": "get_catalog_product_with_options",
    "catalog_variant": "get_catalog_variant",
    "catalog_unit_price_item_sku": "get_catalog_unit_price_item_sku",
    "unit_price_item_sku": "get_unit_price_item_sku",
    "catalog_search_default_page_size": "get_catalog_search_default_page_size",
    "custom_total_item_sku": "get_custom_total_item_sku",
    "total_lines_item_sku": "get_total_lines_item_sku",
    "total_lines_destination": "get_total_lines_destination",
    "disclosure_item_sku": "get_disclosure_item_sku",
    "policy_disclosure_item_sku": "get_policy_disclosure_item_sku",
  }

  def __init__(
    self,
    config_path: str | Path | dict[str, Any],
    fallback_config: dict[str, Any] | None = None,
  ):
    """Initialize DynamicFixtureContext with path or dictionary."""
    if isinstance(config_path, (str, Path)):
      try:
        with Path(config_path).open(encoding="utf-8") as f:
          self._config = json.load(f)
      except (FileNotFoundError, OSError):
        self._config = {}
    elif isinstance(config_path, dict):
      self._config = config_path
    else:
      self._config = {}
    self._fallback_config = fallback_config or {}

  def trigger(self, name: str) -> Any:
    """Return what the server declares for a trigger, or None if nothing.

    Args:
      name: A key of `TRIGGERS`.

    Returns:
      The key's value as its getter reads it, or None when the server
      declares no such key, or a malformed one.

    Raises:
      KeyError: If the name isn't a trigger. That is a mistake in a test,
        not a gap in the fixtures, so it isn't a skip.

    """
    if name not in self.TRIGGERS:
      raise KeyError(
        f"{name!r} is not a trigger; see DynamicFixtureContext.TRIGGERS"
      )
    return getattr(self, self.TRIGGERS[name])()

  def get_test_sku(self) -> str:
    """Get the test SKU or item ID to use in checkout tests."""
    val = self._config.get("test_sku")
    if val is None:
      val = self._fallback_config.get("test_sku")
    if val is not None:
      return str(val)

    val = self._config.get("test_fixtures", {}).get("valid_item", {}).get("sku")
    if val is None:
      val = (
        self._fallback_config.get("test_fixtures", {})
        .get("valid_item", {})
        .get("sku")
      )
    if val is not None:
      return str(val)

    items = self._config.get("items", [{}])
    if not items or items == [{}]:
      items = self._fallback_config.get("items", [{}])
    if items and isinstance(items, list) and len(items) > 0:
      return str(items[0].get("id", "item_1"))
    return "item_1"

  def get_test_price(self) -> int:
    """Get the expected price for the valid item in minor units."""
    val = self._config.get("test_price")
    if val is None:
      val = self._fallback_config.get("test_price")
    if val is not None:
      if isinstance(val, (int, float)):
        return int(round(val * 100))
      return int(val)

    val = (
      self._config.get("test_fixtures", {})
      .get("valid_item", {})
      .get("expected_price")
    )
    if val is None:
      val = (
        self._fallback_config.get("test_fixtures", {})
        .get("valid_item", {})
        .get("expected_price")
      )
    if val is not None:
      if isinstance(val, (int, float)):
        return int(round(val * 100))
      return int(val)

    items = self._config.get("items", [{}])
    if not items or items == [{}]:
      items = self._fallback_config.get("items", [{}])
    if items and isinstance(items, list) and len(items) > 0:
      return int(items[0].get("price", 3500))
    return 3500

  def get_test_destination(self) -> dict[str, Any]:
    """Get the destination address dictionary for shipping."""
    val = self._config.get("test_destination")
    if val is None:
      val = self._fallback_config.get("test_destination")

    if val is not None and isinstance(val, dict):
      dest = dict(val)
    else:
      dest = self._config.get("shipping_locations", {}).get(
        "domestic_destination", {}
      )
      if not dest:
        dest = self._fallback_config.get("shipping_locations", {}).get(
          "domestic_destination", {}
        )
      dest = dict(dest) if dest else {}

    if not dest:
      dest = {
        "street": "123 Market St",
        "city": "San Francisco",
        "state": "CA",
        "postal_code": "94105",
        "country": "US",
      }
    dest.setdefault("address_country", dest.get("country", "US"))
    dest.setdefault("postal_code", dest.get("postal_code", "94105"))
    locality = first_non_none(dest, "address_locality", "locality", "city")
    region = first_non_none(dest, "address_region", "region", "state")
    dest["address_locality"] = (
      locality if locality is not None else "San Francisco"
    )
    dest["address_region"] = region if region is not None else "CA"
    dest.setdefault("street_address", dest.get("street", "123 Market St"))
    return dest

  def get_test_discount_code(self) -> str:
    """Get a valid discount code for tests."""
    val = self._config.get("test_discount_code")
    if val is None:
      val = self._fallback_config.get("test_discount_code")
    if val is not None:
      return str(val)

    val = self._config.get("test_fixtures", {}).get("valid_discount_code")
    if val is None:
      val = self._fallback_config.get("test_fixtures", {}).get(
        "valid_discount_code"
      )
    if val is not None:
      return str(val)
    return "SPRING20"

  @staticmethod
  def _non_blank_string(val: Any) -> str | None:
    """Read a trigger that is a string; None when it is blank or isn't one.

    A code or a SKU is a non-blank string, returned as declared. An empty
    string, or a number in its place, is a malformed key and reads as an
    absent one, so the test that needs it skips instead of sending the
    server a value the fixtures never gave.
    """
    if isinstance(val, str) and val.strip():
      return val
    return None

  def get_test_discount_code_2(self) -> str | None:
    """Get a second valid discount code for tests.

    Returns None when the server under test declares none, or one that
    isn't a non-blank string.
    """
    val = self._config.get("test_discount_code_2")
    if val is None:
      val = self._fallback_config.get("test_discount_code_2")
    if val is not None:
      return self._non_blank_string(val)

    return self._non_blank_string(
      self._get_test_fixture("valid_discount_code_2")
    )

  def get_test_fixed_discount_code(self) -> str | None:
    """Get a valid fixed discount code for tests.

    Returns None when the server under test declares none, or one that
    isn't a non-blank string.
    """
    val = self._config.get("test_fixed_discount_code")
    if val is None:
      val = self._fallback_config.get("test_fixed_discount_code")
    if val is not None:
      return self._non_blank_string(val)

    return self._non_blank_string(
      self._get_test_fixture("valid_fixed_discount_code")
    )

  def get_expected_discount_percentage(self, default=0.0) -> float:
    """Get expected discount percentage (e.g. 10.0 for 10%)."""
    val = self._config.get("test_fixtures", {}).get(
      "expected_discount_percentage"
    )
    if val is None:
      val = self._fallback_config.get("test_fixtures", {}).get(
        "expected_discount_percentage"
      )
    if val is not None:
      return float(val)
    return float(default)

  def get_expected_discount_percentage_2(self, default=0.0) -> float:
    """Get expected discount percentage 2."""
    val = self._config.get("test_fixtures", {}).get(
      "expected_discount_percentage_2"
    )
    if val is None:
      val = self._fallback_config.get("test_fixtures", {}).get(
        "expected_discount_percentage_2"
      )
    if val is not None:
      return float(val)
    return float(default)

  def get_expected_fixed_discount_reduction(self, default=0.0) -> int:
    """Get expected fixed discount reduction in minor units."""
    val = self._config.get("test_fixtures", {}).get(
      "expected_fixed_discount_reduction"
    )
    if val is None:
      val = self._fallback_config.get("test_fixtures", {}).get(
        "expected_fixed_discount_reduction"
      )
    if val is not None:
      return int(round(float(val) * 100))
    return int(round(default * 100))

  def _get_test_fixture(self, key: str) -> Any:
    """Look up a key under test_fixtures in config, then fallback config."""
    fixtures = self._config.get("test_fixtures")
    val = fixtures.get(key) if isinstance(fixtures, dict) else None
    if val is None:
      fallback = self._fallback_config.get("test_fixtures")
      val = fallback.get(key) if isinstance(fallback, dict) else None
    return val

  @staticmethod
  def _customer_fixture(val: Any) -> CustomerFixture | None:
    """Read a customer fixture; None when it is absent or malformed.

    A customer needs an `email`, a non-blank string. Its optional `headers`
    must be an object of header names and values, each a non-blank string.
    Its optional `addresses` must be a list of address objects, each carrying
    at least one non-`id`, non-null field so it cannot match vacuously.
    """
    if not isinstance(val, dict):
      return None
    email = val.get("email")
    if not (isinstance(email, str) and email.strip()):
      return None
    headers = val.get("headers")
    if headers is not None and not _is_header_map(headers):
      return None
    addresses = val.get("addresses")
    if addresses is not None and not (
      isinstance(addresses, list)
      and all(
        isinstance(addr, dict)
        and any(
          field != "id" and value is not None for field, value in addr.items()
        )
        for addr in addresses
      )
    ):
      return None
    return CustomerFixture(val)

  def get_known_customer(self) -> CustomerFixture | None:
    """Get a buyer the server knows and stores addresses for, if configured.

    Returns None when the server under test declares no such customer, in
    which case the stored-address tests skip.
    """
    return self._customer_fixture(self._get_test_fixture("known_customer"))

  def get_known_customer_without_address(self) -> CustomerFixture | None:
    """Get a buyer the server knows but has no stored addresses for."""
    return self._customer_fixture(
      self._get_test_fixture("known_customer_without_address")
    )

  def get_free_shipping_min_subtotal(self) -> int | None:
    """Get the subtotal threshold for free shipping in minor units.

    Returns None when the server under test declares no order-value
    free-shipping promotion, in which case the threshold test skips. A
    threshold that isn't an amount skips it too: the key takes a number of
    major units, zero or more (a numeric string is read as one). A boolean,
    a value that is no number, a negative one and a non-finite one are all
    malformed.
    """
    val = self._get_test_fixture("free_shipping_min_subtotal")
    if isinstance(val, bool) or not isinstance(val, (int, float, str)):
      return None
    try:
      amount = float(val)
    except (ValueError, OverflowError):
      return None
    if (
      not math.isfinite(amount) or not math.isfinite(amount * 100) or amount < 0
    ):
      return None
    return int(round(amount * 100))

  def get_free_shipping_item_sku(self) -> str | None:
    """Get the SKU of an item eligible for item-based free shipping.

    Returns None when the server under test declares none, or one that
    isn't a non-blank string.
    """
    return self._non_blank_string(
      self._get_test_fixture("free_shipping_item_sku")
    )

  def get_bundle_item(self) -> str | None:
    """Get the SKU of an item the business returns as a bundle.

    A bundle is a parent line with components carrying `parent_id`. Returns
    None when the server declares none, or one that isn't a non-blank string.
    """
    return self._non_blank_string(self._get_test_fixture("bundle_item"))

  def get_dynamic_fulfillment(self) -> DynamicFulfillmentFixture | None:
    """Get destination/option pairs for dynamic fulfillment tests.

    Returns None when the server under test declares no dynamic fulfillment
    cases, in which case the dynamic-options test skips. Each case declares a
    destination address (response-schema field names) and the fulfillment
    option id the server returns for that destination.
    """
    val = self._get_test_fixture("dynamic_fulfillment")
    if not isinstance(val, dict):
      return None
    if not isinstance(val.get("domestic"), dict) or not isinstance(
      val.get("international"), dict
    ):
      return None
    domestic = val["domestic"]
    international = val["international"]
    if (
      not isinstance(domestic.get("destination"), dict)
      or self._non_blank_string(domestic.get("expected_option_id")) is None
    ):
      return None
    if (
      not isinstance(international.get("destination"), dict)
      or self._non_blank_string(international.get("expected_option_id")) is None
    ):
      return None
    return DynamicFulfillmentFixture(
      domestic=domestic, international=international
    )

  def get_catalog_product_with_options(
    self,
  ) -> CatalogProductWithOptionsFixture | None:
    """Get a product with configurable options and a selection of them.

    Returns None when the server under test declares none, in which case
    the option-selection test skips. The key takes the product's `id` and
    `selected`, a list of `{"name", "label"}` selections that at least one
    of its variants matches. A selection that names an option twice is
    malformed: a Get Product request names each option at most once.
    """
    val = self._get_test_fixture("catalog_product_with_options")
    if not isinstance(val, dict):
      return None
    product_id = self._non_blank_string(val.get("id"))
    selected = val.get("selected")
    if product_id is None or not isinstance(selected, list) or not selected:
      return None
    names = []
    for entry in selected:
      if not isinstance(entry, dict):
        return None
      name = self._non_blank_string(entry.get("name"))
      if name is None or self._non_blank_string(entry.get("label")) is None:
        return None
      if "id" in entry and self._non_blank_string(entry.get("id")) is None:
        return None
      names.append(name)
    if len(set(names)) != len(names):
      return None
    return CatalogProductWithOptionsFixture(id=product_id, selected=selected)

  def get_catalog_variant(self) -> CatalogVariantFixture | None:
    """Get a catalog product's ID and the ID of one of its variants.

    Returns None when the server under test declares none, in which case
    the lookup tests that need both IDs skip. The two IDs must differ: a
    lookup by both has to name one product with two identifiers.
    """
    val = self._get_test_fixture("catalog_variant")
    if not isinstance(val, dict):
      return None
    product_id = self._non_blank_string(val.get("product_id"))
    variant_id = self._non_blank_string(val.get("variant_id"))
    if product_id is None or variant_id is None or product_id == variant_id:
      return None
    return CatalogVariantFixture(product_id=product_id, variant_id=variant_id)

  def get_catalog_unit_price_item_sku(self) -> str | None:
    """Get the ID of an item whose catalog variant carries `unit_price`.

    Covers catalog display comparators (CATALOG-0003..0009), which a server
    MAY omit on checkout lines (CHECKOUT-0020). Returns None when undeclared
    or not a non-blank string.
    """
    return self._non_blank_string(
      self._get_test_fixture("catalog_unit_price_item_sku")
    )

  def get_unit_price_item_sku(self) -> str | None:
    """Get the ID of an item whose transactional pricing basis differs.

    Covers items priced on a different basis than their sale basis (such as
    catch-weight produce), whose checkout lines MUST echo `item.unit_price`
    (CATALOG-0011). Returns None when undeclared or not a non-blank string.
    """
    return self._non_blank_string(self._get_test_fixture("unit_price_item_sku"))

  def get_catalog_search_default_page_size(self) -> int | None:
    """Get the page size the server applies to a search without a limit.

    Returns None when the server under test declares none, in which case
    the default-page-size test skips. The key takes a whole number, one or
    more; a boolean, a fraction and a numeric string are all malformed.
    """
    val = self._get_test_fixture("catalog_search_default_page_size")
    if isinstance(val, bool) or not isinstance(val, int) or val < 1:
      return None
    return val

  def get_action_item_sku(self) -> str | None:
    """Get an item SKU that surfaces an outstanding Action."""
    return self._non_blank_string(self._get_test_fixture("action_item_sku"))

  def get_order_update_request(self) -> OrderUpdateRequestFixture | None:
    """Get the request that makes the server update a completed order.

    A business updates an order by its own means, a shipment or a refund,
    and the specification defines no operation for it. A server that can be
    asked to declares the request here: a `url` (a full http or https URL,
    or a path on the server's own address) and optionally a `method` (POST
    when absent), `headers` and a JSON `body`.

    Returns:
      The request, its method in upper case and its placeholders as
      declared, or None when the key is absent or malformed.

    """
    val = self._get_test_fixture("order_update_request")
    if not isinstance(val, dict):
      return None
    url = val.get("url")
    if not isinstance(url, str):
      return None
    if url.startswith("/"):
      if url.startswith("//"):
        return None
    elif url.startswith(("http://", "https://")):
      # `https://:80/...` and `https://user@/...` have a netloc and no
      # host, so it is the host that is asked for.
      try:
        host = urlsplit(url).hostname
      except ValueError:
        return None
      if not host:
        return None
    else:
      return None
    method = val.get("method", "POST")
    if (
      not isinstance(method, str) or method.upper() not in ORDER_UPDATE_METHODS
    ):
      return None
    headers = val.get("headers")
    if headers is not None and not _is_header_map(headers):
      return None
    request = OrderUpdateRequestFixture(
      method=method.upper(), url=url, headers=dict(headers or {})
    )
    if val.get("body") is not None:
      request["body"] = val["body"]
    return request

  def get_custom_total_item_sku(self) -> str | None:
    """Get an item whose checkout carries a total of the business's own type.

    Returns None when the server under test declares none, or one that
    isn't a non-blank string.
    """
    return self._non_blank_string(
      self._get_test_fixture("custom_total_item_sku")
    )

  def get_total_lines_item_sku(self) -> str | None:
    """Get an item whose checkout carries a total itemized in `lines[]`.

    Returns None when the server under test declares none, or one that
    isn't a non-blank string.
    """
    return self._non_blank_string(
      self._get_test_fixture("total_lines_item_sku")
    )

  def get_total_lines_destination(self) -> AddressFixture | None:
    """Get a destination whose checkout carries a total itemized in `lines[]`.

    Where an order ships decides, for one, which taxes apply, so a business
    that itemizes a total may do so by destination rather than by item. The
    address uses response-schema field names, each with a non-blank string
    for a value, and names its `address_country` at least. Returns None
    when the server under test declares none, or one of another shape.
    """
    val = self._get_test_fixture("total_lines_destination")
    if not isinstance(val, dict) or "address_country" not in val:
      return None
    if not all(
      isinstance(field, str)
      and field.strip()
      and self._non_blank_string(content) is not None
      for field, content in val.items()
    ):
      return None
    return AddressFixture(val)

  def get_disclosure_item_sku(self) -> str | None:
    """Get an item whose checkout carries a warning that must stay in view.

    Returns None when the server under test declares none, or one that
    isn't a non-blank string.
    """
    return self._non_blank_string(self._get_test_fixture("disclosure_item_sku"))

  def get_policy_disclosure_item_sku(self) -> str | None:
    """Get an item with a policy the business requires shown to the buyer.

    Returns None when the server under test declares none, or one that
    isn't a non-blank string.
    """
    return self._non_blank_string(
      self._get_test_fixture("policy_disclosure_item_sku")
    )


ConfiguredFixtureContext = DynamicFixtureContext


def rest_entry(entries: Any) -> dict[str, Any] | None:
  """Return the REST entry of a service's discovery entries, if any.

  A profile lists a service once per transport, and the REST entry, the
  binding these tests use, need not come first.
  """
  items = entries if isinstance(entries, list) else [entries]
  return next(
    (
      item
      for item in items
      if isinstance(item, dict) and item.get("transport") == "rest"
    ),
    None,
  )


def mcp_entry(entries: Any) -> dict[str, Any] | None:
  """Return the MCP entry of a service's discovery entries, if any."""
  items = entries if isinstance(entries, list) else [entries]
  return next(
    (
      item
      for item in items
      if isinstance(item, dict) and item.get("transport") == "mcp"
    ),
    None,
  )


def shopping_rest_endpoint(profile: dict[str, Any]) -> str:
  """Return the REST endpoint of the shopping service in a profile.

  Raises:
    RuntimeError: The profile lists no shopping service, or no REST entry
      with an endpoint for it.

  """
  ucp_data = profile.get("ucp", profile)
  shopping_services = ucp_data.get("services", {}).get("dev.ucp.shopping", [])
  if not shopping_services:
    raise RuntimeError("Shopping service not found in discovery profile")
  endpoint = (rest_entry(shopping_services) or {}).get("endpoint")
  if not endpoint:
    raise RuntimeError(
      "Shopping service endpoint not found in discovery profile"
    )
  return str(endpoint)


def error_messages(body: Any) -> list[dict[str, Any]]:
  """Return the `type: "error"` messages of a checkout or error response."""
  if not isinstance(body, dict):
    return []
  messages = body.get("messages")
  if not isinstance(messages, list):
    return []
  return [
    m for m in messages if isinstance(m, dict) and m.get("type") == "error"
  ]


def describe_messages(messages: list[dict[str, Any]]) -> str:
  """Render messages as `code at path: content`, one per line."""
  lines = []
  for m in messages:
    where = f" at {m['path']}" if m.get("path") else ""
    content = m.get("content")
    if isinstance(content, dict):
      content = content.get("plain") or content
    lines.append(f"  - {m.get('code', 'error')}{where}: {content}")
  return "\n".join(lines) or "  (no messages)"


def message_text(message: dict[str, Any]) -> str:
  """Return a message's code and content as one lower-case string."""
  content = message.get("content")
  if isinstance(content, dict):
    content = content.get("plain") or " ".join(str(v) for v in content.values())
  return f"{message.get('code') or ''} {content or ''}".casefold()


def explains(
  message: dict[str, Any],
  *,
  paths: tuple[str, ...] = (),
  codes: frozenset[str] | set[str] = frozenset(),
  words: tuple[str, ...] = (),
) -> bool:
  """Return whether a `messages[]` entry speaks to a given problem.

  The spec's error `code` is free-form beyond a short table of standard
  codes, and most conditions a test provokes have no fixed code, so a
  message counts as explaining the problem when any of these holds:

  * its `path` points into one of `paths` (`$.payment` matches
    `$.payment.instruments[0]`);
  * its `code` is one of `codes`;
  * its code or content mentions one of `words` (case-insensitive).

  Args:
    message: One `messages[]` entry as the server returned it.
    paths: JSON paths of the member the problem is about.
    codes: Error codes that name the problem.
    words: Words that describe it.

  """
  path = str(message.get("path") or "")
  if path and any(
    path == p or path.startswith((f"{p}.", f"{p}[")) for p in paths
  ):
    return True
  if message.get("code") in codes:
    return True
  text = message_text(message)
  return any(word.casefold() in text for word in words)


# Names a response is commonly wrapped in. A message `path` that starts at
# one of them, in a response that has no such member, is relative to an
# envelope around the response and not to the response itself.
_WRAPPER_ROOT_KEYS = frozenset(
  {"response", "data", "body", "checkout", "result"}
)


def rfc9535_jsonpath_problems(
  path: Any,
  response_body: dict[str, Any] | None = None,
  *,
  where: str = "messages[].path",
) -> list[str]:
  """Return what stops a message's `path` being what the spec asks of it.

  "`path` MUST be an RFC 9535 JSONPath expression relative to the root of
  the UCP response object" (checkout/index.md, The `path` Field).

  That it is an RFC 9535 expression is checked in full, by
  `framework.jsonpath`. That it is relative to the response's root can only
  be checked where it visibly isn't: a path may point at a member the
  response leaves out, as `$.buyer.email` does on a checkout without a
  buyer, so a path that selects nothing is no problem. One that starts at a
  member named like an envelope (`$.checkout.buyer.email`), in a response
  without such a member, is.

  Args:
    path: The `path` as the server returned it.
    response_body: The response that carried the message, for the second
      check; without it only the first is made.
    where: What carried the path, for the messages.

  """
  if not isinstance(path, str):
    return [f"{where}: expected an RFC 9535 JSONPath string, got {path!r}"]
  try:
    root_member = jsonpath.parse(path).root_member
  except jsonpath.JsonPathError as error:
    return [
      f"{where}: expected an RFC 9535 JSONPath expression (checkout/index.md,"
      f" The `path` Field); {path!r} is not one: {error}"
    ]
  if (
    root_member in _WRAPPER_ROOT_KEYS
    and isinstance(response_body, dict)
    and root_member not in response_body
  ):
    return [
      f"{where}: expected a path relative to the root of the response"
      f" (checkout/index.md, The `path` Field); {path!r} starts at"
      f" {root_member!r}, which is not a member of the response but a name"
      f" for the whole of it (its members: {sorted(response_body)})"
    ]
  return []


def absolute_https_url_problems(
  url: Any, *, where: str = "continue_url", local_http_ok: bool = False
) -> list[str]:
  """Return what stops a value being an absolute HTTPS URL.

  "The `continue_url` MUST be an absolute HTTPS URL" (checkout/index.md,
  Continue URL, Format): a string that parses as a URL, holds no blank
  space or control character, has the scheme `https` and names a host.

  Args:
    url: The URL as the server returned it.
    where: What carried it, for the messages.
    local_http_ok: Let the scheme of an `http://` URL on a local address
      pass. For a run against a server that is itself reached over plain
      HTTP on this machine: it builds the URL from its own address, which
      is the run's arrangement and not the server's choice. Everything else
      stays a problem, an `http://` URL on any other host included.

  """
  if not isinstance(url, str) or not url:
    return [f"{where}: expected an absolute HTTPS URL, got {url!r}"]
  if any(char.isspace() or not char.isprintable() for char in url):
    return [
      f"{where}: expected an absolute HTTPS URL, which holds no blank space"
      f" or control character; got {url!r}"
    ]
  try:
    parts = urlsplit(url)
    # Reading the port checks that it is a number.
    host, _ = parts.hostname, parts.port
  except ValueError as error:
    return [
      f"{where}: expected an absolute HTTPS URL; {url!r} is no URL ({error})"
    ]
  problems = []
  if parts.scheme != "https" and not (local_http_ok and is_local_http_url(url)):
    problems.append(
      f"{where}: expected the scheme 'https', got {parts.scheme!r} in {url!r}"
    )
  if not host:
    problems.append(
      f"{where}: expected an absolute URL, one that names a host; got {url!r}"
    )
  return problems


def placed_order(body: Any) -> dict[str, Any] | None:
  """Return the order a completed checkout carries, else None.

  Complete Checkout places the order when `status` is `completed` and `order`
  is present (checkout/index.md, Complete Checkout); anything else, from
  `complete_in_progress` to an `incomplete` checkout with a recoverable
  error, has placed nothing yet.
  """
  if not isinstance(body, dict) or body.get("status") != "completed":
    return None
  order = body.get("order")
  if isinstance(order, dict) and order.get("id"):
    return order
  return None


def completion_problem(body: Any) -> str | None:
  """Say why a Complete Checkout response placed no order, or return None.

  The sentence quotes what the business reported — its `status` and its
  error messages — so that a test which needed an order fails with the
  business's own words instead of a KeyError on `order` further down.
  """
  if placed_order(body) is not None:
    return None
  if not isinstance(body, dict):
    return f"Complete Checkout returned no JSON object: {body!r}"
  ucp_status = (body.get("ucp") or {}).get("status")
  status = body.get("status")
  errors = error_messages(body)
  if ucp_status == "error" and status is None:
    head = "Complete Checkout returned an Error Response (ucp.status 'error')"
  elif status == "complete_in_progress":
    head = (
      "Complete Checkout was accepted for asynchronous processing"
      " (status 'complete_in_progress') and the checkout did not reach"
      " 'completed' while the test waited"
    )
  elif status == "completed":
    head = "Complete Checkout returned status 'completed' without an order"
  else:
    head = f"Complete Checkout returned status {status!r} without an order"
  return f"{head}; the business reported:\n{describe_messages(errors)}"


def refusal_problem(body: Any, operation: str, status: int = 200) -> str | None:
  """Say why a 200 or 201 answer to `operation` is not a checkout, or None.

  A business may refuse a create, an update or a read in-band: HTTP 200
  with an Error Response, `ucp.status: "error"` and no resource
  (checkout/index.md: "no resource is included in the response body"). A test
  that reads the answer as the checkout would then find nothing where it looks
  for a value, and a test that checks a value is absent would pass. A body
  that is not a JSON object, such as a page from a proxy, is no checkout
  either; it is quoted up to 500 characters.
  """
  if not isinstance(body, dict):
    return (
      f"{operation} answered HTTP {status} with no JSON object:"
      f" {repr(body)[:500]}"
    )
  if body.get("id") and (body.get("ucp") or {}).get("status") != "error":
    return None
  return (
    f"{operation} answered HTTP {status} with an Error Response instead of the"
    " checkout (ucp.status"
    f" {(body.get('ucp') or {}).get('status')!r}, id {body.get('id')!r});"
    f" the business reported:\n{describe_messages(error_messages(body))}"
  )


# The scales a measure may have (common/types/unit.json).
MAX_UNIT_SCALE = 15


def _json_integer(value: Any) -> int | None:
  """Return a JSON number that is an integer, else None.

  JSON Schema counts a number with a zero fraction as an integer, so `5000`
  and `5000.0` are both one. `true` is not a number.
  """
  if isinstance(value, bool):
    return None
  if isinstance(value, int):
    return value
  if isinstance(value, float) and value.is_integer():
    return int(value)
  return None


def _unit_price_shape_problems(
  unit_price: Any, *, where: str = "unit_price"
) -> tuple[
  list[str],
  dict[str, dict[str, Any]],
  dict[str, int],
  dict[str, int],
  int | None,
]:
  """Validate fields common to catalog and line-level `unit_price` objects."""
  problems: list[str] = []
  parts: dict[str, dict[str, Any]] = {}
  for name in ("measure", "reference"):
    part = unit_price.get(name)
    if isinstance(part, dict):
      parts[name] = part
    else:
      problems.append(f"{where}.{name}: expected an object, got {part!r}")

  values: dict[str, int] = {}
  scales: dict[str, int] = {}
  for name, part in parts.items():
    value = _json_integer(part.get("value"))
    if value is not None and value >= 1:
      values[name] = value
    else:
      problems.append(
        f"{where}.{name}.value: expected a positive integer, got "
        f"{part.get('value')!r} (CATALOG-0003)"
      )
    # `scale` is optional (default 0 when omitted) and non-nullable.
    scale = 0 if "scale" not in part else _json_integer(part["scale"])
    if scale is not None and 0 <= scale <= MAX_UNIT_SCALE:
      scales[name] = scale
    else:
      problems.append(
        f"{where}.{name}.scale: expected an integer from 0 to "
        f"{MAX_UNIT_SCALE}, got {part.get('scale')!r}, so the comparator of "
        "CATALOG-0008 is undefined"
      )

  if len(parts) == 2:
    unit = parts["measure"].get("unit")
    other = parts["reference"].get("unit")
    if (
      not (isinstance(unit, str) and unit.strip())
      or not (isinstance(other, str) and other.strip())
      or unit != other
    ):
      problems.append(
        f"{where}: expected `measure.unit` and `reference.unit` to be "
        f"identical, got {unit!r} and {other!r} (CATALOG-0005, CATALOG-0007)"
      )

  amount = _json_integer(unit_price.get("amount"))
  if amount is None or amount < 0:
    problems.append(
      f"{where}.amount: expected a non-negative integer of minor units, got "
      f"{unit_price.get('amount')!r} (CATALOG-0009)"
    )
    amount = None

  return problems, parts, values, scales, amount


def unit_price_problems(
  unit_price: Any, price: Any, where: str = "unit_price"
) -> list[str]:
  """Say what in a `unit_price` breaks the catalog's unit-price rules.

  catalog/index.md, Distinction from unit price, binds a `unit_price` to
  the `price` beside it:

  * CATALOG-0003: `measure.value` and `reference.value` are positive
    integers.
  * CATALOG-0004: `unit_price.currency` equals `price.currency`.
  * CATALOG-0005: `measure.unit` and `reference.unit` are identical.
  * CATALOG-0007: no cross-unit or currency conversion takes part; one
    would show as a second currency, a second unit, or an amount the
    formula doesn't give.
  * CATALOG-0008: the comparator is `(price.amount / (measure.value x
    10^-measure.scale)) x (reference.value x 10^-reference.scale)`.
  * CATALOG-0009: that result, rounded once to minor units, is
    `unit_price.amount`. The Business rounds by its own pricing rules, so
    both the floor and the ceiling of the exact result are accepted.

  Args:
    unit_price: The `unit_price` of a catalog variant.
    price: The `price` it is derived from: `{"amount", "currency"}`.
    where: What the `unit_price` belongs to, for the messages.

  Returns:
    One sentence per problem, each with what was expected and what the
    object holds; empty when the rules hold.

  """
  if not isinstance(unit_price, dict):
    return [f"{where}: expected an object, got {unit_price!r}"]
  if not isinstance(price, dict):
    return [f"{where}: the `price` beside it is not an object: {price!r}"]

  problems, parts, values, scales, amount = _unit_price_shape_problems(
    unit_price, where=where
  )

  currency = unit_price.get("currency")
  price_currency = price.get("currency")
  if (
    not (isinstance(currency, str) and currency.strip())
    or not (isinstance(price_currency, str) and price_currency.strip())
    or currency != price_currency
  ):
    problems.append(
      f"{where}.currency: expected `price.currency` "
      f"{price_currency!r}, got {currency!r} (CATALOG-0004, "
      "CATALOG-0007)"
    )

  price_amount = _json_integer(price.get("amount"))
  if price_amount is None or price_amount < 0:
    problems.append(
      f"{where}.amount: `price.amount` is {price.get('amount')!r}, not a "
      "non-negative integer of minor units, so the comparator of CATALOG-0008 "
      "is undefined"
    )
  elif amount is not None and len(values) == 2 and len(scales) == 2:
    exact = (
      Fraction(price_amount)
      / Fraction(values["measure"], 10 ** scales["measure"])
      * Fraction(values["reference"], 10 ** scales["reference"])
    )
    rounded = sorted({math.floor(exact), math.ceil(exact)})
    if amount not in rounded:
      try:
        exact_text = f"{float(exact):.4f}"
      except OverflowError:
        exact_text = f"{exact.numerator}/{exact.denominator}"
      problems.append(
        f"{where}.amount: expected {' or '.join(map(str, rounded))} "
        f"({exact_text} rounded once to minor units, from "
        f"`price.amount` {price_amount}, measure {parts['measure']!r} and "
        f"reference {parts['reference']!r}), got {amount} (CATALOG-0007, "
        "CATALOG-0008, CATALOG-0009)"
      )
  return problems


def line_unit_price_problems(
  unit_price: Any,
  *,
  currency: str | None = None,
  where: str = "item.unit_price",
) -> list[str]:
  """Validate required fields of a transactional line-level `unit_price`.

  Checks `unit_price.json` required members (`amount`, `currency`, `measure`,
  `reference`) and unit consistency without applying the catalog
  display-comparator ratio formula against `item.price` (catch-weight line
  estimates are derived from `unit_price`, not vice versa).
  """
  if not isinstance(unit_price, dict):
    return [f"{where}: expected an object, got {unit_price!r}"]

  problems, _, _, _, _ = _unit_price_shape_problems(unit_price, where=where)
  got_currency = unit_price.get("currency")
  if not (isinstance(got_currency, str) and got_currency.strip()):
    problems.append(
      f"{where}.currency: expected a non-blank currency string, got "
      f"{got_currency!r}"
    )
  elif (
    isinstance(currency, str) and currency.strip() and got_currency != currency
  ):
    problems.append(
      f"{where}.currency: expected checkout currency {currency!r}, got "
      f"{got_currency!r}"
    )
  return problems


# Every shopping test needs the checkout capability; declaring it here makes
# BaseIntegrationTest skip before it starts the agent profile server.
@requires_capability("dev.ucp.shopping.checkout")
class ShoppingIntegrationTestBase(BaseIntegrationTest):
  """Base integration test class for all UCP Retail Shopping tests."""

  default_conformance_input = DEFAULT_CONFORMANCE_INPUT

  # The buyer a checkout is completed with when a test names none. A business
  # may need a buyer email to place an order (the spec's own Create Checkout
  # example answers a create without one with a recoverable error at
  # `$.buyer.email`), so the completion helpers put this buyer on the
  # checkout first.
  DEFAULT_BUYER: dict[str, Any] = {
    "email": "conformance-test-buyer@example.com",
    "first_name": "Conformance",
    "last_name": "Test Buyer",
  }

  def setUp(self) -> None:
    """Set up shopping fixtures, configs, and endpoints."""
    super().setUp()

    paths = fixture_paths()

    # Load fixture configuration
    fixture_config = {}
    fix_cfg_path = paths["fixture_config"]
    if Path(fix_cfg_path).exists():
      with Path(fix_cfg_path).open(encoding="utf-8") as f:
        fixture_config = json.load(f)
    else:
      logging.warning("Fixture config not found at %s", fix_cfg_path)

    self.fixture_ctx = DynamicFixtureContext(
      fixture_config, fallback_config=self.conformance_config
    )

    # Load CSV test data
    fixtures_dir = paths["data_dir"]
    if Path(fixtures_dir).exists():
      try:
        shopping_test_data.load(fixtures_dir)
      except Exception as e:  # pylint: disable=broad-exception-caught
        logging.warning("Failed to load shopping CSV fixtures: %s", e)
    else:
      logging.warning("Test data directory not found at %s", fixtures_dir)

    self._shopping_service_endpoint: str | None = None

  @property
  def shopping_service_endpoint(self) -> str:
    """Cached property for the shopping service endpoint."""
    if self._shopping_service_endpoint is None:
      discovery_resp = self.client.get(self.discovery_url)
      self.assert_response_status(discovery_resp, 200)
      self._shopping_service_endpoint = shopping_rest_endpoint(
        discovery_resp.json()
      )
    return self._shopping_service_endpoint

  def get_shopping_url(self, path: str) -> str:
    """Construct a full URL for the shopping service."""
    base = self.shopping_service_endpoint.rstrip("/")
    path = path.lstrip("/")
    return f"{base}/{path}"

  def get_order_url(self, order_id: str) -> str:
    """Construct a full URL for an order resource."""
    return self.get_shopping_url(f"/orders/{order_id}")

  def put_order_or_skip(self, order_id: str, payload: dict[str, Any]):
    """Send `PUT /orders/{id}`, skipping the test if the server lacks it.

    No spec version defines `PUT /orders/{id}`: the Order REST binding has
    only Get Order, and order changes reach the platform through the Order
    Event Webhook. Some sample servers expose PUT as their own endpoint, so
    tests that use it still run there, but a server that follows the spec
    answers 404 or 405 and the test is skipped, as not exercised, instead
    of failing.

    Args:
      order_id: The order to update.
      payload: The JSON body to send.

    Returns:
      The HTTP response, when the server accepted the method.

    """
    response = self.client.put(
      self.get_order_url(order_id),
      json=payload,
      headers=self.get_headers(),
    )
    if response.status_code in ORDER_UPDATE_UNSUPPORTED_STATUSES:
      self.skip_not_exercised(
        f"PUT /orders/{{id}} returned {response.status_code}; the spec "
        "defines only GET /orders/{id}, so the server is not required to "
        "support order updates"
      )
    return response

  def get_order(self, order_id: str) -> dict[str, Any]:
    """Return an order as Get Order answers it now."""
    response = self.client.get(
      self.get_order_url(order_id), headers=self.get_headers()
    )
    self.assert_response_status(response, 200)
    return response.json()

  def send_order_update_request(
    self, order_id: str, secret: str | None
  ) -> httpx.Response:
    """Send the fixtures' `order_update_request` for an order.

    The request goes out with the suite's usual headers and the declared
    ones, which replace any of the same name. The answer comes back as it
    is, for a test of the request itself; `request_order_update` is the
    call for a test that needs the order updated.

    Args:
      order_id: What `{order_id}` becomes.
      secret: What `{simulation_secret}` becomes: `FLAGS.simulation_secret`
        for the request as the fixtures mean it, another value for a wrong
        secret, or None for the request without its secret (see
        `fill_order_update_request`).

    Returns:
      The server's response, whatever its status.

    """
    declared = self.require_trigger("order_update_request")
    request = fill_order_update_request(declared, order_id, secret)
    content = {"json": request["body"]} if "body" in request else {}
    return self.client.request(
      request["method"],
      request["url"],
      headers=merged_headers(self.get_headers(), request["headers"]),
      **content,
    )

  def request_order_update(self, order_id: str) -> httpx.Response:
    """Ask the business to update an order, or skip where it can't be asked.

    A business updates an order by its own means, a shipment or a refund;
    the specification defines no operation for it, so the fixtures declare
    the request that makes the server under test do it (the sample
    server's is its /testing/simulate-shipping hook). Without one the test
    skips as "no trigger declared", and so it does when the server answers
    the declared request with 404 or 405: the request is another server's.
    A 401 or 403 is the run's own credential refused, the secret given
    with --simulation_secret or a header the fixtures declare, and skips
    as an environment problem. Any other answer outside 2xx fails the test.

    Args:
      order_id: The order to update.

    Returns:
      The server's 2xx response.

    """
    declared = self.require_trigger("order_update_request")
    sent = describe_order_update_request(declared)
    response = self.send_order_update_request(order_id, FLAGS.simulation_secret)
    status = response.status_code
    if status in (404, 405):
      self.skip_no_trigger(
        "an order_update_request the server has an endpoint for (it "
        f"answered {sent} with {status})"
      )
    if status in (401, 403):
      if uses_simulation_secret(declared):
        self.skip_environment(
          f"the simulation secret was rejected ({sent} -> {status}); pass "
          "--simulation_secret matching the server under test"
        )
      self.skip_environment(
        f"the server refused the order_update_request ({sent} -> {status}); "
        "check the credentials its headers declare in test_fixtures"
      )
    self.assertTrue(
      response.is_success,
      f"The order_update_request failed: {sent} answered {status}, not a "
      f"2xx. Response: {redact_secrets(response.text)}",
    )
    return response

  # How long an order update's delivery is waited for: the receiver is read
  # every tenth of a second, for up to five seconds.
  ORDER_UPDATE_POLLS = 50
  ORDER_UPDATE_POLL_SECONDS = 0.1

  def trigger_order_update(
    self, order_id: str, deliveries: Callable[[], list[dict[str, Any]]]
  ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Have the business update an order, and wait for the update's delivery.

    Reads the order, sends the fixtures' request (`request_order_update`),
    and waits for a delivery that shows the order changed: one that arrives
    after the request and carries an order that differs from the order as
    it was. Without the trigger the test skips before it reads the order,
    so a server that declares none is asked nothing.

    What the update is, a shipment or a refund, is the business's own
    affair; the tests ask only that the order changed. A request that
    changes nothing, in what Get Order returns or in a delivery, has
    updated nothing, so the test skips, naming the trigger. An order that
    Get Order shows changed, with no delivery that shows it, fails the test
    (order/index.md, Events: Businesses MUST send the full order entity on
    updates).

    Args:
      order_id: The order to update. Its "Order created" delivery has
        arrived.
      deliveries: Returns the deliveries the test's receiver holds for the
        order, in the order they arrived.

    Returns:
      The order as Get Order returned it before the request, and the
      deliveries after the request that show it changed, at least one.

    """
    declared = self.require_trigger("order_update_request")
    before = self.get_order(order_id)
    seen = len(deliveries())
    response = self.request_order_update(order_id)

    def updates() -> list[dict[str, Any]]:
      return [
        delivery
        for delivery in deliveries()[seen:]
        if snapshot_differences(before, delivery.get("payload"))
      ]

    for _ in range(self.ORDER_UPDATE_POLLS):
      if updates():
        break
      time.sleep(self.ORDER_UPDATE_POLL_SECONDS)
    found = updates()
    if found:
      return before, found

    sent = describe_order_update_request(declared)
    changes = snapshot_differences(
      before, self.get_order(order_id), reference="the order as it was"
    )
    if not changes:
      self.skip_no_trigger(
        f"an order_update_request that changes the order ({sent} answered "
        f"{response.status_code}, and afterwards Get Order returned the "
        "order as it was and no delivery showed a change)"
      )
    followed = len(deliveries()) - seen
    self.fail(
      "No order-event webhook showed the order's update (order/index.md, "
      "Events: Businesses MUST send the full order entity on updates). "
      f"After {sent}, Get Order returns a changed order:\n  "
      + "\n  ".join(changes)
      + (
        f"\nThe deliveries that followed ({followed}) carry the order as "
        "it was."
        if followed
        else "\nNo delivery followed."
      )
    )

  def require_trigger(self, name: str) -> Any:
    """Return what the fixtures declare for a trigger, or skip the test.

    The skip reads "no trigger declared: <name>", which names the key of
    `test_fixtures` to add (see `shopping/fixtures/README.md`). A test that
    needs more of a declared trigger, such as a known customer with two
    stored addresses, checks that itself and skips with `skip_no_trigger`,
    naming the key and the shape it needs.

    Args:
      name: A key of `DynamicFixtureContext.TRIGGERS`.

    Returns:
      The key's value, as its getter reads it.

    """
    value = self.fixture_ctx.trigger(name)
    if value is None:
      self.skip_no_trigger(name)
    return value

  def require_any_trigger(self, *names: str) -> tuple[str, Any]:
    """Return the first of several triggers the fixtures declare, or skip.

    For a situation more than one trigger can produce: a total is itemized
    because of the item bought, or because of where the order ships. A
    server declares whichever is how it works. The skip reads "no trigger
    declared: <first> or <second>".

    Args:
      *names: Keys of `DynamicFixtureContext.TRIGGERS`, in the order to
        look for them; any one gives the test what it needs.

    Returns:
      The first declared key and its value, as its getter reads it.

    """
    if not names:
      raise ValueError("require_any_trigger requires at least one trigger name")
    declared = {name: self.fixture_ctx.trigger(name) for name in names}
    for name, value in declared.items():
      if value is not None:
        return name, value
    self.skip_no_trigger(" or ".join(names))

  # The first release whose identity-linking page says a business MUST NOT
  # return stored user-specific state unless the request is
  # user-authenticated and authorized (common/identity-linking/index.md,
  # Business-Populated Response Values). The catalog doesn't cover that
  # page, so the release is named here instead of read from a rule.
  STORED_STATE_NEEDS_USER_AUTH_SINCE = "2026-08-25"

  def act_as(
    self,
    customer: CustomerFixture,
    *,
    key: str = "known_customer",
    expects_stored_state: bool = True,
  ) -> None:
    """Make the test's requests, from here on, as a known customer.

    The customer's `headers`, when the fixtures declare any, are what makes
    a request user-authenticated (`Authorization: Bearer ...`, say).
    `get_headers` adds them to every request the test sends afterwards,
    the helpers' own included.

    Without them a request names the buyer by email and nothing more. Up to
    2026-04-08 no rule speaks of that, and the sample server fills in a
    buyer's saved addresses from the email alone. From 2026-08-25 a
    business MUST NOT return stored user-specific state unless the request
    is user-authenticated, so a test that expects that state back cannot
    ask it of an email: against such a server it skips, naming what the
    fixtures lack.

    Args:
      customer: The `known_customer` or `known_customer_without_address`
        fixture.
      key: The fixture key the customer came from, for the skip reason.
      expects_stored_state: Whether the test expects the business to
        recognize the customer and answer from what it stores for them.
        False for a test that only needs a buyer the business knows.

    """
    headers = dict(customer.get("headers") or {})
    if (
      not headers
      and expects_stored_state
      and self.server_implements(
        self.STORED_STATE_NEEDS_USER_AUTH_SINCE, "dev.ucp.shopping.checkout"
      )
    ):
      self.skip_no_trigger(
        f"{key} with headers that authenticate the user (from "
        f"{self.STORED_STATE_NEEDS_USER_AUTH_SINCE} a business MUST NOT "
        "return stored user state to a request that is not "
        "user-authenticated)"
      )
    self.user_headers = headers or None

  def assert_totals_consistent(
    self, checkout_obj, expected_subtotal, expected_discount=0
  ):
    """Assert that the checkout totals are consistent and correct.

    The grand total is verified with the spec's own formula (checkout.md
    "Verification"): sum of the signed amounts of every non-``total``
    entry equals the ``total`` entry's amount. Every entry participates:
    all types except ``subtotal``/``total`` MAY repeat (checkout.md
    "Repeating Types" — e.g. multi-jurisdiction tax lines or itemized
    fees) and ``type`` is an open string, so picking one entry per
    well-known type would both reject conformant servers and miss
    servers whose total drops a repeated or custom entry.
    """
    subtotal = next(
      (t.amount for t in checkout_obj.totals if t.type == "subtotal"), 0
    )
    discount = sum(
      t.amount for t in checkout_obj.totals if t.type in DISCOUNT_TOTAL_TYPES
    )
    total_entries = [t for t in checkout_obj.totals if t.type == "total"]
    self.assertLen(
      total_entries,
      1,
      "Exactly one totals entry of type 'total' must be present "
      "(checkout.md totals invariants), got "
      f"{[(t.type, t.amount) for t in checkout_obj.totals]}",
    )
    total = total_entries[0].amount

    self.assertEqual(
      subtotal,
      expected_subtotal,
      f"Subtotal mismatch: expected {expected_subtotal}, got {subtotal}",
    )
    if expected_discount:
      if isinstance(expected_discount, (list, set, tuple)):
        self.assertIn(
          abs(discount),
          expected_discount,
          (
            f"Discount mismatch: expected one of {expected_discount}, got"
            f" {discount}"
          ),
        )
      else:
        self.assertEqual(
          abs(discount),
          expected_discount,
          f"Discount mismatch: expected {expected_discount}, got {discount}",
        )
    # checkout.md "Verification":
    #   assert sum(e.amount for e in totals if e.type != "total") \
    #     == total_entry.amount
    # Amounts are signed integers; the sign IS the direction.
    calculated_total = sum(
      t.amount for t in checkout_obj.totals if t.type != "total"
    )
    self.assertEqual(
      total,
      calculated_total,
      (
        f"Total math mismatch: calculated {calculated_total} from entries "
        f"{[(t.type, t.amount) for t in checkout_obj.totals]}, got {total}"
      ),
    )

  def assert_no_problems(self, problems: list[str], about: str) -> None:
    """Fail with every problem a `*_problems` helper found, one to a line.

    Args:
      problems: What the helper returned; an empty list passes.
      about: What was checked, to head the failure message.

    """
    if problems:
      self.fail(f"{about}:\n  " + "\n  ".join(problems))

  def create_checkout_payload(
    self,
    quantity=1,
    item_id: str | None = None,
    currency: str | None = None,
    handlers=None,
    buyer: dict[str, Any] | None = None,
    include_fulfillment: bool = True,
    context: dict[str, Any] | None = None,
    destination: dict[str, Any] | None = None,
  ) -> checkout_create_request.CheckoutCreateRequest:
    """Create a valid checkout creation payload.

    The body carries what Create Checkout takes as input: the line items,
    the payment handlers, and optionally a buyer, a shipping destination and
    a context. `currency` is accepted for compatibility and not sent; the
    business sets the checkout's currency.

    The destination is the fixtures' default one unless `destination` gives
    another, in response-schema field names. That one goes out as it is
    declared, with no field defaulted or renamed: a test passes it because
    of what the business does for that very address, such as the taxes it
    itemizes there.
    """
    del currency  # Not a Create Checkout input; the business decides it.
    ctx = getattr(self, "fixture_ctx", None) or DynamicFixtureContext(
      getattr(self, "conformance_config", {})
    )

    if item_id is None:
      item_id = ctx.get_test_sku()

    if handlers is None:
      handlers = [
        payment_handler.Base(
          id="google_pay",
          name="google.pay",
          version=self.ucp_version,
          spec="https://example.com/spec",
          config_schema="https://example.com/schema",
          instrument_schemas=["https://example.com/instrument_schema"],
          config={},
        )
      ]

    item = item_create_request.ItemCreateRequest(id=item_id)
    line_item = line_item_create_request.LineItemCreateRequest(
      quantity=quantity, item=item
    )

    payment = payment_create_request.PaymentCreateRequest(
      instruments=[],
      handlers=[h.model_dump(mode="json", exclude_none=True) for h in handlers],
    )

    fulfillment = None
    if include_fulfillment and destination is not None:
      fulfillment = {
        "methods": [
          {
            "type": "shipping",
            "destinations": [
              {**destination, "id": "dest_1", "type": "shipping_address"}
            ],
            "selected_destination_id": "dest_1",
          }
        ]
      }
    elif include_fulfillment:
      # A destination with the spec's field names (fulfillment.md,
      # Destinations). The business builds the method's groups and options
      # from it; ensure_fulfillment_ready then selects the first option it
      # offers, so no option id is guessed here.
      dest_data = ctx.get_test_destination()
      default_destination = (
        shipping_destination_create_request.ShippingDestinationCreateRequest(
          id="dest_1",
          type="shipping_address",
          address_country=dest_data.get(
            "address_country", dest_data.get("country", "US")
          ),
          postal_code=dest_data.get("postal_code", "94105"),
          address_locality=first_non_none(
            dest_data, "address_locality", "locality", "city"
          ),
          address_region=first_non_none(
            dest_data, "address_region", "region", "state"
          ),
          street_address=dest_data.get(
            "street_address", dest_data.get("street")
          ),
        )
      )
      method = fulfillment_method_create_request.FulfillmentMethodCreateRequest(
        type="shipping",
        destinations=[default_destination],
        selected_destination_id="dest_1",
      )
      fulfillment = {
        "methods": [
          method.model_dump(mode="json", exclude_none=True, by_alias=True)
        ]
      }

    # Only what Create Checkout takes as input (checkout/index.md, Create
    # Checkout): no id, status, currency, totals or links, which the business
    # sets, and no line item id or price, which it assigns.
    return checkout_create_request.CheckoutCreateRequest(
      line_items=[line_item],
      payment=payment,
      buyer=buyer,
      fulfillment=fulfillment,
      context=context,
    )

  def create_checkout_session(
    self,
    quantity: int = 1,
    item_id: str | None = None,
    currency: str | None = None,
    handlers: list[Any] | None = None,
    buyer: dict[str, Any] | None = None,
    select_fulfillment: bool = True,
    headers: dict[str, str] | None = None,
    context: dict[str, Any] | None = None,
  ) -> Any:
    """Create a checkout session and return the response JSON."""
    create_payload = self.create_checkout_payload(
      quantity=quantity,
      item_id=item_id,
      currency=currency,
      handlers=handlers,
      buyer=buyer,
      include_fulfillment=select_fulfillment,
      context=context,
    )

    request_headers = self.get_headers()
    if headers:
      request_headers.update(headers)

    response = self.client.post(
      self.get_shopping_url("/checkout-sessions"),
      json=create_payload.model_dump(
        mode="json", by_alias=True, exclude_none=True
      ),
      headers=request_headers,
    )
    self.assert_response_status(response, [200, 201])
    checkout_data = self.checkout_from(response, "Create Checkout")

    if select_fulfillment:
      checkout_data = self.ensure_fulfillment_ready(
        checkout_data["id"], context=context
      )
    self.note_error_messages(checkout_data, "The new checkout")

    return checkout_data

  def checkout_from(self, response: httpx.Response, operation: str) -> Any:
    """Return the checkout a 200/201 answer carries; fail on a refusal.

    See `refusal_problem`: an in-band Error Response is not the checkout.
    """
    try:
      body = response.json()
    except ValueError:
      body = response.text
    problem = refusal_problem(body, operation, response.status_code)
    if problem:
      self.fail(problem)
    return body

  def note_error_messages(self, body: Any, where: str) -> None:
    """Log the error messages a response carries, so they are not lost.

    The helpers that set a checkout up read the checkout back and go on; a
    business that reports a problem in `messages` at that point would
    otherwise be heard from only when completion fails. The log line shows
    under -v, and a completion failure quotes the messages again.
    """
    errors = error_messages(body)
    if errors:
      logging.warning(
        "%s carries %d error message(s):\n%s",
        where,
        len(errors),
        describe_messages(errors),
      )

  # The statuses a checkout may report while it carries an error message
  # and has not been completed (checkout.json status enum).
  NON_COMPLETED_STATUSES = frozenset(
    {
      "incomplete",
      "requires_escalation",
      "ready_for_complete",
      "complete_in_progress",
      "canceled",
    }
  )

  def assert_business_error(
    self,
    response: httpx.Response,
    *,
    about: str,
    paths: tuple[str, ...] = (),
    codes: frozenset[str] | set[str] = frozenset(),
    words: tuple[str, ...] = (),
    terminal: str | None = None,
  ) -> None:
    """Assert a business-level refusal in any posture the spec permits.

    The spec models business failures in-band: checkout/rest.md's Error
    Response example answers an all-items-out-of-stock create with HTTP
    200 and `ucp.status: "error"` plus a typed `messages[]` entry, and a
    failure on an existing session rides as error messages on the
    checkout itself ("Business outcomes: Return HTTP 200 with UCP envelope
    and messages array"). A transport-level 4xx, the posture the sample
    server implements, is accepted too. Each posture is checked strictly:

    * 4xx: the body describes the problem — a UCP Error Response (`messages[]`
      with the full error envelope), a REST protocol-error JSON object
      (`{"code": ..., "content": ...}`), or a `detail` / plain-text body that
      mentions one of `words`.
    * 200/201: `messages[]` carries at least one `type: "error"` entry
      with the full envelope (type, code, content, severity, which
      message_error.json requires), and at least one error explains the
      problem — by `path`, `code` or wording, see `explains`; the spec
      fixes no code for most conditions. Two in-band shapes are accepted:

      * resourceless (no `id`): the Error Response shape, `ucp.status`
        must be `"error"` (checkout/index.md: "no resource is included in
        the response body");
      * resource-bearing (`id` present): the checkout itself with the
        failure in `messages[]`; `ucp.status` must not claim `"error"`,
        and the checkout must not have been completed by the failed
        call — unless `terminal` names the status the session already
        had (`"completed"` or `"canceled"`), in which case the business
        returned it unchanged (with no `order` when `"canceled"`).

    Args:
      response: The response to the refused request.
      about: What was refused, for the failure message.
      paths: JSON paths an explaining message may point into.
      codes: Error codes that name the problem.
      words: Words that describe it, in a message or a 4xx body.
      terminal: The status the session was already in, when the request
        was refused for being made on a terminal session.

    """
    if 400 <= response.status_code < 500:
      self._assert_structured_4xx_error(
        response, about=about, paths=paths, codes=codes, words=words
      )
      return

    self.assert_response_status(response, [200, 201])
    try:
      data = response.json()
    except ValueError:
      data = None
    self.assertIsInstance(
      data,
      dict,
      f"A refusal ({about}) answered with {response.status_code} must return"
      f" a JSON object; got: {response.text[:500]}",
    )
    errors = error_messages(data)
    self.assertTrue(
      errors,
      f"A refusal ({about}) answered with {response.status_code} must carry"
      " an in-band messages[] entry of type 'error' (checkout/index.md,"
      f" Error Handling); got: {response.text[:500]}",
    )
    self._assert_error_envelope(errors)
    self.assertTrue(
      any(explains(m, paths=paths, codes=codes, words=words) for m in errors),
      f"Expected an error message about {about} (a path under"
      f" {list(paths) or '-'}, a code in {sorted(codes) or '-'}, or a"
      f" mention of {list(words) or '-'}); got:\n{describe_messages(errors)}",
    )
    ucp_envelope = data.get("ucp") or {}
    if data.get("id") is None:
      # Resourceless Error Response shape: no resource was established.
      self.assertEqual(
        ucp_envelope.get("status"),
        "error",
        "Expected ucp.status 'error' on a resourceless refusal "
        "(checkout/index.md: 'no resource is included in the response "
        f"body'); got: {response.text[:500]}",
      )
      return
    # Resource-bearing shape: the session exists and the failure rides as
    # messages[] on it. ucp.status 'error' means error information is
    # returned INSTEAD of a resource, so a resource-bearing answer must
    # not claim it (absent defaults to 'success' per ucp.json).
    self.assertEqual(
      ucp_envelope.get("status", "success"),
      "success",
      "A response carrying a checkout resource must not set ucp.status "
      "'error' (checkout/index.md: an error-status response includes no "
      "resource)",
    )
    if terminal is not None:
      self.assertEqual(
        data.get("status"),
        terminal,
        f"A refusal on a {terminal} session must return it unchanged;"
        f" got status {data.get('status')!r}",
      )
      if terminal == "canceled":
        self.assertIsNone(
          data.get("order"),
          "A canceled checkout carrying an in-band refusal must not carry an"
          " order",
        )
      return
    self.assertIn(
      data.get("status"),
      self.NON_COMPLETED_STATUSES,
      "A checkout carrying an in-band refusal must report a valid, "
      f"non-'completed' status; got {data.get('status')!r}",
    )
    self.assertIsNone(
      data.get("order"),
      "A checkout carrying an in-band refusal must not carry an order",
    )

  def _assert_error_envelope(self, errors: list[dict[str, Any]]) -> None:
    """Assert every error message carries the required message_error fields."""
    for message in errors:
      for field in ("type", "code", "content", "severity"):
        self.assertTrue(
          message.get(field),
          f"Error message missing required field '{field}' "
          f"(message_error.json): {message}",
        )

  def _assert_structured_4xx_error(
    self,
    response: httpx.Response,
    *,
    about: str,
    paths: tuple[str, ...],
    codes: frozenset[str] | set[str],
    words: tuple[str, ...],
  ) -> None:
    """Assert that a 4xx body describes the refused request's problem."""
    try:
      data = response.json()
    except ValueError:
      data = None
    if isinstance(data, dict) and isinstance(data.get("messages"), list):
      errors = error_messages(data)
      self.assertTrue(
        errors,
        f"A 4xx Error Response ({about}) must carry at least one error"
        f" message; got: {response.text[:500]}",
      )
      self._assert_error_envelope(errors)
      self.assertTrue(
        any(explains(m, paths=paths, codes=codes, words=words) for m in errors),
        f"Expected the 4xx error message to be about {about}; got:\n"
        f"{describe_messages(errors)}",
      )
      return
    if isinstance(data, dict) and ("code" in data or "content" in data):
      # REST binding protocol-error object: {"code": ..., "content": ...}.
      self.assertTrue(
        explains(data, paths=paths, codes=codes, words=words),
        f"Expected the 4xx protocol error to be about {about} (a path under"
        f" {list(paths) or '-'}, a code in {sorted(codes) or '-'}, or a"
        f" mention of {list(words) or '-'}); got: {response.text[:500]}",
      )
      return
    if isinstance(data, dict):
      detail = data.get("detail")
      text = str(detail).casefold() if detail is not None else ""
    else:
      text = response.text.casefold()
    self.assertTrue(
      any(word.casefold() in text for word in words),
      f"Expected the 4xx body to describe {about} (one of {list(words)});"
      f" got: {response.text[:500]}",
    )

  def fetch_checkout(self, checkout_id: str) -> Any:
    """Read a checkout. Tests for another transport override this."""
    response = self.client.get(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      headers=self.get_headers(),
    )
    self.assert_response_status(response, 200)
    return self.checkout_from(response, "Get Checkout")

  def send_checkout_update(
    self, checkout_id: str, payload: dict[str, Any], headers: dict[str, str]
  ) -> Any:
    """Send a checkout update. Tests for another transport override this."""
    response = self.client.put(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      json=payload,
      headers=headers,
    )
    self.assert_response_status(response, 200)
    return self.checkout_from(response, "Update Checkout")

  def ensure_fulfillment_ready(
    self,
    checkout_id: str,
    context: Any | None = None,
    destination: dict[str, Any] | None = None,
  ) -> Any:
    """Ensure a fulfillment option is selected for the checkout.

    Args:
      checkout_id: The checkout to get ready.
      context: The `context` the platform means to be in effect. Update
        Checkout is a full replacement, so a caller that set `context` on the
        create has to say so here too: a business is free not to echo
        `context` back, and without this the updates below would rebuild
        their bodies from a response that does not carry it and would
        silently rescind it.
      destination: Optional destination address to send if the checkout has no
        destinations yet (preserves a fixture-declared destination instead of
        falling back to the default test address).

    """
    checkout_data = self.fetch_checkout(checkout_id)

    def is_ready(data):
      if not data.get("fulfillment") or not data["fulfillment"].get("methods"):
        return False
      method = data["fulfillment"]["methods"][0]
      if not method.get("selected_destination_id"):
        return False
      return method.get("groups") and method["groups"][0].get(
        "selected_option_id"
      )

    if is_ready(checkout_data):
      return checkout_data

    checkout_obj = f_models.Checkout(**checkout_data)

    has_destinations = (
      checkout_data.get("fulfillment")
      and checkout_data["fulfillment"].get("methods")
      and checkout_data["fulfillment"]["methods"][0].get("destinations")
    )

    if not has_destinations:
      if destination is not None:
        address = {
          **destination,
          "id": "dest_default",
          "type": "shipping_address",
        }
      else:
        default_dest = self.fixture_ctx.get_test_destination()
        address = {
          "id": "dest_default",
          "type": "shipping_address",
          "street_address": default_dest["street_address"],
          "address_locality": default_dest["address_locality"],
          "address_region": default_dest["address_region"],
          "postal_code": default_dest["postal_code"],
          "address_country": default_dest["address_country"],
        }
      methods = (checkout_data.get("fulfillment") or {}).get("methods") or [{}]
      method = methods[0]
      method_payload = {
        "id": method.get("id") or "method_1",
        "type": "shipping",
        "line_item_ids": method.get("line_item_ids")
        or [item.id for item in checkout_obj.line_items],
        "destinations": [address],
        "selected_destination_id": "dest_default",
      }

      checkout_data = self.update_checkout_session(
        checkout_obj,
        fulfillment={"methods": [method_payload]},
        context=context,
      )
      checkout_obj = f_models.Checkout(**checkout_data)

    method = checkout_data["fulfillment"]["methods"][0]
    if not method.get("selected_destination_id") and method.get("destinations"):
      dest_id = method["destinations"][0]["id"]
      method_payload = method.copy()
      method_payload["selected_destination_id"] = dest_id

      checkout_data = self.update_checkout_session(
        checkout_obj,
        fulfillment={"methods": [method_payload]},
        context=context,
      )
      checkout_obj = f_models.Checkout(**checkout_data)

    method = checkout_data["fulfillment"]["methods"][0]
    has_selection = False
    if method.get("groups"):
      for g in method["groups"]:
        if g.get("selected_option_id"):
          has_selection = True
          break

    if not has_selection and (
      method.get("groups") and method["groups"][0].get("options")
    ):
      option_id = method["groups"][0]["options"][0]["id"]
      method_payload = method.copy()
      method_payload["groups"][0]["selected_option_id"] = option_id

      checkout_data = self.update_checkout_session(
        checkout_obj,
        fulfillment={"methods": [method_payload]},
        context=context,
      )

    return checkout_data

  def attempt_complete_checkout(
    self,
    checkout_id: str,
    payment_payload: dict[str, Any] | None = None,
  ) -> httpx.Response:
    """POST /checkout-sessions/{id}/complete and return the raw response."""
    if payment_payload is None:
      payment_payload = get_valid_payment_payload()
    return self.client.post(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}/complete"),
      json=payment_payload,
      headers=self.get_headers(),
    )

  def ensure_buyer(
    self,
    checkout_data: dict[str, Any],
    buyer: dict[str, Any] | None = None,
    context: Any | None = None,
  ) -> dict[str, Any]:
    """Put a buyer on the checkout when it has none; return the checkout.

    A business may need a buyer email to place an order. The buyer goes on
    the checkout through Update Checkout, which is where the spec puts it;
    Complete Checkout takes payment, not buyer details.

    Args:
      checkout_data: The checkout as last read.
      buyer: The buyer to set. None keeps a buyer the checkout already has
        and otherwise sets `DEFAULT_BUYER`.
      context: The `context` the platform means to be in effect, for the same
        reason `ensure_fulfillment_ready` takes one. This PUT is a full
        replacement built from `checkout_data`, and a business is free to
        echo back neither `context` nor `buyer`, so a caller whose claim has
        to survive the completion says so here rather than relying on the
        response to carry it.

    """
    current = checkout_data.get("buyer") or {}
    if buyer is None:
      if current.get("email"):
        return checkout_data
      buyer = self.DEFAULT_BUYER
    checkout_obj = f_models.Checkout(**checkout_data)
    updated = self.update_checkout_session(
      checkout_obj, buyer=buyer, context=context
    )
    self.note_error_messages(updated, "Update Checkout (buyer)")
    return updated

  # How long complete_checkout_session waits for an accepted completion to
  # finish: Get Checkout every half second, for up to five seconds.
  COMPLETION_POLLS = 10
  COMPLETION_POLL_SECONDS = 0.5

  def settle_completion(
    self,
    checkout_id: str,
    body: dict[str, Any],
    *,
    read_response: Callable[[httpx.Response], dict[str, Any]] | None = None,
  ) -> dict[str, Any]:
    """Follow an accepted completion with Get Checkout until it settles.

    `complete_in_progress` means the business accepted the request and is
    still processing it; the platform polls Get Checkout, never Complete
    Checkout again (checkout/index.md, Accepted completion). Any other
    status is returned as is.

    A caller can supply a reader to validate each raw polling response before
    returning its checkout body.
    """
    for _ in range(self.COMPLETION_POLLS):
      if body.get("status") != "complete_in_progress":
        break
      time.sleep(self.COMPLETION_POLL_SECONDS)
      response = self.client.get(
        self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
        headers=self.get_headers(),
      )
      if read_response is None:
        self.assert_response_status(response, 200)
        body = response.json()
      else:
        body = read_response(response)
    return body

  def complete_checkout_session(
    self,
    checkout_id: str,
    payment_payload: dict[str, Any] | None = None,
    buyer: dict[str, Any] | None = None,
    context: Any | None = None,
  ) -> Any:
    """Complete a checkout session and return the completed checkout.

    Gets the checkout ready first (a selected destination and option, and a
    buyer), completes it, and waits out an accepted completion. The result
    is a checkout with `status: completed` and an `order`; when the
    business returns anything else, the test fails with the business's
    own `status` and error messages, so an implementer can act on them.

    Tests that want to see what the business answers to a completion as
    is, without this preparation, use `attempt_complete_checkout`.

    Both helpers it drives send a full replacement body, so a test whose
    checkout carries a `context` it set passes that `context` here too: a
    business may echo back neither `context` nor `buyer`, and either omission
    would otherwise rescind the claim before the completion this call makes.
    """
    checkout_data = self.ensure_fulfillment_ready(checkout_id, context=context)
    checkout_data = self.ensure_buyer(checkout_data, buyer, context=context)
    response = self.attempt_complete_checkout(checkout_id, payment_payload)
    self.assert_response_status(response, 200)
    body = self.settle_completion(checkout_id, response.json())
    problem = completion_problem(body)
    if problem is not None:
      before = checkout_data.get("status")
      self.fail(
        f"{problem}\n(The checkout read back as status {before!r} just before"
        " completion.)"
      )
    return body

  def create_completed_order(self, buyer: dict[str, Any] | None = None) -> str:
    """Create a checkout with a buyer, complete it, and return the order id."""
    checkout_data = self.create_checkout_session(
      buyer=buyer or self.DEFAULT_BUYER
    )
    complete_data = self.complete_checkout_session(checkout_data["id"])
    return complete_data["order"]["id"]

  def checkout_update_payload(
    self,
    checkout_obj: Any,
    currency: str | None = None,
    line_items: list[Any] | None = None,
    payment: Any | None = None,
    buyer: Any | None = None,
    fulfillment: Any | None = None,
    discounts: Any | None = None,
    platform: Any | None = None,
    context: Any | None = None,
  ) -> dict[str, Any]:
    """Build the body of an Update Checkout request, as JSON.

    PUT replaces the whole checkout, so every optional field that is not
    passed explicitly is carried over from `checkout_obj`; otherwise a partial
    update such as `update_checkout_session(obj, discounts=...)` would wipe
    the buyer and fulfillment state the test set up earlier.
    """
    currency = currency if currency is not None else checkout_obj.currency

    def to_json(obj):
      if obj is not None and hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json", exclude_none=True)
      return obj

    if buyer is None:
      buyer = to_json(getattr(checkout_obj, "buyer", None))
    if fulfillment is None:
      fulfillment = to_json(getattr(checkout_obj, "fulfillment", None))
    if discounts is None:
      discounts = to_json(getattr(checkout_obj, "discounts", None))
    if platform is None:
      platform = to_json(getattr(checkout_obj, "platform", None))
    if context is None:
      # Carried over like every other optional member, from the checkout the
      # caller passed in. A test that puts something in `context`, an
      # eligibility claim for instance, and then drives the checkout through
      # `ensure_fulfillment_ready` had it rescinded here on a
      # full-replacement server before the completion it was testing.
      #
      # This fallback reads the BUSINESS response, which is allowed not to
      # carry `context` at all, so a caller whose claim has to survive the
      # update passes it explicitly rather than relying on this.
      context = to_json(getattr(checkout_obj, "context", None))

    if line_items is None:
      line_items = []
      for li in checkout_obj.line_items:
        item_update = item_update_request.ItemUpdateRequest(
          id=li.item.id,
        )
        line_items.append(
          line_item_update_request.LineItemUpdateRequest(
            id=li.id,
            item=item_update,
            quantity=li.quantity,
            parent_id=li.parent_id,
          )
        )

    if payment is None and checkout_obj.payment:
      # As JSON, like the other carried-over fields: the response model's
      # instrument objects are not instances of the request model's, so the
      # request model's validator rejects them as they are.
      payment = payment_update_request.PaymentUpdateRequest(
        instruments=[
          to_json(i)
          for i in getattr(checkout_obj.payment, "instruments", None) or []
        ],
      )

    if isinstance(fulfillment, dict) and "methods" in fulfillment:
      for m in fulfillment["methods"]:
        if isinstance(m, dict) and "destinations" in m and m["destinations"]:
          for d in m["destinations"]:
            if isinstance(d, dict) and "type" not in d:
              d["type"] = "shipping_address"

    update_payload = UnifiedUpdate(
      id=checkout_obj.id,
      currency=currency,
      line_items=line_items,
      payment=payment,
      buyer=buyer,
      fulfillment=fulfillment,
      discounts=discounts,
      platform=platform,
      context=context,
    )
    return update_payload.model_dump(
      mode="json", by_alias=True, exclude_none=True
    )

  def update_checkout_session(
    self,
    checkout_obj: Any,
    currency: str | None = None,
    line_items: list[Any] | None = None,
    payment: Any | None = None,
    buyer: Any | None = None,
    fulfillment: Any | None = None,
    discounts: Any | None = None,
    platform: Any | None = None,
    context: Any | None = None,
    headers: dict[str, str] | None = None,
  ) -> Any:
    """Update a checkout session; return the response JSON.

    The body comes from `checkout_update_payload`, which carries over every
    field not passed explicitly, since PUT replaces the whole checkout.
    """
    request_headers = self.get_headers()
    if headers:
      request_headers.update(headers)

    return self.send_checkout_update(
      checkout_obj.id,
      self.checkout_update_payload(
        checkout_obj,
        currency=currency,
        line_items=line_items,
        payment=payment,
        buyer=buyer,
        fulfillment=fulfillment,
        discounts=discounts,
        platform=platform,
        context=context,
      ),
      request_headers,
    )

  def assert_outstanding_actions(
    self, body: Any, where: str = "entity"
  ) -> None:
    """Assert `body` surfaces at least one outstanding Action in `actions`."""
    problems = outstanding_actions_problems(body, where=where)
    self.assertFalse(
      problems,
      f"{where} violates outstanding Actions rules:\n  "
      + "\n  ".join(problems),
    )

  def assert_cart_action_non_blocking(
    self,
    before_cart: Any,
    after_cart: Any,
    *,
    expected_bag: list[tuple[Any, int]],
    where: str = "cart update response",
  ) -> None:
    """Assert an outstanding Action does not block an unrelated cart update."""
    problems = cart_action_non_blocking_problems(
      before_cart, after_cart, expected_bag=expected_bag, where=where
    )
    self.assertFalse(
      problems,
      f"{where} violates non-blocking Cart Action rules:\n  "
      + "\n  ".join(problems),
    )

  def require_embedded_shopping(self) -> None:
    """Skip if the server does not advertise the embedded shopping transport."""
    if self.server_profile is not None and not advertises_embedded_shopping(
      self.server_profile
    ):
      self.skipTest(
        skip_reason(CAPABILITY, "dev.ucp.shopping (embedded transport)")
      )

  def assert_embedded_service_binding(
    self,
    response_body: Any,
    *,
    rule_id: str = "CART-0030",
    where: str = "response",
  ) -> None:
    """Assert `response_body` carries an embedded binding `config.delegate`."""
    problems = embedded_service_binding_problems(
      response_body, rule_id=rule_id, where=where
    )
    self.assertFalse(
      problems,
      f"{where} violates embedded service binding rules:\n  "
      + "\n  ".join(problems),
    )

  def assert_version_unsupported(
    self,
    response: httpx.Response,
    *,
    resource_label: str = "checkout",
    resource_fields: tuple[str, ...] = ("id",),
  ) -> None:
    """Assert that a response is a spec-conformant version_unsupported error.

    overview/index.md (Error Codes and Request-Time Validation) defines
    version_unsupported with REST status 422 and specifies that no resource
    is created. Two resourceless JSON shapes are accepted:

    * HTTP 422 carrying the REST protocol-error shape
      ({"code": "version_unsupported", "content": "..."});
    * HTTP 422 or HTTP 200 carrying a resourceless UCP Error Response
      (ucp.status == "error", messages[] containing a valid error
      envelope with code == "version_unsupported").

    Other 4xx codes (such as 400 invalid_profile_url or 424
    profile_unreachable), 5xx responses, and resource-bearing responses are
    rejected even if the body mentions the word "version".
    """
    self.assertIn(
      response.status_code,
      (422, 200),
      "A request whose profile declares an unsupported version"
      f" ({AgentProfileServer.UNSUPPORTED_VERSION}) must receive HTTP 422"
      " (or a resourceless HTTP 200 UCP Error Response) with code"
      " 'version_unsupported' (overview/index.md, Request-Time Validation);"
      f" got HTTP {response.status_code}: {response.text[:500]}",
    )
    try:
      data = response.json()
    except ValueError:
      data = None
    self.assertIsInstance(
      data,
      dict,
      "A version_unsupported refusal must return a JSON object;"
      f" got HTTP {response.status_code}: {response.text[:500]}",
    )
    leaked = [f for f in resource_fields if data.get(f) is not None]
    self.assertFalse(
      leaked,
      f"A version_unsupported refusal must not create or return a"
      f" {resource_label} resource (overview/index.md, Request-Time"
      f" Validation); got fields {leaked!r}: {response.text[:500]}",
    )

    if isinstance(data.get("messages"), list):
      errors = error_messages(data)
      self.assertTrue(
        errors,
        "A UCP Error Response for version_unsupported must carry at least one"
        f" messages[] entry of type 'error'; got: {response.text[:500]}",
      )
      self._assert_error_envelope(errors)
      ucp_envelope = data.get("ucp")
      self.assertIsInstance(
        ucp_envelope,
        dict,
        "A UCP Error Response for version_unsupported must carry a ucp"
        f" envelope with status 'error'; got: {response.text[:500]}",
      )
      self.assertEqual(
        ucp_envelope.get("status"),
        "error",
        "Expected ucp.status 'error' on a resourceless version_unsupported"
        f" response; got: {response.text[:500]}",
      )
      self.assertTrue(
        any(m.get("code") == "version_unsupported" for m in errors),
        "Expected a messages[] error with code 'version_unsupported'"
        " (overview/index.md, Error Codes); got:\n"
        f"{describe_messages(errors)}",
      )
      return

    self.assertEqual(
      response.status_code,
      422,
      "An HTTP 200 refusal for version_unsupported must be a resourceless UCP"
      " Error Response carrying ucp.status 'error' and messages[];"
      f" got: {response.text[:500]}",
    )
    self.assertEqual(
      data.get("code"),
      "version_unsupported",
      "Expected REST protocol error code 'version_unsupported' on HTTP 422"
      f" (overview/index.md, Error Codes); got: {response.text[:500]}",
    )
    self.assertTrue(
      isinstance(data.get("content"), str) and data["content"].strip(),
      "Expected a non-empty 'content' description on a 422"
      f" version_unsupported error; got: {response.text[:500]}",
    )

  # ── cart capability (cart.md, cart/rest.md) ──────────────────────────────

  def create_cart(
    self,
    quantity: int = 1,
    item_id: str | None = None,
    buyer: dict[str, Any] | None = None,
    discounts: dict[str, Any] | None = None,
    **extra: Any,
  ) -> dict[str, Any]:
    """POST /carts with the fixtures' item; return the cart as created.

    Args:
      quantity: The quantity of the line.
      item_id: The item to put in the cart; the fixtures' SKU by default.
      buyer: An optional buyer object (cart.json: optional on create).
      discounts: An optional discounts object, for a cart extended with
        the discount extension.
      **extra: Further top-level request members.

    Returns:
      The cart entity, as the server returned it.

    """
    payload: dict[str, Any] = {
      "line_items": [
        {
          "item": {"id": item_id or self.fixture_ctx.get_test_sku()},
          "quantity": quantity,
        }
      ]
    }
    if buyer is not None:
      payload["buyer"] = buyer
    if discounts is not None:
      payload["discounts"] = discounts
    payload.update(extra)
    response = self.client.post(
      self.get_shopping_url("/carts"), json=payload, headers=self.get_headers()
    )
    self.assert_response_status(response, [200, 201])
    cart = response.json()
    self.assertTrue(cart.get("id"), f"the created cart has no id: {cart}")
    return cart

  def update_cart(
    self,
    cart_id: str,
    line_items: list[dict[str, Any]],
    **extra: Any,
  ) -> httpx.Response:
    """PUT /carts/{id} with full replacement payload; return raw response.

    cart.json marks `id` as `"ucp_request": "omit"` starting in 2026-08-25
    (it was required in 2026-04-08), so `id` is omitted when the server
    implements 2026-08-25 or later.
    """
    payload: dict[str, Any] = {"line_items": line_items}
    if not self.server_implements("2026-08-25", "dev.ucp.shopping.cart"):
      payload["id"] = cart_id
    payload.update(extra)
    return self.client.put(
      self.get_shopping_url(f"/carts/{cart_id}"),
      json=payload,
      headers=self.get_headers(),
    )

  def get_cart(self, cart_id: str) -> httpx.Response:
    """GET /carts/{id}; return the raw response."""
    return self.client.get(
      self.get_shopping_url(f"/carts/{cart_id}"), headers=self.get_headers()
    )

  def cancel_cart(self, cart_id: str) -> httpx.Response:
    """POST /carts/{id}/cancel with an empty JSON object; return response."""
    return self.client.post(
      self.get_shopping_url(f"/carts/{cart_id}/cancel"),
      json={},
      headers=self.get_headers(),
    )

  def convert_cart(self, cart_id: str, **payload: Any) -> dict[str, Any]:
    """Create a checkout from a cart; return the checkout.

    cart.md (Cart-to-Checkout Conversion): the platform passes `cart_id` in
    the Create Checkout request, MUST include `line_items` and SHOULD set it
    to an empty array. Each call sends a fresh Idempotency-Key, so a second
    conversion is a new request, not a replay.

    Args:
      cart_id: The cart to convert.
      **payload: Further request members, such as the overlapping fields a
        test wants the business to ignore.

    Returns:
      The checkout entity, as the server returned it.

    """
    body: dict[str, Any] = {"cart_id": cart_id, "line_items": []}
    body.update(payload)
    response = self.client.post(
      self.get_shopping_url("/checkout-sessions"),
      json=body,
      headers=self.get_headers(),
    )
    self.assert_response_status(response, [200, 201])
    checkout_data = response.json()
    self.assertTrue(
      checkout_data.get("id"),
      f"the checkout created from cart {cart_id} has no id: {checkout_data}",
    )
    return checkout_data

  @staticmethod
  def line_item_bag(entity: dict[str, Any]) -> list[tuple[Any, int]]:
    """Return an entity's line items as a sorted bag of (item id, quantity)."""
    return line_item_bag(entity)
