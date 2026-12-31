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

"""Tests for Card Credential in UCP SDK Server."""

from absl.testing import absltest
from framework.decorators import requires_capability
from shopping.base import ShoppingIntegrationTestBase
from ucp_sdk.models.schemas.shopping import checkout as checkout

try:
  from ucp_sdk.models.schemas.shopping.payment import (
    Payment,
  )
except ImportError:
  from ucp_sdk.models.schemas.common.types.payment import (
    Payment,
  )


# Rebuild models to resolve forward references
checkout.Checkout.model_rebuild(_types_namespace={"Payment": Payment})


# A card credential is a payment data type (common/types/card_credential.json),
# not an advertised capability, so the only precondition is the checkout
# endpoint the payment is submitted to.
@requires_capability("dev.ucp.shopping.checkout")
class CardCredentialTest(ShoppingIntegrationTestBase):
  """Tests for Card Credential.

  Validated Paths:
  - POST /checkout-sessions/{id}/complete
  """

  def test_card_credential_payment(self) -> None:
    """Test successful payment processing with raw Card Credential.

    Given a ready-to-complete checkout session,
    When a completion request is made using a valid CardCredential,
    Then the request should succeed with status 200.
    """
    response_json = self.create_checkout_session()
    checkout_id = checkout.Checkout(**response_json).id

    payment_instrument = {
      "id": "instr_card",
      "handler_id": "mock_payment_handler",
      "type": "card",
      "display": {
        "brand": "Visa",
        "last_digits": "1111",
      },
      "credential": {
        "type": "card",
        "card_number_type": "fpan",
        "number": "4242424242424242",
        "expiry_month": 12,
        "expiry_year": 2030,
        "cvc": "123",
        "name": "John Doe",
      },
    }
    payment_payload = {
      "payment": {"instruments": [payment_instrument]},
      "risk_signals": {},
    }

    response = self.client.post(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}/complete"),
      json=payment_payload,
      headers=self.get_headers(),
    )

    self.assert_response_status(response, 200)
    settled = self.settle_completion(checkout_id, response.json())
    self.assertEqual(
      settled.get("status"),
      "completed",
      msg=f"Checkout status not 'completed', got '{settled.get('status')}'",
    )


if __name__ == "__main__":
  absltest.main()
