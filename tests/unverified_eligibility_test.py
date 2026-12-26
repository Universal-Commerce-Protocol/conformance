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

"""Unit tests for the unverified eligibility claim check.

The sample server accepts no eligibility claims, so a run against it skips the
check.
"""

from typing import Any
import unittest

from framework.outcomes import NO_TRIGGER
import httpx
from shopping.checkout import eligibility_test
from tests.strict_store import StrictStore, _error, failure, skipped, wired

CLAIM = "com.example.store_card"
FIXTURES = {"unverifiable_eligibility_claim": CLAIM}


class ClaimStore(StrictStore):
  """A store that accepts `CLAIM` and can't verify it, with one fault."""

  def __init__(self, fault: str | None = None, **kwargs: Any) -> None:
    """Take the fault Complete Checkout shows."""
    super().__init__(**kwargs)
    self.fault = fault

  def _complete(
    self, checkout: dict[str, Any], body: dict[str, Any]
  ) -> httpx.Response:
    claims = (checkout.get("context") or {}).get("eligibility") or []
    if CLAIM not in claims or self.fault == "complete":
      return super()._complete(checkout, body)
    if self.fault == "http_400":
      return httpx.Response(400, json={"detail": "eligibility"})
    error = _error("eligibility_invalid", "$.context.eligibility[0]", "No.")
    if self.fault == "other_code":
      error["code"] = "payment_failed"
    if self.fault == "unrecoverable":
      error["severity"] = "unrecoverable"
    if self.fault == "warning":
      error["type"] = "warning"
    checkout["status"] = "incomplete"
    checkout["messages"] = [] if self.fault == "silent" else [error]
    return httpx.Response(200, json=self._view(checkout))


class HidingStore(ClaimStore):
  """A `ClaimStore` that echoes neither `context` nor `buyer`."""

  @staticmethod
  def _view(checkout: dict[str, Any]) -> dict[str, Any]:
    view = StrictStore._view(checkout)
    view.pop("context", None)
    view.pop("buyer", None)
    return view


class DecliningStore(StrictStore):
  """A store that answers the claim with `eligibility_not_accepted`."""

  @staticmethod
  def _view(checkout: dict[str, Any]) -> dict[str, Any]:
    view = StrictStore._view(checkout)
    view["messages"] = [
      *view["messages"],
      {
        "type": "warning",
        "code": "eligibility_not_accepted",
        "content": "This benefit is not offered.",
      },
    ]
    return view


class UnverifiedEligibilityTest(unittest.TestCase):
  """Tests for the check, against stores that keep or break the rule."""

  def check(self, store: StrictStore, fixtures: dict[str, Any] | None = None):
    """Return the conformance test, wired to the store."""
    method = "test_unverified_eligibility_claim_stops_the_completion"
    case = wired(
      eligibility_test.UnverifiedEligibilityClaimTest,
      method,
      store,
      FIXTURES if fixtures is None else fixtures,
    )
    return getattr(case, method)

  def test_conforming_stores_pass(self):
    """Test a store that reports the claim, echoing it or not."""
    for store in (ClaimStore(), HidingStore()):
      with self.subTest(store=type(store).__name__):
        self.check(store)()
        (checkout,) = store.checkouts.values()
        self.assertEqual(checkout["context"], {"eligibility": [CLAIM]})
        self.assertEqual(store.orders, {})

  def test_faults_fail(self):
    """Test that each way to break a rule fails the check."""
    for fault, message in (
      ("complete", "completed the checkout"),
      ("silent", "without an eligibility_invalid error"),
      ("other_code", "payment_failed"),
      ("warning", "without an eligibility_invalid error"),
      ("unrecoverable", "must be recoverable"),
      ("http_400", "got 400"),
    ):
      with self.subTest(fault=fault):
        self.assertIn(message, failure(self.check(ClaimStore(fault))))

  def test_late_completion_fails(self):
    """Test a store that takes the claim and completes asynchronously."""
    store = ClaimStore("complete", async_completion=True)
    self.assertIn("completed the checkout", failure(self.check(store)))

  def test_skips(self):
    """Test the skips without a declared claim, and for one not accepted."""
    for store, fixtures in ((ClaimStore(), {}), (DecliningStore(), FIXTURES)):
      with self.subTest(store=type(store).__name__):
        self.assertEqual(skipped(self.check(store, fixtures))[0], NO_TRIGGER)


if __name__ == "__main__":
  unittest.main()
