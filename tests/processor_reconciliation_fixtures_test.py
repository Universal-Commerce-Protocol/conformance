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

"""Tests for the processor-reconciliation vectors (ucp#1109 Limits).

These tests need no server, so they live in tests/ and run with
`uv run pytest tests`. They check the fixture pairs in
common/payments/fixtures/processor_reconciliation/ and
`reconcile_processor` against each other, and check that the fixtures'
receipt chains verify cleanly under the Platform Verification rules, so the
business-side comparison is the only place an orphan or a phantom shows up.
"""

import copy
import json
from typing import Any

from absl.testing import absltest
from common.payments import ap2_receipt_verifier as v
from common.payments import processor_reconciliation_fixtures as fixtures


def _load(name: str) -> dict[str, Any]:
  path = fixtures.FIXTURE_DIR / f"{name}.json"
  with path.open(encoding="utf-8") as f:
    return json.load(f)


def _reconcile(fixture: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
  inputs = fixture["inputs"]
  return fixtures.reconcile_processor(
    inputs["order"], inputs["processor_records"]
  )


class ProcessorReconciliationTest(absltest.TestCase):
  """Runs the fixture pairs through the business-side comparison."""

  def test_fixtures_are_current(self) -> None:
    """The committed fixtures match the generator byte for byte."""
    files = fixtures.build_fixtures()
    for name, text in files.items():
      path = fixtures.FIXTURE_DIR / name
      self.assertTrue(path.is_file(), f"missing fixture {name}")
      self.assertEqual(
        path.read_text(encoding="utf-8"), text, f"stale fixture {name}"
      )
    committed = {p.name for p in fixtures.FIXTURE_DIR.glob("*.json")}
    self.assertEqual(committed, set(files), "fixtures not generated")

  def test_pr1_matches_and_reports_orphan(self) -> None:
    """pr1: the capture and refund match; the ent_3 refund is an orphan."""
    fixture = _load("pr1_processor_orphan_refund")
    self.assertEqual(_reconcile(fixture), fixture["expected"])

  def test_pr2_reports_phantom_and_counts_follow_up_once(self) -> None:
    """pr2: ent_2 is a phantom; the ent_1 follow-up is matched once."""
    fixture = _load("pr2_phantom_capture")
    report = _reconcile(fixture)
    self.assertEqual(report, fixture["expected"])
    ent_1 = [m for m in report["matched"] if m["entry_id"] == "ent_1"]
    self.assertLen(ent_1, 1)
    self.assertEqual(ent_1[0]["receipt_index"], 1)

  def test_pr3_reports_refund_reversal_without_receipt(self) -> None:
    """pr3: one returned refund is receipted and matches, one is not."""
    fixture = _load("pr3_refund_reversal_without_receipt")
    report = _reconcile(fixture)
    self.assertEqual(report, fixture["expected"])
    ent_2 = [m["type"] for m in report["matched"] if m["entry_id"] == "ent_2"]
    self.assertEqual(ent_2, ["refund", "refund_reversal"])

  def test_receipted_reversal_without_record_is_phantom(self) -> None:
    """A refund_reversal receipt the processor does not back is a phantom."""
    fixture = _load("pr3_refund_reversal_without_receipt")
    inputs = copy.deepcopy(fixture["inputs"])
    report = fixtures.reconcile_processor(
      inputs["order"],
      [
        r for r in inputs["processor_records"] if r["type"] != "refund_reversal"
      ],
    )
    self.assertEmpty(report["orphans"])
    self.assertEqual(
      [(p["type"], p["entry_id"]) for p in report["phantoms"]],
      [("refund_reversal", "ent_2")],
    )

  def test_every_captured_or_refunded_type_is_compared(self) -> None:
    """Only types that change captured or refunded can be an orphan."""
    order = _load("pr1_processor_orphan_refund")["inputs"]["order"]
    compared = []
    for event_type in (
      "authorization",
      "authorization_adjustment",
      "release",
      "capture",
      "capture_reversal",
      "refund",
      "refund_reversal",
    ):
      record = {
        "entry_id": "ent_9",
        "type": event_type,
        "amount": 100,
        "currency": "USD",
        "status": "succeeded",
      }
      if fixtures.reconcile_processor(order, [record])["orphans"]:
        compared.append(event_type)
    self.assertEqual(
      compared, ["capture", "capture_reversal", "refund", "refund_reversal"]
    )

  def test_orphan_attribution_is_open(self) -> None:
    """Every orphan carries attribution "open", and at least one exists."""
    orphans = []
    for name, text in fixtures.build_fixtures().items():
      fixture = json.loads(text)
      report = _reconcile(fixture)
      orphans.extend(report["orphans"])
      self.assertEqual(report["orphans"], fixture["expected"]["orphans"], name)
    self.assertNotEmpty(orphans)
    for orphan in orphans:
      self.assertEqual(orphan["attribution"], fixtures.ATTRIBUTION_OPEN)

  def test_receipt_chains_verify_clean(self) -> None:
    """Every chain passes Platform Verification with no findings.

    The orphan and the phantom are invisible to the platform-side rules,
    which is the point of the Limits note: only the business-side
    comparison reports them.
    """
    for name, text in fixtures.build_fixtures().items():
      fixture = json.loads(text)
      inputs = fixture["inputs"]
      result = v.verify_order_receipts(
        inputs["order"],
        {iss: issuer["keys"] for iss, issuer in inputs["issuers"].items()},
        [
          v.Mandate(m["credential_token"], m["business"], m["payment_amount"])
          for m in inputs["mandates"]
        ],
      )
      self.assertEmpty(result.outcomes, name)
      self.assertEmpty(result.warnings, name)
      self.assertEmpty(result.reconciliation, name)
      self.assertEmpty(result.malformed, name)

  def test_pending_records_are_not_counted(self) -> None:
    """A pending processor record is not an orphan."""
    fixture = _load("pr1_processor_orphan_refund")
    inputs = copy.deepcopy(fixture["inputs"])
    for record in inputs["processor_records"]:
      if record["entry_id"] == "ent_3":
        record["status"] = "pending"
    report = fixtures.reconcile_processor(
      inputs["order"], inputs["processor_records"]
    )
    self.assertEmpty(report["orphans"])
    self.assertEqual(report["matched"], fixture["expected"]["matched"])
    self.assertEmpty(report["phantoms"])

  def test_amount_mismatch_is_orphan_and_phantom(self) -> None:
    """A record and receipt that disagree on amount account for nothing.

    The processor moved one amount and the receipt attests another, so
    neither side accounts for the other: the record is an orphan (with
    attribution open) and the receipt movement is a phantom.
    """
    fixture = _load("pr1_processor_orphan_refund")
    inputs = copy.deepcopy(fixture["inputs"])
    for record in inputs["processor_records"]:
      if record["entry_id"] == "ent_1":
        record["amount"] = 6000
    report = fixtures.reconcile_processor(
      inputs["order"], inputs["processor_records"]
    )
    orphan_ids = [o["entry_id"] for o in report["orphans"]]
    self.assertEqual(orphan_ids, ["ent_1", "ent_3"])
    for orphan in report["orphans"]:
      self.assertEqual(orphan["attribution"], fixtures.ATTRIBUTION_OPEN)
    self.assertEqual([p["entry_id"] for p in report["phantoms"]], ["ent_1"])
    self.assertEqual(report["phantoms"][0]["receipt_index"], 1)


if __name__ == "__main__":
  absltest.main()
