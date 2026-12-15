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

"""Update Checkout carries `context` over, like every other optional member.

PUT replaces the whole checkout, so a member the platform leaves out is a
member it asks the business to drop. `checkout_update_payload` says it carries
over every optional field not passed explicitly, and it carries `buyer`,
`fulfillment`, `discounts` and `platform`. `context` was missing, so any test
that puts something there and then drives the checkout through
`ensure_fulfillment_ready` had it rescinded on a full-replacement server
before the completion it was testing.

WHERE THIS IS VISIBLE. Not against the 2026-04-08 reference: measured
2026-12-01, with the carry-over removed the live eligibility test still passes
there, 1 run and 0 failures, because that server does not rescind `context` on
a full replacement update. The rule it breaks is the one `checkout/rest.md`
states, so a business that does replace the whole resource loses the claim,
and these offline cases are the only place that difference can be seen.
"""

import contextlib
import json
import unittest

from shopping import base
from tests import strict_store


_CONTEXT = {"eligibility": ["com.example.ucp_conformance_unknown_benefit"]}


def _probe(store) -> base.ShoppingIntegrationTestBase:
  """Return a test instance whose requests land in `store`."""

  class Probe(base.ShoppingIntegrationTestBase):
    """A test instance wired to a scripted store."""

    def runTest(self):  # noqa: N802
      """Do nothing; the helpers are called directly."""

  probe = Probe()
  probe.client = store.client()
  probe._shopping_service_endpoint = strict_store.ENDPOINT
  probe.conformance_config = {}
  probe.fixture_ctx = base.DynamicFixtureContext({})
  probe.COMPLETION_POLL_SECONDS = 0
  return probe


class UpdatePayloadContextTest(unittest.TestCase):
  """The built body carries the context the resource had."""

  def test_context_is_carried_over(self):
    """Not passed explicitly, so it comes from the checkout."""
    store = strict_store.StrictStore()
    probe = _probe(store)
    created = probe.create_checkout_session(
      buyer=probe.DEFAULT_BUYER, context=_CONTEXT
    )
    body = probe.checkout_update_payload(_as_model(created))
    self.assertEqual(
      body.get("context"),
      _CONTEXT,
      f"the update dropped `context`, so it asks the business to rescind it: "
      f"{body}",
    )

  def test_an_explicit_context_wins(self):
    """A caller that passes one is not overridden by the resource."""
    store = strict_store.StrictStore()
    probe = _probe(store)
    created = probe.create_checkout_session(
      buyer=probe.DEFAULT_BUYER, context=_CONTEXT
    )
    other = {"eligibility": ["com.example.other"]}
    body = probe.checkout_update_payload(_as_model(created), context=other)
    self.assertEqual(body.get("context"), other, body)

  def test_a_checkout_without_context_sends_none(self):
    """Nothing is invented for a resource that has no context."""
    store = strict_store.StrictStore()
    probe = _probe(store)
    created = probe.create_checkout_session(buyer=probe.DEFAULT_BUYER)
    body = probe.checkout_update_payload(_as_model(created))
    self.assertNotIn("context", body, body)

  def test_update_checkout_session_passes_an_explicit_context(self):
    """A caller may set it, not only have it carried."""
    store = strict_store.StrictStore()
    probe = _probe(store)
    created = probe.create_checkout_session(
      buyer=probe.DEFAULT_BUYER, context=_CONTEXT
    )
    other = {"eligibility": ["com.example.other"]}
    probe.update_checkout_session(_as_model(created), context=other)
    body = [
      json.loads(r.content)
      for r in store.requests
      if r.method == "PUT" and r.content
    ][-1]
    self.assertEqual(body.get("context"), other, body)

  def test_the_store_rescinds_a_context_the_body_omits(self):
    """The control: without this posture the test above cannot fail.

    A full-replacement server drops what the body leaves out, which is the
    whole reason an update has to carry `context` over.
    """
    store = strict_store.StrictStore()
    probe = _probe(store)
    created = probe.create_checkout_session(
      buyer=probe.DEFAULT_BUYER, context=_CONTEXT
    )
    self.assertEqual(created.get("context"), _CONTEXT, created)
    bare = probe.checkout_update_payload(_as_model(created))
    bare.pop("context")
    response = probe.client.put(
      probe.get_shopping_url(f"/checkout-sessions/{created['id']}"),
      json=bare,
      headers=probe.get_headers(),
    )
    self.assertEqual(response.status_code, 200, response.text)
    self.assertNotIn(
      "context",
      response.json(),
      "the store kept a context the body omitted, so it is not a "
      "full-replacement stand-in and the carry-over test proves nothing",
    )

  def test_the_context_survives_ensure_fulfillment_ready(self):
    """The path the review named: a PUT that would rescind the claim."""
    store = strict_store.StrictStore()
    probe = _probe(store)
    created = probe.create_checkout_session(
      buyer=probe.DEFAULT_BUYER, context=_CONTEXT
    )
    probe.ensure_fulfillment_ready(created["id"])
    puts = [
      json.loads(r.content)
      for r in store.requests
      if r.method == "PUT" and r.content
    ]
    self.assertTrue(puts, "ensure_fulfillment_ready sent no PUT")
    for body in puts:
      self.assertEqual(
        body.get("context"),
        _CONTEXT,
        f"a PUT rescinded the context the create set: {body}",
      )


class _EchoesNothingOptional(strict_store.StrictStore):
  """A full-replacement business that echoes no optional member it need not.

  It drops `context`, `buyer` and the selected shipping option from every
  response. The `required` list in `shopping/checkout.json` is ucp, id,
  line_items, status, currency, totals and links, so none of the three is
  owed, and dropping them is what a conformant business may do.

  Each omission sends the platform down a different full-replacement path:
  no buyer makes `ensure_buyer` send a PUT, and no selected option makes
  `ensure_fulfillment_ready` send its own. Together they reach every update
  `complete_checkout_session` drives.
  """

  @staticmethod
  def _view(checkout):
    view = strict_store.StrictStore._view(checkout)
    view.pop("context", None)
    view.pop("buyer", None)
    for method in ((view.get("fulfillment") or {}).get("methods")) or []:
      for group in method.get("groups") or []:
        group.pop("selected_option_id", None)
    return view


class CompletionPathCarriesContextTest(unittest.TestCase):
  """Every update the completion path sends carries the stated context."""

  def test_every_update_the_completion_path_sends_carries_the_context(self):
    """`complete_checkout_session` states the context on all of its updates.

    It drives two helpers that each build a full replacement body,
    `ensure_fulfillment_ready` and `ensure_buyer`. Against a business that
    echoes none of the optional members, both send a PUT, and neither can
    recover the claim from the response. This asserts on the bodies rather
    than on the completion outcome, because a business that hides a member
    it needs reports an error about that member, and that error would mask
    the one a completion assertion was looking for.
    """
    store = _EchoesNothingOptional()
    probe = _probe(store)
    created = probe.create_checkout_session(
      buyer=probe.DEFAULT_BUYER, context=_CONTEXT
    )
    before = len([r for r in store.requests if r.method == "PUT"])
    # The refusal is expected and is not what this case asserts. A business
    # that hides the option it needs then declines to complete, and the helper
    # fails on that refusal. What is under test is the bodies it sent on the
    # way, checked below, so the outcome is deliberately not gated here.
    with contextlib.suppress(AssertionError):
      probe.complete_checkout_session(created["id"], context=_CONTEXT)
    puts = [
      json.loads(r.content)
      for r in store.requests
      if r.method == "PUT" and r.content
    ]
    self.assertGreater(
      len(puts),
      before,
      "the completion path sent no update of its own, so this case did not "
      "exercise the helpers it exists for",
    )
    for body in puts:
      self.assertEqual(
        body.get("context"),
        _CONTEXT,
        f"an update on the completion path rescinded the claim: {body}",
      )
    # The posture is asserted, not assumed. If this store quietly started
    # echoing any of the three members, the helpers would stop sending the
    # updates this case exists to inspect and it would pass for the wrong
    # reason.
    served = store._view(list(store.checkouts.values())[0])
    self.assertNotIn("context", served, served)
    self.assertNotIn("buyer", served, served)
    options = [
      group.get("selected_option_id")
      for method in ((served.get("fulfillment") or {}).get("methods")) or []
      for group in method.get("groups") or []
    ]
    self.assertNotIn(
      True,
      [o is not None for o in options],
      f"this store echoed a selected option, so the completion path no "
      f"longer sends the update this case inspects: {served}",
    )


def _as_model(created: dict):
  """Parse a create response into the Checkout model."""
  from ucp_sdk.models.schemas.shopping import checkout as checkout_model

  return checkout_model.Checkout(**created)


if __name__ == "__main__":
  unittest.main()
