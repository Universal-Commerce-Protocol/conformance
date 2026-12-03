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

"""Offline regressions for REST checkout credential non-disclosure."""

import copy
import json
import unittest
from unittest import mock

import httpx
from shopping import base
from shopping.checkout import credential_response_test
from tests import strict_store

_METHOD = "test_checkout_responses_do_not_echo_credentials"
_SECRET = "synthetic-credential-do-not-print"
_FIXTURE = {
  "id": "instr_1",
  "handler_id": "configured-handler",
  "type": "wallet",
  "brand": "Test",
  "last_digits": "1234",
  "token": _SECRET,
}


class _CredentialStore(strict_store.StrictStore):
  """Optionally echo credentials in a selected raw REST response."""

  def __init__(self, echo_at=None, **kwargs):
    """Choose the response on which this store exposes synthetic data."""
    super().__init__(**kwargs)
    self.echo_at = echo_at
    self.after_complete = False

  def handle(self, request):
    """Answer normally, optionally injecting a credential into the raw body."""
    response = super().handle(request)
    is_complete = request.url.path.endswith("/complete")
    is_read = request.method == "GET" and self.after_complete
    if is_complete:
      self.after_complete = True
    if (self.echo_at == "complete" and is_complete) or (
      self.echo_at in ("read", "poll") and is_read
    ):
      body = response.json()
      body["payment"] = {
        "instruments": [{"id": "instr_1", "credential": {"token": _SECRET}}]
      }
      if self.echo_at == "poll":
        body["status"] = "complete_in_progress"
        body.pop("order", None)
      return httpx.Response(response.status_code, json=body)
    return response


class CredentialResponseTest(unittest.TestCase):
  """Drive the real conformance case without a live merchant."""

  def _case(self, store):
    case = strict_store.wired(
      credential_response_test.CheckoutCredentialResponseTest, _METHOD, store
    )
    case.conformance_config["ucp_version"] = "2026-08-25"
    self.addCleanup(case.client.close)
    return case

  def _run(self, case):
    with mock.patch.object(
      base.shopping_test_data, "payment_instruments", [copy.deepcopy(_FIXTURE)]
    ):
      getattr(case, _METHOD)()

  def test_compliant_sync_and_async_businesses_pass(self):
    """Omitted payment is allowed, and async completion is polled."""
    for asynchronous in (False, True):
      with self.subTest(asynchronous=asynchronous):
        store = _CredentialStore(async_completion=asynchronous)
        case = self._case(store)
        existing_hooks = list(case.client.event_hooks["response"])
        self._run(case)
        complete = [
          r for r in store.requests if r.url.path.endswith("/complete")
        ]
        self.assertEqual(len(complete), 1)
        submitted = json.loads(complete[0].content)["payment"]["instruments"][0]
        self.assertEqual(submitted["handler_id"], _FIXTURE["handler_id"])
        self.assertEqual(submitted["credential"]["token"], _SECRET)
        self.assertEqual(submitted["type"], "wallet")
        after_complete = store.requests.index(complete[0]) + 1
        reads = [
          r for r in store.requests[after_complete:] if r.method == "GET"
        ]
        self.assertEqual(len(reads), 2 if asynchronous else 1)
        self.assertEqual(case.client.event_hooks["response"], existing_hooks)

  def test_echo_fails_on_complete_read_and_intermediate_poll(self):
    """An echo is rejected before a later compliant response can hide it."""
    for where in ("complete", "read", "poll"):
      with self.subTest(where=where):
        store = _CredentialStore(
          echo_at=where, async_completion=where == "poll"
        )
        case = self._case(store)
        existing_hooks = list(case.client.event_hooks["response"])
        message = strict_store.failure(self._run, case)
        self.assertIn("payment.instruments[0].credential", message)
        self.assertNotIn(_SECRET, message)
        self.assertEqual(case.client.event_hooks["response"], existing_hooks)

  def test_older_release_skips_before_sending_any_request(self):
    """Only the release whose rule was verified, and later, is exercised."""
    store = _CredentialStore()
    case = self._case(store)
    case.conformance_config["ucp_version"] = "2026-04-08"
    with self.assertRaisesRegex(unittest.SkipTest, "not applicable:"):
      self._run(case)
    self.assertEqual(store.requests, [])

  def _inspect(self, body, *, status=200):
    case = credential_response_test.CheckoutCredentialResponseTest(_METHOD)
    response = httpx.Response(
      status,
      json=body,
      request=httpx.Request(
        "POST", "https://store.example/checkout-sessions/chk/complete"
      ),
    )
    case._assert_no_credentials(response)

  def test_absent_null_and_descriptive_credentials_are_allowed(self):
    """A schema describing an input credential is not an echoed credential."""
    for body in (
      {},
      {"payment": None},
      {"payment": {}},
      {"payment": {"instruments": []}},
      {"payment": {"instruments": [{"id": "instr_1"}]}},
      {"payment": {"instruments": [{"id": "instr_1", "credential": None}]}},
      {
        "payment": {
          "instruments": [
            {
              "id": "instr_1",
              "display": {"description": "credential"},
              "request_constraints": {
                "properties": {"credential": {"type": "object"}}
              },
            }
          ]
        }
      },
      {"metadata": {"credential": {"description": "not a payment instrument"}}},
    ):
      with self.subTest(body=body):
        self._inspect(body)

  def test_non_null_credentials_fail_without_printing_the_value(self):
    """Even empty data is prohibited; checks include every instrument."""
    for credential in ({"token": _SECRET}, {}, "", False, 0, []):
      body = {
        "payment": {
          "instruments": [
            {"id": "safe"},
            {"id": "unsafe", "credential": credential},
          ]
        }
      }
      message = strict_store.failure(self._inspect, body)
      self.assertIn("payment.instruments[1].credential", message)
      self.assertNotIn(_SECRET, message)
      self.assertNotIn(repr(body), message)

  def test_malformed_response_fails_without_dumping_its_body(self):
    """Bad response shapes cannot silently bypass the raw-response check."""
    for body in (
      [_SECRET],
      {"payment": _SECRET},
      {"payment": {"instruments": _SECRET}},
      {"payment": {"instruments": [_SECRET]}},
    ):
      message = strict_store.failure(self._inspect, body)
      self.assertNotIn(_SECRET, message)

  def test_http_failure_does_not_dump_the_body(self):
    """An unsuccessful response gives status-only failure context."""
    message = strict_store.failure(
      self._inspect, {"error": _SECRET}, status=500
    )
    self.assertIn("HTTP 500", message)
    self.assertNotIn(_SECRET, message)


if __name__ == "__main__":
  unittest.main()
