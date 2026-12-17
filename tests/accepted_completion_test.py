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

"""Unit tests for the `complete_in_progress` checks.

`shopping.checkout.accepted_completion_test` checks what a business answers
while a completion is in progress: no `order` in a `complete_in_progress`
response, and an Update Checkout that changes nothing and gets a recoverable
error. The sample server completes synchronously, so the conformance run
skips both checks there. These tests drive them against a scripted store
that completes asynchronously, conforming and not.
"""

import copy
import json
import unittest

import httpx
from framework.outcomes import NOT_EXERCISED

# Import the module, not the class, so pytest does not collect the
# conformance test as a test of this file.
from shopping.checkout import accepted_completion_test
from tests import strict_store

NO_ORDER = "test_in_progress_checkout_carries_no_order"
UPDATE = "test_update_during_completion_changes_nothing"


class _AsyncStore(strict_store.StrictStore):
  """A store that accepts a completion and places the order later.

  Args:
    sync: Complete synchronously instead, as the sample server does.
    in_progress_reads: How many Get Checkout reads still answer
      `complete_in_progress` before the order is placed.
    order_on: Put a provisional `order` on an in-progress response:
      "complete" on the Complete Checkout answer, "read" on Get Checkout.
    on_update: What an Update Checkout during the completion does.
      "refuse": the current checkout with a recoverable error (conforming).
      "apply": applies the update, as the plain store does. "silent": leaves
      the checkout unchanged with no message. "warning": unchanged with a
      warning instead of an error. "in_band": an HTTP 200 Error Response.
      "http": a 409 with a problem body. "settled": processing finishes
      first, and the update is refused in-band as one to a completed
      checkout. "apply_later": answers like "refuse" but applies the update,
      so only a later read shows it.

  """

  def __init__(
    self,
    sync: bool = False,
    in_progress_reads: int = 1,
    order_on: str | None = None,
    on_update: str = "refuse",
  ) -> None:
    super().__init__(async_completion=not sync)
    self.in_progress_reads = in_progress_reads
    self.order_on = order_on
    self.on_update = on_update
    self.in_progress_puts = 0

  def _provisional(self, response: httpx.Response) -> httpx.Response:
    body = response.json()
    body["order"] = {"id": "ord_pending"}
    return httpx.Response(200, json=body)

  def _complete(self, checkout, body) -> httpx.Response:
    response = super()._complete(checkout, body)
    if checkout["status"] == "complete_in_progress" and self.order_on == (
      "complete"
    ):
      return self._provisional(response)
    return response

  def _get(self, checkout) -> httpx.Response:
    if checkout["id"] in self._pending and self.in_progress_reads > 0:
      self.in_progress_reads -= 1
      response = httpx.Response(200, json=self._view(checkout))
      if self.order_on == "read":
        return self._provisional(response)
      return response
    return super()._get(checkout)

  def _update(self, checkout, body) -> httpx.Response:
    if checkout["status"] != "complete_in_progress":
      return super()._update(checkout, body)
    self.in_progress_puts += 1
    mode = self.on_update
    if mode == "apply":
      checkout["status"] = "incomplete"
      response = super()._update(checkout, body)
      checkout["status"] = "complete_in_progress"
      return response
    if mode == "settled":
      self._pending.discard(checkout["id"])
      self._place(checkout)
      return super()._update(checkout, body)
    if mode == "in_band":
      return self._error_response(
        "invalid_parameter", "$.status", "Checkout is being completed."
      )
    if mode == "http":
      return httpx.Response(409, json={"detail": "Checkout is locked"})
    view = copy.deepcopy(self._view(checkout))
    if mode == "silent":
      return httpx.Response(200, json=view)
    message = {
      "type": "error",
      "code": "invalid_parameter",
      "path": "$.status",
      "content": "Checkout is being completed and cannot be updated.",
      "severity": "recoverable",
    }
    if mode == "warning":
      message = {
        "type": "warning",
        "code": "checkout_locked",
        "content": "Checkout is being completed.",
      }
    view["messages"] = [*view.get("messages", []), message]
    if mode == "apply_later":
      for line in checkout["line_items"]:
        line["quantity"] += 1
    return httpx.Response(200, json=view)


def _wired(store: _AsyncStore, method: str):
  return strict_store.wired(
    accepted_completion_test.AcceptedCompletionTest, method, store
  )


class NoOrderInProgressTest(unittest.TestCase):
  """REQ-SHOPPING-CHECKOUT-0021: no `order` while in progress."""

  def test_passes_when_no_in_progress_response_carries_order(self) -> None:
    """In-progress answers without `order` pass, polled until settled."""
    store = _AsyncStore(in_progress_reads=2)
    _wired(store, NO_ORDER).test_in_progress_checkout_carries_no_order()
    reads = [r for r in store.requests if r.method == "GET"]
    self.assertGreaterEqual(len(reads), 3, "polled past the in-progress reads")

  def test_fails_on_order_in_the_complete_response(self) -> None:
    """A provisional `order` on the Complete Checkout answer fails."""
    store = _AsyncStore(order_on="complete")
    message = strict_store.failure(
      _wired(store, NO_ORDER).test_in_progress_checkout_carries_no_order
    )
    self.assertIn("Complete Checkout response", message)
    self.assertIn("MUST NOT contain `order`", message)

  def test_fails_on_order_in_an_in_progress_read(self) -> None:
    """A provisional `order` on an in-progress Get Checkout fails."""
    store = _AsyncStore(order_on="read")
    message = strict_store.failure(
      _wired(store, NO_ORDER).test_in_progress_checkout_carries_no_order
    )
    self.assertIn("Get Checkout #1", message)

  def test_skips_when_completion_is_synchronous(self) -> None:
    """A synchronous completion leaves nothing to check."""
    store = _AsyncStore(sync=True)
    category, detail = strict_store.skipped(
      _wired(store, NO_ORDER).test_in_progress_checkout_carries_no_order
    )
    self.assertEqual(category, NOT_EXERCISED)
    self.assertIn("'completed'", detail)


class UpdateDuringCompletionTest(unittest.TestCase):
  """REQ-SHOPPING-CHECKOUT-0028/0245: an update changes nothing."""

  def run_update(self, store: _AsyncStore) -> None:
    """Run the update check against `store`."""
    _wired(store, UPDATE).test_update_during_completion_changes_nothing()

  def fails(self, store: _AsyncStore) -> str:
    """Run the update check against `store`; return its failure."""
    return strict_store.failure(
      _wired(store, UPDATE).test_update_during_completion_changes_nothing
    )

  def test_passes_when_refused_with_the_current_checkout(self) -> None:
    """The current checkout with a recoverable error passes."""
    store = _AsyncStore()
    self.run_update(store)
    self.assertEqual(store.in_progress_puts, 1)
    put = [r for r in store.requests if r.method == "PUT"][-1]
    sent = json.loads(put.content)["line_items"]
    self.assertEqual([line["quantity"] for line in sent], [2])

  def test_fails_when_the_update_is_applied(self) -> None:
    """An update that changes the quantities fails."""
    message = self.fails(_AsyncStore(on_update="apply"))
    self.assertIn("MUST leave the Checkout unchanged", message)

  def test_fails_when_a_later_read_shows_the_update(self) -> None:
    """A change only a later Get Checkout shows fails."""
    message = self.fails(_AsyncStore(on_update="apply_later"))
    self.assertIn("Get Checkout after the update", message)

  def test_fails_without_a_recoverable_error(self) -> None:
    """The unchanged checkout with no message fails."""
    message = self.fails(_AsyncStore(on_update="silent"))
    self.assertIn("severity 'recoverable'", message)

  def test_fails_on_a_warning_instead_of_an_error(self) -> None:
    """A warning is not a recoverable error message."""
    message = self.fails(_AsyncStore(on_update="warning"))
    self.assertIn("severity 'recoverable'", message)

  def test_fails_on_an_in_band_error_response(self) -> None:
    """An Error Response is not the current checkout."""
    message = self.fails(_AsyncStore(on_update="in_band", in_progress_reads=5))
    self.assertIn("Error Response instead of the checkout", message)

  def test_fails_on_an_http_refusal_without_the_checkout(self) -> None:
    """A 409 without the checkout is not the current checkout."""
    message = self.fails(_AsyncStore(on_update="http", in_progress_reads=5))
    self.assertIn("HTTP 409", message)

  def test_skips_when_the_checkout_settled_before_the_update(self) -> None:
    """An update that lands after the checkout settled is skipped."""
    store = _AsyncStore(on_update="settled")
    category, detail = strict_store.skipped(
      _wired(store, UPDATE).test_update_during_completion_changes_nothing
    )
    self.assertEqual(category, NOT_EXERCISED)
    self.assertIn("'completed'", detail)

  def test_skips_when_completion_is_synchronous(self) -> None:
    """A synchronous completion leaves nothing to check."""
    category, _ = strict_store.skipped(
      _wired(
        _AsyncStore(sync=True), UPDATE
      ).test_update_during_completion_changes_nothing
    )
    self.assertEqual(category, NOT_EXERCISED)


if __name__ == "__main__":
  unittest.main()
