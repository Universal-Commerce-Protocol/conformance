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

"""Unit tests for reading an in-band refusal as a refusal, not a checkout.

A business may refuse a call with HTTP 200 and an Error Response:
`ucp.status: "error"`, `messages[]` and no resource. The suite read that body
as the checkout, so four tests that check a value is absent passed when the
business refused the very call they test:

* DiscountTest.test_unknown_discount_code: the update with an unknown code;
* DiscountSemanticsTest.test_empty_codes_removes_discount: the update that
  clears the codes;
* CheckoutFieldOwnershipTest, the omit-members create test: the create
  that carries the omit-only members;
* CheckoutFieldOwnershipTest, the omit-members persistence test: the GET
  that reads the created checkout back.

A 200 or 201 body that is not JSON at all fails the same way, as an assertion
and not as a decoding error.

Each runs here against the scripted store, which refuses that one call
in-band and answers every other call as before. No server is needed.
"""

from collections.abc import Callable
from typing import Any
import unittest

import httpx
from shopping import base
from shopping.checkout import field_ownership_test
from shopping.discount import discount_test, semantics_test
from tests.strict_store import StrictStore, failure, wired

CODE = "Save5"

UNKNOWN_CODE_TEST = (discount_test.DiscountTest, "test_unknown_discount_code")
CLEARING_TEST = (
  semantics_test.DiscountSemanticsTest,
  "test_empty_codes_removes_discount",
)
OMIT_MEMBERS_TEST = (
  field_ownership_test.CheckoutFieldOwnershipTest,
  "test_create_does_not_adopt_caller_supplied_omit_members",
)
GET_TEST = (
  field_ownership_test.CheckoutFieldOwnershipTest,
  "test_create_does_not_persist_caller_supplied_omit_members",
)


def _unknown_code(
  store: StrictStore, operation: str, checkout: Any, body: dict
) -> bool:
  """Refuse an update that submits a code the store does not take."""
  if operation != "update":
    return False
  codes = (body.get("discounts") or {}).get("codes") or []
  known = {code.upper() for code in store.discount_codes or {}}
  return any(code.upper() not in known for code in codes)


def _clearing(
  store: StrictStore, operation: str, checkout: Any, body: dict
) -> bool:
  """Refuse an update that clears the codes the checkout carries."""
  del store
  if operation != "update":
    return False
  had = (checkout.get("discounts") or {}).get("codes")
  return bool(had) and (body.get("discounts") or {}).get("codes") == []


def _omit_members(
  store: StrictStore, operation: str, checkout: Any, body: dict
) -> bool:
  """Refuse a create that carries a member no request may carry."""
  del store, checkout
  return operation == "create" and "order" in body


def _get_refused(
  store: StrictStore, operation: str, checkout: Any, body: dict
) -> bool:
  """Refuse a read of the checkout."""
  del store, checkout, body
  return operation == "get"


class RefusingStore(StrictStore):
  """The scripted store, refusing in-band the one call `refuses` names."""

  def __init__(
    self,
    refuses: Callable[[StrictStore, str, Any, dict], bool],
    **options: Any,
  ) -> None:
    """Refuse a call when `refuses(store, operation, checkout, body)` is true.

    `operation` is "create", "update" or "get". `checkout` is None for a
    create and the stored checkout otherwise; `body` is empty for a get.
    """
    super().__init__(**options)
    self.refuses = refuses
    self.refused = 0

  def _refusal(self) -> httpx.Response:
    self.refused += 1
    return self._error_response(
      "invalid_parameter", "$", "The request was refused."
    )

  def _create(self, body: dict[str, Any]) -> httpx.Response:
    if self.refuses(self, "create", None, body):
      return self._refusal()
    return super()._create(body)

  def _update(
    self, checkout: dict[str, Any], body: dict[str, Any]
  ) -> httpx.Response:
    if self.refuses(self, "update", checkout, body):
      return self._refusal()
    return super()._update(checkout, body)

  def _get(self, checkout: dict[str, Any]) -> httpx.Response:
    if self.refuses(self, "get", checkout, {}):
      return self._refusal()
    return super()._get(checkout)


def run(
  suite_test: tuple[type, str],
  refuses: Callable[[StrictStore, str, Any, dict], bool],
  store: RefusingStore | None = None,
) -> RefusingStore:
  """Run a suite test against a store that refuses the call `refuses` names."""
  case, method = suite_test
  store = store or RefusingStore(refuses, discount_codes={CODE: 500})
  test = wired(case, method, store, {"valid_discount_code": CODE})
  # What DiscountSemanticsTest.setUp would read from the fixtures.
  test._code = test.fixture_ctx.get_test_discount_code()
  getattr(test, method)()
  return store


def _never(
  store: StrictStore, operation: str, checkout: Any, body: dict
) -> bool:
  del store, operation, checkout, body
  return False


CASES = (
  (UNKNOWN_CODE_TEST, _unknown_code, "Update Checkout"),
  (CLEARING_TEST, _clearing, "Update Checkout"),
  (OMIT_MEMBERS_TEST, _omit_members, "Create Checkout"),
  (GET_TEST, _get_refused, "Get Checkout"),
)


class RefusalProblemTest(unittest.TestCase):
  """`refusal_problem` tells a checkout from an Error Response."""

  REFUSAL = {
    "ucp": {"version": "2026-08-25", "status": "error"},
    "messages": [
      {
        "type": "error",
        "code": "invalid_parameter",
        "path": "$.discounts",
        "content": "No.",
        "severity": "recoverable",
      }
    ],
  }

  def test_a_checkout_is_no_problem(self):
    """The checkout, with or without error messages of its own."""
    for body in (
      {"id": "chk_1", "ucp": {"version": "2026-08-25"}},
      {"id": "chk_1", "ucp": {"status": "success"}, "messages": []},
      {"id": "chk_1", "messages": self.REFUSAL["messages"]},
    ):
      with self.subTest(body=body):
        self.assertIsNone(base.refusal_problem(body, "Update Checkout"))

  def test_an_error_response_is_named_with_the_business_words(self):
    """The operation, the status and the business's own message."""
    problem = base.refusal_problem(self.REFUSAL, "Update Checkout")

    self.assertIn("Update Checkout answered HTTP 200 with an Error", problem)
    self.assertIn("ucp.status 'error'", problem)
    self.assertIn("invalid_parameter at $.discounts: No.", problem)

  def test_no_id_or_an_error_status_is_not_a_checkout(self):
    """Either is enough: a resource must not claim `ucp.status: error`."""
    for body in (
      {"ucp": {"version": "2026-08-25"}, "messages": []},
      {"id": "chk_1", "ucp": {"status": "error"}},
      {},
    ):
      with self.subTest(body=body):
        self.assertIsNotNone(base.refusal_problem(body, "Create Checkout"))

  def test_a_body_that_is_not_an_object_is_named(self):
    """A list or a string is reported as it is."""
    self.assertIn(
      "Create Checkout answered HTTP 200 with no JSON object: ['chk_1']",
      base.refusal_problem(["chk_1"], "Create Checkout"),
    )


class InBandRefusalTest(unittest.TestCase):
  """The four tests fail a business that refuses the call they test."""

  def test_they_pass_a_store_that_accepts_the_call(self):
    """The control: a store that refuses nothing passes all four."""
    for suite_test, _, _ in CASES:
      with self.subTest(test=suite_test[1]):
        store = run(suite_test, _never)

        self.assertEqual(store.refused, 0)

  def test_they_fail_a_store_that_refuses_the_call_in_band(self):
    """HTTP 200 and an Error Response is a refusal, not an empty checkout."""
    for suite_test, refuses, operation in CASES:
      with self.subTest(test=suite_test[1]):
        store = RefusingStore(refuses, discount_codes={CODE: 500})

        message = failure(run, suite_test, refuses, store)

        self.assertIn(
          f"{operation} answered HTTP 200 with an Error Response", message
        )
        self.assertIn(
          "invalid_parameter at $: The request was refused", message
        )
        # One call was refused; the message above names which.
        self.assertEqual(store.refused, 1)

  def test_the_get_that_prepares_a_checkout_is_read_as_a_refusal_too(self):
    """create_checkout_session reads the checkout back to select fulfillment.

    A store that refuses that GET fails the test with the business's words,
    not with a validation error from a body that is no checkout.
    """
    store = RefusingStore(_get_refused, discount_codes={CODE: 500})

    message = failure(run, UNKNOWN_CODE_TEST, _get_refused, store)

    self.assertIn(
      "Get Checkout answered HTTP 200 with an Error Response", message
    )
    self.assertEqual(store.refused, 1)

  def test_the_get_fails_a_store_that_answers_not_found_in_band(self):
    """The GET answers HTTP 200 and `not_found`, as for a missing id.

    Every omit member is absent from such a body, so a test that only
    checks they are absent would pass on it.
    """
    case, method = GET_TEST

    class MissingStore(StrictStore):
      def _get(self, checkout: dict[str, Any]) -> httpx.Response:
        return self._not_found(checkout["id"])

    test = wired(case, method, MissingStore())

    message = failure(getattr(test, method))

    self.assertIn(
      "Get Checkout answered HTTP 200 with an Error Response", message
    )
    self.assertIn("not_found: Checkout", message)


class NonJsonBodyTest(unittest.TestCase):
  """A 200 or 201 body that is not JSON fails the test as an assertion."""

  def _test(self) -> base.ShoppingIntegrationTestBase:
    case, method = GET_TEST
    return wired(case, method, StrictStore())

  def test_a_body_that_is_not_json_is_a_failure_not_a_decoding_error(self):
    """The 200 and the 201 the helpers accept, with a page and with nothing."""
    for status in (200, 201):
      for text in ("<html>Bad Gateway</html>", ""):
        with self.subTest(status=status, text=text):
          response = httpx.Response(status, text=text)

          message = failure(
            self._test().checkout_from, response, "Get Checkout"
          )

          self.assertEqual(
            message,
            f"Get Checkout answered HTTP {status} with no JSON object: "
            f"{text!r}",
          )

  def test_the_body_is_quoted_up_to_500_characters(self):
    """A long page does not flood the report."""
    response = httpx.Response(200, text="x" * 2000)

    message = failure(self._test().checkout_from, response, "Get Checkout")

    self.assertEqual(len(message.split(": ", 1)[1]), 500)

  def test_a_json_body_that_is_no_object_is_quoted_up_to_500_characters(self):
    """The same limit holds for valid JSON that is not an object."""
    response = httpx.Response(200, json=["x" * 2000])

    message = failure(self._test().checkout_from, response, "Get Checkout")

    self.assertEqual(len(message.split(": ", 1)[1]), 500)

  def test_the_get_fails_a_store_that_answers_with_a_page(self):
    """End to end: the GET behind the persistence test answers with a page."""
    case, method = GET_TEST

    class PageStore(StrictStore):
      def _get(self, checkout: dict[str, Any]) -> httpx.Response:
        return httpx.Response(200, text="<html>Bad Gateway</html>")

    test = wired(case, method, PageStore())

    message = failure(getattr(test, method))

    self.assertIn(
      "Get Checkout answered HTTP 200 with no JSON object: "
      "'<html>Bad Gateway</html>'",
      message,
    )


if __name__ == "__main__":
  unittest.main()
