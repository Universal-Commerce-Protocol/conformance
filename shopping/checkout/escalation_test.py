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

"""Conformance test for what a requires_escalation checkout must carry.

checkout/index.md says a business MUST provide `continue_url` when returning
`status` = `requires_escalation`, MUST include at least one message with
`severity` of `requires_buyer_input` or `requires_buyer_review` when it does,
and that `continue_url` MUST be an absolute HTTPS URL. No test cites any of
these today.

The test drives a checkout that is not ready to complete, with no buyer and no
fulfillment selection, and then calls Complete Checkout on it anyway. Those
are the two places a business is most likely to escalate. Every checkout body
it gets back is checked, and the rules apply to any that reports
`requires_escalation`.

Deliberately not asserted: what Complete Checkout must do when the checkout is
not `ready_for_complete`. The specification says Complete "places the order
from `ready_for_complete`" and that any other status it returns keeps its
lifecycle meaning, but no keyword says the call must be refused, so a refusal,
an `incomplete` checkout and an escalation are all accepted here. A business
that never escalates on this path skips the test rather than failing it.
"""

from typing import Any

from absl.testing import absltest
from framework.decorators import partly, requires_capability, spec_assert
from shopping.base import (
  ShoppingIntegrationTestBase,
  absolute_https_url_problems,
  get_valid_payment_payload,
)

_CHECKOUT_CAPABILITY = "dev.ucp.shopping.checkout"

_ESCALATION_SEVERITIES = frozenset(
  {"requires_buyer_input", "requires_buyer_review"}
)


@requires_capability(_CHECKOUT_CAPABILITY)
class CheckoutEscalationTest(ShoppingIntegrationTestBase):
  """A requires_escalation checkout hands the buyer off correctly."""

  def _checkout_bodies(self, response) -> list[dict[str, Any]]:
    """Return the body if it is a checkout, else nothing."""
    if response.status_code >= 300:
      return []
    try:
      body = response.json()
    except ValueError:
      return []
    return [body] if isinstance(body, dict) and "status" in body else []

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0091",  # MUST provide continue_url on escalation
    "REQ-SHOPPING-CHECKOUT-0107",  # same rule, Business guidelines
    "REQ-SHOPPING-CHECKOUT-0108",  # MUST carry a requires_buyer_* message
    partly(
      "REQ-SHOPPING-CHECKOUT-0094",  # continue_url MUST be absolute HTTPS
      "checked only on requires_escalation responses",
    ),
  )
  def test_requires_escalation_carries_continue_url_and_buyer_message(
    self,
  ) -> None:
    """An escalated checkout carries a handoff URL and the reason for it.

    Given a checkout created with no buyer and no fulfillment selection,
    When it is read, completed before it is ready, and read again,
    Then every response reporting 'requires_escalation' carries an absolute
    HTTPS continue_url and a message with severity 'requires_buyer_input' or
    'requires_buyer_review'.
    """
    created = self.create_checkout_session(select_fulfillment=False)
    checkout_id = created["id"]
    url = self.get_shopping_url(f"/checkout-sessions/{checkout_id}")

    observed: list[tuple[str, dict[str, Any]]] = [("create", created)]
    observed += [
      ("get", b)
      for b in self._checkout_bodies(
        self.client.get(url, headers=self.get_headers())
      )
    ]
    observed += [
      ("complete", b)
      for b in self._checkout_bodies(
        self.client.post(
          f"{url}/complete",
          json=get_valid_payment_payload(),
          headers=self.get_headers(),
        )
      )
    ]
    observed += [
      ("get after complete", b)
      for b in self._checkout_bodies(
        self.client.get(url, headers=self.get_headers())
      )
    ]

    escalated = [
      (step, body)
      for step, body in observed
      if body.get("status") == "requires_escalation"
    ]
    if not escalated:
      self.skip_not_exercised(
        "the business did not return requires_escalation on this path "
        f"(statuses seen: {[(s, b.get('status')) for s, b in observed]})"
      )

    local_http = self.reached_over_local_http()
    unchecked_local_urls: list[str] = []
    subtest_failed = False
    for step, body in escalated:
      with self.subTest(step=step):
        try:
          continue_url = body.get("continue_url")
          self.assertTrue(
            continue_url,
            f"{step} returned requires_escalation without continue_url",
          )
          where = f"{step} continue_url"
          self.assert_no_problems(
            absolute_https_url_problems(
              continue_url, where=where, local_http_ok=local_http
            ),
            f"{step} returned continue_url {continue_url!r}, which is not an "
            "absolute HTTPS URL",
          )
          if absolute_https_url_problems(continue_url, where=where):
            unchecked_local_urls.append(continue_url)
          messages = body.get("messages")
          if messages is None:
            messages = []
          self.assertIsInstance(
            messages,
            list,
            f"{step} returned messages {messages!r}, which is not a list",
          )
          severities = {
            m.get("severity")
            for m in messages
            if isinstance(m, dict) and m.get("type") == "error"
          }
          self.assertTrue(
            severities & _ESCALATION_SEVERITIES,
            f"{step} returned requires_escalation with no message of severity "
            f"requires_buyer_input or requires_buyer_review: "
            f"{body.get('messages')}",
          )
        except AssertionError:
          subtest_failed = True
          raise
    if unchecked_local_urls and not subtest_failed:
      self.skip_environment(
        f"the server is reached over plain HTTP on this machine "
        f"({self.base_url}) and builds its continue_url from that address "
        f"({unchecked_local_urls[0]}), so the HTTPS the URL MUST use can't "
        "be checked: serve the server over HTTPS, or test a deployed one"
      )


if __name__ == "__main__":
  absltest.main()
