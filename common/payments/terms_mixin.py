# Copyright 2026 UCP Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Domain-agnostic conformance checks for payment terms (terms.md).

Extracts the cross-field invariants of ``payment.terms`` (PT-001 through
PT-007) from the shopping-bound ``PaymentTermsTest`` so any session-based
capability (such as shopping checkout or lodging booking) can reuse them
without importing ``shopping`` or SDK shopping models:

  PT-001  where ``terms`` is present it is non-empty, ``selected_term_id``
          is present and names one of ``terms[].id``
  PT-002  ``terms[].id`` are unique within the session
  PT-003  the selected term's schedule amounts sum to the session total
  PT-004  selecting a term is an update; the response either honors the
          selection or reports the change with a ``payment_term_changed``
          warning, including when the selected term is rewritten in
          place, and always keeps the sum invariant
  PT-005  a selection that does not resolve is never silently
          substituted: the business either rejects the update or reports
          a ``payment_term_changed`` warning in ``messages[]``
  PT-006  the accepted term travels unchanged to the completed record,
          and on an unadjusted record its schedule amounts sum to the
          record total; where the completed session is itself the record
          (``completed_session_is_record``), a re-read of that session
          keeps the term agreed at completion
  PT-007  ``due_at``, where a schedule carries one, is a parseable
          RFC 3339 date-time

Assertions operate on raw wire dicts (``response.json()``) rather than
parsed SDK models, so they validate the on-the-wire contract directly and
work across domains regardless of SDK model coverage.

Server-agnostic: whether a session carries terms, how many, and their
amounts are business decisions, so every assertion is relative to the
terms the business returned, and a response that resolves a selection
conflict differently from the request is accepted wherever the spec
sanctions it (the ``payment_term_changed`` warning is the designed
detection channel). The tests skip honestly when the business does not
advertise the capability or when the driven session carries no terms.

Neither mixin inherits from ``unittest.TestCase``, so test discovery never
loads them as standalone suites. Concrete domain test classes combine
``PaymentTermsTestMixin`` (for ready-to-run ``test_*`` methods) or
``PaymentTermsBaseMixin`` (to wrap ``assert_*`` with custom method names or
spec markers) with their domain's ``BaseIntegrationTest`` subclass, set
``terms_profile_server`` and ``terms_profile_template`` for non-shopping
domains so the served agent profile declares their parent capability rather
than ``shopping-agent-test.json``, and implement the five session hooks:

  - ``_create_terms_session(ready_for_complete=False)``
  - ``_select_term(raw, term_id)``
  - ``_raw_selection_put(raw, term_id)``
  - ``_complete_ready_session(ready)``
  - ``_resolve_completed_record(complete_data)``

Domains with no separate post-completion record, such as lodging booking,
set ``completed_session_is_record = True`` and have
``_resolve_completed_record`` re-read the completed session.
"""

import datetime
import re
from typing import Any
import uuid

from common.payments.terms_support import (
  PT_CAPABILITY,
  TermsAgentProfileServer,
)
from framework.base_test import FLAGS, flag_value
from framework.decorators import requires_capability
import httpx

PT_WARNING_CODE = "payment_term_changed"

# RFC 3339 date-time shape (section 5.6): full date, T, partial time with
# optional fraction, and a mandatory Z or numeric UTC offset. Lowercase
# t/z are explicitly permitted by the RFC; a missing offset is not.
# Offset minutes are constrained to 00-59 here because Python's parser
# normalizes larger values into hours instead of rejecting them; offset
# hours are left to the parser, which bounds the total offset below 24h.
_RFC3339_RE = re.compile(
  r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(\.\d+)?([Zz]|[+-]\d{2}:[0-5]\d)$"
)
_RFC3339_FRACTION_RE = re.compile(r"\.\d+")


def is_fully_deferred_without_handler(ready: dict[str, Any]) -> bool:
  """Return whether a ready session has nothing due now and offers no handler.

  terms.md, "Payment instruments and eligibility": where the selected term
  is fully deferred and no instrument is submitted, "the Platform MUST
  provide an empty payment object (``"payment": {}``) in the complete
  request", and a Business "MUST reject" an instrument that cannot fund
  the selected term.

  Returns ``True`` only when both hold on the ready session: every schedule
  of the selected term has a timing class other than ``immediate`` (the one
  class that is due at completion), and ``ucp.payment_handlers`` offers no
  handler. Every other session, including one this cannot read, returns
  ``False``.
  """
  payment = ready.get("payment")
  payment = payment if isinstance(payment, dict) else {}
  selected_id = payment.get("selected_term_id")
  terms = payment.get("terms")
  selected = [
    term
    for term in (terms if isinstance(terms, list) else [])
    if isinstance(term, dict)
    and isinstance(selected_id, str)
    and term.get("id") == selected_id
  ]
  schedules = selected[0].get("schedules") if len(selected) == 1 else None
  nothing_due_now = (
    isinstance(schedules, list)
    and bool(schedules)
    and all(
      isinstance(schedule, dict)
      and isinstance(schedule.get("type"), str)
      and bool(schedule.get("type"))
      and schedule.get("type") != "immediate"
      for schedule in schedules
    )
  )
  ucp = ready.get("ucp")
  handlers = ucp.get("payment_handlers") if isinstance(ucp, dict) else None
  no_handler_offered = isinstance(handlers, dict) and all(
    isinstance(offered, list) and not offered for offered in handlers.values()
  )
  return nothing_due_now and no_handler_offered


class PaymentTermsBaseMixin:
  """Domain-agnostic payment-terms wire helpers and PT-001..PT-007 assertions.

  Intended to be mixed into a ``BaseIntegrationTest`` subclass (which
  supplies ``unittest.TestCase`` assertions, ``skipTest``, and
  ``get_headers``). Does not set ``_required_capabilities`` at the class
  level so it never shadows the domain base class's capabilities in MRO;
  concrete test classes should carry ``@requires_capability(PT_CAPABILITY)``.
  """

  # Domain nouns used in failure and skip messages. Subclasses may override
  # these (for example, "checkout"/"order" or "booking"/"booking").
  session_noun: str = "session"
  completed_record_noun: str = "order"

  # False (default): the completed record is a separate resource that
  # projects the agreed term as payment.accepted_term (shopping order).
  # True: the completed session is itself the record and states the agreed
  # term through payment.selected_term_id and payment.terms (lodging
  # booking, which payment_terms.json extends without accepted_term).
  completed_session_is_record: bool = False

  # Profile server class and optional template path used to negotiate
  # dev.ucp.common.payment.terms. Non-shopping suites override these with a
  # TermsAgentProfileServer subclass declaring their domain's TERMS_EXTENDS.
  terms_profile_server: type[TermsAgentProfileServer] = TermsAgentProfileServer
  terms_profile_template: str | None = None

  def _start_agent_server(self) -> None:
    """Serve the agent profiles, including the one that declares terms."""
    if (
      "dev.ucp.shopping.checkout" not in self.terms_profile_server.TERMS_EXTENDS
      and self.terms_profile_template is None
    ):
      raise ValueError(
        f"{type(self).__name__} uses non-shopping terms_profile_server "
        f"{self.terms_profile_server.__name__} without setting "
        "terms_profile_template; refusing to fall back to "
        "shopping-agent-test.json"
      )
    flags = FLAGS
    kwargs: dict[str, Any] = {
      "port": flags.mock_agent_port if flags.is_parsed() else 8285,
      "webhook_port": flags.mock_webhook_port if flags.is_parsed() else 8284,
      "ucp_version": self.ucp_version,
      "webhook_base_url": flag_value("webhook_base_url"),
    }
    if self.terms_profile_template is not None:
      kwargs["profile_template_path"] = str(self.terms_profile_template)
    self.agent_server = self.terms_profile_server(**kwargs)
    self.agent_server.start()
    self.addCleanup(self.agent_server.stop)

  def _terms_profile_url(self) -> str:
    """Return the URL of the agent profile that declares terms."""
    flags = FLAGS
    port = flags.mock_agent_port if flags.is_parsed() else 8285
    return (
      f"http://localhost:{port}{self.terms_profile_server.TERMS_PROFILE_PATH}"
    )

  def get_headers(
    self,
    idempotency_key: str | None = None,
    request_id: str | None = None,
    custom_profile_url: str | None = None,
  ) -> dict[str, str]:
    """Use the agent profile that declares the payment-terms extension."""
    return super().get_headers(
      idempotency_key,
      request_id,
      custom_profile_url=custom_profile_url or self._terms_profile_url(),
    )

  # ── domain driver hooks (implemented by concrete domain subclasses) ─────
  def _create_terms_session(
    self, *, ready_for_complete: bool = False
  ) -> dict[str, Any]:
    """Create a session and return its raw wire dict.

    When ``ready_for_complete`` is True, drive the session as close to
    ``ready_for_complete`` as the domain's fixture setup allows without
    completing it.
    """
    raise NotImplementedError(
      f"{type(self).__name__} must implement _create_terms_session"
    )

  def _select_term(self, raw: dict[str, Any], term_id: str) -> dict[str, Any]:
    """Update the session to select ``term_id`` and return the updated dict."""
    raise NotImplementedError(
      f"{type(self).__name__} must implement _select_term"
    )

  def _raw_selection_put(
    self, raw: dict[str, Any], term_id: str
  ) -> httpx.Response:
    """Send a minimal selection update and return the raw httpx.Response."""
    raise NotImplementedError(
      f"{type(self).__name__} must implement _raw_selection_put"
    )

  def _complete_ready_session(self, ready: dict[str, Any]) -> dict[str, Any]:
    """Complete a ready session without extra recomputing updates."""
    raise NotImplementedError(
      f"{type(self).__name__} must implement _complete_ready_session"
    )

  def _resolve_completed_record(
    self, complete_data: dict[str, Any]
  ) -> dict[str, Any]:
    """Return the post-completion record PT-006 examines.

    By default this is the separate record carrying
    ``payment.accepted_term``. With ``completed_session_is_record`` set, it
    is a fresh read of the completed session itself (for example Get
    Booking), so PT-006 observes the persisted session rather than the
    completion response it has already checked.
    """
    raise NotImplementedError(
      f"{type(self).__name__} must implement _resolve_completed_record"
    )

  # ── shared wire helpers (raw wire dicts throughout) ─────────────────────
  def _new_terms_session(
    self, *, ready_for_complete: bool = False
  ) -> dict[str, Any]:
    """Create a session and return its raw dict; skip if it has no terms.

    Offering terms on a given session is a business decision
    (terms.md: payment terms are optional), so a business that
    advertises the capability but returns no terms for the default test
    fixture leaves nothing to assert.
    """
    raw = self._create_terms_session(ready_for_complete=ready_for_complete)
    terms = self._terms(raw)
    if terms is None:
      self.skipTest(
        "business advertises payment terms but returned none on the "
        f"driven {self.session_noun}; nothing to assert"
      )
    # An absent terms[] is a business decision; a present but empty one
    # is not allowed, so it is asserted rather than skipped.
    self.assertTrue(
      terms,
      "payment.terms is present but empty (terms.md: where terms is "
      "present it MUST contain at least one term)",
    )
    return raw

  @staticmethod
  def _terms(raw: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Return payment.terms from a raw session response, or None."""
    return (raw.get("payment") or {}).get("terms")

  @staticmethod
  def _selected_id(raw: dict[str, Any]) -> str | None:
    """Return payment.selected_term_id from a raw session response."""
    return (raw.get("payment") or {}).get("selected_term_id")

  @staticmethod
  def _total_amount(raw: dict[str, Any]) -> int | None:
    """Return the amount of the single 'total' totals entry, or None."""
    t = next(
      (t for t in (raw.get("totals") or []) if t.get("type") == "total"), None
    )
    return t.get("amount") if t else None

  @staticmethod
  def _warning_codes(
    raw: dict[str, Any], *, warning_only: bool = True
  ) -> list[str | None]:
    """Return the message codes carried by a raw response.

    By default, restrict to messages with type == 'warning'
    (message_warning.json). The checks for ``payment_term_changed`` rely on
    that: terms.md requires the change to be reported "as a
    ``payment_term_changed`` warning", so the same code on another message
    type does not report it. Pass warning_only=False for every code.
    """
    return [
      m.get("code")
      for m in (raw.get("messages") or [])
      if isinstance(m, dict)
      and (not warning_only or m.get("type") == "warning")
    ]

  @staticmethod
  def _term_shape(
    term: dict[str, Any],
  ) -> list[tuple[Any, Any, Any, Any]]:
    """Return the amounts-and-timing shape of a term, for change detection.

    Compares only what the spec names as an in-place rewrite of the term
    in effect (schedules, due dates, amounts), so a business that merely
    re-words a description is not accused of changing the term.
    """
    return [
      (s.get("id"), s.get("amount"), s.get("due_at"), s.get("type"))
      for s in (term.get("schedules") or [])
    ]

  @staticmethod
  def _canonical_due_at(value: Any) -> Any:
    """Normalize a valid RFC 3339 date-time to a UTC instant for comparison.

    Malformed values and leap seconds are left verbatim so PT-007 still owns
    syntax validation and a leap second never collapses into :59.
    """
    if not isinstance(value, str) or not _RFC3339_RE.match(value):
      return value
    if value[17:19] == "60":
      return value
    probe = value[:10] + "T" + value[11:]
    if probe[-1] in "zZ":
      probe = probe[:-1] + "+00:00"
    try:
      dt = datetime.datetime.fromisoformat(probe)
    except ValueError:
      return value
    return (
      dt.astimezone(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    )

  @classmethod
  def _order_term_shape(
    cls, term: dict[str, Any]
  ) -> list[tuple[Any, Any, Any]]:
    """Return the normative schedule shape for post-completion projection.

    Compares ordered (amount, normalized due_at, type) tuples. Schedule id is
    excluded across completion projection because payment_schedule.json marks
    id stability as SHOULD rather than MUST. Prose descriptions are excluded
    to avoid false failures on re-wording; timing stated only in description
    when due_at is omitted is not enforced here.
    """
    return [
      (s.get("amount"), cls._canonical_due_at(s.get("due_at")), s.get("type"))
      for s in (term.get("schedules") or [])
    ]

  def _schedule_sum(self, term: dict[str, Any]) -> int:
    """Sum a term's schedule amounts, asserting they are wire integers."""
    schedules = term.get("schedules") or []
    self.assertTrue(
      schedules,
      f"term '{term.get('id')}' must carry at least one schedule "
      "(payment_term.json: schedules minItems 1)",
    )
    for s in schedules:
      self.assertIsInstance(s, dict, f"schedule entry must be an object: {s!r}")
      self.assertIsInstance(
        s.get("amount"),
        int,
        f"schedule 'amount' must be an integer minor-unit value: {s}",
      )
      self.assertNotIsInstance(
        s.get("amount"),
        bool,
        f"schedule 'amount' must be an integer, not a boolean: {s}",
      )
    return sum(s["amount"] for s in schedules)

  def _selected_term(self, raw: dict[str, Any]) -> dict[str, Any]:
    """Return the term object named by selected_term_id, asserting it."""
    terms = self._terms(raw)
    selected_id = self._selected_id(raw)
    self.assertIsNotNone(
      selected_id,
      "a response carrying payment.terms must carry selected_term_id "
      "(terms.md: name one of the offered terms on every "
      "response that carries terms)",
    )
    matches = [t for t in terms if t.get("id") == selected_id]
    self.assertEqual(
      len(matches),
      1,
      f"selected_term_id '{selected_id}' must resolve to exactly one "
      f"offered term (offered ids: {[t.get('id') for t in terms]})",
    )
    return matches[0]

  def _resolve_accepted_term_baseline(
    self, ready: dict[str, Any], complete_data: dict[str, Any]
  ) -> tuple[dict[str, Any] | None, str | None, int]:
    """Return (expected_term, expected_id, expected_sum) for PT-006.

    Uses the completed session's payment.terms when present, requiring a
    payment_term_changed warning (type == "warning") if the selection or
    normative schedule shape changed from ``ready``. When completion omits
    payment.terms, selected_term_id must also be absent
    (payment_terms.json) and any change from ``ready``'s schedule sum to the
    completed session total requires a payment_term_changed warning.
    ``ready``'s selected term anchors the baseline unless completion reports a
    payment_term_changed warning, in which case exact term continuity is not
    observable and the fallback narrows to the completed session total.
    """
    noun = self.session_noun
    ready_term = self._selected_term(ready)
    ready_id = ready_term.get("id")
    ready_sum = self._schedule_sum(ready_term)
    ready_total = self._total_amount(ready)
    self.assertIsNotNone(
      ready_total,
      f"ready {noun} must carry a 'total' totals entry",
    )
    self.assertEqual(
      ready_sum,
      ready_total,
      f"precondition: ready {noun} selected term '{ready_id}' "
      f"schedule amounts must sum to the {noun} total {ready_total}",
    )

    complete_terms = self._terms(complete_data)
    complete_selected_id = self._selected_id(complete_data)
    complete_total = self._total_amount(complete_data)
    complete_warnings = self._warning_codes(complete_data)
    self.assertIsNotNone(
      complete_total,
      f"completed {noun} must carry a 'total' totals entry",
    )
    if complete_terms is not None:
      self.assertTrue(
        complete_terms,
        f"completed {noun} payment.terms is present but empty "
        "(terms.md: where terms is present it MUST contain at least one term)",
      )
      complete_term = self._selected_term(complete_data)
      complete_sum = self._schedule_sum(complete_term)
      self.assertEqual(
        complete_sum,
        complete_total,
        f"completed {noun} selected term '{complete_term.get('id')}' "
        f"schedule amounts must sum to the {noun} total {complete_total}",
      )
      id_changed = complete_term.get("id") != ready_id
      complete_shape = self._order_term_shape(complete_term)
      ready_shape = self._order_term_shape(ready_term)
      if id_changed or complete_shape != ready_shape:
        self.assertIn(
          PT_WARNING_CODE,
          complete_warnings,
          "completion changed the selected term from "
          f"'{ready_id}' ({ready_shape}) to "
          f"'{complete_term.get('id')}' ({complete_shape}) without "
          f"reporting a '{PT_WARNING_CODE}' warning (warning codes: "
          f"{complete_warnings})",
        )
      return complete_term, complete_term.get("id"), complete_sum

    self.assertIsNone(
      complete_selected_id,
      f"completed {noun} must not carry payment.selected_term_id "
      f"('{complete_selected_id}') when payment.terms is absent "
      "(payment_terms.json: present whenever terms is, absent otherwise)",
    )
    if complete_total != ready_sum:
      self.assertIn(
        PT_WARNING_CODE,
        complete_warnings,
        f"completion changed the {noun} total from "
        f"{ready_sum} to {complete_total} without reporting a "
        f"'{PT_WARNING_CODE}' warning (warning codes: "
        f"{complete_warnings})",
      )
    if PT_WARNING_CODE in complete_warnings:
      return None, None, complete_total

    return ready_term, ready_id, ready_sum

  def _assert_completed_session_keeps_term(
    self,
    record: dict[str, Any],
    expected_term: dict[str, Any] | None,
    expected_id: str | None,
    expected_sum: int,
  ) -> None:
    """Check a re-read completed session against the term agreed at completion.

    payment_terms.json defines no ``accepted_term`` for a session that is
    its own record, and no rule requires a completed session to carry
    ``payment.terms``, so an omitted ``terms`` is accepted. Where the
    re-read session carries ``terms``, the selected term's schedules sum to
    its total, and a change from the term agreed at completion is reported
    with a ``payment_term_changed`` warning, as on any other response.
    """
    noun = self.completed_record_noun
    record_total = self._total_amount(record)
    self.assertIsNotNone(
      record_total, f"the re-read {noun} must carry a 'total' totals entry"
    )
    warnings = self._warning_codes(record)
    terms = self._terms(record)
    if terms is None:
      self.assertIsNone(
        self._selected_id(record),
        f"the re-read {noun} must not carry payment.selected_term_id "
        "when payment.terms is absent "
        "(payment_terms.json: present whenever terms is, absent otherwise)",
      )
      if record_total != expected_sum:
        self.assertIn(
          PT_WARNING_CODE,
          warnings,
          f"the re-read {noun} changed the total from {expected_sum} to "
          f"{record_total} without reporting a '{PT_WARNING_CODE}' warning "
          f"(warning codes: {warnings})",
        )
      return

    self.assertTrue(
      terms,
      f"the re-read {noun} payment.terms is present but empty "
      "(terms.md: where terms is present it MUST contain at least one term)",
    )
    term = self._selected_term(record)
    term_sum = self._schedule_sum(term)
    self.assertEqual(
      term_sum,
      record_total,
      f"the re-read {noun} selected term '{term.get('id')}' schedule "
      f"amounts must sum to the {noun} total {record_total}",
    )
    if expected_term is None:
      changed = term_sum != expected_sum
      agreed: Any = expected_sum
      observed: Any = term_sum
    else:
      agreed = (expected_id, self._order_term_shape(expected_term))
      observed = (term.get("id"), self._order_term_shape(term))
      changed = observed != agreed
    if changed:
      self.assertIn(
        PT_WARNING_CODE,
        warnings,
        f"the re-read {noun} changed the term agreed at completion from "
        f"{agreed} to {observed} without reporting a '{PT_WARNING_CODE}' "
        f"warning (warning codes: {warnings})",
      )

  # ── PT-001: selected_term_id present and resolving ──────────────────────
  def assert_selected_term_names_an_offered_term(self) -> None:
    """PT-001: Every response carrying terms names one as selected.

    Given a session whose response carries payment.terms,
    When the response is examined,
    Then terms[] is non-empty and selected_term_id names exactly one of
    terms[].id (terms.md: "Where terms is present it MUST contain at least
    one term, and selected_term_id MUST name one of them").
    """
    raw = self._new_terms_session()
    self._selected_term(raw)

  # ── PT-002: terms[].id unique within the session ────────────────────────
  def assert_term_ids_unique(self) -> None:
    """PT-002: Term ids are unique within the session.

    Given a session whose response carries payment.terms,
    When the offered term ids are collected,
    Then no id appears twice (terms.md: "A Business MUST make
    terms[].id unique within a Checkout").
    """
    raw = self._new_terms_session()
    ids = [t.get("id") for t in self._terms(raw)]
    self.assertEqual(
      len(ids),
      len(set(ids)),
      f"terms[].id must be unique within the {self.session_noun}, got {ids}",
    )

  # ── PT-003: selected term's schedules sum to the session total ──────────
  def assert_selected_term_schedules_sum_to_total(self) -> None:
    """PT-003: The selected term's schedule amounts sum to the session total.

    Given a session whose response carries payment.terms,
    When the selected term's schedule amounts are summed,
    Then the sum equals the session totals[] 'total' amount
    (terms.md: "For the selected term, the Business MUST ensure
    that sum equals the checkout total").
    """
    raw = self._new_terms_session()
    selected = self._selected_term(raw)
    total = self._total_amount(raw)
    self.assertIsNotNone(
      total, f"{self.session_noun} must carry a 'total' totals entry"
    )
    self.assertEqual(
      self._schedule_sum(selected),
      total,
      f"selected term '{selected.get('id')}' schedule amounts must sum "
      f"to the {self.session_noun} total {total}",
    )

  # ── PT-004: selection is an update; response is authoritative ───────────
  def assert_selecting_each_term_recomputes_session(self) -> None:
    """PT-004: Each selection is honored or warned and keeps the sum.

    Given a session offering one or more payment terms,
    When each currently offered term is selected through Update,
    Then each response either names the requested term as selected, or
    reports the changed selection with a 'payment_term_changed' warning;
    and where the requested term stays selected but is rewritten in
    place, that warning is required too (terms.md: a business
    "MUST also report that warning when changing the selected term in
    place, by altering its schedules, due dates, or amounts, without
    naming a different term", so "A Platform can therefore detect a
    changed selection from the code alone"). In every case the
    response's selected term resolves and its schedule amounts sum to
    that response's total.

    Selections are always drawn from the latest response's terms[], as
    the spec directs, because a recomputed response may legitimately
    change which terms are offered.
    """
    raw = self._new_terms_session()
    bound = len(self._terms(raw))
    visited = set()
    for _ in range(bound):
      candidates = [
        t.get("id")
        for t in self._terms(raw) or []
        if t.get("id") not in visited
      ]
      # Visit the term in effect first. The in-place rule only applies to
      # that term, so leaving it to the end of the walk would make the rule
      # unreachable for a business that lists its default anywhere but
      # first.
      selected_now = self._selected_id(raw)
      candidates.sort(key=lambda tid: tid != selected_now)
      if not candidates:
        break
      term_id = candidates[0]
      visited.add(term_id)
      before = next(
        (t for t in self._terms(raw) if t.get("id") == term_id), None
      )
      # Only the term already in effect is covered by the in-place rule.
      # An unselected term is indicative, and the spec directs a platform
      # not to assume its amounts survive selection unchanged (terms.md),
      # so recomputing one on selection needs no warning.
      was_selected = self._selected_id(raw) == term_id
      raw = self._select_term(raw, term_id)
      if self._terms(raw) is None:
        # The spec does not forbid a recomputed response from no longer
        # carrying terms; with none offered there is nothing left to select
        # or assert. ABSENT is that case. A present but empty terms[] is a
        # defect, so it falls through to the assertions instead of ending the
        # walk, which is the distinction _new_terms_session draws.
        break
      after = next(
        (t for t in self._terms(raw) if t.get("id") == term_id), None
      )
      if (
        was_selected
        and self._selected_id(raw) == term_id
        and before is not None
        and after is not None
        and self._term_shape(before) != self._term_shape(after)
      ):
        self.assertIn(
          PT_WARNING_CODE,
          self._warning_codes(raw),
          f"the response kept '{term_id}' selected but rewrote it in "
          f"place ({self._term_shape(before)} -> "
          f"{self._term_shape(after)}) without reporting a "
          f"'{PT_WARNING_CODE}' warning; a change to the term in "
          "effect must be detectable from the code alone "
          "(messages[] warning codes: "
          f"{self._warning_codes(raw)})",
        )
      if self._selected_id(raw) != term_id:
        self.assertIn(
          PT_WARNING_CODE,
          self._warning_codes(raw),
          f"the update response selected "
          f"'{self._selected_id(raw)}' instead of the requested "
          f"'{term_id}' without reporting a '{PT_WARNING_CODE}' "
          "warning; a changed selection must be detectable from the "
          "code alone (messages[] warning codes: "
          f"{self._warning_codes(raw)})",
        )
      selected = self._selected_term(raw)
      total = self._total_amount(raw)
      self.assertIsNotNone(
        total, f"{self.session_noun} must carry a 'total' totals entry"
      )
      self.assertEqual(
        self._schedule_sum(selected),
        total,
        f"after selecting '{term_id}' the selected term's schedule "
        f"amounts must sum to the recomputed {self.session_noun} total {total}",
      )

  # ── PT-005: unresolvable selection is never silent ──────────────────────
  def assert_unresolvable_selection_not_silently_substituted(self) -> None:
    """PT-005: An unresolvable selection is rejected or warned, never silent.

    Given a session offering payment terms,
    When an update names a selected_term_id that matches no offered term,
    Then the business either rejects the update, or returns a session
    that reports a 'payment_term_changed' warning in messages[] and
    whose selected term still resolves (terms.md: "MUST NOT
    silently substitute a term, and MUST report the change as a
    payment_term_changed warning in messages[]").

    A control update using the currently selected id must succeed
    first, so a later 4xx is attributable to the unresolvable id rather
    than to the update body's shape.
    """
    raw = self._new_terms_session()
    control_id = self._selected_term(raw).get("id")
    control = self._raw_selection_put(raw, control_id)
    self.assertEqual(
      control.status_code,
      200,
      "control: re-selecting the currently selected term "
      f"'{control_id}' must succeed for this probe to be meaningful "
      f"(got {control.status_code}: {control.text[:200]})",
    )
    raw = control.json()
    selected_before = self._selected_id(raw)
    control_messages = [
      m for m in (raw.get("messages") or []) if isinstance(m, dict)
    ]
    control_term = next(
      (t for t in (self._terms(raw) or []) if t.get("id") == selected_before),
      None,
    )
    bogus = f"pt_unresolvable_{uuid.uuid4().hex[:12]}"
    resp = self._raw_selection_put(raw, bogus)
    if 400 <= resp.status_code < 500:
      return  # rejecting the update outright is not a silent substitution
    self.assertEqual(
      resp.status_code,
      200,
      "an unresolvable selection must be rejected (4xx) or answered "
      f"with a warned {self.session_noun} (200), got {resp.status_code}",
    )
    updated = resp.json()
    if self._terms(updated) is not None:
      self._selected_term(updated)
    # A business may refuse the update through the message channel rather
    # than an HTTP 4xx, returning the session with a recoverable error for
    # the platform to correct in band. Only an error this probe produced
    # counts: an incomplete session already lists what it still needs as
    # recoverable errors, and treating those as a refusal would excuse a
    # business that ignored the selection outright. The refusal must also
    # have changed nothing, in the selection and in the schedules of the
    # term in effect, since a rewrite of the term in effect is the very
    # thing the warning exists to report.
    refused = [
      m
      for m in (updated.get("messages") or [])
      if isinstance(m, dict)
      and m.get("type") == "error"
      and m not in control_messages
    ]
    kept = next(
      (
        t
        for t in (self._terms(updated) or [])
        if t.get("id") == self._selected_id(updated)
      ),
      None,
    )
    # ``kept is None`` is not a pass: a business that dropped terms[] while
    # keeping selected_term_id changed the term in effect to nothing, which is
    # exactly the rewrite this warning exists to report. When a control term
    # existed, the term in effect must still be present and still match.
    untouched = self._selected_id(updated) == selected_before and (
      control_term is None
      or (
        kept is not None
        and self._term_shape(kept) == self._term_shape(control_term)
      )
    )
    if refused and untouched:
      return
    self.assertIn(
      PT_WARNING_CODE,
      self._warning_codes(updated),
      "accepting an unresolvable selection without a "
      f"'{PT_WARNING_CODE}' warning is a silent substitution "
      "(messages[] warning codes: "
      f"{self._warning_codes(updated)})",
    )

  # ── PT-006: the accepted term travels to the completed record ───────────
  def assert_accepted_term_travels_to_completed_record(self) -> None:
    """PT-006: The completed record preserves the accepted term and total.

    Given a session that offers payment terms and is driven to readiness
    and completed without extra recomputing updates,
    When the resulting completed record is examined (embedded or fetched
    immediately via the domain's record lookup),
    Then:
      - payment.accepted_term is present, and preserves the agreed term's
        id and normative schedule shape (ordered amounts, normalized due_at
        instants, types) whenever the agreed term is observable (narrowing
        to schedule-sum equality against the completed session total only
        when completion reports a payment_term_changed warning without
        echoing payment.terms), even when post-purchase adjustments change
        or preserve the displayed record total (terms.md: "A Business MUST
        NOT modify the accepted term after the Order is created;
        post-purchase changes are recorded in adjustments[]"); and
      - when adjustments[] is absent or empty, its schedule amounts sum to
        the record total (terms.md: "When the Order is created, a Business
        MUST ensure its schedule amounts sum to the Order total").

    Standard thin confirmation references may only carry id, permalink_url,
    and optional label, so subclasses resolve the full record when needed.
    Although an immediate GET is not a direct observation of creation (and
    specs permit policy-based omission of optional fields), PT-006 applies
    the schedule-sum check whenever adjustments[] is absent or empty,
    inferring from terms.md's requirement that post-purchase changes are
    recorded in adjustments[] that an unadjusted record still reflects its
    creation-time total. Accepted-term presence is always enforced; exact
    id and schedule-shape preservation are enforced against the completed
    session's selected term when completion echoes payment.terms, or
    against the ready session's selected term when completion omits
    payment.terms without a payment_term_changed warning (type ==
    "warning"), whereas warned omissions without echoed terms allow only a
    schedule-sum check against the completed session total. Records
    carrying adjustments are never blanket-skipped, and credits are never
    required to be netted into totals.

    With ``completed_session_is_record`` set, the completed record is a
    re-read of the completed session and carries no
    ``payment.accepted_term``. The completion response is checked against
    the ready session as above, and the re-read session is then held to
    the same session rules: where it carries ``payment.terms``, the
    selected term's schedules sum to its total and any change from the
    term agreed at completion is reported with a ``payment_term_changed``
    warning. Omitting ``payment.terms`` is accepted, since no rule
    requires a completed session to carry it.
    """
    noun = self.session_noun
    record_noun = self.completed_record_noun
    ready = self._new_terms_session(ready_for_complete=True)
    if ready.get("status") != "ready_for_complete":
      # The term is already agreed before a session can reach
      # ready_for_complete, so only a capture made at readiness is
      # anchored; completing from an earlier state may involve further
      # recomputing updates that change the selection, as the spec allows.
      self.skipTest(
        f"the driven {noun} did not reach ready_for_complete; the "
        "accepted-term capture point cannot be anchored"
      )
    complete_data = self._complete_ready_session(ready)
    complete_status = complete_data.get("status")
    if complete_status in ("complete_in_progress", "requires_escalation"):
      self.skipTest(
        f"{noun} completion returned status '{complete_status}' rather "
        f"than 'completed'; no created {record_noun} is synchronously "
        "available"
      )
    self.assertEqual(
      complete_status,
      "completed",
      f"expected completed {noun} after completing ready session, "
      f"got status {complete_status!r}",
    )
    expected_term, expected_id, expected_sum = (
      self._resolve_accepted_term_baseline(ready, complete_data)
    )
    record = self._resolve_completed_record(complete_data)
    if self.completed_session_is_record:
      self._assert_completed_session_keeps_term(
        record, expected_term, expected_id, expected_sum
      )
      return
    record_payment = record.get("payment")
    accepted = (
      record_payment.get("accepted_term")
      if isinstance(record_payment, dict)
      else None
    )
    self.assertIsNotNone(
      accepted,
      f"a {noun} that carried payment terms must project the accepted "
      f"term onto the {record_noun} as payment.accepted_term",
    )
    self.assertIsInstance(
      accepted,
      dict,
      f"{record_noun} payment.accepted_term must be an object, "
      f"got {accepted!r}",
    )
    accepted_sum = self._schedule_sum(accepted)
    if expected_id is not None:
      self.assertEqual(
        accepted.get("id"),
        expected_id,
        f"the accepted term must carry the id agreed at {noun} completion",
      )
    if expected_term is not None:
      self.assertEqual(
        self._order_term_shape(accepted),
        self._order_term_shape(expected_term),
        f"the accepted term carried onto the {record_noun} must preserve the "
        "agreed schedules (amounts, due dates, types) unchanged "
        "(terms.md: a business MUST NOT modify the accepted term after "
        f"the {record_noun} is created)",
      )
    else:
      self.assertEqual(
        accepted_sum,
        expected_sum,
        "the accepted term's schedule amounts must match the completed "
        f"{noun} total {expected_sum} even if later {record_noun} totals "
        "change",
      )
    if not record.get("adjustments"):
      record_total = self._total_amount(record)
      self.assertIsNotNone(
        record_total, f"{record_noun} must carry a 'total' entry"
      )
      self.assertEqual(
        accepted_sum,
        record_total,
        f"the accepted term's schedule amounts must sum to the {record_noun} "
        f"total {record_total} when no adjustments are recorded",
      )

  # ── PT-007: due_at, where present, is RFC 3339 ──────────────────────────
  def assert_due_at_when_present_is_rfc3339(self) -> None:
    """PT-007: Every schedule due_at present on the wire is RFC 3339.

    Given a session whose terms carry schedules,
    When a schedule states a due_at,
    Then it is an absolute RFC 3339 date-time (payment_schedule.json:
    format date-time; terms.md: "due_at is an absolute RFC 3339
    date-time"). The shape check follows RFC 3339 itself rather than
    Python's parser: lowercase t/z and a leap second are conformant and
    accepted; a naive date-time without a UTC offset is not absolute and
    is rejected. Skips when no schedule states one, since due_at is
    required to be omitted when the date depends on a future event.
    """
    raw = self._new_terms_session()
    checked = 0
    for term in self._terms(raw):
      for s in term.get("schedules") or []:
        value = s.get("due_at")
        if value is None:
          continue
        checked += 1
        self.assertIsInstance(
          value, str, f"due_at must be a string when present: {s}"
        )
        where = f"schedule '{s.get('id')}' of term '{term.get('id')}'"
        if not _RFC3339_RE.match(value):
          self.fail(
            f"due_at '{value}' on {where} is not an absolute RFC 3339 "
            "date-time (date, time, and a Z or numeric UTC offset)"
          )
        # Range-validate the calendar fields. Fractional seconds carry
        # no range information and the RFC 3339 leap second is legal, so
        # both are normalized away before handing to the parser.
        probe = _RFC3339_FRACTION_RE.sub("", value)
        if probe[17:19] == "60":
          probe = probe[:17] + "59" + probe[19:]
        probe = probe[:10] + "T" + probe[11:]
        probe = (probe[:-1] + "+00:00") if probe[-1] in "zZ" else probe
        try:
          datetime.datetime.fromisoformat(probe)
        except ValueError:
          self.fail(
            f"due_at '{value}' on {where} has out-of-range date or time fields"
          )
    if checked == 0:
      self.skipTest("no schedule states a due_at; nothing to assert")


class PaymentTermsTestMixin(PaymentTermsBaseMixin):
  """Ready-to-run domain-agnostic PT-001..PT-007 test methods.

  Mix into any ``BaseIntegrationTest`` subclass (such as a lodging booking
  test base), set ``terms_profile_server`` and ``terms_profile_template``
  for non-shopping domains, and implement the five session hooks to inherit
  the full Payment Terms conformance suite with zero shopping dependencies.
  """

  @requires_capability(PT_CAPABILITY)
  def test_selected_term_names_an_offered_term(self):
    """PT-001: Every response carrying terms names one as selected."""
    self.assert_selected_term_names_an_offered_term()

  @requires_capability(PT_CAPABILITY)
  def test_term_ids_unique_within_session(self):
    """PT-002: Term ids are unique within the session."""
    self.assert_term_ids_unique()

  @requires_capability(PT_CAPABILITY)
  def test_selected_term_schedules_sum_to_session_total(self):
    """PT-003: The selected term's schedule amounts sum to the session total."""
    self.assert_selected_term_schedules_sum_to_total()

  @requires_capability(PT_CAPABILITY)
  def test_selecting_each_term_recomputes_the_session(self):
    """PT-004: Each selection is honored or warned and keeps the sum."""
    self.assert_selecting_each_term_recomputes_session()

  @requires_capability(PT_CAPABILITY)
  def test_unresolvable_selection_is_not_silently_substituted(self):
    """PT-005: An unresolvable selection is rejected or warned, never silent."""
    self.assert_unresolvable_selection_not_silently_substituted()

  @requires_capability(PT_CAPABILITY)
  def test_accepted_term_travels_to_completed_record(self):
    """PT-006: The completed record preserves the accepted term and total."""
    self.assert_accepted_term_travels_to_completed_record()

  @requires_capability(PT_CAPABILITY)
  def test_due_at_when_present_is_rfc3339(self):
    """PT-007: Every schedule due_at present on the wire is RFC 3339."""
    self.assert_due_at_when_present_is_rfc3339()
