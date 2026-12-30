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

"""Unit tests for the domain-agnostic payment-terms mixin and support."""

import ast
import asyncio
import copy
import json
from pathlib import Path
import tempfile
from typing import Any
import unittest
from unittest import mock

from common.payments import terms_mixin
from common.payments import terms_support
from common.payments import terms_test
from framework.decorators import requires_capability
import httpx

_REPO_ROOT = Path(__file__).resolve().parent.parent

_TERM_CHANGED_WARNING = {
  "type": "warning",
  "code": "payment_term_changed",
  "content": "Payment terms changed during update.",
}


class _LodgingTermsAgentProfileServer(terms_support.TermsAgentProfileServer):
  """Two-line lodging terms profile server overriding path and extends."""

  TERMS_PROFILE_PATH = "/profiles/lodging-agent-terms.json"
  TERMS_EXTENDS = ("dev.ucp.lodging.booking",)


def _warned_keep_put(
  session: dict[str, Any], request: httpx.Request
) -> httpx.Response:
  """Keep the current term and attach a payment_term_changed warning."""
  requested = (json.loads(request.content).get("payment") or {}).get(
    "selected_term_id"
  )
  resp = copy.deepcopy(session)
  if requested != session["payment"]["selected_term_id"]:
    resp["messages"] = [_TERM_CHANGED_WARNING]
  return httpx.Response(200, json=resp)


def _deposit_term(
  term_id: str = "term_deposit",
  amounts: tuple[int, ...] = (15000, 35000),
  due_dates: tuple[str | None, ...] = (
    "2026-12-01T12:00:00Z",
    "2027-01-15T12:00:00Z",
  ),
  schedule_types: tuple[str, ...] = ("immediate", "deferred"),
) -> dict[str, Any]:
  """Build a synthetic lodging deposit + balance payment term."""
  schedules = []
  for idx, (amount, due_at, stype) in enumerate(
    zip(amounts, due_dates, schedule_types, strict=True), start=1
  ):
    entry: dict[str, Any] = {
      "id": f"sched_{idx}",
      "amount": amount,
      "type": stype,
    }
    if due_at is not None:
      entry["due_at"] = due_at
    schedules.append(entry)
  return {"id": term_id, "schedules": schedules}


def _full_term(
  term_id: str = "term_full",
  amount: int = 50000,
  due_at: str | None = "2026-12-01T12:00:00Z",
) -> dict[str, Any]:
  """Build a synthetic pay-in-full lodging payment term."""
  schedule: dict[str, Any] = {
    "id": "sched_full",
    "amount": amount,
    "type": "immediate",
  }
  if due_at is not None:
    schedule["due_at"] = due_at
  return {"id": term_id, "schedules": [schedule]}


def _booking_session(
  *,
  status: str = "ready_for_complete",
  total: int | None = 50000,
  terms: list[dict[str, Any]] | None = None,
  omit_terms: bool = False,
  selected_term_id: str | None = "term_deposit",
  omit_selected: bool = False,
  messages: list[dict[str, Any]] | None = None,
  payment_handlers: dict[str, list[Any]] | None = None,
) -> dict[str, Any]:
  """Build a minimal lodging booking session dict with no shopping fields."""
  payment: dict[str, Any] = {}
  if not omit_terms:
    payment["terms"] = (
      [_deposit_term(), _full_term()] if terms is None else terms
    )
  if not omit_selected and selected_term_id is not None:
    payment["selected_term_id"] = selected_term_id
  session: dict[str, Any] = {
    "id": "bkg_1",
    "status": status,
    "currency": "USD",
    "totals": [{"type": "total", "amount": total}] if total is not None else [],
    "payment": payment,
    "ucp": {
      "version": "2026-08-25",
      "payment_handlers": (
        {"com.example.card": [{"id": "h1"}]}
        if payment_handlers is None
        else payment_handlers
      ),
    },
  }
  if messages is not None:
    session["messages"] = messages
  return session


def _completed_booking(**overrides: Any) -> dict[str, Any]:
  """Build a completed lodging booking response.

  payment_terms.json extends lodging booking with payment.terms and
  payment.selected_term_id only, so the booking carries no accepted_term.
  """
  body = _booking_session(status="completed", **overrides)
  body["confirmation"] = {"id": "conf_1"}
  return body


def _make_lodging_probe(
  handler,
  *,
  completed_record: dict[str, Any] | None = None,
  session_is_record: bool = True,
):
  """Create a minimal non-shopping PaymentTermsTestMixin probe."""

  @requires_capability("dev.ucp.lodging.booking")
  class LodgingBase(unittest.TestCase):
    """Minimal lodging base with zero shopping dependencies."""

    def get_headers(
      self,
      idempotency_key: str | None = None,
      request_id: str | None = None,
      custom_profile_url: str | None = None,
    ) -> dict[str, str]:
      """Return headers including the negotiated UCP-Agent profile URL."""
      headers: dict[str, str] = {}
      if custom_profile_url:
        headers["UCP-Agent"] = f'profile="{custom_profile_url}"'
      return headers

    ucp_version = "2026-08-25"

    def runTest(self):  # noqa: N802
      """Do nothing; individual test methods are invoked directly."""

  @requires_capability(terms_support.PT_CAPABILITY)
  class LodgingPaymentTermsProbe(
    terms_mixin.PaymentTermsTestMixin, LodgingBase
  ):
    """Lodging-style subclass consuming PaymentTermsTestMixin directly."""

    session_noun = "booking"
    completed_record_noun = "booking"
    completed_session_is_record = session_is_record
    terms_profile_server = _LodgingTermsAgentProfileServer

    def _create_terms_session(self, *, ready_for_complete: bool = False):
      resp = self.client.post(
        "/booking-sessions", json={"ready": ready_for_complete}
      )
      self.assertEqual(resp.status_code, 201)
      return resp.json()

    def _select_term(self, raw, term_id):
      resp = self._raw_selection_put(raw, term_id)
      self.assertEqual(resp.status_code, 200)
      return resp.json()

    def _raw_selection_put(self, raw, term_id):
      return self.client.put(
        f"/booking-sessions/{raw['id']}",
        json={"id": raw["id"], "payment": {"selected_term_id": term_id}},
      )

    def _complete_ready_session(self, ready):
      payload = (
        {"payment": {}}
        if terms_mixin.is_fully_deferred_without_handler(ready)
        else {"payment": {"instruments": [{"id": "inst_1"}]}}
      )
      resp = self.client.post(
        f"/booking-sessions/{ready['id']}/complete", json=payload
      )
      self.assertEqual(resp.status_code, 200)
      return resp.json()

    def _resolve_completed_record(self, complete_data):
      if completed_record is not None:
        return copy.deepcopy(completed_record)
      resp = self.client.get(f"/booking-sessions/{complete_data['id']}")
      self.assertEqual(resp.status_code, 200)
      return resp.json()

  probe = LodgingPaymentTermsProbe()
  client = httpx.Client(
    base_url="https://lodging.example",
    transport=httpx.MockTransport(handler),
  )
  probe.client = client
  return probe, client


def _run_lodging_test(
  test_name: str,
  *,
  create_session: dict[str, Any] | None = None,
  on_put=None,
  complete_response: dict[str, Any] | None = None,
  reread_response: dict[str, Any] | None = None,
  completed_record: dict[str, Any] | None = None,
  session_is_record: bool = True,
) -> None:
  """Run one PaymentTermsTestMixin test against a lodging MockTransport."""
  state = {
    "session": (
      _booking_session()
      if create_session is None
      else copy.deepcopy(create_session)
    )
  }
  completed = (
    _completed_booking()
    if complete_response is None
    else copy.deepcopy(complete_response)
  )

  def handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if request.method == "POST" and path == "/booking-sessions":
      return httpx.Response(201, json=state["session"])
    if request.method == "PUT" and path == "/booking-sessions/bkg_1":
      if on_put is not None:
        return on_put(state["session"], request)
      body = json.loads(request.content)
      requested = (body.get("payment") or {}).get("selected_term_id")
      terms = (state["session"].get("payment") or {}).get("terms") or []
      valid_ids = {t.get("id") for t in terms}
      if requested not in valid_ids:
        return httpx.Response(400, json={"detail": "unknown payment term"})
      updated = copy.deepcopy(state["session"])
      updated["payment"]["selected_term_id"] = requested
      state["session"] = updated
      return httpx.Response(200, json=updated)
    if request.method == "POST" and path == "/booking-sessions/bkg_1/complete":
      return httpx.Response(200, json=completed)
    if request.method == "GET" and path == "/booking-sessions/bkg_1":
      return httpx.Response(
        200, json=completed if reread_response is None else reread_response
      )
    return httpx.Response(404, json={"detail": f"unexpected {path}"})

  probe, client = _make_lodging_probe(
    handler,
    completed_record=completed_record,
    session_is_record=session_is_record,
  )
  with client:
    getattr(probe, test_name)()


class DecouplingAndDiscoveryTest(unittest.TestCase):
  """Verify zero shopping imports, safe discovery, and capability MRO."""

  def test_mixin_and_support_do_not_directly_import_shopping_or_ucp_sdk(self):
    """terms_mixin.py and terms_support.py have no shopping or SDK imports."""
    forbidden = ("shopping", "ucp_sdk")
    for rel_path in (
      "common/payments/terms_mixin.py",
      "common/payments/terms_support.py",
    ):
      source = (_REPO_ROOT / rel_path).read_text(encoding="utf-8")
      tree = ast.parse(source, filename=rel_path)
      for node in ast.walk(tree):
        if isinstance(node, ast.Import):
          for alias in node.names:
            root = alias.name.split(".")[0]
            self.assertNotIn(
              root, forbidden, f"{rel_path} imports {alias.name}"
            )
        elif isinstance(node, ast.ImportFrom) and node.module:
          root = node.module.split(".")[0]
          self.assertNotIn(root, forbidden, f"{rel_path} imports {node.module}")

  def test_mixins_are_not_unittest_testcases(self):
    """Abstract mixins are never discovered as standalone unittest suites."""
    self.assertFalse(
      issubclass(terms_mixin.PaymentTermsBaseMixin, unittest.TestCase)
    )
    self.assertFalse(
      issubclass(terms_mixin.PaymentTermsTestMixin, unittest.TestCase)
    )

  def test_shopping_payment_terms_test_preserves_test_ids_and_capabilities(
    self,
  ):
    """PaymentTermsTest keeps exact method names and both capabilities."""
    loader = unittest.TestLoader()
    discovered = set(loader.getTestCaseNames(terms_test.PaymentTermsTest))
    self.assertEqual(
      discovered,
      {
        "test_selected_term_names_an_offered_term",
        "test_term_ids_unique_within_checkout",
        "test_selected_term_schedules_sum_to_checkout_total",
        "test_selecting_each_term_recomputes_the_checkout",
        "test_unresolvable_selection_is_not_silently_substituted",
        "test_accepted_term_travels_to_the_order",
        "test_due_at_when_present_is_rfc3339",
      },
    )
    caps = getattr(terms_test.PaymentTermsTest, "_required_capabilities", set())
    self.assertIn(("dev.ucp.shopping.checkout", None), caps)
    self.assertIn((terms_support.PT_CAPABILITY, None), caps)

  def test_lodging_subclass_accumulates_capabilities_and_uses_profile_url(self):
    """Mixing PaymentTermsTestMixin keeps both caps and domain profile URL."""
    probe, client = _make_lodging_probe(lambda _: httpx.Response(404, json={}))
    client.close()
    caps = getattr(type(probe), "_required_capabilities", set())
    self.assertIn(("dev.ucp.lodging.booking", None), caps)
    self.assertIn((terms_support.PT_CAPABILITY, None), caps)
    for name in unittest.TestLoader().getTestCaseNames(type(probe)):
      method = getattr(type(probe), name)
      self.assertIn(
        (terms_support.PT_CAPABILITY, None),
        getattr(method, "_required_capabilities", set()),
      )
    headers = probe.get_headers()
    self.assertIn("/profiles/lodging-agent-terms.json", headers["UCP-Agent"])


class LodgingReuseAndMutantTest(unittest.TestCase):
  """Verify PT-001..PT-007 pass and kill mutants on a non-shopping caller."""

  ALL_MIXIN_TESTS = (
    "test_selected_term_names_an_offered_term",
    "test_term_ids_unique_within_session",
    "test_selected_term_schedules_sum_to_session_total",
    "test_selecting_each_term_recomputes_the_session",
    "test_unresolvable_selection_is_not_silently_substituted",
    "test_accepted_term_travels_to_completed_record",
    "test_due_at_when_present_is_rfc3339",
  )

  def test_all_seven_checks_pass_on_valid_lodging_server(self):
    """A conformant lodging server passes all seven PT-001..PT-007 checks."""
    for test_name in self.ALL_MIXIN_TESTS:
      with self.subTest(test=test_name):
        _run_lodging_test(test_name)

  def test_absent_terms_skips_with_domain_noun(self):
    """Absent payment.terms skips cleanly and names the domain's session."""
    with self.assertRaisesRegex(unittest.SkipTest, "driven booking"):
      _run_lodging_test(
        "test_selected_term_names_an_offered_term",
        create_session=_booking_session(omit_terms=True, omit_selected=True),
      )

  def test_pt001_kills_empty_missing_and_unresolvable_selection(self):
    """PT-001 rejects empty terms[], absent selected_term_id, and bad id."""
    cases = (
      ("empty_terms", _booking_session(terms=[])),
      ("missing_selected", _booking_session(omit_selected=True)),
      ("unknown_selected", _booking_session(selected_term_id="no_such_term")),
    )
    for label, session in cases:
      with (
        self.subTest(case=label),
        self.assertRaises(AssertionError),
      ):
        _run_lodging_test(
          "test_selected_term_names_an_offered_term", create_session=session
        )

  def test_pt002_kills_duplicate_term_ids(self):
    """PT-002 fails when two offered terms share the same id."""
    dup = _booking_session(
      terms=[_deposit_term(term_id="dup"), _full_term(term_id="dup")],
      selected_term_id="dup",
    )
    with self.assertRaisesRegex(AssertionError, "unique within the booking"):
      _run_lodging_test(
        "test_term_ids_unique_within_session", create_session=dup
      )

  def test_pt003_kills_sum_mismatch_missing_total_and_bool_amount(self):
    """PT-003 fails on sum mismatch, missing total, or boolean amount."""
    cases = (
      ("sum_mismatch", _booking_session(total=50001)),
      ("missing_total", _booking_session(total=None)),
      (
        "bool_amount",
        _booking_session(
          terms=[_full_term(term_id="term_bool", amount=True)],  # type: ignore[arg-type]
          selected_term_id="term_bool",
          total=1,
        ),
      ),
    )
    for label, session in cases:
      with (
        self.subTest(case=label),
        self.assertRaises(AssertionError),
      ):
        _run_lodging_test(
          "test_selected_term_schedules_sum_to_session_total",
          create_session=session,
        )

  def test_pt004_kills_silent_substitution_and_accepts_warned_substitution(
    self,
  ):
    """PT-004 fails on silent switch and passes with payment_term_changed."""

    def silent_keep(session, _request):
      return httpx.Response(200, json=session)

    with self.assertRaisesRegex(AssertionError, "payment_term_changed"):
      _run_lodging_test(
        "test_selecting_each_term_recomputes_the_session", on_put=silent_keep
      )

    _run_lodging_test(
      "test_selecting_each_term_recomputes_the_session", on_put=_warned_keep_put
    )

  def test_pt005_kills_silent_unresolvable_and_accepts_warning_or_in_band_error(
    self,
  ):
    """PT-005 rejects silent fallback and accepts warned or in-band refusal."""

    def silent_fallback(session, _request):
      return httpx.Response(200, json=session)

    with self.assertRaisesRegex(AssertionError, "silent substitution"):
      _run_lodging_test(
        "test_unresolvable_selection_is_not_silently_substituted",
        on_put=silent_fallback,
      )

    _run_lodging_test(
      "test_unresolvable_selection_is_not_silently_substituted",
      on_put=_warned_keep_put,
    )

    def in_band_refusal(session, request):
      requested = (json.loads(request.content).get("payment") or {}).get(
        "selected_term_id"
      )
      resp = copy.deepcopy(session)
      if requested != session["payment"]["selected_term_id"]:
        resp["messages"] = [
          {"type": "error", "code": "invalid_term", "content": "unknown term"}
        ]
      return httpx.Response(200, json=resp)

    _run_lodging_test(
      "test_unresolvable_selection_is_not_silently_substituted",
      on_put=in_band_refusal,
    )

  def _pt006(self, **kwargs: Any) -> None:
    """Run PT-006 against the lodging probe."""
    _run_lodging_test(
      "test_accepted_term_travels_to_completed_record", **kwargs
    )

  def test_pt006_kills_silent_change_on_completion(self):
    """PT-006 catches a silent term or total change in the completion."""
    rewritten = [_deposit_term(amounts=(20000, 30000)), _full_term()]
    cases = [
      (
        _completed_booking(selected_term_id="term_full"),
        "completion changed the selected term",
      ),
      (
        _completed_booking(terms=rewritten),
        "completion changed the selected term",
      ),
      (
        _completed_booking(omit_terms=True, omit_selected=True, total=60000),
        "completion changed the booking total",
      ),
    ]
    for completed, pattern in cases:
      with (
        self.subTest(pattern=pattern),
        self.assertRaisesRegex(AssertionError, pattern),
      ):
        self._pt006(complete_response=completed)

    # A warned change on completion becomes the agreed term.
    self._pt006(
      complete_response=_completed_booking(
        terms=rewritten, messages=[_TERM_CHANGED_WARNING]
      ),
      reread_response=_completed_booking(terms=rewritten),
    )

  def test_pt006_kills_silent_change_on_reread_booking(self):
    """PT-006 holds the re-read completed booking to the agreed term."""
    rewritten = [_deposit_term(amounts=(20000, 30000)), _full_term()]
    cases = [
      (
        _completed_booking(selected_term_id="term_full"),
        "re-read booking changed the term agreed at completion",
      ),
      (
        _completed_booking(terms=rewritten),
        "re-read booking changed the term agreed at completion",
      ),
      (
        _completed_booking(total=60000),
        "sum to the booking total 60000",
      ),
      (
        _completed_booking(omit_terms=True, omit_selected=True, total=60000),
        "re-read booking changed the total",
      ),
      (
        _completed_booking(omit_terms=True),
        "must not carry payment.selected_term_id",
      ),
      (_completed_booking(terms=[]), "present but empty"),
      (
        _completed_booking(omit_selected=True),
        "must carry selected_term_id",
      ),
      (_completed_booking(total=None), "must carry a 'total' totals entry"),
    ]
    for reread, pattern in cases:
      with (
        self.subTest(pattern=pattern),
        self.assertRaisesRegex(AssertionError, pattern),
      ):
        self._pt006(reread_response=reread)

    # A change the re-read reports with payment_term_changed is accepted.
    self._pt006(
      reread_response=_completed_booking(
        terms=rewritten, messages=[_TERM_CHANGED_WARNING]
      )
    )

  def test_pt006_accepts_completed_booking_without_terms(self):
    """No rule requires a completed booking to carry payment.terms."""
    bare = _completed_booking(omit_terms=True, omit_selected=True)
    self._pt006(complete_response=bare)
    self._pt006(reread_response=bare)
    # Completion omitted terms, so the re-read is held to the ready term.
    self._pt006(complete_response=bare, reread_response=_completed_booking())
    with self.assertRaisesRegex(AssertionError, "changed the term agreed"):
      self._pt006(
        complete_response=bare,
        reread_response=_completed_booking(selected_term_id="term_full"),
      )

    # A warned omission on completion narrows to the completed total.
    warned = _completed_booking(
      omit_terms=True,
      omit_selected=True,
      total=60000,
      messages=[_TERM_CHANGED_WARNING],
    )
    self._pt006(
      complete_response=warned,
      reread_response=_completed_booking(
        total=60000,
        terms=[_full_term(amount=60000)],
        selected_term_id="term_full",
      ),
    )
    with self.assertRaisesRegex(AssertionError, "changed the term agreed"):
      self._pt006(
        complete_response=warned, reread_response=_completed_booking()
      )

  def test_pt006_default_still_requires_accepted_term(self):
    """Without completed_session_is_record, PT-006 reads accepted_term."""
    self.assertFalse(
      terms_mixin.PaymentTermsTestMixin.completed_session_is_record
    )
    self.assertFalse(terms_test.PaymentTermsTest.completed_session_is_record)
    with self.assertRaisesRegex(AssertionError, "payment.accepted_term"):
      self._pt006(session_is_record=False)

    def record(term: dict[str, Any], **extra: Any) -> dict[str, Any]:
      return {
        "id": "rec_1",
        "totals": [{"type": "total", "amount": 50000}],
        "payment": {"accepted_term": term},
        **extra,
      }

    self._pt006(
      session_is_record=False, completed_record=record(_deposit_term())
    )
    with self.assertRaisesRegex(AssertionError, "preserve the agreed"):
      self._pt006(
        session_is_record=False,
        completed_record=record(_deposit_term(amounts=(20000, 30000))),
      )
    with self.assertRaisesRegex(AssertionError, "sum to the booking total"):
      self._pt006(
        session_is_record=False,
        completed_record=record(
          _deposit_term(), totals=[{"type": "total", "amount": 60000}]
        ),
      )
    # Post-completion adjustment does not fail PT-006 when accepted_term holds.
    self._pt006(
      session_is_record=False,
      completed_record=record(
        _deposit_term(),
        totals=[{"type": "total", "amount": 45000}],
        adjustments=[{"id": "adj_1", "amount": -5000}],
      ),
    )

  def test_pt007_validates_rfc3339_edge_cases(self):
    """PT-007 accepts lowercase t/z and leap seconds; rejects bad dates."""
    valid_edge = _booking_session(
      terms=[
        _deposit_term(
          due_dates=("2026-12-31t23:59:60z", "2027-01-15T12:00:00.123+02:00")
        )
      ]
    )
    _run_lodging_test(
      "test_due_at_when_present_is_rfc3339", create_session=valid_edge
    )

    for label, bad_due in (
      ("naive", "2026-12-01T12:00:00"),
      ("bad_month", "2026-13-01T12:00:00Z"),
    ):
      with (
        self.subTest(case=label),
        self.assertRaises(AssertionError),
      ):
        _run_lodging_test(
          "test_due_at_when_present_is_rfc3339",
          create_session=_booking_session(
            terms=[_full_term(term_id="term_deposit", due_at=bad_due)]
          ),
        )

    with self.assertRaises(unittest.SkipTest):
      _run_lodging_test(
        "test_due_at_when_present_is_rfc3339",
        create_session=_booking_session(
          terms=[_full_term(term_id="term_deposit", due_at=None)]
        ),
      )


class TermsAgentProfileServerTest(unittest.TestCase):
  """Verify shopping default and non-shopping profile negotiation."""

  @staticmethod
  def _get_json(app, path: str) -> dict[str, Any]:
    """Fetch JSON from a FastAPI app over ASGI without opening sockets."""

    async def _fetch():
      transport = httpx.ASGITransport(app=app)
      async with httpx.AsyncClient(
        transport=transport, base_url="http://test"
      ) as client:
        resp = await client.get(path)
        if resp.status_code != 200:
          raise AssertionError(
            f"GET {path} returned {resp.status_code}: {resp.text[:200]}"
          )
        return resp.json()

    return asyncio.run(_fetch())

  def test_default_shopping_profile_declares_checkout_and_terms(self):
    """Default TermsAgentProfileServer preserves shopping checkout + terms."""
    server = terms_support.TermsAgentProfileServer(
      port=0, webhook_port=8284, ucp_version="2026-08-25"
    )
    body = self._get_json(
      server.app, terms_support.TermsAgentProfileServer.TERMS_PROFILE_PATH
    )
    caps = body["ucp"]["capabilities"]
    self.assertIn("dev.ucp.shopping.checkout", caps)
    self.assertEqual(
      caps[terms_support.PT_CAPABILITY][0]["extends"],
      ["dev.ucp.shopping.checkout", "dev.ucp.shopping.order"],
    )

  def test_lodging_subclass_declares_lodging_extends_without_shopping(self):
    """Overriding TERMS_EXTENDS negotiates terms without injecting shopping."""
    lodging_template = {
      "ucp": {
        "version": "{ucp_version}",
        "capabilities": {
          "dev.ucp.lodging.booking": [
            {"version": "{ucp_version}", "spec": "https://ucp.dev/lodging"}
          ]
        },
      }
    }
    server = _LodgingTermsAgentProfileServer(
      port=0,
      webhook_port=8284,
      ucp_version="2026-08-25",
      profile_dict=lodging_template,
    )
    body = self._get_json(server.app, "/profiles/lodging-agent-terms.json")
    caps = body["ucp"]["capabilities"]
    self.assertNotIn("dev.ucp.shopping.checkout", caps)
    self.assertIn("dev.ucp.lodging.booking", caps)
    self.assertEqual(
      caps[terms_support.PT_CAPABILITY][0]["extends"],
      ["dev.ucp.lodging.booking"],
    )

  def test_mixin_start_agent_server_serves_lodging_template_without_shopping(
    self,
  ):
    """_start_agent_server wires a lodging template with zero shopping caps."""
    lodging_template = {
      "ucp": {
        "version": "{ucp_version}",
        "capabilities": {
          "dev.ucp.lodging.booking": [
            {"version": "{ucp_version}", "spec": "https://ucp.dev/lodging"}
          ]
        },
      }
    }
    probe, client = _make_lodging_probe(lambda _: httpx.Response(404, json={}))
    client.close()
    with tempfile.TemporaryDirectory() as tmpdir:
      template_path = Path(tmpdir) / "lodging-agent-test.json"
      template_path.write_text(json.dumps(lodging_template), encoding="utf-8")
      probe.terms_profile_template = str(template_path)
      with (
        mock.patch.object(_LodgingTermsAgentProfileServer, "start"),
        mock.patch.object(_LodgingTermsAgentProfileServer, "stop"),
      ):
        probe._start_agent_server()
      body = self._get_json(
        probe.agent_server.app, "/profiles/lodging-agent-terms.json"
      )
      caps = body["ucp"]["capabilities"]
      self.assertFalse(
        any(name.startswith("dev.ucp.shopping.") for name in caps),
        f"unexpected shopping capabilities in lodging profile: {sorted(caps)}",
      )
      self.assertIn("dev.ucp.lodging.booking", caps)
      self.assertEqual(
        caps[terms_support.PT_CAPABILITY][0]["extends"],
        ["dev.ucp.lodging.booking"],
      )

  def test_mixin_start_agent_server_refuses_non_shopping_without_template(self):
    """Non-shopping server without a template raises ValueError."""
    probe, client = _make_lodging_probe(lambda _: httpx.Response(404, json={}))
    client.close()
    probe.terms_profile_template = None
    with self.assertRaisesRegex(ValueError, "terms_profile_template"):
      probe._start_agent_server()

  def test_older_release_omits_payment_terms(self):
    """Releases before 2026-08-25 return the profile without payment.terms."""
    server = terms_support.TermsAgentProfileServer(
      port=0, webhook_port=8284, ucp_version="2026-01-11"
    )
    body = self._get_json(
      server.app, terms_support.TermsAgentProfileServer.TERMS_PROFILE_PATH
    )
    caps = body["ucp"]["capabilities"]
    self.assertNotIn(terms_support.PT_CAPABILITY, caps)


class DeferredHelperTest(unittest.TestCase):
  """Direct unit tests for is_fully_deferred_without_handler."""

  def test_deferred_without_handlers_returns_true(self):
    """Fully deferred term with empty handler map returns True."""
    session = _booking_session(
      terms=[
        _deposit_term(
          term_id="term_deferred",
          schedule_types=("deferred", "deferred"),
        )
      ],
      selected_term_id="term_deferred",
      payment_handlers={},
    )
    self.assertTrue(terms_mixin.is_fully_deferred_without_handler(session))

  def test_immediate_schedule_returns_false(self):
    """Any immediate schedule returns False even with no handlers."""
    session = _booking_session(payment_handlers={})
    self.assertFalse(terms_mixin.is_fully_deferred_without_handler(session))


if __name__ == "__main__":
  unittest.main()
