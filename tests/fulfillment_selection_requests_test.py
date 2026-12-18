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

"""What the destination-selection test puts on the wire.

The method id is the business's to assign, and the scripted store here mints
one of its own, so a test that re-sent an id it had chosen would be asserting
against its own invention rather than against the method the business holds.
The 2026-04-08 reference happens to keep the id the platform proposes, which
is why this cannot be shown against the reference at all: only a store that
replaces the id makes the difference visible. This drives the real test
method against such a store and asserts on the requests it sent.
"""

import contextlib
import json
import unittest

from shopping import base
from shopping.fulfillment import selection_test
from tests import strict_store


_MINTED = "method_7f3a9c"


class _MintingStore(strict_store.StrictStore):
  """A store that replaces the proposed method id, which the reference keeps.

  It also quotes one option per country rather than a constant set, which is
  what the re-quote test needs: a server that quotes every option on every
  destination makes the assertion after the re-bind hold on the earlier quote
  alone, and the guard in the test rightly skips against one.
  """

  _BY_COUNTRY = {"US": "ground", "CA": "express"}

  def _apply_fulfillment(self, checkout, fulfillment):
    super()._apply_fulfillment(checkout, fulfillment)
    methods = (checkout.get("fulfillment") or {}).get("methods")
    if not methods:
      return
    methods[0]["id"] = _MINTED
    country = None
    for dest in methods[0].get("destinations") or []:
      country = dest.get("address_country") or country
    wanted = self._BY_COUNTRY.get(country)
    for group in methods[0].get("groups") or []:
      options = group.get("options") or []
      if wanted:
        group["options"] = [o for o in options if o["id"] == wanted]


def _dynamic(domestic_option: str, international_option: str) -> dict:
  """Return a dynamic_fulfillment pair naming those two option ids."""
  return {
    "test_fixtures": {
      "dynamic_fulfillment": {
        "domestic": {
          "destination": {
            "street_address": "1 Example Way",
            "address_locality": "Springfield",
            "postal_code": "11111",
            "address_country": "US",
          },
          "expected_option_id": domestic_option,
        },
        "international": {
          "destination": {
            "street_address": "2 Example Road",
            "address_locality": "Toronto",
            "postal_code": "M4B 1B3",
            "address_country": "CA",
          },
          "expected_option_id": international_option,
        },
      }
    }
  }


def _probe(store, fixtures=None) -> selection_test.FulfillmentSelectionTest:
  """Return the selection test wired to `store`, with no socket."""

  class Probe(selection_test.FulfillmentSelectionTest):
    """A FulfillmentSelectionTest driven against a scripted store."""

    def runTest(self):  # noqa: N802
      """Do nothing; the test method is invoked directly."""

  probe = Probe()
  probe.client = store.client()
  probe._shopping_service_endpoint = strict_store.ENDPOINT
  probe.conformance_config = {}
  probe.fixture_ctx = base.DynamicFixtureContext(fixtures or {})
  probe.COMPLETION_POLL_SECONDS = 0
  return probe


def _puts(store) -> list[dict]:
  """Return the body of every PUT the suite sent, in order."""
  return [
    json.loads(r.content)
    for r in store.requests
    if r.method == "PUT" and r.content
  ]


class SelectionRequestsTest(unittest.TestCase):
  """Every update after the first carries the id the business assigned."""

  def test_the_second_put_carries_the_minted_method_id(self):
    """And not the id the platform proposed on the first update."""
    store = _MintingStore()
    probe = _probe(store)
    # Whether this store satisfies the rule is not the subject: it reports
    # postures the reference does not, so the conformance assertions may well
    # fail against it. What is under test is the requests the suite sent, and
    # the count below is what proves both updates happened.
    with contextlib.suppress(AssertionError, unittest.SkipTest):
      probe.test_unrecognized_selected_destination_is_rejected_unchanged()

    bodies = _puts(store)
    self.assertGreaterEqual(
      len(bodies), 2, f"expected at least two PUTs, got {len(bodies)}"
    )
    ids = [
      ((b.get("fulfillment") or {}).get("methods") or [{}])[0].get("id")
      for b in bodies
    ]
    self.assertEqual(
      ids[0],
      selection_test._PROPOSED_METHOD_ID,
      f"the first update should name the method the platform introduces: {ids}",
    )
    self.assertEqual(
      ids[1],
      _MINTED,
      "every later update has to carry the id the business assigned, or it "
      f"names a method the business does not have: {ids}",
    )


class ReselectionRequestsTest(unittest.TestCase):
  """The re-quote test also carries the id the business assigned."""

  def _run(self, fixtures):
    store = _MintingStore()
    probe = _probe(store, fixtures)
    skipped = None
    try:
      probe.test_reselected_destination_is_quoted_on_its_current_content()
    except unittest.SkipTest as exc:
      skipped = str(exc)
    except AssertionError:
      pass
    return store, skipped

  def test_the_second_put_carries_the_minted_method_id(self):
    """The same rule as the rejection test, on the other update path."""
    store, skipped = self._run(_dynamic("ground", "express"))
    self.assertIsNone(skipped, f"the test skipped: {skipped}")
    bodies = _puts(store)
    self.assertGreaterEqual(
      len(bodies), 2, f"expected at least two PUTs, got {len(bodies)}"
    )
    ids = [
      ((b.get("fulfillment") or {}).get("methods") or [{}])[0].get("id")
      for b in bodies
    ]
    self.assertEqual(ids[0], selection_test._PROPOSED_METHOD_ID, ids)
    self.assertEqual(
      ids[1],
      _MINTED,
      f"the re-quote update has to carry the id the business assigned: {ids}",
    )

  def test_a_shared_option_id_skips_instead_of_asserting_nothing(self):
    """Both fixtures quoting one option makes the re-quote unprovable."""
    _, skipped = self._run(_dynamic("ground", "ground"))
    self.assertIsNotNone(
      skipped, "a fixture pair sharing the option id should skip"
    )
    self.assertIn("share the option id", skipped)


class _TwoHundredRejectionStore(strict_store.StrictStore):
  """Answers a rejected selection with 200 and an error Message.

  The 2026-04-08 reference answers 400, so the 200 branch of the rejection
  test never runs against it and nothing exercised its four assertions: an
  error Message present, one whose path selects the attempted
  `selected_destination_id`, one of those recoverable, and the returned
  `fulfillment` being the current one rather than the rejected update.
  Mutating any of the four changed no test result until this store existed.

  `posture` picks which of the four to break, so each one has a case that
  fails without it.
  """

  _PATH = "$.fulfillment.methods[0].selected_destination_id"

  def __init__(self, posture: str = "conforming", **kwargs) -> None:
    super().__init__(**kwargs)
    self.posture = posture

  def _messages_for(self) -> list[dict]:
    if self.posture == "no_message":
      return []
    path = self._PATH
    if self.posture == "wrong_path":
      path = "$.fulfillment.methods[0].groups[0].selected_option_id"
    message = strict_store._error(
      "destination_unavailable",
      path,
      "That shipping destination is not one of ours.",
    )
    if self.posture == "unrecoverable":
      message["severity"] = "unrecoverable"
    return [message]

  def _update(self, checkout, body):
    sent = ((body.get("fulfillment") or {}).get("methods") or [{}])[0]
    wanted = sent.get("selected_destination_id")
    known = {d.get("id") for d in sent.get("destinations") or []}
    if wanted and wanted not in known:
      if self.posture == "changes_the_checkout":
        # The response is impeccable and the STORED checkout moves anyway, so
        # only the read after the rejection can catch it. Without that read
        # comparing `after` with `before`, this is invisible.
        checkout["buyer"] = {"email": "someone.else@example.com"}
        current = dict(checkout)
        current["messages"] = self._messages_for()
        return strict_store.httpx.Response(200, json=self._view(current))
      # The rejection. 200, the checkout as it stands, and the Messages the
      # posture asks for. `echoes_update` instead returns the rejected
      # fulfillment, which is the defect the fourth assertion is for.
      if self.posture == "echoes_update":
        echoed = dict(checkout)
        echoed["fulfillment"] = {"methods": [dict(sent)]}
        echoed["messages"] = self._messages_for()
        return strict_store.httpx.Response(200, json=self._view(echoed))
      current = dict(checkout)
      current["messages"] = self._messages_for()
      return strict_store.httpx.Response(200, json=self._view(current))
    return super()._update(checkout, body)


class TwoHundredRejectionBranchTest(unittest.TestCase):
  """The 200 branch of the rejection test can pass, and can fail."""

  def _run(self, posture: str) -> None:
    probe = _probe(_TwoHundredRejectionStore(posture=posture))
    probe.test_unrecognized_selected_destination_is_rejected_unchanged()

  def test_a_conforming_200_rejection_passes(self):
    """A recoverable Message on the right path, and the checkout unchanged."""
    self._run("conforming")

  def test_a_200_with_no_message_fails(self):
    """Silently absorbing the unknown id is the defect this test is for."""
    with self.assertRaises(AssertionError) as caught:
      self._run("no_message")
    self.assertIn("carries no error Message", str(caught.exception))

  def test_a_200_whose_message_selects_something_else_fails(self):
    """A Message about the option tells the platform nothing about the id."""
    with self.assertRaises(AssertionError) as caught:
      self._run("wrong_path")
    self.assertIn("selects the selected_destination_id", str(caught.exception))

  def test_a_200_whose_selecting_message_is_unrecoverable_fails(self):
    """Unrecoverable would tell the platform the checkout cannot continue."""
    with self.assertRaises(AssertionError) as caught:
      self._run("unrecoverable")
    self.assertIn("recoverable", str(caught.exception))

  def test_a_200_that_returns_the_rejected_update_fails(self):
    """The returned Checkout must be the current one, not what was sent."""
    with self.assertRaises(AssertionError) as caught:
      self._run("echoes_update")
    self.assertIn("current one", str(caught.exception))


class _StaleQuoteStore(_MintingStore):
  """Accepts a re-bind and goes on quoting the option it quoted before.

  This is the defect REQ-SHOPPING-FULFILLMENT-0014 is about: the terms a
  business quotes have to follow the current content of the destination. A
  store that re-quotes correctly, which `_MintingStore` does, cannot show
  that the assertion works, so this one ignores the new content.
  """

  def _apply_fulfillment(self, checkout, fulfillment):
    before = [
      list(g.get("options") or [])
      for m in (checkout.get("fulfillment") or {}).get("methods") or []
      for g in m.get("groups") or []
    ]
    super()._apply_fulfillment(checkout, fulfillment)
    if not before or not any(before):
      return
    # Put the earlier quote back, whatever the new content asked for.
    methods = (checkout.get("fulfillment") or {}).get("methods") or []
    for m in methods:
      for i, g in enumerate(m.get("groups") or []):
        if i < len(before) and before[i]:
          g["options"] = before[i]


class RevalidationAssertionTest(unittest.TestCase):
  """The re-quote assertion can fail, against a store that does not re-quote."""

  # The reader looks under `test_fixtures`, so the wrapper is part of the shape.
  _FIXTURES = {
    "test_fixtures": {
      "dynamic_fulfillment": {
        "domestic": {
          "destination": {
            "street_address": "1 Test St",
            "address_locality": "Springfield",
            "postal_code": "11111",
            "address_country": "US",
          },
          "expected_option_id": "ground",
        },
        "international": {
          "destination": {
            "street_address": "2 Rue Test",
            "address_locality": "Montreal",
            "postal_code": "H2X 1Y4",
            "address_country": "CA",
          },
          "expected_option_id": "express",
        },
      }
    }
  }

  def test_a_store_that_re_quotes_passes(self):
    """The conforming posture, so the failure below is not the only outcome."""
    probe = _probe(_MintingStore(), fixtures=self._FIXTURES)
    probe.test_reselected_destination_is_quoted_on_its_current_content()

  def test_a_store_that_keeps_the_earlier_quote_fails(self):
    """Stale terms after a re-bind are what this test exists to catch."""
    probe = _probe(_StaleQuoteStore(), fixtures=self._FIXTURES)
    with self.assertRaises(AssertionError) as caught:
      probe.test_reselected_destination_is_quoted_on_its_current_content()
    self.assertIn("international option", str(caught.exception))


class RejectionLeavesTheCheckoutAloneTest(unittest.TestCase):
  """The read after a rejection is what catches a checkout that moved."""

  def test_a_store_that_changes_the_checkout_fails(self):
    """An impeccable rejection response, and the checkout moved anyway."""
    probe = _probe(_TwoHundredRejectionStore(posture="changes_the_checkout"))
    with self.assertRaises(AssertionError) as caught:
      probe.test_unrecognized_selected_destination_is_rejected_unchanged()
    self.assertIn("leave the Checkout unchanged", str(caught.exception))


if __name__ == "__main__":
  unittest.main()
