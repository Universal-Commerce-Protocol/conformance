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

"""Both halves of the eligibility test can actually fail.

REQ-SHOPPING-CHECKOUT-0048 forbids a business from blocking a checkout over an
eligibility claim it does not recognize. A business can block at either end, so
both ends need a posture here that fails.

The completion half is only live if the claim is still on the checkout when
Complete Checkout runs. Update Checkout replaces the whole resource, so on a
full-replacement server the PUT that `ensure_fulfillment_ready` sends rescinds
the claim unless the body carries it, and the completion then succeeds for a
reason that has nothing to do with eligibility. The store below blocks a
completion while a claim is stored, so driving the real test method against it
has to fail. Flip the carry-over off and it passes, which is the shape of the
defect.

The create half is covered by a business that refuses Create Checkout when the
claim is sent, over HTTP and in band. What is NOT a failure is a business that
accepts the create and does not echo `context` back: `context` is not a
required member of the Checkout response and an unrecognized value MUST be
ignored without error, so that business conforms and the case below says so.
"""

import unittest
from typing import Any

from framework.outcomes import NO_TRIGGER, NOT_EXERCISED
from shopping import base
from shopping.checkout import eligibility_test
from tests import strict_store


class _ClaimBlockingStore(strict_store.StrictStore):
  """Refuses the completion while an eligibility claim is on the checkout."""

  def _complete(self, checkout, body):
    if (checkout.get("context") or {}).get("eligibility"):
      checkout["status"] = "incomplete"
      checkout["messages"] = [
        strict_store._error(
          "eligibility_invalid",
          "$.context.eligibility",
          "This benefit cannot be verified.",
        )
      ]
      return strict_store.httpx.Response(200, json=self._view(checkout))
    return super()._complete(checkout, body)


class _BuyerRequiringStore(strict_store.StrictStore):
  """Refuses the completion unless the checkout carries buyer details.

  The posture the review named: a merchant that needs buyer details before
  completing. On current main it does NOT produce the false failure the review
  described, because `complete_checkout_session` calls `ensure_buyer` and
  supplies one, so the completion succeeds whether or not the create carried a
  buyer. What the buyer on the create changes is the number of full
  replacement PUTs that reach the business, which is what the case below
  pins.
  """

  def _complete(self, checkout, body):
    if not checkout.get("buyer"):
      checkout["status"] = "incomplete"
      checkout["messages"] = [
        strict_store._error(
          "missing_parameter",
          "$.buyer",
          "Buyer details are required before completing.",
        )
      ]
      return strict_store.httpx.Response(200, json=self._view(checkout))
    return super()._complete(checkout, body)


class _SilentlyBlockingStore(strict_store.StrictStore):
  """Stores the claim, never echoes it back, and blocks the completion on it.

  The posture that shows whether the completion half really is live. This
  business violates REQ-SHOPPING-CHECKOUT-0048, since it blocks a checkout
  over a claim it cannot recognize, and it is entitled not to echo `context`,
  so the claim is invisible on the wire while still governing its behavior.
  Nothing may let it pass.
  """

  def _complete(self, checkout, body):
    if (checkout.get("context") or {}).get("eligibility"):
      checkout["status"] = "incomplete"
      checkout["messages"] = [
        strict_store._error(
          "eligibility_invalid",
          "$.context.eligibility",
          "This benefit cannot be verified.",
        )
      ]
      return strict_store.httpx.Response(200, json=self._view(checkout))
    return super()._complete(checkout, body)

  @staticmethod
  def _view(checkout):
    view = strict_store.StrictStore._view(checkout)
    view.pop("context", None)
    return view


class _SilentlyBlockingHiddenBuyerStore(_SilentlyBlockingStore):
  """The silent blocker, which also declines to echo `buyer`.

  `buyer` is exactly as optional as `context` in the Checkout response: the
  `required` list in `shopping/checkout.json` is ucp, id, line_items, status,
  currency, totals and links, and neither member is on it. So the argument
  that a business may drop an unrecognized claim from the response applies
  one member over, and a business that echoes no buyer is conformant.

  It matters because `ensure_buyer` only sends its PUT when the checkout it
  reads back has no buyer email. Against a business that echoes the buyer the
  claim sees one update; against this one it sees two, and the second is built
  from a response that carries neither member. That second PUT is the one that
  can rescind the claim without any test noticing.
  """

  @staticmethod
  def _view(checkout):
    view = _SilentlyBlockingStore._view(checkout)
    view.pop("buyer", None)
    return view


class _ContextDroppingStore(strict_store.StrictStore):
  """Accepts the create and does not echo `context` back.

  A conforming business, not a failing one. `context` is absent from the
  Checkout response `required` list in `shopping/checkout.json`, and
  `common/types/context.json` says businesses "MUST ignore unrecognized values
  without error", so dropping an unrecognized claim from the response is
  allowed. The checkout still reaches an order, which is the whole of what
  REQ-SHOPPING-CHECKOUT-0048 asks, so this store MUST pass.

  It ignores the member on the update as well as the create, because a
  business that does not understand `context` does not start understanding it
  on a PUT. Dropping it on the create alone would be a business that rejects
  the claim once and then stores the same claim when the platform sends it
  again.
  """

  def __init__(self, **kwargs):
    super().__init__(**kwargs)
    # Every `context` this business held after a write. Checked by the case,
    # because Update Checkout is a full replacement: a store that kept the
    # claim on the create and dropped it on the update would end with no
    # `context` either, and an assertion on the end state alone cannot tell
    # the two apart.
    self.contexts_held: list[Any] = []

  def _note(self) -> None:
    for checkout in self.checkouts.values():
      self.contexts_held.append(checkout.get("context"))

  def _create(self, body):
    stripped = dict(body)
    stripped.pop("context", None)
    response = super()._create(stripped)
    self._note()
    return response

  def _update(self, checkout, body):
    stripped = dict(body)
    stripped.pop("context", None)
    response = super()._update(checkout, stripped)
    self._note()
    return response


class _CreateRefusingStore(strict_store.StrictStore):
  """Refuses Create Checkout outright when an eligibility claim is sent.

  The posture REQ-SHOPPING-CHECKOUT-0048 forbids, at the create end: the claim
  cannot be recognized, so it MUST NOT block the checkout, and this business
  blocks it before a checkout exists.
  """

  def _create(self, body):
    if (body.get("context") or {}).get("eligibility"):
      return strict_store.httpx.Response(
        400,
        json={
          "ucp": {"version": "2026-08-25", "status": "error"},
          "messages": [
            strict_store._error(
              "eligibility_not_accepted",
              "$.context.eligibility",
              "This benefit is not offered.",
            )
          ],
        },
      )
    return super()._create(body)


class _InBandCreateRefusingStore(strict_store.StrictStore):
  """Refuses the create in band: HTTP 200 carrying `ucp.status` error.

  The same blocked checkout as `_CreateRefusingStore`, by the other mechanism
  the specification allows for errors. It gets a posture of its own because the
  suite does not report the two alike; the case below records which.
  """

  def _create(self, body):
    if (body.get("context") or {}).get("eligibility"):
      refusal = self._error_response(
        "eligibility_not_accepted",
        "$.context.eligibility",
        "This benefit is not offered.",
      )
      self.refused_with = refusal.status_code
      return refusal
    return super()._create(body)


def _assert_hides(case, store, *members: str) -> None:
  """Fail unless `store` really withheld each named member.

  A posture that quietly stopped hiding what it exists to hide would leave
  its case passing for the wrong reason, since these businesses fail the test
  on their refusal either way. This reads the view the store serves, so the
  case asserts the posture instead of assuming it.
  """
  checkouts = list(store.checkouts.values())
  case.assertTrue(
    checkouts, "the store recorded no checkout, so this case drove nothing"
  )
  served = store._view(checkouts[0])
  for member in members:
    case.assertNotIn(
      member,
      served,
      f"this store echoed `{member}` after all, so the case no longer "
      f"covers a business that withholds it: {served}",
    )


def _probe(store) -> eligibility_test.CheckoutEligibilityTest:
  """Return the eligibility test wired to `store`, with no socket."""

  class Probe(eligibility_test.CheckoutEligibilityTest):
    """A CheckoutEligibilityTest driven against a scripted store."""

    def runTest(self):  # noqa: N802
      """Do nothing; the test method is invoked directly."""

  probe = Probe()
  probe.client = store.client()
  probe._shopping_service_endpoint = strict_store.ENDPOINT
  probe.conformance_config = {}
  probe.fixture_ctx = base.DynamicFixtureContext({})
  probe.COMPLETION_POLL_SECONDS = 0
  return probe


class CompletionHalfIsLiveTest(unittest.TestCase):
  """A business that blocks on the claim is caught, not passed."""

  def test_a_business_that_blocks_on_the_claim_fails_the_test(self):
    """The claim reaches Complete Checkout, so the refusal is seen.

    The message is checked, not only that something failed. Without the
    `context` carried onto the update, the claim is rescinded before Complete
    Checkout and this business completes happily, so the case stops failing
    altogether rather than failing differently; asserting only that an
    AssertionError arrived would still not say the completion half is what
    caught it.
    """
    probe = _probe(_ClaimBlockingStore())
    with self.assertRaises(AssertionError) as caught:
      probe.test_unrecognized_eligibility_claim_does_not_block_the_checkout()
    message = str(caught.exception)
    self.assertIn(
      "eligibility_invalid",
      message,
      "the test failed, but not on the completion the business refused, so "
      f"the completion half is not what caught it: {message}",
    )

  def test_a_business_that_blocks_without_echoing_the_claim_is_caught(self):
    """The completion half does not depend on the business echoing.

    A business may decline to echo `context`, so the claim this test sends
    must still be on the resource at Complete Checkout when the business kept
    it. Update Checkout is a full replacement, so the platform has to send the
    claim it set rather than whatever came back, or a business that blocks on
    a stored claim it never shows goes unnoticed.
    """
    store = _SilentlyBlockingStore()
    probe = _probe(store)
    with self.assertRaises(AssertionError) as caught:
      probe.test_unrecognized_eligibility_claim_does_not_block_the_checkout()
    message = str(caught.exception)
    self.assertIn(
      "eligibility_invalid",
      message,
      "the test failed, but not on the completion this business refused, so "
      "the completion half is not live for a business that does not echo: "
      f"{message}",
    )
    _assert_hides(self, store, "context")

  def test_a_business_that_blocks_and_echoes_no_buyer_is_caught(self):
    """The completion half survives the second update as well as the first.

    `complete_checkout_session` drives two helpers that each build a full
    replacement body, `ensure_fulfillment_ready` and `ensure_buyer`, and
    `ensure_buyer` sends its PUT whenever the checkout it read back has no
    buyer email. A business is free to echo neither `context` nor `buyer`, so
    the platform has to put the claim on that body too; otherwise the claim is
    rescinded between the fulfillment update and Complete Checkout, and a
    business that blocks on a stored claim completes happily.

    Without the claim on the second body this case does not fail differently,
    it stops failing at all, which is why the message is checked rather than
    only the type.
    """
    store = _SilentlyBlockingHiddenBuyerStore()
    probe = _probe(store)
    with self.assertRaises(AssertionError) as caught:
      probe.test_unrecognized_eligibility_claim_does_not_block_the_checkout()
    message = str(caught.exception)
    self.assertIn(
      "eligibility_invalid",
      message,
      "the test failed, but not on the completion this business refused, so "
      "the claim did not survive the update that ensure_buyer sends: "
      f"{message}",
    )
    _assert_hides(self, store, "context", "buyer")

  def test_a_business_that_needs_a_buyer_is_not_failed(self):
    """A buyer-requiring merchant is not failed by this test.

    Measured: dropping the buyer from the create does NOT fail this case,
    because `ensure_buyer` supplies one before the completion. The case is
    here because the posture has to be exercised at all, and the sequence
    case below is what makes the buyer on the create detectable.
    """
    probe = _probe(_BuyerRequiringStore())
    probe.test_unrecognized_eligibility_claim_does_not_block_the_checkout()

  def test_a_business_that_drops_the_claim_passes(self):
    """A business free to drop an unrecognized claim is not failed.

    `context` is not required in the Checkout response and an unrecognized
    value MUST be ignored without error, so accepting the create and not
    echoing the claim back is conformant. REQ-SHOPPING-CHECKOUT-0048 is about
    the checkout not being blocked, and this checkout is not blocked.

    A case that asserts a pass would pass against a store that echoed the
    claim too, so the posture is checked rather than assumed: the business
    side must have held no `context` at all.
    """
    store = _ContextDroppingStore()
    probe = _probe(store)
    probe.test_unrecognized_eligibility_claim_does_not_block_the_checkout()
    self.assertTrue(
      store.contexts_held,
      "the store recorded no write at all, so this case ran nothing",
    )
    self.assertEqual(
      [c for c in store.contexts_held if c is not None],
      [],
      "the store held `context` at some point, so this case is not "
      f"exercising a business that drops the claim: {store.contexts_held}",
    )

  def test_a_business_that_refuses_the_create_fails_the_test(self):
    """The create half still fails once the echo is not asserted.

    This is what keeps the create covered: the refusal is reported as the
    status the business actually returned, so the failure names what happened
    rather than inferring it from a missing member.
    """
    probe = _probe(_CreateRefusingStore())
    with self.assertRaises(AssertionError) as caught:
      probe.test_unrecognized_eligibility_claim_does_not_block_the_checkout()
    message = str(caught.exception)
    self.assertIn(
      "got 400",
      message,
      "the test failed, but not on the create the business refused, so the "
      f"create half is not what caught it: {message}",
    )

  def test_a_business_that_refuses_the_create_in_band_is_not_passed(self):
    """An in-band refusal is caught too, though not reported as cleanly.

    A business may refuse with HTTP 200 and `ucp.status` error rather than an
    HTTP error, and that is the same blocked checkout, so it must not pass.
    Measured, it surfaces as `KeyError: 'id'` from `create_checkout_session`,
    which reads `checkout_data["id"]` without consulting `ucp.status`, rather
    than as a named conformance failure. Either shape is accepted here: the
    case pins that the posture is not passed, and a helper that grew a clean
    assertion for it would satisfy this case just as well.
    """
    store = _InBandCreateRefusingStore()
    probe = _probe(store)
    with self.assertRaises((AssertionError, KeyError)):
      probe.test_unrecognized_eligibility_claim_does_not_block_the_checkout()
    # Accepting either exception shape means the case cannot tell this
    # posture from an HTTP refusal on its own, so the mechanism is pinned
    # here instead: the refusal really did arrive with a 2xx.
    self.assertEqual(
      getattr(store, "refused_with", None),
      200,
      "this store did not refuse in band, so the case is a duplicate of the "
      "HTTP refusal above rather than cover of the other mechanism",
    )

  def test_one_update_reaches_the_business_before_the_completion(self):
    """The buyer on the create saves a full-replacement PUT.

    `complete_checkout_session` calls `ensure_buyer`, which sends an Update
    Checkout when the checkout carries no buyer email. Every extra
    full-replacement PUT before Complete Checkout is another body that has
    to carry `context` for the claim under test to survive, so the create
    carries the buyer and the sequence stays at one update: the one
    `ensure_fulfillment_ready` sends.
    """
    store = _BuyerRequiringStore()
    probe = _probe(store)
    probe.test_unrecognized_eligibility_claim_does_not_block_the_checkout()
    updates = [r for r in store.requests if r.method == "PUT"]
    self.assertEqual(
      len(updates),
      1,
      "more than the one fulfillment update reached the business before the "
      "completion, so a buyer is being added by a later PUT: "
      f"{[(r.method, str(r.url)) for r in store.requests]}",
    )

  def test_a_business_that_ignores_the_claim_passes(self):
    """The ordinary conforming posture is not failed."""
    probe = _probe(strict_store.StrictStore())
    probe.test_unrecognized_eligibility_claim_does_not_block_the_checkout()


_ACTION_KEY = "com.example.identity.age_verification"
_ACTION_METHOD = (
  "test_action_blocking_completion_returns_incomplete_with_action_path"
)


class _ActionBlockingStore(strict_store.StrictStore):
  """Surfaces an Action on `action_sku` and blocks completion per spec."""

  def __init__(
    self,
    *,
    has_actions: bool = True,
    outcome: str = "block",
    error_path: str | None = f"$.actions['{_ACTION_KEY}'][0]",
    error_severity: str = "recoverable",
    keep_actions_on_block: bool = True,
    return_order_on_block: bool = False,
  ) -> None:
    super().__init__()
    self.has_actions = has_actions
    self.outcome = outcome
    self.error_path = error_path
    self.error_severity = error_severity
    self.keep_actions_on_block = keep_actions_on_block
    self.return_order_on_block = return_order_on_block

  def _action_map(self) -> dict[str, Any]:
    return {
      _ACTION_KEY: [
        {
          "id": "act_1",
          "config": {"verification_url": "https://store.example/verify/1"},
        }
      ]
    }

  def _create(self, body: dict[str, Any]) -> strict_store.httpx.Response:
    response = super()._create(body)
    if self.has_actions and response.status_code == 201:
      checkout = self.checkouts[response.json()["id"]]
      if checkout["line_items"][0]["item"]["id"] == "action_sku":
        checkout["actions"] = self._action_map()
        return strict_store.httpx.Response(201, json=self._view(checkout))
    return response

  def _update(
    self, checkout: dict[str, Any], body: dict[str, Any]
  ) -> strict_store.httpx.Response:
    response = super()._update(checkout, body)
    if (
      self.has_actions
      and checkout["line_items"][0]["item"]["id"] == "action_sku"
    ):
      checkout["actions"] = self._action_map()
      return strict_store.httpx.Response(200, json=self._view(checkout))
    return response

  def _complete(
    self, checkout: dict[str, Any], body: dict[str, Any]
  ) -> strict_store.httpx.Response:
    if self.outcome in ("completed", "complete_in_progress"):
      resp = super()._complete(checkout, body)
      if self.outcome == "complete_in_progress":
        data = resp.json()
        data["status"] = "complete_in_progress"
        data.pop("order", None)
        return strict_store.httpx.Response(200, json=data)
      return resp
    if self.outcome == "http_error":
      return strict_store.httpx.Response(409, json={"detail": "action pending"})
    if self.outcome == "in_band_error":
      return self._error_response(
        "eligibility_invalid",
        f"$.actions['{_ACTION_KEY}'][0]",
        "Complete verification first.",
      )
    view = self._view(checkout)
    view["status"] = "incomplete" if self.outcome == "block" else self.outcome
    if not self.keep_actions_on_block:
      view.pop("actions", None)
    if self.return_order_on_block:
      view["order"] = {"id": "ord_bad", "permalink_url": "https://s.example/o"}
    message: dict[str, Any] = {
      "type": "error",
      "code": "eligibility_invalid",
      "severity": self.error_severity,
      "content": "Complete age verification first.",
    }
    if self.error_path is not None:
      message["path"] = self.error_path
    view["messages"] = [message]
    return strict_store.httpx.Response(200, json=view)


def _action_check(
  store: strict_store.StrictStore,
  fixtures: dict[str, Any] | None = None,
):
  declared = (
    {"valid_item": {"sku": "roses"}, "action_item_sku": "action_sku"}
    if fixtures is None
    else fixtures
  )
  case = strict_store.wired(
    eligibility_test.CheckoutEligibilityTest,
    _ACTION_METHOD,
    store,
    declared,
  )
  return getattr(case, _ACTION_METHOD)


class ActionBlockingCompletionTest(unittest.TestCase):
  """Tests for REQ-SHOPPING-CHECKOUT-0023 and REQ-SHOPPING-CHECKOUT-0054."""

  def test_conforming_stores_pass(self) -> None:
    """Index and unique-ID filter paths selecting the occurrence pass."""
    for path in (
      f"$.actions['{_ACTION_KEY}'][0]",
      f'$.actions["{_ACTION_KEY}"][0]',
      f"$.actions['{_ACTION_KEY}'][?@.id == 'act_1']",
      f"$.actions['{_ACTION_KEY}'][?(@.id == 'act_1')]",
    ):
      with self.subTest(path=path):
        _action_check(_ActionBlockingStore(error_path=path))()

  def test_skips(self) -> None:
    """Missing trigger, absent actions, or non-blocking Actions skip."""
    self.assertEqual(
      strict_store.skipped(_action_check(_ActionBlockingStore(), {}))[0],
      NO_TRIGGER,
    )
    self.assertEqual(
      strict_store.skipped(
        _action_check(_ActionBlockingStore(has_actions=False))
      )[0],
      NOT_EXERCISED,
    )
    for outcome in ("completed", "complete_in_progress"):
      with self.subTest(outcome=outcome):
        self.assertEqual(
          strict_store.skipped(
            _action_check(_ActionBlockingStore(outcome=outcome))
          )[0],
          NOT_EXERCISED,
        )

  def test_faults_fail(self) -> None:
    """Every way to break 0023 or 0054 fails with a clear assertion."""
    cases = [
      ("http_error", {"outcome": "http_error"}, "200"),
      ("in_band_error", {"outcome": "in_band_error"}, "Error Response"),
      (
        "wrong_status_ready",
        {"outcome": "ready_for_complete"},
        "status 'incomplete'",
      ),
      (
        "wrong_status_escalation",
        {"outcome": "requires_escalation"},
        "status 'incomplete'",
      ),
      ("returns_order", {"return_order_on_block": True}, "order"),
      ("drops_actions", {"keep_actions_on_block": False}, ".actions"),
      (
        "wrong_severity",
        {"error_severity": "unrecoverable"},
        "recoverable error",
      ),
      (
        "buyer_input_severity",
        {"error_severity": "requires_buyer_input"},
        "recoverable error",
      ),
      ("missing_path", {"error_path": None}, "exact Action occurrence"),
      (
        "invalid_jsonpath",
        {"error_path": "$.actions["},
        "exact Action occurrence",
      ),
      (
        "points_to_actions_map",
        {"error_path": "$.actions"},
        "exact Action occurrence",
      ),
      (
        "points_to_action_array",
        {"error_path": f"$.actions['{_ACTION_KEY}']"},
        "exact Action occurrence",
      ),
      (
        "out_of_range_index",
        {"error_path": f"$.actions['{_ACTION_KEY}'][1]"},
        "exact Action occurrence",
      ),
      (
        "targets_nested_field",
        {"error_path": f"$.actions['{_ACTION_KEY}'][0].config"},
        "exact Action occurrence",
      ),
      (
        "unknown_action_id",
        {"error_path": f"$.actions['{_ACTION_KEY}'][?@.id == 'missing']"},
        "exact Action occurrence",
      ),
    ]
    for name, kwargs, expected in cases:
      with self.subTest(case=name):
        msg = strict_store.failure(
          _action_check(_ActionBlockingStore(**kwargs))
        )
        self.assertIn(expected, msg)


if __name__ == "__main__":
  unittest.main()
