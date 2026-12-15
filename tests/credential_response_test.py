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

import io
import json
import unittest
from unittest import mock

from framework.content_digest import add_content_digest
from framework.outcomes import RecordingResult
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
    self.submitted_credential = None
    self.reads_after_complete = 0

  def _complete(self, checkout, body):
    instrument = body["payment"]["instruments"][0]
    self.submitted_credential = instrument["credential"]
    response = super()._complete(checkout, body)
    return self._with_payment(response, "complete")

  def _get(self, checkout):
    if self.submitted_credential is None:
      return super()._get(checkout)
    self.reads_after_complete += 1
    if self.async_completion and self.reads_after_complete == 1:
      # Hold the checkout in progress for one poll. The parent completes it
      # on the next GET even if this first response carried a credential.
      response = httpx.Response(200, json=self._view(checkout))
      return self._with_payment(response, "intermediate_poll")
    where = (
      "settled_poll" if checkout["status"] == "complete_in_progress" else "read"
    )
    return self._with_payment(super()._get(checkout), where)

  def _with_payment(self, response, where):
    if where != self.echo_at and where != "read":
      return response
    body = response.json()
    body["ucp"]["request_constraints"] = {
      "path": "$.payment.instruments[*]",
      "required": ["credential"],
      "properties": {
        "credential": {"properties": {"type": {"const": "token"}}}
      },
    }
    instrument = {
      "id": "instr_1",
      "handler_id": _FIXTURE["handler_id"],
      "type": _FIXTURE["type"],
      "display": {"last_digits": "1234"},
    }
    if where == self.echo_at:
      instrument["credential"] = self.submitted_credential
    body["payment"] = {"instruments": [instrument]}
    return httpx.Response(response.status_code, json=body)


class CredentialResponseTest(unittest.TestCase):
  """Drive the real conformance case without a live merchant."""

  def _case(self, store, version="2026-08-25"):
    case = strict_store.wired(
      credential_response_test.CheckoutCredentialResponseTest, _METHOD, store
    )
    case.conformance_config["ucp_version"] = version
    self.addCleanup(case.client.close)
    return case

  def setUp(self):
    """Give the real case a merchant-defined wallet and token."""
    fixture = mock.patch.object(
      base.shopping_test_data, "payment_instruments", [dict(_FIXTURE)]
    )
    fixture.start()
    self.addCleanup(fixture.stop)

  def _run(self, case):
    getattr(case, _METHOD)()

  def test_compliant_sync_and_async_businesses_pass(self):
    """Omitted payment is allowed, and async completion is polled."""
    for version, asynchronous in (
      ("2026-01-23", False),
      ("2026-04-08", False),
      ("2026-08-25", False),
      ("2026-08-25", True),
    ):
      with self.subTest(version=version, asynchronous=asynchronous):
        store = _CredentialStore(async_completion=asynchronous)
        case = self._case(store, version)
        self._run(case)
        self.assertNotIn("fulfillment", json.loads(store.requests[0].content))
        fulfillment_update = next(
          request for request in store.requests if request.method == "PUT"
        )
        update = json.loads(fulfillment_update.content)
        method = update["fulfillment"]["methods"][0]
        self.assertEqual(
          method["line_item_ids"], [update["line_items"][0]["id"]]
        )
        self.assertEqual(method["destinations"][0]["postal_code"], "94105")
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
        self.assertEqual(len(reads), 3 if asynchronous else 1)

  def test_echo_fails_on_complete_read_and_polls(self):
    """An echo is rejected before a later compliant response can hide it."""
    for where, asynchronous, expected_reads in (
      ("complete", False, 0),
      ("read", False, 1),
      ("intermediate_poll", True, 1),
      ("settled_poll", True, 2),
      ("read", True, 3),
    ):
      with self.subTest(where=where, asynchronous=asynchronous):
        store = _CredentialStore(echo_at=where, async_completion=asynchronous)
        case = self._case(store, "2026-08-25" if asynchronous else "2026-04-08")
        message = strict_store.failure(self._run, case)
        operation = (
          "Complete Checkout" if where == "complete" else "Get Checkout"
        )
        self.assertIn(
          f"{operation} exposes payment.instruments[0].credential", message
        )
        self.assertNotIn(_SECRET, message)
        self.assertEqual(store.reads_after_complete, expected_reads)

  def test_missing_payment_fixture_skips_before_sending_any_request(self):
    """A missing or blank token never falls back to a sample credential."""
    store = _CredentialStore()
    case = self._case(store)
    for rows in ([], [dict(_FIXTURE, token="")]):
      with (
        self.subTest(rows=len(rows)),
        mock.patch.object(base.shopping_test_data, "payment_instruments", rows),
        self.assertRaisesRegex(unittest.SkipTest, "instr_1"),
      ):
        self._run(case)
    self.assertEqual(store.requests, [])

  def test_declined_fixture_does_not_count_as_pass(self):
    """A valid refusal gives a categorized skip after the Get is checked."""
    store = _CredentialStore()
    case = self._case(store)
    with (
      mock.patch.object(
        base.shopping_test_data,
        "payment_instruments",
        [dict(_FIXTURE, token="fail_token")],
      ),
      self.assertRaisesRegex(unittest.SkipTest, "did not produce a completed"),
    ):
      self._run(case)
    self.assertEqual(store.reads_after_complete, 1)

  def test_checkout_still_pending_after_polling_does_not_count_as_pass(self):
    """The case respects the polling budget when there is no settlement."""
    store = _CredentialStore(async_completion=True)
    case = self._case(store)
    case.COMPLETION_POLLS = 1
    with self.assertRaisesRegex(unittest.SkipTest, "still processing"):
      self._run(case)
    self.assertEqual(store.reads_after_complete, 1)

  def test_runner_and_verbose_http_redact_request_and_echo(self):
    """Use the runner's result and real HTTP diagnostics with MockTransport."""
    case = self._case(_CredentialStore(echo_at="complete"))
    case._verbose_http = True
    case.client.event_hooks["request"] = [
      add_content_digest,
      case._note_request,
    ]
    case.client.event_hooks["response"] = [case._note_response]
    stream = io.StringIO()
    with (
      mock.patch.object(case, "setUp"),
      self.assertLogs(level="INFO") as captured,
    ):
      result = unittest.TextTestRunner(
        stream=stream, resultclass=RecordingResult
      ).run(case)
    self.assertEqual(len(result.failures), 1)
    self.assertIn(
      "Complete Checkout exposes payment.instruments[0].credential",
      stream.getvalue(),
    )
    self.assertIn("Last HTTP exchange:", stream.getvalue())
    self.assertNotIn(_SECRET, stream.getvalue())
    logs = "\n".join(captured.output)
    self.assertIn("HTTP request", logs)
    self.assertIn("HTTP response", logs)
    self.assertNotIn(_SECRET, logs)

  def _inspect(self, body, *, status=200):
    case = credential_response_test.CheckoutCredentialResponseTest(_METHOD)
    response = httpx.Response(
      status,
      json=body,
      request=httpx.Request(
        "POST", "https://store.example/checkout-sessions/chk/complete"
      ),
    )
    case._read_checkout(response)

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
              "ucp": {
                "request_constraints": {
                  "properties": {
                    "credential": {"properties": {"type": {"const": "token"}}}
                  }
                }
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
