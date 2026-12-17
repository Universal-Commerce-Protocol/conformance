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

"""Unit tests for the tests of message paths, disclosures and revisions.

checkout/index.md has the `path` of a message be an RFC 9535 JSONPath
relative to the response, a warning that must stay in view be marked a
disclosure, a disclosure that renders a policy take the policy's type for
its code, and a revised line quantity come with a message that explains
it. The four suite tests that check this run here against the scripted
store in `strict_store.py`, which is told what to say about an item and
what to do with a quantity it does not stock: both what the rules ask for,
and what they forbid. No server or fixture file is needed.
"""

from collections.abc import Callable
import json
from typing import Any
import unittest

from framework.outcomes import NO_TRIGGER, NOT_EXERCISED, skip_category
import httpx
from shopping import base
from shopping.validation import validation_test
from tests.strict_store import StrictStore, failure, wired

PATHS_TEST = "test_message_paths_are_rfc9535_jsonpath"
REVISION_TEST = "test_quantity_revision_is_explained"
DISCLOSURE_TEST = "test_disclosure_item_emits_disclosure_warning"
POLICY_TEST = "test_policy_disclosure_code_matches_policy_type"

ASKED = validation_test.ValidationTest._EXCESSIVE_QUANTITY

# checkout/index.md, Warning Presentation, and overview/index.md, Policies:
# the specification's own examples of a disclosure, and of a policy with
# the disclosure that renders it.
ALLERGENS = {
  "type": "warning",
  "code": "allergens",
  "path": "$.line_items[0]",
  "content": "**Contains: tree nuts.**",
  "content_type": "markdown",
  "presentation": "disclosure",
}
FINAL_SALE_POLICY = {
  "type": "dev.ucp.shopping.policy.return",
  "description": {"plain": "This engraved item is final sale."},
  "applies_to": ["$.line_items[0]"],
}
FINAL_SALE = {
  "type": "warning",
  "code": "dev.ucp.shopping.policy.return",
  "path": "$.line_items[0]",
  "presentation": "disclosure",
  "content": "This engraved item is final sale and cannot be returned.",
}
# checkout/index.md, Quantity and sale basis: the specification's example
# of the message that goes with a revised quantity, but for its code.
ADJUSTED = {
  "type": "warning",
  "code": "quantity_adjusted",
  "path": "$.line_items[0].quantity",
  "content": "Only 100 are available; your request was adjusted.",
}


class MessagesStore(StrictStore):
  """A `StrictStore` that is told what its messages say, and of what.

  It adds messages and policies to the checkouts of an item, rewrites the
  `path` of every message it sends, has nothing of some items, and does as
  it is told with a line quantity above 1000.
  """

  def __init__(
    self,
    *,
    messages_by_item: dict[str, list[Any]] | None = None,
    policies_by_item: dict[str, list[Any]] | None = None,
    paths: Callable[[str], Any] | None = None,
    unavailable: frozenset[str] | set[str] = frozenset(),
    over_stock_status: int | None = None,
    over_stock_quantity: Any = None,
    over_stock_messages: Any = None,
    renumber_lines: bool = False,
    **options: Any,
  ) -> None:
    """Configure the store.

    Args:
      messages_by_item: For an item ID, messages its checkout carries.
      policies_by_item: For an item ID, the `policies` of its checkout.
      paths: Rewrites the `path` of each message the store sends; a path
        it turns into None is left out.
      unavailable: Items the store has none of: Create Checkout for one is
        answered with an Error Response that points at the line.
      over_stock_status: The HTTP status that refuses an update to more
        than 1000 units of a line. None for a store that takes the update.
      over_stock_quantity: The quantity such an update comes back with, in
        place of the one asked for. None for a store that keeps it.
      over_stock_messages: The `messages` the answer to such an update
        carries, in place of the store's own.
      renumber_lines: Give the lines of an updated checkout new IDs.
      **options: What `StrictStore` takes.

    """
    super().__init__(**options)
    self.messages_by_item = messages_by_item or {}
    self.policies_by_item = policies_by_item or {}
    self.paths = paths
    self.unavailable = frozenset(unavailable)
    self.over_stock_status = over_stock_status
    self.over_stock_quantity = over_stock_quantity
    self.over_stock_messages = over_stock_messages
    self.renumber_lines = renumber_lines

  def handle(self, request: httpx.Request) -> httpx.Response:
    """Answer as `StrictStore` does, with the changes the store is told."""
    asked = json.loads(request.content) if request.content else {}
    items = [line["item"]["id"] for line in asked.get("line_items", [])]
    if request.method == "POST" and self.unavailable.intersection(items):
      self.requests.append(request)
      body = {
        "ucp": {"version": "2026-08-25", "status": "error"},
        "messages": [
          {
            "type": "error",
            "code": "out_of_stock",
            "path": "$.line_items[0]",
            "content": "This item is out of stock.",
            "severity": "recoverable",
          }
        ],
      }
      return httpx.Response(200, json=self._rewritten(body))
    over_stock = request.method == "PUT" and any(
      line.get("quantity", 0) > 1000 for line in asked.get("line_items", [])
    )
    if over_stock and self.over_stock_status is not None:
      self.requests.append(request)
      return httpx.Response(
        self.over_stock_status, json={"detail": "Insufficient stock"}
      )
    response = super().handle(request)
    body = json.loads(response.content)
    for line in body.get("line_items", []):
      body.setdefault("messages", []).extend(
        self.messages_by_item.get(line["item"]["id"], [])
      )
      if line["item"]["id"] in self.policies_by_item:
        body["policies"] = self.policies_by_item[line["item"]["id"]]
    if over_stock:
      for line in body["line_items"]:
        if self.over_stock_quantity is not None:
          line["quantity"] = self.over_stock_quantity
        if self.renumber_lines:
          line["id"] = f"{line['id']}_updated"
      if self.over_stock_messages is not None:
        body["messages"] = self.over_stock_messages
    return httpx.Response(response.status_code, json=self._rewritten(body))

  def _rewritten(self, body: dict[str, Any]) -> dict[str, Any]:
    """Return a body with the `path` of each message rewritten."""
    messages = body.get("messages")
    if self.paths is None or not isinstance(messages, list):
      return body
    rewritten = []
    for message in messages:
      if isinstance(message, dict) and "path" in message:
        message = dict(message, path=self.paths(message["path"]))
        if message["path"] is None:
          del message["path"]
      rewritten.append(message)
    return {**body, "messages": rewritten}


def run(method: str, fixtures: dict | None = None, **store_options: Any):
  """Run a validation suite test against a store; return the store."""
  store = MessagesStore(**store_options)
  test = wired(validation_test.ValidationTest, method, store, fixtures)
  getattr(test, method)()
  return store


class SkipMixin:
  """Reads the skip of a suite test that is expected to skip."""

  def skip_of(self, method: str, fixtures=None, **store_options: Any):
    """Return the category and the detail of the test's skip."""
    with self.assertRaises(unittest.SkipTest) as skipped:
      run(method, fixtures, **store_options)
    return skip_category(str(skipped.exception))


class JsonPathProblemsTest(unittest.TestCase):
  """`rfc9535_jsonpath_problems`: the two halves of the rule on `path`."""

  CHECKOUT = {
    "id": "chk_1",
    "line_items": [{"id": "li_1", "quantity": 1}],
    "messages": [],
  }

  def test_the_paths_of_the_specification_are_no_problem(self):
    """With or without the response, whether or not the member is there."""
    for path in (
      "$.buyer.email",
      "$.line_items[0].quantity",
      "$.actions['com.example.identity.student_verification'][0]",
      "$",
    ):
      with self.subTest(path=path):
        self.assertEqual(base.rfc9535_jsonpath_problems(path), [])
        self.assertEqual(
          base.rfc9535_jsonpath_problems(path, self.CHECKOUT), []
        )

  def test_a_value_that_is_no_string_is_a_problem(self):
    """A `path` is a string; anything else has no syntax to check."""
    for path in (5, ["$.buyer"], {"path": "$.buyer"}, True):
      with self.subTest(path=path):
        self.assertEqual(
          base.rfc9535_jsonpath_problems(path, where="messages[2].path"),
          [
            "messages[2].path: expected an RFC 9535 JSONPath string, got "
            f"{path!r}"
          ],
        )

  def test_a_string_that_is_no_jsonpath_is_a_problem(self):
    """The message carries the path and what the parser made of it."""
    for path, reason in (
      ("", "it does not start with the root identifier '$'"),
      ("buyer.email", "it does not start with the root identifier '$'"),
      ("/line_items/0/quantity", "it does not start with the root"),
      ("$.line_items.0.quantity", "expected a member name"),
      ("$.line_items[0", "expected ',' or ']' at offset 14"),
      ("$.line_items[first]", "expected a selector at offset 13"),
      ("$.buyer.email ", "unexpected ' ' at offset 13"),
    ):
      with self.subTest(path=path):
        problems = base.rfc9535_jsonpath_problems(path, self.CHECKOUT)
        self.assertEqual(len(problems), 1)
        self.assertIn(
          "messages[].path: expected an RFC 9535 JSONPath expression",
          problems[0],
        )
        self.assertIn(f"{path!r} is not one: {reason}", problems[0])

  def test_a_path_into_an_envelope_the_response_lacks_is_a_problem(self):
    """`$.checkout.buyer` is relative to a wrapper, not to the response."""
    for path in (
      "$.checkout.buyer.email",
      "$['checkout'].line_items[0]",
      "$.data.line_items[0]",
      "$.response.messages",
      "$.body.id",
      "$.result",
    ):
      with self.subTest(path=path):
        problems = base.rfc9535_jsonpath_problems(path, self.CHECKOUT)
        self.assertEqual(len(problems), 1)
        self.assertIn(
          "expected a path relative to the root of the response", problems[0]
        )
        self.assertIn("['id', 'line_items', 'messages']", problems[0])

  def test_a_member_of_that_name_in_the_response_is_no_envelope(self):
    """A response that does have a `data` member can be pointed into."""
    self.assertEqual(
      base.rfc9535_jsonpath_problems(
        "$.data.rows[0]", {**self.CHECKOUT, "data": {"rows": [1]}}
      ),
      [],
    )

  def test_only_the_syntax_is_checked_without_a_response(self):
    """Whether a name is a member cannot be told then."""
    for response in (None, [], "checkout"):
      with self.subTest(response=response):
        self.assertEqual(
          base.rfc9535_jsonpath_problems("$.checkout.buyer", response), []
        )

  def test_a_path_that_does_not_start_at_a_member_is_not_judged(self):
    """An index, a wildcard or a descendant names no member of the root."""
    for path in ("$[0].checkout", "$..checkout", "$.*", "$['data', 'id']"):
      with self.subTest(path=path):
        self.assertEqual(
          base.rfc9535_jsonpath_problems(path, self.CHECKOUT), []
        )


class MessageHelpersTest(unittest.TestCase):
  """The helpers the validation tests read messages and policies with."""

  def test_a_message_about_a_line_explains_a_revision(self):
    """By a path into `line_items`, however it is written."""
    for path in (
      "$.line_items[0]",
      "$.line_items[0].quantity",
      "$['line_items'][0]['quantity']",
      "$.line_items",
    ):
      with self.subTest(path=path):
        self.assertTrue(
          validation_test._explains_line({"type": "info", "path": path})
        )

  def test_a_message_about_quantity_or_stock_explains_a_revision(self):
    """In its code or its content, in any case, of any type."""
    for message in (
      {"type": "warning", "code": "quantity_adjusted"},
      {"type": "warning", "code": "quantity_increment_revised"},
      {"type": "error", "code": "item_unavailable", "content": "Low STOCK"},
      {"type": "info", "code": "notice", "content": "Quantity changed."},
      {"code": "x", "content": {"plain": "Only 5 left in stock"}},
    ):
      with self.subTest(message=message):
        self.assertTrue(validation_test._explains_line(message))

  def test_a_message_about_something_else_does_not(self):
    """Nor does a value that is no message."""
    for message in (
      {"type": "info", "code": "promo", "content": "Free shipping"},
      {"type": "error", "code": "missing", "path": "$.buyer.email"},
      {"type": "warning", "code": "allergens", "content": "Contains nuts"},
      {},
      "quantity",
      None,
    ):
      with self.subTest(message=message):
        self.assertFalse(validation_test._explains_line(message))

  def test_quantity_numbers_match_only_at_word_boundaries(self):
    """A single-digit quantity does not match inside unrelated numbers/ids."""
    self.assertFalse(
      validation_test._explains_line(
        {"type": "info", "code": "promo_1", "content": "Save 10% today"},
        asked=10001,
        quantity=1,
      )
    )
    self.assertTrue(
      validation_test._explains_line(
        {"type": "info", "code": "notice", "content": "Only 1 left."},
        asked=10001,
        quantity=1,
      )
    )

  def test_disclosures_are_the_warnings_presented_as_such(self):
    """Not a notice, and not a message of another type."""
    notice = {**ALLERGENS, "presentation": "notice"}
    default = {k: v for k, v in ALLERGENS.items() if k != "presentation"}
    body = {
      "messages": [
        notice,
        ALLERGENS,
        default,
        {**ALLERGENS, "type": "info"},
        {**ALLERGENS, "type": "error", "severity": "recoverable"},
        "disclosure",
        FINAL_SALE,
      ]
    }
    self.assertEqual(
      validation_test._disclosure_warnings(body), [ALLERGENS, FINAL_SALE]
    )
    for empty in ({}, {"messages": None}, {"messages": "disclosure"}, None):
      with self.subTest(body=empty):
        self.assertEqual(validation_test._disclosure_warnings(empty), [])

  def test_policy_types_are_read_from_the_policies(self):
    """In their order; an entry without a string type has none."""
    body = {
      "policies": [
        FINAL_SALE_POLICY,
        {"description": {"plain": "No type"}},
        {"type": 5},
        {"type": ""},
        {"type": "   "},
        "policy",
        {"type": "com.example.policy.price_match"},
      ]
    }
    self.assertEqual(
      validation_test._policy_types(body),
      ["dev.ucp.shopping.policy.return", "com.example.policy.price_match"],
    )
    for empty in ({}, {"policies": None}, {"policies": {}}, []):
      with self.subTest(body=empty):
        self.assertEqual(validation_test._policy_types(empty), [])


class MessagePathsSuiteTest(SkipMixin, unittest.TestCase):
  """`test_message_paths_are_rfc9535_jsonpath` against stores."""

  def test_it_passes_on_paths_that_are_jsonpath_and_reads_three_responses(
    self,
  ):
    """A created checkout, an update of it, and a refused creation."""
    store = run(PATHS_TEST, unavailable={"out_of_stock_item_1"})

    self.assertEqual(
      [(r.method, r.url.path.rsplit("/", 2)[-2:]) for r in store.requests],
      [
        ("POST", ["ucp", "checkout-sessions"]),
        ("PUT", ["checkout-sessions", "chk_1"]),
        ("POST", ["ucp", "checkout-sessions"]),
      ],
    )

  def test_a_path_that_is_no_jsonpath_fails(self):
    """Whatever the notation: the failure quotes the path and the reason."""
    for label, paths, complaint in (
      ("no root", lambda path: path[2:], "'fulfillment' is not one"),
      (
        "a JSON Pointer",
        lambda path: path[1:].replace(".", "/"),
        "'/fulfillment' is not one",
      ),
      ("not a string", lambda path: 7, "JSONPath string, got 7"),
      (
        "an envelope",
        lambda path: "$.checkout" + path[1:],
        "'$.checkout.fulfillment' starts at 'checkout'",
      ),
    ):
      with self.subTest(label):
        message = failure(run, PATHS_TEST, paths=paths)

        self.assertIn("A message path of Create Checkout is not", message)
        self.assertIn("messages[0].path: expected", message)
        self.assertIn(complaint, message)

  def test_every_bad_path_of_a_response_is_reported(self):
    """One message after another, each by its index."""
    message = failure(run, PATHS_TEST, paths=lambda path: path[1:])

    self.assertIn("messages[0].path", message)
    self.assertIn("messages[1].path", message)

  def test_the_update_and_the_refused_creation_are_judged_too(self):
    """A bad path that only a later response carries still fails."""
    update = failure(
      run,
      PATHS_TEST,
      over_stock_quantity=100,
      over_stock_messages=[{**ADJUSTED, "path": "line_items[0].quantity"}],
    )
    refusal = failure(
      run,
      PATHS_TEST,
      unavailable={"out_of_stock_item_1"},
      paths=lambda path: "line_items/0" if "line_items" in path else path,
    )

    self.assertIn(
      "A message path of Update Checkout with an excessive quantity", update
    )
    self.assertIn(
      "A message path of Create Checkout for an out-of-stock item", refusal
    )

  def test_a_response_that_is_no_json_is_passed_over(self):
    """A refusal in plain words has no message to read."""
    run(PATHS_TEST, over_stock_status=409)

  def test_it_skips_when_no_message_carries_a_path(self):
    """`path` is optional; a server without any is not judged."""
    for store_options in (
      {"paths": lambda path: None},
      {"paths": lambda path: None, "unavailable": {"out_of_stock_item_1"}},
    ):
      with self.subTest(store_options=sorted(store_options)):
        category, detail = self.skip_of(PATHS_TEST, **store_options)

        self.assertEqual(category, NOT_EXERCISED)
        self.assertIn("no message carries a path", detail)


class QuantityRevisionSuiteTest(SkipMixin, unittest.TestCase):
  """`test_quantity_revision_is_explained` against stores."""

  def test_a_lowered_quantity_with_its_explanation_passes(self):
    """By a path into the line, by a code, or in words: any one explains."""
    for explanation in (
      ADJUSTED,
      {"type": "info", "code": "updated", "path": "$.line_items[0]"},
      {"type": "warning", "code": "quantity_adjusted", "content": "Changed"},
      {"type": "warning", "code": "limited", "content": "Not enough stock."},
      {
        "type": "info",
        "code": "increment",
        "content": (
          "This item is sold in 0.25 lb increments. "
          "Your requested 1.37 lb was adjusted to 1.25 lb."
        ),
      },
      {"type": "info", "code": "inventory_limit", "content": "Max reached."},
      {"type": "warning", "code": "notice", "content": "Too many units."},
    ):
      with self.subTest(explanation=explanation):
        run(
          REVISION_TEST,
          over_stock_quantity=100,
          over_stock_messages=[explanation],
        )

  def test_a_raised_quantity_with_its_explanation_passes(self):
    """A business may revise upwards, to a multiple it sells in."""
    run(
      REVISION_TEST,
      over_stock_quantity=ASKED + 9,
      over_stock_messages=[
        {
          "type": "warning",
          "code": "quantity_increment_revised",
          "path": "$.line_items[0].quantity",
          "content": "Sold in boxes of 10.",
        }
      ],
    )

  def test_a_quantity_revised_in_silence_fails(self):
    """Lowered or raised, with no message, or none about the line."""
    for quantity in (100, ASKED + 9):
      for messages in (
        [],
        "quantity",
        [{"type": "info", "code": "promo", "content": "Free shipping"}],
        [{"type": "error", "code": "missing", "path": "$.buyer.email"}],
      ):
        with self.subTest(quantity=quantity, messages=messages):
          message = failure(
            run,
            REVISION_TEST,
            over_stock_quantity=quantity,
            over_stock_messages=messages,
          )

          self.assertIn(
            f"The server was asked for {ASKED} units of line 'li_2' and"
            f" returned {quantity} with no messages[] entry that explains"
            " it",
            message,
          )
          self.assertIn("MUST NOT silently reinterpret", message)
          self.assertIn(f"got messages: {messages!r}", message)

  def test_the_line_is_found_by_its_item_when_its_id_changes(self):
    """A store that renumbers its lines does not escape the check."""
    run(
      REVISION_TEST,
      over_stock_quantity=100,
      over_stock_messages=[ADJUSTED],
      renumber_lines=True,
    )
    message = failure(
      run,
      REVISION_TEST,
      over_stock_quantity=100,
      over_stock_messages=[],
      renumber_lines=True,
    )

    self.assertIn("returned 100 with no messages[] entry", message)

  def test_a_quantity_that_is_no_integer_fails(self):
    """A revision is returned as a line quantity, which is an integer."""
    for quantity in ("100", 99.5, True):
      with self.subTest(quantity=quantity):
        message = failure(
          run,
          REVISION_TEST,
          over_stock_quantity=quantity,
          over_stock_messages=[ADJUSTED],
        )

        self.assertIn(
          f"Expected the line's quantity as an integer after asking for"
          f" {ASKED} units; got {quantity!r}",
          message,
        )

  def test_in_band_rejection_keeping_original_quantity_is_no_revision(self):
    """HTTP 200 with unchanged quantity=1 and an error skips as not revised."""
    for error in (
      {
        "type": "error",
        "code": "out_of_stock",
        "path": "$.line_items[0]",
        "content": "Out of stock.",
        "severity": "recoverable",
      },
      {
        "type": "error",
        "code": "inventory_exceeded",
        "content": "Only 50 available.",
        "severity": "recoverable",
      },
    ):
      with self.subTest(code=error["code"]):
        category, detail = self.skip_of(
          REVISION_TEST,
          over_stock_quantity=1,
          over_stock_messages=[error],
        )
        self.assertEqual(category, NOT_EXERCISED)
        self.assertIn("rejected a quantity", detail)

  def test_preexisting_line_message_does_not_excuse_silent_revision(self):
    """A baseline allergen disclosure on $.line_items[0] cannot mask silence."""
    message = failure(
      run,
      REVISION_TEST,
      messages_by_item={"item_1": [ALLERGENS]},
      over_stock_quantity=100,
      over_stock_messages=[ALLERGENS],
    )
    self.assertIn("returned 100 with no messages[] entry", message)

  def test_preexisting_baseline_error_does_not_skip_silent_clamp(self):
    """A baseline $.buyer.email error cannot turn silent clamp 10001->1 skip."""
    message = failure(
      run,
      REVISION_TEST,
      needs_buyer=True,
      over_stock_quantity=1,
    )
    self.assertIn("returned 1 with no messages[] entry", message)

  def test_a_refused_update_is_no_revision(self):
    """A 4xx refuses the quantity; there is nothing revised to explain."""
    for status in (400, 409, 422):
      with self.subTest(status=status):
        category, detail = self.skip_of(REVISION_TEST, over_stock_status=status)

        self.assertEqual(category, NOT_EXERCISED)
        self.assertEqual(
          detail,
          f"the server answered a quantity of {ASKED} with HTTP {status},"
          " not with the checkout, so it made no revision to explain",
        )

  def test_a_quantity_kept_as_asked_is_no_revision(self):
    """Taken as it is, or left as it is beside an error about the stock."""
    for messages in (
      None,
      [
        {
          "type": "error",
          "code": "out_of_stock",
          "path": "$.line_items[0]",
          "content": "Only 100 in stock.",
          "severity": "recoverable",
        }
      ],
    ):
      with self.subTest(messages=messages):
        category, detail = self.skip_of(
          REVISION_TEST, over_stock_messages=messages
        )

        self.assertEqual(category, NOT_EXERCISED)
        self.assertEqual(
          detail,
          f"the server kept the quantity of {ASKED} it was asked for, so it"
          " made no revision to explain",
        )


class DisclosureSuiteTest(SkipMixin, unittest.TestCase):
  """`test_disclosure_item_emits_disclosure_warning` against stores."""

  FIXTURES = {"disclosure_item_sku": "nut_butter"}

  def test_without_the_trigger_it_skips_and_sends_nothing(self):
    """The skip names the key that would run the test."""
    self.assertEqual(
      self.skip_of(DISCLOSURE_TEST), (NO_TRIGGER, "disclosure_item_sku")
    )

  def test_a_warning_presented_as_a_disclosure_passes(self):
    """The declared item is bought, and its checkout carries the notice."""
    store = run(
      DISCLOSURE_TEST,
      self.FIXTURES,
      messages_by_item={"nut_butter": [ALLERGENS]},
    )

    created = json.loads(store.requests[0].content)
    self.assertEqual(created["line_items"][0]["item"]["id"], "nut_butter")
    self.assertEqual(len(store.requests), 1)

  def test_a_disclosure_needs_no_path_to_pass(self):
    """`path` is a SHOULD of its own; without one it is the whole response."""
    whole = {k: v for k, v in ALLERGENS.items() if k != "path"}

    run(
      DISCLOSURE_TEST, self.FIXTURES, messages_by_item={"nut_butter": [whole]}
    )

  def test_a_warning_that_is_no_disclosure_fails(self):
    """A notice, by default or by name, may be shown anywhere or dismissed."""
    default = {k: v for k, v in ALLERGENS.items() if k != "presentation"}
    for messages in (
      [default],
      [{**ALLERGENS, "presentation": "notice"}],
      [{**ALLERGENS, "type": "info"}],
      [],
    ):
      with self.subTest(messages=messages):
        message = failure(
          run,
          DISCLOSURE_TEST,
          self.FIXTURES,
          messages_by_item={"nut_butter": messages},
          needs_buyer=False,
        )

        self.assertIn(
          "The fixtures declare 'nut_butter' (disclosure_item_sku)", message
        )
        self.assertIn('MUST set presentation "disclosure"', message)
        self.assertIn("got messages: [", message)


class PolicyDisclosureSuiteTest(SkipMixin, unittest.TestCase):
  """`test_policy_disclosure_code_matches_policy_type` against stores."""

  FIXTURES = {"policy_disclosure_item_sku": "engraved_ring"}

  def _store_options(self, policies, messages):
    return {
      "policies_by_item": {"engraved_ring": policies},
      "messages_by_item": {"engraved_ring": messages},
    }

  def test_without_the_trigger_it_skips_and_sends_nothing(self):
    """The skip names the key that would run the test."""
    self.assertEqual(
      self.skip_of(POLICY_TEST), (NO_TRIGGER, "policy_disclosure_item_sku")
    )

  def test_a_disclosure_with_the_type_of_its_policy_for_code_passes(self):
    """The specification's own final-sale example."""
    store = run(
      POLICY_TEST,
      self.FIXTURES,
      **self._store_options([FINAL_SALE_POLICY], [FINAL_SALE]),
    )

    created = json.loads(store.requests[0].content)
    self.assertEqual(created["line_items"][0]["item"]["id"], "engraved_ring")

  def test_one_linked_disclosure_among_others_passes(self):
    """Other policies need no notice, and other notices no policy."""
    run(
      POLICY_TEST,
      self.FIXTURES,
      **self._store_options(
        [
          {
            "type": "dev.ucp.shopping.policy.warranty",
            "description": {"plain": "Two years."},
          },
          FINAL_SALE_POLICY,
        ],
        [ALLERGENS, FINAL_SALE],
      ),
    )

  def test_a_disclosure_with_another_code_fails(self):
    """The notice is there, the policy is there, and nothing links them."""
    for code in ("final_sale", "DEV.UCP.SHOPPING.POLICY.RETURN", None, 7):
      with self.subTest(code=code):
        message = failure(
          run,
          POLICY_TEST,
          self.FIXTURES,
          **self._store_options(
            [FINAL_SALE_POLICY], [{**FINAL_SALE, "code": code}]
          ),
        )

        self.assertIn(
          "The fixtures declare 'engraved_ring' (policy_disclosure_item_sku)",
          message,
        )
        self.assertIn("MUST equal that policy's type", message)
        self.assertIn(f"the codes [{code!r}]", message)
        self.assertIn("['dev.ucp.shopping.policy.return']", message)

  def test_a_checkout_without_a_policy_skips(self):
    """Nothing structured to render: not the situation the key stands for."""
    for policies in ([], None, [{"description": {"plain": "No type"}}]):
      with self.subTest(policies=policies):
        category, detail = self.skip_of(
          POLICY_TEST,
          self.FIXTURES,
          **self._store_options(policies, [FINAL_SALE]),
        )

        self.assertEqual(category, NO_TRIGGER)
        self.assertEqual(
          detail,
          "a policy_disclosure_item_sku whose checkout carries a policies[]"
          " entry (that of 'engraved_ring' carries none)",
        )

  def test_a_checkout_without_a_disclosure_skips(self):
    """A policy alone has no code to compare with its type."""
    notice = {**FINAL_SALE, "presentation": "notice"}
    for messages in ([], [notice]):
      with self.subTest(messages=messages):
        category, detail = self.skip_of(
          POLICY_TEST,
          self.FIXTURES,
          **self._store_options([FINAL_SALE_POLICY], messages),
        )

        self.assertEqual(category, NO_TRIGGER)
        self.assertEqual(
          detail,
          "a policy_disclosure_item_sku whose checkout carries a disclosure"
          " warning (that of 'engraved_ring' carries none)",
        )

  def test_an_item_whose_disclosure_renders_no_policy_takes_one_key(self):
    """An allergen notice beside a store-wide policy passes on its own key."""
    store_options = {
      "policies_by_item": {
        "nut_butter": [
          {
            "type": "dev.ucp.shopping.policy.return",
            "description": {"plain": "Free 30-day returns."},
          }
        ]
      },
      "messages_by_item": {"nut_butter": [ALLERGENS]},
    }
    fixtures = {"disclosure_item_sku": "nut_butter"}

    run(DISCLOSURE_TEST, fixtures, **store_options)

    self.assertEqual(
      self.skip_of(POLICY_TEST, fixtures, **store_options),
      (NO_TRIGGER, "policy_disclosure_item_sku"),
    )


if __name__ == "__main__":
  unittest.main()
