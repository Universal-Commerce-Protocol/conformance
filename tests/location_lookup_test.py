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

"""Server-free controls for REST Location Lookup."""

from common.location import lookup_test
from framework import outcomes
import httpx
from tests.location_search_test import VERSION, LocationTestCase

LOOKUP = "dev.ucp.common.location.lookup"
UCP = {"version": VERSION, "capabilities": {LOOKUP: [{"version": VERSION}]}}
DUPLICATE = "test_duplicate_id"
AT_LIMIT = "test_at_batch_limit"
OVER_LIMIT = "test_over_batch_limit"
ONE = {"location": {"lookup_ids": ["A"]}}
BATCH = {"location": {"lookup_ids": ["A", "B", "C"], "max_lookup_ids": 2}}
NOTICE = {
  "type": "info",
  "code": "batch_limit_applied",
  "content": "Up to two IDs per request. One omitted.",
}
A = {"id": "A", "name": "Store A", "inputs": [{"id": "A", "extra": True}]}
B = {"id": "B", "name": "Store B", "inputs": [{"id": "B"}]}
C = {"id": "C", "name": "Store C", "inputs": [{"id": "C"}]}


class LocationLookupTest(LocationTestCase):
  """Check requests and outcomes with only Lookup advertised."""

  suite = lookup_test.LocationLookupTest
  operation = "lookup"
  ucp = UCP

  def _over(self, expected, **changes):
    # The first two distinct IDs are C and A. Return them in reverse order.
    body = {"ucp": UCP, "locations": [A, C], "messages": [NOTICE], **changes}
    exchange = ({"ids": ["C", "C", "A", "B"]}, httpx.Response(200, json=body))
    self._check(OVER_LIMIT, expected, exchange, config=BATCH)

  def test_duplicate_without_limit(self):
    """A repeated ID needs exactly one location with one matching input."""
    for locations in (
      [A],
      [],
      [A, A],
      [{**A, "inputs": []}],
      [{**A, "inputs": [{"id": "A"}, {"id": "A"}]}],
      [{"id": "A"}],
      [{**A, "inputs": [None]}],
      [{**A, "inputs": [{"id": "a"}]}],
    ):
      with self.subTest(locations=locations):
        body = {"ucp": UCP, "locations": locations}
        exchange = ({"ids": ["A", "A"]}, httpx.Response(200, json=body))
        expected = outcomes.PASSED if locations == [A] else outcomes.FAILED
        self._check(DUPLICATE, expected, exchange, config=ONE)

  def test_limit_after_deduplication(self):
    """Exactly N fixtures suffice at the limit and no notice is due."""
    config = {"location": {"lookup_ids": ["A", "B"], "max_lookup_ids": 2}}
    for messages in ([], [NOTICE]):
      body = {"ucp": UCP, "locations": [A, B], "messages": messages}
      expected = outcomes.FAILED if messages else outcomes.PASSED
      exchange = ({"ids": ["B", "A", "B"]}, httpx.Response(200, json=body))
      self._check(AT_LIMIT, expected, exchange, config=config)
    self._check(OVER_LIMIT, outcomes.NO_TRIGGER, config=config)

  def test_distinct_prefix(self):
    """Reject raw truncation, sorting, duplicates and incorrect correlation."""
    self._over(outcomes.PASSED)
    for locations in (
      [C],
      [A, B],
      [A, C, B],
      [A, C, C],
      [A, {**C, "inputs": [{"id": "C"}, {"id": "B"}]}],
      [{**A, "inputs": C["inputs"]}, {**C, "inputs": A["inputs"]}],
    ):
      with self.subTest(locations=locations):
        self._over(outcomes.FAILED, locations=locations)

  def test_single_id_limit(self):
    """Even a limit of one requires a successful prefix response."""
    config = {"location": {"lookup_ids": ["A", "B"], "max_lookup_ids": 1}}
    request = {"ids": ["B", "B", "A"]}
    notice = {**NOTICE, "content": "Limit one. One omitted."}
    body = {"ucp": UCP, "locations": [B], "messages": [notice]}
    success = httpx.Response(200, json=body)
    refusal = httpx.Response(400, json={"code": "request_too_large"})
    self._check(OVER_LIMIT, outcomes.PASSED, (request, success), config=config)
    self._check(OVER_LIMIT, outcomes.FAILED, (request, refusal), config=config)

  def test_batch_messages(self):
    """Require the notice and reject errors or unresolved IDs anywhere."""
    for messages in (
      [{**NOTICE, "content": {"plain": NOTICE["content"]}}],
      [],
      None,
      [None],
      [{**NOTICE, "type": "warning"}],
      [{**NOTICE, "content": "  "}],
      [{**NOTICE, "content": {"plain": ""}}],
      [{**NOTICE, "content": 2}],
      [{**NOTICE, "content_type": "html"}],
      [{**NOTICE, "path": 42}],
      [NOTICE, {"type": "info", "code": "not_found", "content": "B"}],
      [NOTICE, {"type": "error", "code": "invalid_request"}],
    ):
      with self.subTest(messages=messages):
        self._over(outcomes.FAILED, messages=messages)

  def test_success_envelope(self):
    """The response must activate Lookup at the negotiated version."""
    for changes in (
      {"status": "error"},
      {"version": "2026-04-08"},
      {"capabilities": {}},
      {"capabilities": {LOOKUP: []}},
      {"capabilities": {LOOKUP: [{"version": "2026-04-08"}]}},
    ):
      with self.subTest(changes=changes):
        self._over(outcomes.FAILED, ucp={**UCP, **changes})

  def test_triggers(self):
    """Missing or invalid fixtures skip before any request."""
    self._check(DUPLICATE, outcomes.NO_TRIGGER)
    for ids in (None, "A", [], [" "], ["A", {}], ["A", "A"]):
      config = {"location": {"lookup_ids": ids}}
      self._check(DUPLICATE, outcomes.NO_TRIGGER, config=config)
    self._check(AT_LIMIT, outcomes.NO_TRIGGER, config=ONE)
    for limit in (True, 0, -1, 1.5, "1", 2):
      config = {"location": {"lookup_ids": ["A"], "max_lookup_ids": limit}}
      self._check(AT_LIMIT, outcomes.NO_TRIGGER, config=config)

  def test_gates(self):
    """Require Lookup, a common REST endpoint and an eligible agent."""
    self._check(DUPLICATE, outcomes.CAPABILITY, advertised=False, config=ONE)
    self._check(DUPLICATE, outcomes.OTHER, rest=False, config=ONE)
    old = {**ONE, "ucp_version": "2026-04-08"}
    self._check(DUPLICATE, outcomes.ENVIRONMENT, config=old)

  def test_identity_scope(self):
    """Only a scope for Lookup should block these unauthenticated checks."""
    scopes = {"dev.ucp.common.location.search:read": {}}
    self.ucp = {
      **UCP,
      "capabilities": {
        **UCP["capabilities"],
        "dev.ucp.common.identity_linking": [
          {"version": VERSION, "config": {"scopes": scopes}}
        ],
      },
    }
    self._over(outcomes.PASSED)
    scopes[f"{LOOKUP}:read"] = {}
    self._check(DUPLICATE, outcomes.OTHER, config=ONE)
