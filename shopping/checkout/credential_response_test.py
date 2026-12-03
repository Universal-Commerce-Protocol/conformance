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

"""REST checkout checks for payment credential data in Business responses."""

from typing import Any

from framework.decorators import outside_catalog
import httpx
from shopping.base import (
  get_valid_payment_payload,
  placed_order,
  ShoppingIntegrationTestBase,
  shopping_test_data,
)


class CheckoutCredentialResponseTest(ShoppingIntegrationTestBase):
  """Check raw REST Complete Checkout and subsequent Get Checkout responses.

  Validated Paths:
  - POST /checkout-sessions/{id}/complete
  - GET /checkout-sessions/{id}

  An omitted credential or JSON null carries no credential data. The base
  credential schema separately requires an object when the field is present.
  """

  # The request carries the fixture token and a defective response can echo it.
  include_http_bodies = False

  def _read_checkout(self, response: httpx.Response) -> dict[str, Any]:
    """Read raw JSON and report a credential's path without its value."""
    operation = (
      "Complete Checkout"
      if response.request.method == "POST"
      else "Get Checkout"
    )
    try:
      body = response.json()
    except ValueError:
      raise self.failureException(
        f"{operation} returned HTTP {response.status_code} with a non-JSON body"
      ) from None
    if not isinstance(body, dict):
      self.fail(f"{operation} returned a non-object response")
    payment = body.get("payment")
    if payment is not None:
      if not isinstance(payment, dict):
        self.fail(f"{operation} returned a non-object payment")
      instruments = payment.get("instruments", [])
      if not isinstance(instruments, list):
        self.fail(f"{operation} returned non-array payment.instruments")
      for index, instrument in enumerate(instruments):
        if not isinstance(instrument, dict):
          self.fail(f"{operation} returned a non-object payment instrument")
        if instrument.get("credential") is not None:
          self.fail(
            f"{operation} exposes payment.instruments[{index}].credential"
          )
    if response.status_code != 200:
      self.fail(
        f"{operation} returned HTTP {response.status_code}; expected 200"
      )
    return body

  @outside_catalog(
    "Overview, Credential Flow & PCI Scope: Businesses MUST NOT echo "
    "credentials back in responses. The overview is outside the shopping "
    "catalog. This case covers REST Complete and subsequent Get Checkout."
  )
  def test_checkout_responses_do_not_echo_credentials(self) -> None:
    """Reject credential data on Complete, polling reads and the final read."""
    if not any(
      row.get("id") == "instr_1" and row.get("handler_id") and row.get("token")
      for row in shopping_test_data.payment_instruments
    ):
      self.skip_no_trigger(
        "payment_instruments.csv needs an instr_1 row with a handler and token"
      )

    created = self.create_checkout_session(
      buyer=self.DEFAULT_BUYER, select_fulfillment=False
    )
    checkout_id = created["id"]
    if self.server_profile is None or self.server_profile.supports_capability(
      "dev.ucp.shopping.fulfillment"
    ):
      created = self.ensure_fulfillment_ready(checkout_id)
    self.ensure_buyer(created)
    complete = self.attempt_complete_checkout(
      checkout_id, payment_payload=get_valid_payment_payload()
    )
    settled = self.settle_completion(
      checkout_id,
      self._read_checkout(complete),
      read_response=self._read_checkout,
    )
    if settled.get("status") == "complete_in_progress":
      self.skip_not_exercised("checkout was still processing after polling")
    read = self.client.get(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      headers=self.get_headers(),
    )
    checkout = self._read_checkout(read)
    self.assertTrue(
      checkout.get("id") == checkout_id,
      msg="Get Checkout returned a different checkout",
    )
    if not (placed_order(settled) or placed_order(checkout)):
      self.skip_not_exercised(
        "the fixture payment did not produce a completed checkout with an order"
      )
