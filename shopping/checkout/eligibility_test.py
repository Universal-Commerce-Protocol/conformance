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

"""Conformance tests for eligibility claims at completion.

`UnverifiedEligibilityClaimTest` covers a claim the business accepts and cannot
verify, which must stop the completion. The rest of this text is about
`CheckoutEligibilityTest` and a claim the business does not recognize.

checkout.md "Eligibility Verification at Completion" says platforms provide
`context.eligibility`, that these are claims rather than verified facts, and
that unrecognized or inapplicable claims MUST NOT block the checkout. No test
sends an eligibility claim at all today, so nothing exercises that.

The claim this test sends is a reverse domain name under `com.example` that
names no benefit any business could offer, so a business cannot recognize it
and the MUST NOT applies by construction rather than by assumption.

What "not blocked" is taken to mean is the observable thing: the create is not
refused, and the checkout still reaches a completed order. Both halves matter.
A business that refuses the create fails the first, and one that accepts the
create and then refuses completion fails the second, which is the posture a
create only assertion would miss. The second half does not rest on the
business echoing the claim back: Update Checkout is a full replacement, so the
claim goes on every update this test drives, which is what keeps it on the
resource at Complete Checkout for a business that is entitled to hold it
without showing it.

Deliberately not asserted, because it would be stricter than the rule. The
specification gives `warning` with `eligibility_not_accepted` for a claim that
is not recognized, but only as a SHOULD, so its absence is not a failure. And
nothing here asserts that `eligibility_invalid` is absent: that code belongs to
accepted claims left unverified at completion, so a business using it for an
unrecognized claim would be misreading the table, but it would not thereby have
blocked anything. Nor is the create asserted to echo `context` back: it is not
a required member of the Checkout response and an unrecognized value MUST be
ignored without error, so a business that drops the claim from its response
conforms. The only failure is a checkout that does not get through.
"""

from absl.testing import absltest
from framework.decorators import requires_capability
from framework.decorators import spec_assert
from shopping.base import ShoppingIntegrationTestBase
from shopping.base import describe_messages
from shopping.base import error_messages

_CHECKOUT_CAPABILITY = "dev.ucp.shopping.checkout"

# A reverse domain name under the documentation domain, naming a benefit no
# business offers, so no business can recognize it.
_UNRECOGNIZED_CLAIM = "com.example.ucp_conformance_unknown_benefit"


@requires_capability(_CHECKOUT_CAPABILITY)
class CheckoutEligibilityTest(ShoppingIntegrationTestBase):
  """An unrecognized eligibility claim does not stop a checkout."""

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0048",  # unrecognized claims MUST NOT block
  )
  def test_unrecognized_eligibility_claim_does_not_block_the_checkout(
    self,
  ) -> None:
    """An unrecognized claim still reaches a completed order.

    Given a checkout created with a context.eligibility claim that names a
    benefit no business offers,
    When the checkout is driven through fulfillment selection and completion,
    Then the create is not refused and the completion returns an order.
    """
    # `create_checkout_session` takes both of these, so the claim and the
    # buyer go on the create through the shared helper rather than a hand
    # built POST. The buyer is not load bearing for the OUTCOME:
    # `complete_checkout_session` calls `ensure_buyer`, so a business that
    # needs buyer details completes either way. What it changes is the
    # request sequence, and that does matter here: with the buyer on the
    # create, exactly one full replacement PUT reaches the business before
    # Complete Checkout instead of two, and every extra PUT is another body
    # that has to carry `context` for the claim to survive.
    created = self.create_checkout_session(
      buyer=self.DEFAULT_BUYER,
      context={"eligibility": [_UNRECOGNIZED_CLAIM]},
    )
    checkout_id = created["id"]

    # Nothing asserts that the create echoed the claim back. `context` is not
    # a required member of the Checkout response, and an unrecognized value
    # MUST be ignored without error, so a business that drops the claim from
    # the response has still not blocked anything and conforms. A business
    # that blocks at the create is caught by the refusal itself: over HTTP
    # `create_checkout_session` reports the status it was given, and an
    # in-band refusal fails too, though on the missing id rather than on a
    # named conformance failure.

    # complete_checkout_session gets the checkout ready, completes it, polls
    # out an accepted `complete_in_progress`, and fails with the status and
    # error messages of the business itself when no order is placed (#138).
    # That failure is exactly the one this test looks for, a business that
    # accepted the create and then would not complete, so there is no
    # assertion to add after it.
    self.complete_checkout_session(
      checkout_id, context={"eligibility": [_UNRECOGNIZED_CLAIM]}
    )


@requires_capability(_CHECKOUT_CAPABILITY)
class UnverifiedEligibilityClaimTest(ShoppingIntegrationTestBase):
  """An accepted claim the business cannot verify stops the completion."""

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0047",  # accepted claims resolved before completing
    "REQ-SHOPPING-CHECKOUT-0051",  # an unverified one results in an error
    "REQ-SHOPPING-CHECKOUT-0052",  # no completion with an unresolved claim
    "REQ-SHOPPING-CHECKOUT-0053",  # eligibility_invalid, severity recoverable
  )
  def test_unverified_eligibility_claim_stops_the_completion(self) -> None:
    """A claim that fails verification is reported and no order is placed.

    Given a checkout with a claim the business accepts and that nothing this
    test sends can prove,
    When Complete Checkout is called with the claim still in place,
    Then the checkout does not complete and `messages` carries a recoverable
    `eligibility_invalid` error.
    """
    claim = self.require_trigger("unverifiable_eligibility_claim")
    context = {"eligibility": [claim]}
    checkout_data = self.create_checkout_session(
      buyer=self.DEFAULT_BUYER, context=context
    )
    if any(
      message.get("code") == "eligibility_not_accepted"
      for message in checkout_data.get("messages") or []
    ):
      self.skip_no_trigger(
        "an unverifiable_eligibility_claim the business accepts (it answered "
        f"{claim!r} with eligibility_not_accepted)"
      )
    checkout_id = checkout_data["id"]
    # A PUT without `context` would rescind the claim, see `ensure_buyer`.
    checkout_data = self.ensure_fulfillment_ready(checkout_id, context=context)
    self.ensure_buyer(checkout_data, context=context)
    response = self.attempt_complete_checkout(checkout_id)
    # Business outcomes, errors included, are HTTP 200 (checkout/rest.md).
    self.assert_response_status(response, 200)
    body = self.settle_completion(checkout_id, response.json())

    self.assertNotEqual(
      body.get("status"),
      "completed",
      f"the business completed the checkout with {claim!r} unverified",
    )
    errors = error_messages(body)
    invalid = [m for m in errors if m.get("code") == "eligibility_invalid"]
    self.assertTrue(
      invalid,
      f"Complete Checkout returned status {body.get('status')!r} without an "
      f"eligibility_invalid error; the business reported:\n"
      f"{describe_messages(errors)}",
    )
    for message in invalid:
      self.assertEqual(
        message.get("severity"),
        "recoverable",
        f"an eligibility_invalid error must be recoverable: {message}",
      )


if __name__ == "__main__":
  absltest.main()
