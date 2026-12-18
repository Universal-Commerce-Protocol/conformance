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

"""Unit tests for the totals tests of unknown types and of sub-lines.

checkout/index.md has a total of a type outside the well-known set include
its `display_text`, and the `lines` of an itemized total add up to its
amount. The two suite tests that check this run here against the scripted
store in `strict_store.py`, with totals added to its checkouts for an item
or for the country an order ships to: totals that follow the two rules, and
totals that break them. No server or fixture file is needed.
"""

import json
from typing import Any
import unittest

from framework.outcomes import NO_TRIGGER, skip_category
import httpx
from shopping import base
from shopping.checkout import totals_test
from tests.strict_store import StrictStore, failure, wired

UNKNOWN_TYPE_TEST = "test_unknown_total_types_include_display_text"
LINES_TEST = "test_sub_lines_sum_equals_parent_amount"

# checkout/index.md, Totals, "Collapsed fees with optional breakdown" and
# "Discount and account credit": the specification's own examples.
FEES = {
  "type": "fee",
  "display_text": "Fees",
  "amount": 549,
  "lines": [
    {"display_text": "Service Fee", "amount": 399},
    {"display_text": "Recycling Fee", "amount": 150},
  ],
}
ACCOUNT_CREDIT = {
  "type": "account_credit",
  "display_text": "Account Credit",
  "amount": -2500,
}

QUEBEC = {
  "street_address": "275 Rue Notre-Dame E",
  "address_locality": "Montreal",
  "address_region": "QC",
  "postal_code": "H2Y 1C6",
  "address_country": "CA",
}
SALES_TAX = {
  "type": "tax",
  "amount": 749,
  "lines": [
    {"display_text": "GST", "amount": 250},
    {"display_text": "QST", "amount": 499},
  ],
}


class TotalsStore(StrictStore):
  """A `StrictStore` whose checkouts carry more `totals[]` entries.

  The entries are the ones given for an item of the checkout, or else for
  the country it ships to. They go in before the `total` entry, which
  grows by their amounts, so the totals still add up.
  """

  def __init__(
    self,
    *,
    by_item: dict[str, list[dict[str, Any]]] | None = None,
    by_country: dict[str, list[dict[str, Any]]] | None = None,
    once_option_selected: bool = False,
    **options: Any,
  ) -> None:
    """Configure the store.

    Args:
      by_item: For an item ID, the `totals[]` entries its checkout carries.
      by_country: The same for the `address_country` of the selected
        destination.
      once_option_selected: Leave the entries out until the checkout has a
        fulfillment option selected, as a business does for a charge that
        depends on the option.
      **options: What `StrictStore` takes.

    """
    super().__init__(**options)
    self.by_item = by_item or {}
    self.by_country = by_country or {}
    self.once_option_selected = once_option_selected

  def handle(self, request: httpx.Request) -> httpx.Response:
    """Answer as `StrictStore` does, with the entries added to a checkout."""
    response = super().handle(request)
    body = json.loads(response.content)
    if "totals" not in body:
      return response
    extra = self._extra_totals(body)
    total = next(t for t in body["totals"] if t["type"] == "total")
    total["amount"] += sum(
      entry["amount"] for entry in extra if isinstance(entry["amount"], int)
    )
    body["totals"][-1:-1] = extra
    return httpx.Response(response.status_code, json=body)

  def _extra_totals(self, checkout: dict[str, Any]) -> list[dict[str, Any]]:
    method = (checkout.get("fulfillment") or {}).get("methods", [{}])[0]
    option = (method.get("groups") or [{}])[0].get("selected_option_id")
    if self.once_option_selected and not option:
      return []
    for line in checkout["line_items"]:
      if line["item"]["id"] in self.by_item:
        return self.by_item[line["item"]["id"]]
    selected = next(
      (
        destination
        for destination in method.get("destinations", [])
        if destination["id"] == method.get("selected_destination_id")
      ),
      {},
    )
    return self.by_country.get(selected.get("address_country"), [])


def run(method: str, fixtures: dict | None = None, **store_options: Any):
  """Run a totals suite test against a store; return the store."""
  store = TotalsStore(**store_options)
  getattr(wired(totals_test.TotalsTest, method, store, fixtures), method)()
  return store


def created(store: TotalsStore) -> list[tuple[str, dict[str, Any]]]:
  """Return the item and the destination of each checkout the store made."""
  made = []
  for request in store.requests:
    if request.method == "POST" and request.url.path.endswith(
      "/checkout-sessions"
    ):
      body = json.loads(request.content)
      method = body["fulfillment"]["methods"][0]
      destination = next(
        d
        for d in method["destinations"]
        if d["id"] == method["selected_destination_id"]
      )
      made.append((body["line_items"][0]["item"]["id"], destination))
  return made


class UnknownTotalTypesHelpersTest(unittest.TestCase):
  """The helpers that find totals of an unknown type, and judge them."""

  TOTALS = [
    {"type": "subtotal", "amount": 10000},
    {"type": "discount", "display_text": "Summer Sale", "amount": -1500},
    {"type": "tax", "amount": 680},
    ACCOUNT_CREDIT,
    "not an entry",
    {"amount": 5},
    {"type": 7, "amount": 5},
    {"type": "total", "display_text": "Amount Due", "amount": 6680},
  ]

  def test_the_well_known_types_are_the_specifications_seven(self):
    """checkout/index.md, Well-Known Types."""
    self.assertEqual(
      base.WELL_KNOWN_TOTAL_TYPES,
      {
        "subtotal",
        "discount",
        "items_discount",
        "fulfillment",
        "tax",
        "fee",
        "total",
      },
    )

  def test_entries_of_another_type_are_found_with_their_index(self):
    """A value without a string type is of no type, known or unknown."""
    self.assertEqual(
      base.unknown_total_entries(self.TOTALS), [(3, ACCOUNT_CREDIT)]
    )
    self.assertEqual(
      base.unknown_total_entries([{"type": "", "amount": 1}]),
      [(0, {"type": "", "amount": 1})],
    )

  def test_totals_that_are_not_a_list_have_no_entries(self):
    """A missing or malformed `totals` reads as none of either kind."""
    for totals in (None, {}, "totals", 7):
      with self.subTest(totals=totals):
        self.assertEqual(base.unknown_total_entries(totals), [])
        self.assertEqual(base.itemized_total_entries(totals), [])
        self.assertEqual(base.unknown_total_type_problems(totals), [])
        self.assertEqual(base.total_sub_lines_problems(totals), [])

  def test_an_unknown_type_with_display_text_is_no_problem(self):
    """The specification's own `account_credit` example."""
    self.assertEqual(base.unknown_total_type_problems(self.TOTALS), [])

  def test_a_well_known_type_needs_no_display_text(self):
    """A platform has a default label for those."""
    self.assertEqual(
      base.unknown_total_type_problems(
        [{"type": "subtotal", "amount": 1}, {"type": "total", "amount": 1}]
      ),
      [],
    )

  def test_an_unknown_type_without_display_text_is_a_problem(self):
    """Missing, blank, or anything but a string: there is nothing to show."""
    for display_text in (None, "", "   ", 7, ["Deposit"]):
      with self.subTest(display_text=display_text):
        entry = {"type": "bottle_deposit", "amount": 100}
        if display_text is not None:
          entry["display_text"] = display_text
        problems = base.unknown_total_type_problems(
          [{"type": "subtotal", "amount": 1}, entry], where="checkout.totals"
        )
        self.assertEqual(len(problems), 1)
        self.assertIn(
          "checkout.totals[1]: an entry of the unknown type 'bottle_deposit'"
          " MUST include display_text",
          problems[0],
        )
        self.assertIn(f"got display_text {display_text!r}", problems[0])

  def test_every_unknown_entry_is_judged(self):
    """One with its text does not excuse another without."""
    problems = base.unknown_total_type_problems(
      [ACCOUNT_CREDIT, {"type": "eco_fee", "amount": 30}]
    )
    self.assertEqual(len(problems), 1)
    self.assertIn("totals[1]", problems[0])


class SubLinesHelpersTest(unittest.TestCase):
  """The helpers that find itemized totals, and add their lines up."""

  def test_entries_with_lines_are_found_with_their_index(self):
    """Only non-empty `lines` arrays count as an exercised breakdown."""
    empty = {"type": "fee", "amount": 0, "lines": []}
    totals = [
      {"type": "subtotal", "amount": 4999},
      FEES,
      {"type": "tax", "amount": 444, "lines": None},
      "not an entry",
      empty,
    ]
    self.assertEqual(base.itemized_total_entries(totals), [(1, FEES)])

  def test_lines_that_add_up_are_no_problem(self):
    """The specification's example, negative lines, and no lines for 0."""
    for entry in (
      FEES,
      SALES_TAX,
      {
        "type": "discount",
        "amount": -700,
        "lines": [{"amount": -500}, {"amount": -200}],
      },
      {
        "type": "fee",
        "amount": 100,
        "lines": [{"amount": 150}, {"amount": -50}],
      },
      {"type": "fee", "amount": 0, "lines": []},
    ):
      with self.subTest(entry=entry):
        self.assertEqual(
          base.total_sub_lines_problems(
            [{"type": "subtotal", "amount": 1}, entry]
          ),
          [],
        )

  def test_lines_that_do_not_add_up_are_a_problem(self):
    """The message gives both sums, and where."""
    for amount, lines, summed in (
      (550, FEES["lines"], 549),
      (549, FEES["lines"][:1], 399),
      (549, [], 0),
      (-549, FEES["lines"], 549),
    ):
      with self.subTest(amount=amount, lines=lines):
        problems = base.total_sub_lines_problems(
          [
            {"type": "subtotal", "amount": 4999},
            {"type": "fee", "amount": amount, "lines": lines},
          ],
          where="checkout.totals",
        )
        self.assertEqual(len(problems), 1)
        self.assertIn(
          "checkout.totals[1]: sum(lines[].amount) MUST equal the entry's"
          " amount",
          problems[0],
        )
        self.assertIn(
          f"the lines add up to {summed} and the amount is {amount}",
          problems[0],
        )

  def test_a_breakdown_that_cannot_be_summed_is_a_problem(self):
    """A `lines` that is no list, or an amount that is no integer."""
    for entry in (
      {"type": "fee", "amount": 549, "lines": {"Service Fee": 549}},
      {"type": "fee", "amount": 549, "lines": "549"},
      {"type": "fee", "amount": 549, "lines": [{"display_text": "Fee"}]},
      {"type": "fee", "amount": 549, "lines": [{"amount": "549"}]},
      {"type": "fee", "amount": 549, "lines": [{"amount": 549.0}]},
      {"type": "fee", "amount": 1, "lines": [{"amount": True}]},
      {"type": "fee", "amount": 549, "lines": [549]},
      {"type": "fee", "amount": "549", "lines": [{"amount": 549}]},
      {"type": "fee", "lines": [{"amount": 549}]},
    ):
      with self.subTest(entry=entry):
        problems = base.total_sub_lines_problems([entry])
        self.assertEqual(len(problems), 1)
        self.assertIn("totals[0]: expected an integer amount", problems[0])

  def test_every_itemized_entry_is_judged(self):
    """One that adds up does not excuse another that doesn't."""
    problems = base.total_sub_lines_problems(
      [FEES, {**SALES_TAX, "amount": 750}]
    )
    self.assertEqual(len(problems), 1)
    self.assertIn("totals[1]", problems[0])
    self.assertIn("add up to 749 and the amount is 750", problems[0])


class UnknownTotalTypesSuiteTest(unittest.TestCase):
  """`test_unknown_total_types_include_display_text` against stores."""

  DEPOSIT = {
    "type": "bottle_deposit",
    "display_text": "Bottle deposit",
    "amount": 100,
  }
  FIXTURES = {"custom_total_item_sku": "bottled"}

  def _skip(self, fixtures=None, **store_options):
    with self.assertRaises(unittest.SkipTest) as skipped:
      run(UNKNOWN_TYPE_TEST, fixtures, **store_options)
    return skip_category(str(skipped.exception))

  def test_a_default_checkout_with_an_unknown_type_needs_no_trigger(self):
    """A store that adds its own total to every checkout is checked as is."""
    store = run(UNKNOWN_TYPE_TEST, by_country={"US": [self.DEPOSIT]})

    self.assertEqual([item for item, _ in created(store)], ["item_1"])

  def test_a_default_checkout_is_failed_for_a_missing_display_text(self):
    """Declared or not, the entry is there to be judged."""
    message = failure(
      run,
      UNKNOWN_TYPE_TEST,
      by_country={"US": [{"type": "bottle_deposit", "amount": 100}]},
    )

    self.assertIn(
      "an entry of the unknown type 'bottle_deposit' MUST include display_text",
      message,
    )

  def test_the_declared_item_is_bought_when_the_default_shows_none(self):
    """Its checkout carries the entry, with its text, and the test passes."""
    store = run(
      UNKNOWN_TYPE_TEST, self.FIXTURES, by_item={"bottled": [self.DEPOSIT]}
    )

    self.assertEqual(
      [item for item, _ in created(store)], ["item_1", "bottled"]
    )

  def test_the_declared_item_is_failed_for_a_missing_display_text(self):
    """Missing, blank or no string: the failure names the entry."""
    for display_text in (None, "", "  ", 5):
      with self.subTest(display_text=display_text):
        entry = dict(self.DEPOSIT, display_text=display_text)
        if display_text is None:
          del entry["display_text"]

        message = failure(
          run, UNKNOWN_TYPE_TEST, self.FIXTURES, by_item={"bottled": [entry]}
        )

        self.assertIn("A totals[] entry of an unknown type", message)
        self.assertIn("totals[2]: an entry of the unknown type", message)
        self.assertIn(f"got display_text {display_text!r}", message)

  def test_an_entry_that_shows_once_an_option_is_selected_is_judged(self):
    """The totals are read again when the checkout has its option."""
    run(
      UNKNOWN_TYPE_TEST,
      by_country={"US": [self.DEPOSIT]},
      once_option_selected=True,
    )
    message = failure(
      run,
      UNKNOWN_TYPE_TEST,
      by_country={"US": [{"type": "bottle_deposit", "amount": 100}]},
      once_option_selected=True,
    )

    self.assertIn("the unknown type 'bottle_deposit'", message)

  def test_one_entry_with_its_text_does_not_pass_another_without(self):
    """Every entry of an unknown type is looked at."""
    message = failure(
      run,
      UNKNOWN_TYPE_TEST,
      self.FIXTURES,
      by_item={"bottled": [self.DEPOSIT, {"type": "eco_fee", "amount": 30}]},
    )

    self.assertIn("the unknown type 'eco_fee'", message)
    self.assertNotIn("the unknown type 'bottle_deposit'", message)

  def test_without_an_unknown_type_or_a_trigger_it_skips(self):
    """The skip names the key that would run the test."""
    self.assertEqual(self._skip(), (NO_TRIGGER, "custom_total_item_sku"))

  def test_a_declared_item_that_brings_no_unknown_type_skips(self):
    """Not a pass, and not a failure of a rule the server didn't break."""
    category, detail = self._skip(self.FIXTURES, tax=700)

    self.assertEqual(category, NO_TRIGGER)
    self.assertEqual(
      detail,
      "a custom_total_item_sku whose checkout carries a totals[] entry of a"
      " type outside the well-known set (that of 'bottled' carries none)",
    )


class SubLinesSuiteTest(unittest.TestCase):
  """`test_sub_lines_sum_equals_parent_amount`, by item and by destination."""

  def _skip(self, fixtures=None, **store_options):
    with self.assertRaises(unittest.SkipTest) as skipped:
      run(LINES_TEST, fixtures, **store_options)
    return skip_category(str(skipped.exception))

  def test_a_default_checkout_with_a_breakdown_needs_no_trigger(self):
    """A store that itemizes every checkout's tax is checked as it is."""
    store = run(LINES_TEST, by_country={"US": [SALES_TAX]})

    self.assertEqual([item for item, _ in created(store)], ["item_1"])

  def test_a_default_checkout_is_failed_for_lines_that_do_not_add_up(self):
    """Declared or not, the breakdown is there to be judged."""
    message = failure(
      run, LINES_TEST, by_country={"US": [{**SALES_TAX, "amount": 750}]}
    )

    self.assertIn(
      "The lines[] of a totals[] entry do not add up to its amount", message
    )
    self.assertIn("the lines add up to 749 and the amount is 750", message)

  def test_it_passes_by_item_on_a_store_that_itemizes_for_the_item(self):
    """The declared item is bought, and ships to the default address."""
    store = run(
      LINES_TEST,
      {"total_lines_item_sku": "split_tax"},
      by_item={"split_tax": [SALES_TAX]},
    )

    (_, default), (item, destination) = created(store)
    self.assertEqual(item, "split_tax")
    self.assertEqual(destination, default)
    self.assertEqual(destination["address_country"], "US")

  def test_it_passes_by_destination_on_a_store_that_goes_by_the_address(self):
    """The default item ships to the declared address, sent as declared."""
    store = run(
      LINES_TEST,
      {"total_lines_destination": QUEBEC},
      by_country={"CA": [SALES_TAX]},
    )

    item, destination = created(store)[1]
    self.assertEqual(item, "item_1")
    self.assertEqual(
      destination, {**QUEBEC, "id": "dest_1", "type": "shipping_address"}
    )
    checkout = list(store.checkouts.values())[1]
    method = checkout["fulfillment"]["methods"][0]
    self.assertEqual(method["selected_destination_id"], "dest_1")
    self.assertTrue(method["groups"][0]["selected_option_id"])

  def test_only_the_declared_fields_of_the_destination_are_sent(self):
    """Nothing is defaulted: the address decides what the business does."""
    store = run(
      LINES_TEST,
      {"total_lines_destination": {"address_country": "CA"}},
      by_country={"CA": [SALES_TAX]},
    )

    self.assertEqual(
      created(store)[1][1],
      {"address_country": "CA", "id": "dest_1", "type": "shipping_address"},
    )

  def test_the_item_comes_first_when_both_are_declared(self):
    """The keys are tried in the order the test names them."""
    store = run(
      LINES_TEST,
      {"total_lines_destination": QUEBEC, "total_lines_item_sku": "split_tax"},
      by_item={"split_tax": [SALES_TAX]},
      by_country={"CA": [{**SALES_TAX, "amount": 1}]},
    )

    item, destination = created(store)[1]
    self.assertEqual(item, "split_tax")
    self.assertEqual(destination["address_country"], "US")

  def test_lines_that_do_not_add_up_fail_by_either_trigger(self):
    """The rule is checked on the breakdown the trigger brought."""
    off_by_one = [{**SALES_TAX, "amount": 750}]
    for fixtures, store_options in (
      (
        {"total_lines_item_sku": "split_tax"},
        {"by_item": {"split_tax": off_by_one}},
      ),
      ({"total_lines_destination": QUEBEC}, {"by_country": {"CA": off_by_one}}),
    ):
      with self.subTest(trigger=list(fixtures)):
        message = failure(run, LINES_TEST, fixtures, **store_options)

        self.assertIn("totals[2]: sum(lines[].amount) MUST equal", message)
        self.assertIn("the lines add up to 749 and the amount is 750", message)

  def test_a_breakdown_that_shows_once_an_option_is_selected_is_judged(self):
    """The totals are read again when the checkout has its option."""
    run(LINES_TEST, by_country={"US": [SALES_TAX]}, once_option_selected=True)
    message = failure(
      run,
      LINES_TEST,
      {"total_lines_destination": QUEBEC},
      by_country={"CA": [{**SALES_TAX, "amount": 750}]},
      once_option_selected=True,
    )

    self.assertIn("the lines add up to 749 and the amount is 750", message)

  def test_a_breakdown_that_cannot_be_summed_fails(self):
    """A line without an integer amount equals nothing."""
    message = failure(
      run,
      LINES_TEST,
      {"total_lines_item_sku": "split_tax"},
      by_item={
        "split_tax": [
          {"type": "tax", "amount": 749, "lines": [{"display_text": "GST"}]}
        ]
      },
    )

    self.assertIn("expected an integer amount and a lines[] list", message)

  def test_without_a_breakdown_or_a_trigger_it_skips_naming_both_keys(self):
    """A default checkout with no `lines` gives the rule nothing to check."""
    self.assertEqual(
      self._skip(tax=700),
      (NO_TRIGGER, "total_lines_item_sku or total_lines_destination"),
    )

  def test_a_declared_trigger_that_brings_no_breakdown_skips(self):
    """Not a pass, and not a failure of a rule the server didn't break."""
    for fixtures, key, shown in (
      (
        {"total_lines_item_sku": "split_tax"},
        "total_lines_item_sku",
        "'split_tax'",
      ),
      (
        {"total_lines_destination": {"address_country": "CA"}},
        "total_lines_destination",
        "{'address_country': 'CA'}",
      ),
    ):
      with self.subTest(key=key):
        category, detail = self._skip(fixtures, tax=700)

        self.assertEqual(category, NO_TRIGGER)
        self.assertEqual(
          detail,
          f"a {key} whose checkout carries a totals[] entry with a lines[]"
          f" breakdown (that of {shown} carries none)",
        )


class CreateCheckoutPayloadDestinationTest(unittest.TestCase):
  """`create_checkout_payload(destination=...)` ships where it is told."""

  def _payload(self, **arguments):
    probe = wired(totals_test.TotalsTest, LINES_TEST, StrictStore())
    return probe.create_checkout_payload(**arguments).model_dump(
      mode="json", by_alias=True, exclude_none=True
    )

  def test_the_destination_given_replaces_the_default_one(self):
    """As declared, with the id the selection names and its type."""
    self.assertEqual(
      self._payload(destination=QUEBEC)["fulfillment"],
      {
        "methods": [
          {
            "type": "shipping",
            "destinations": [
              {**QUEBEC, "id": "dest_1", "type": "shipping_address"}
            ],
            "selected_destination_id": "dest_1",
          }
        ]
      },
    )

  def test_no_field_of_it_is_defaulted_or_renamed(self):
    """The address decides what the business does; type stays shipping."""
    destination = {
      "address_country": "CA",
      "postal_code": "H2Y 1C6",
      "type": "stray_type",
    }

    self.assertEqual(
      self._payload(destination=destination)["fulfillment"]["methods"][0][
        "destinations"
      ],
      [{**destination, "id": "dest_1", "type": "shipping_address"}],
    )

  def test_require_any_trigger_with_no_names_raises(self):
    """Passing zero trigger names raises ValueError instead of skipping."""
    test = totals_test.TotalsTest("test_sub_lines_sum_equals_parent_amount")
    test.fixture_ctx = base.DynamicFixtureContext({})
    with self.assertRaises(ValueError):
      test.require_any_trigger()

  def test_empty_default_lines_does_not_skip_trigger_lookup(self):
    """An empty `lines: []` on default checkout still checks the trigger."""
    empty_tax = {"type": "tax", "amount": 0, "lines": []}
    bad_fees = {"type": "fee", "amount": 550, "lines": FEES["lines"]}
    message = failure(
      run,
      LINES_TEST,
      {"total_lines_item_sku": "shipping_fee_item"},
      by_item={"item_1": [empty_tax], "shipping_fee_item": [bad_fees]},
    )
    self.assertIn("549", message)

  def test_without_one_the_default_destination_is_sent_as_before(self):
    """The fixtures' destination, with the fields the helper fills in."""
    destination = self._payload()["fulfillment"]["methods"][0]["destinations"][
      0
    ]

    self.assertEqual(destination["address_country"], "US")
    self.assertEqual(destination["address_locality"], "San Francisco")

  def test_no_destination_is_sent_without_fulfillment(self):
    """`include_fulfillment=False` leaves fulfillment out, as before."""
    self.assertNotIn(
      "fulfillment",
      self._payload(destination=QUEBEC, include_fulfillment=False),
    )


if __name__ == "__main__":
  unittest.main()
