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

import httpx
from framework.decorators import outside_catalog, requires_capability
from shopping.base import (
  get_valid_payment_payload,
  ShoppingIntegrationTestBase,
)


@requires_capability("dev.ucp.shopping.checkout")
class CheckoutCredentialResponseTest(ShoppingIntegrationTestBase):
  """Check credential non-disclosure without response-model filtering.

  Validated Paths:
  - POST /checkout-sessions/{id}/complete
  - GET /checkout-sessions/{id}

  This checks credential data, not schema omission: an absent or null
  credential carries no data. Embedded credential-transfer messages and
  request constraints describing credential fields are outside this check.
  """

  def _assert_no_credentials(self, response: httpx.Response) -> None:
    """Inspect raw JSON and report only the offending path, never its value."""
    operation = (
      "Complete Checkout"
      if response.request.method == "POST"
      else "Get Checkout"
    )
    response.read()
    try:
      body = response.json()
    except ValueError:
      self.fail(f"{operation} returned a non-JSON response")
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

  @outside_catalog(
    "overview/index.md, Credential Flow & PCI Scope: Businesses MUST NOT "
    "echo credentials back in responses. The shopping-only catalog does "
    "not include the overview. Checks REST Complete and Get Checkout only."
  )
  def test_checkout_responses_do_not_echo_credentials(self) -> None:
    """Reject credential data on Complete, polling reads and the final read."""
    if self.ucp_version < "2026-08-25":
      self.skipTest(
        "not applicable: credential non-echo rule verified for 2026-08-25 "
        "and later"
      )

    created = self.create_checkout_session(buyer=self.DEFAULT_BUYER)
    checkout_id = created["id"]
    checkout_url = httpx.URL(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}")
    )
    complete_url = httpx.URL(f"{checkout_url}/complete")

    def inspect_response(response: httpx.Response) -> None:
      """Limit inspection to this checkout's REST completion and reads."""
      request = response.request
      if (request.method == "POST" and request.url == complete_url) or (
        request.method == "GET" and request.url == checkout_url
      ):
        self._assert_no_credentials(response)

    # The completion helper polls asynchronous responses. Inspect each raw
    # response before model parsing or later polls can discard a credential.
    hooks = self.client.event_hooks["response"]
    hooks.append(inspect_response)
    try:
      self.complete_checkout_session(
        checkout_id, payment_payload=get_valid_payment_payload()
      )
      response = self.client.get(
        checkout_url,
        headers=self.get_headers(),
      )
      self.assertTrue(
        response.json().get("id") == checkout_id,
        msg="Get Checkout returned a different checkout",
      )
    finally:
      hooks.remove(inspect_response)
