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

"""Conformance test for eligibility claims that a business does not recognize.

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

import re
from typing import Any

from absl.testing import absltest
from framework.decorators import requires_capability
from framework.decorators import spec_assert
from shopping.base import (
  ShoppingIntegrationTestBase,
  describe_messages,
  rfc9535_jsonpath_problems,
)

_CHECKOUT_CAPABILITY = "dev.ucp.shopping.checkout"

# A reverse domain name under the documentation domain, naming a benefit no
# business offers, so no business can recognize it.
_UNRECOGNIZED_CLAIM = "com.example.ucp_conformance_unknown_benefit"

_ACTION_PATH_PREFIX_RE = re.compile(
  r"""
  ^(?:\$\.actions|\$\['actions'\]|\$\["actions"\])
  (?:
    \.([A-Za-z_][A-Za-z0-9_]*)
    |\['([^'\\]+)'\]
    |\["([^"\\]+)"\]
  )
  (?P<selector>\[.*\])\Z
  """,
  re.VERBOSE,
)
_ACTION_INDEX_RE = re.compile(r"^\[(-?\d+)\]\Z")
_ACTION_ID_FILTER_RE = re.compile(
  r"""
  ^\[\?\s*(?:\(\s*)?
  (?:
    @\.id\s*==\s*(['"])([^'"]+)\1
    |(['"])([^'"]+)\3\s*==\s*@\.id
  )
  (?:\s*\))?\s*\]\Z
  """,
  re.VERBOSE,
)


def _selects_exact_action_occurrence(path: str, body: dict[str, Any]) -> bool:
  """Return whether `path` selects exactly one Action occurrence in `body`."""
  if rfc9535_jsonpath_problems(path, body):
    return False
  match = _ACTION_PATH_PREFIX_RE.match(path)
  if not match:
    return False
  action_type = match.group(1) or match.group(2) or match.group(3)
  actions = body.get("actions")
  if not isinstance(actions, dict) or action_type not in actions:
    return False
  instances = actions[action_type]
  if not isinstance(instances, list) or not instances:
    return False
  selector = match.group("selector")
  idx_match = _ACTION_INDEX_RE.match(selector)
  if idx_match:
    index = int(idx_match.group(1))
    return -len(instances) <= index < len(instances)
  id_match = _ACTION_ID_FILTER_RE.match(selector)
  if id_match:
    target_id = id_match.group(2) or id_match.group(4)
    hits = [
      item
      for item in instances
      if isinstance(item, dict) and item.get("id") == target_id
    ]
    return len(hits) == 1
  return False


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

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0023",  # blocked Complete returns incomplete + error
    "REQ-SHOPPING-CHECKOUT-0054",  # error path selects exact Action occurrence
  )
  def test_action_blocking_completion_returns_incomplete_with_action_path(
    self,
  ) -> None:
    """An Action blocking completion returns incomplete and an Action path.

    Given a checkout carrying an outstanding Action for `action_item_sku`,
    When Complete Checkout is rejected because of that Action,
    Then the response is HTTP 200 with `status: incomplete`, no `order`, and
    a recoverable error Message whose `path` selects that exact Action
    occurrence.
    """
    action_sku = self.require_trigger("action_item_sku")
    ready = self.create_checkout_session(
      item_id=action_sku,
      buyer=self.DEFAULT_BUYER,
      select_fulfillment=True,
    )
    checkout_id = ready["id"]
    if not ready.get("actions"):
      self.skip_not_exercised(
        "checkout for action_item_sku returned no actions; pass "
        "--agent_profile_url advertising the extension that declares the "
        "Action"
      )
    self.assert_outstanding_actions(
      ready, where="checkout before Complete Checkout"
    )

    response = self.attempt_complete_checkout(checkout_id)
    if 200 <= response.status_code < 300:
      try:
        candidate = response.json()
      except ValueError:
        candidate = None
      if (
        isinstance(candidate, dict)
        and (candidate.get("ucp") or {}).get("status") != "error"
        and candidate.get("status") in ("completed", "complete_in_progress")
      ):
        self.skip_not_exercised(
          "the outstanding Action for action_item_sku did not prevent "
          "Complete Checkout from being accepted"
        )

    self.assert_response_status(response, 200)
    body = self.checkout_from(response, "Complete Checkout")
    self.assertEqual(
      body.get("id"),
      checkout_id,
      "Complete Checkout returned a different checkout id",
    )
    self.assertIsNone(
      body.get("order"),
      "Action-blocked Complete Checkout must not return an order",
    )
    self.assertEqual(
      body.get("status"),
      "incomplete",
      "Action-blocked Complete Checkout must return status 'incomplete', "
      f"got {body.get('status')!r}",
    )
    self.assert_outstanding_actions(
      body, where="Action-blocked Complete Checkout"
    )
    recoverable_errors = [
      m
      for m in (body.get("messages") or [])
      if isinstance(m, dict)
      and m.get("type") == "error"
      and m.get("severity") == "recoverable"
    ]
    self.assertTrue(
      recoverable_errors,
      "Action-blocked Complete Checkout must include a recoverable error "
      f"message:\n{describe_messages(body.get('messages') or [])}",
    )
    self.assertTrue(
      any(
        isinstance(m.get("path"), str)
        and _selects_exact_action_occurrence(m["path"], body)
        for m in recoverable_errors
      ),
      "No recoverable error message path selects an exact Action occurrence "
      f"in actions:\n{describe_messages(recoverable_errors)}",
    )


if __name__ == "__main__":
  absltest.main()
