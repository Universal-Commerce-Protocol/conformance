#   Copyright 2026 UCP Authors
#
#   Licensed under the Apache License, Version 2.0 (the "License");
#   you may not use this file except in compliance with the License.
#   You may obtain a copy of the License at
#
#   https://www.apache.org/licenses/LICENSE-2.0
#
#   Unless required by applicable law or agreed to in writing, software
#   distributed under the License is distributed on an "AS IS" BASIS,
#   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#   See the License for the specific language governing permissions and
#   limitations under the License.

"""Offline coverage for the lost Complete Checkout response scenario."""

import unittest
from unittest import mock

import httpx
from shopping import base
from shopping.checkout import lifecycle_test
from tests import strict_store


class CheckoutRecoveryTest(unittest.TestCase):
  """Run the lifecycle case with the scripted store and a real HTTPX client."""

  def _run_recovery(self, store: strict_store.StrictStore) -> None:
    method = "test_get_checkout_after_lost_complete_response"
    case = strict_store.wired(
      lifecycle_test.CheckoutLifecycleTest, method, store
    )
    self.addCleanup(case.client.close)
    case.conformance_config["ucp_version"] = "2026-08-25"
    getattr(case, method)()

  def test_recovers_original_order_after_one_complete(self) -> None:
    """One Complete is followed by a Get of the same checkout."""
    store = strict_store.StrictStore()
    try:
      self._run_recovery(store)
    except unittest.SkipTest as error:
      self.fail(f"Synchronous recovery unexpectedly skipped: {error}")

    (checkout_id,) = store.checkouts
    checkout_path = (
      f"{httpx.URL(strict_store.ENDPOINT).path}/checkout-sessions/{checkout_id}"
    )
    complete = ("POST", f"{checkout_path}/complete")
    requests = [(r.method, r.url.path) for r in store.requests]
    self.assertEqual(requests.count(complete), 1)
    self.assertEqual(requests[-2:], [complete, ("GET", checkout_path)])

  def test_skips_in_progress_completion(self) -> None:
    """An accepted asynchronous completion skips the synchronous check."""
    with self.assertRaisesRegex(
      unittest.SkipTest, "requires synchronous Complete Checkout"
    ):
      self._run_recovery(strict_store.StrictStore(async_completion=True))

  def test_reports_business_error_from_incomplete_completion(self) -> None:
    """An incomplete Complete response explains the business refusal."""
    payment = base.get_valid_payment_payload()
    payment["payment"]["instruments"][0]["credential"]["token"] = "fail_token"
    with mock.patch.object(
      base, "get_valid_payment_payload", return_value=payment
    ):
      failure = strict_store.failure(
        self._run_recovery, strict_store.StrictStore()
      )
    self.assertIn(
      "payment_declined at $.payment: The card was declined.", failure
    )

  def test_rejects_mismatched_order_id(self) -> None:
    """Changing only the Get Checkout order ID fails the lifecycle case."""

    class WrongOrderStore(strict_store.StrictStore):
      """Return a different order ID on the completed checkout read."""

      def handle(self, request: httpx.Request) -> httpx.Response:
        """Leave the Complete response intact and change the Get response."""
        response = super().handle(request)
        if request.method == "GET" and response.status_code == 200:
          body = response.json()
          if body.get("status") == "completed":
            body["order"]["id"] = "ord_other"
            return httpx.Response(200, json=body)
        return response

    failure = strict_store.failure(self._run_recovery, WrongOrderStore())
    self.assertIn("Get Checkout did not recover the original order ID", failure)
