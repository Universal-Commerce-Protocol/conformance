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

"""Processor-reconciliation vectors: receipt chains against processor records.

The Limits section of ucp#1109 ("Movements the Order never reports", added
in f76a64f) says a business SHOULD compare its receipt chains against its
processor's records of captures and refunds: a `succeeded` movement with no
mandate-bound receipt is unaccounted-for movement. Each fixture in
fixtures/processor_reconciliation/ pairs a receipt chain with a processor
record list and states the expected classification of every movement:

* **matched**: a processor record and a succeeded receipt movement that
  agree on `type`, `event.ref.processing_entry_id`, `amount` and
  `currency`;
* **orphan**: a succeeded processor record with no mandate-bound receipt.
  This is the unaccounted-for movement of the Limits note. Its
  `attribution` is reported as "open": without a receipt, no mandate (and
  so no authorization) can be joined to the movement, which is exactly
  what a later dispute needs to know.
* **phantom**: a succeeded receipt movement that no processor record
  backs. The receipt attests money movement the processor never saw.

A reversal is compared like the movement it reverses. The Limits note names
captures and refunds, and a refund that comes back after it succeeded still
moves money: without its receipt, the chain says the buyer was refunded
while the processor says otherwise. `capture_reversal` and
`refund_reversal` are therefore movements of their own here, as they are in
Running Totals.

This is the business-side comparison, not a platform outcome: none of
these classifications is a `receipt_verification_outcome`, and the chains
in every fixture verify cleanly under the Platform Verification rules
(common/payments/ap2_receipt_verifier.py). The fixtures are therefore a
separate group from the ap2_order_receipts vectors.

Regenerate the fixtures, or check that the committed ones are current:

  uv run python -m common.payments.processor_reconciliation_fixtures
  uv run python -m common.payments.processor_reconciliation_fixtures --check

The output is byte-for-byte reproducible: every receipt is signed with the
same TEST-ONLY P-256 keys as the AP2 receipt vectors, derived from fixed
labels in ap2_receipt_fixtures.py, using deterministic ECDSA (RFC 6979).
The TEST-ONLY keys are public by construction. Never use them for anything
but these vectors.
"""

import argparse
from collections.abc import Mapping, Sequence
import json
from pathlib import Path
import sys
from typing import Any

from common.payments import ap2_receipt_fixtures as gen
from common.payments import ap2_receipt_verifier as v

FIXTURE_DIR = (
  Path(__file__).resolve().parent / "fixtures" / "processor_reconciliation"
)

# The attribution reported for an orphan: no receipt binds the movement to
# a mandate, so who authorized it is an open question.
ATTRIBUTION_OPEN = "open"

# The movements of captures and refunds: every event type that changes
# `captured` or `refunded` in Running Totals.
RECORD_TYPES = ("capture", "capture_reversal", "refund", "refund_reversal")

# ucp#1109 Limits text at c40b662, quoted without Markdown emphasis.
_LIMITS_UNREPORTED = (
  "Limits, Movements the Order never reports are invisible to the "
  "platform: a refund made at the processor and never reported on the "
  "Order cannot be detected from receipts. A business SHOULD compare its "
  "receipt chains against its processor's records of captures and "
  "refunds: a `succeeded` movement with no mandate-bound receipt is "
  "unaccounted-for movement."
)
_LIMITS_REFUSALS = (
  "Limits, Refusals are not receipts: a platform or agent that refuses to "
  "request a movement moves no money, so no receipt is issued. A platform "
  "that records such a refusal SHOULD include the `mandate_ref`, and the "
  "`event.ref.adjustment_id` where one applies, that the movement would "
  "have cited, so the refusal can be matched to any later dispute."
)


def reconcile_processor(
  order: Mapping[str, Any],
  processor_records: Sequence[Mapping[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
  """Compare an Order's receipt chains with the processor's records.

  This is the business-side check of the ucp#1109 Limits note: the
  receipts are the business's own, already issued and already verified
  platform-side (Platform Verification is ap2_receipt_verifier.py), so
  signatures are not checked again here. Only `succeeded` movements count
  on either side, and each movement counts once: a later receipt with the
  same `type` and `event.ref.processing_entry_id` as an earlier succeeded
  receipt is a follow-up ("Running Totals", each movement once) and does
  not produce a second movement. Receipt movements without a
  `processing_entry_id` cannot be joined to a record and are left out of
  the comparison.

  Args:
    order: The Order, with its compact JWS receipts in `ap2.receipts`.
    processor_records: The processor's records of captures and refunds.
      Each carries `entry_id`, `type`, `amount`, `currency` and `status`.
      A reversal is a record of its own, with the `entry_id` of the movement
      it reverses, as its receipt has the same `event.ref`. Records that are
      not `succeeded`, or whose `type` is not in `RECORD_TYPES`, are ignored.

  Returns:
    A dict with three lists, each deterministic for a given input:

    * `matched`: records with a receipt movement agreeing on `type`,
      `entry_id`, `amount` and `currency`, in receipt order, as
      `{receipt_index, entry_id, type, amount, currency}`;
    * `orphans`: succeeded records no receipt movement accounts for (also
      a second record for a movement already matched, or a record whose
      receipt states a different amount or currency), in record order,
      as `{entry_id, type, amount, currency, attribution}` with
      `attribution` always "open";
    * `phantoms`: succeeded receipt movements no record backs, in receipt
      order, as `{receipt_index, entry_id, type, amount, currency}`.

  """
  movements: dict[tuple[str, str], dict[str, Any]] = {}
  for index, compact in enumerate(order["ap2"]["receipts"]):
    _, payload = v.decode_receipt(compact)
    event = payload["event"]
    if event["status"] != "succeeded" or event["type"] not in RECORD_TYPES:
      continue
    entry_id = (event.get("ref") or {}).get("processing_entry_id")
    if entry_id is None:
      continue
    key = (event["type"], entry_id)
    if key in movements:
      continue  # A follow-up; the movement already counted.
    movements[key] = {
      "receipt_index": index,
      "entry_id": entry_id,
      "type": event["type"],
      "amount": event["amount"],
      "currency": event["currency"],
    }

  matched: list[dict[str, Any]] = []
  orphans: list[dict[str, Any]] = []
  accounted: set[tuple[str, str]] = set()
  for record in processor_records:
    if record["status"] != "succeeded" or record["type"] not in RECORD_TYPES:
      continue
    key = (record["type"], record["entry_id"])
    movement = movements.get(key)
    if (
      movement is not None
      and key not in accounted
      and movement["amount"] == record["amount"]
      and movement["currency"] == record["currency"]
    ):
      accounted.add(key)
      matched.append(dict(movement))
    else:
      orphans.append(
        {
          "entry_id": record["entry_id"],
          "type": record["type"],
          "amount": record["amount"],
          "currency": record["currency"],
          "attribution": ATTRIBUTION_OPEN,
        }
      )
  matched.sort(key=lambda movement: movement["receipt_index"])
  phantoms = sorted(
    (
      dict(movement)
      for key, movement in movements.items()
      if key not in accounted
    ),
    key=lambda movement: movement["receipt_index"],
  )
  return {"matched": matched, "orphans": orphans, "phantoms": phantoms}


def _record(
  entry_id: str,
  event_type: str,
  amount: int,
  occurred_at: str,
  status: str = "succeeded",
  currency: str = "USD",
) -> dict[str, Any]:
  """One processor record, as the business's processor reports it."""
  return {
    "entry_id": entry_id,
    "type": event_type,
    "amount": amount,
    "currency": currency,
    "status": status,
    "occurred_at": occurred_at,
  }


def _fixture(
  vector_id: str,
  title: str,
  rules: list[str],
  chain: Any,
  receipts: list[str],
  processor_records: list[dict[str, Any]],
  matched: list[dict[str, Any]],
  orphans: list[dict[str, Any]],
  phantoms: list[dict[str, Any]],
  notes: str,
) -> dict[str, Any]:
  """Assemble one fixture pair (a receipt chain, a processor record list)."""
  order = gen._order(
    chain.order_id,
    chain.checkout_id,
    chain.currency,
    [gen._line("li_1", 5000)],
    gen._usd_totals(5000, 400),
    receipts,
  )
  fixture: dict[str, Any] = {
    "id": vector_id,
    "title": title,
    "test_plan_vector": None,
    "spec": rules,
    "signing": gen._TEST_ONLY_SIGNING,
    "notes": notes,
    "inputs": {
      "issuers": {chain.iss: {"keys": [chain.signer.jwk]}},
      "mandates": [
        {
          "credential_token": chain.token,
          "business": chain.iss,
          "payment_amount": chain.totals["mandated"],
        }
      ],
      "order": order,
      "processor_records": processor_records,
    },
  }
  decoded = []
  for compact in receipts:
    header, payload = v.decode_receipt(compact)
    decoded.append({"header": header, "payload": payload})
  fixture["decoded_receipts"] = decoded
  fixture["expected"] = {
    "matched": matched,
    "orphans": orphans,
    "phantoms": phantoms,
  }
  return fixture


def _pr1() -> dict:
  """Pair a clean chain with a refund list holding one orphan (ucp#1063)."""
  chain = gen._simple_chain("pr1")
  receipts = [
    chain.issue("authorization", 5400, "2026-11-09T14:53:20Z"),
    chain.issue(
      "capture",
      5400,
      "2026-11-10T02:00:00Z",
      ref={"processing_entry_id": "ent_1"},
    ),
    chain.issue(
      "refund",
      1200,
      "2026-11-12T04:00:00Z",
      ref={"processing_entry_id": "ent_2"},
    ),
  ]
  records = [
    _record("ent_1", "capture", 5400, "2026-11-10T02:00:00Z"),
    _record("ent_2", "refund", 1200, "2026-11-12T04:00:00Z"),
    _record("ent_3", "refund", 900, "2026-11-13T09:30:00Z"),
    _record("ent_4", "refund", 600, "2026-11-14T08:00:00Z", status="pending"),
  ]
  return _fixture(
    "pr1_processor_orphan_refund",
    "A succeeded processor refund with no receipt is an orphan",
    [_LIMITS_UNREPORTED, _LIMITS_REFUSALS],
    chain,
    receipts,
    records,
    matched=[
      {
        "receipt_index": 1,
        "entry_id": "ent_1",
        "type": "capture",
        "amount": 5400,
        "currency": "USD",
      },
      {
        "receipt_index": 2,
        "entry_id": "ent_2",
        "type": "refund",
        "amount": 1200,
        "currency": "USD",
      },
    ],
    orphans=[
      {
        "entry_id": "ent_3",
        "type": "refund",
        "amount": 900,
        "currency": "USD",
        "attribution": ATTRIBUTION_OPEN,
      }
    ],
    phantoms=[],
    notes=(
      "The ent_3 refund exists only in the processor's records: the Order "
      "was never told, so no receipt binds it to a mandate. It is "
      "unaccounted-for movement with attribution open. The pending ent_4 "
      "refund is not counted on either side. The chain itself verifies "
      "cleanly: the gap is invisible to Platform Verification, which is "
      "why the Limits note puts this comparison on the business."
    ),
  )


def _pr2() -> dict:
  """Pair a chain holding a capture the processor never saw (a phantom)."""
  chain = gen._simple_chain("pr2")
  receipts = [
    chain.issue("authorization", 5400, "2026-11-09T14:53:20Z"),
    chain.issue(
      "capture",
      3000,
      "2026-11-10T02:00:00Z",
      ref={"processing_entry_id": "ent_1"},
    ),
    chain.issue(
      "capture",
      2400,
      "2026-11-12T02:00:00Z",
      ref={"processing_entry_id": "ent_2"},
    ),
    chain.issue(
      "capture",
      3000,
      "2026-11-10T02:00:00Z",
      ref={"processing_entry_id": "ent_1"},
      network_ref="74000000000000000001063",
    ),
  ]
  records = [_record("ent_1", "capture", 3000, "2026-11-10T02:00:00Z")]
  return _fixture(
    "pr2_phantom_capture",
    "A receipted capture with no processor record is a phantom",
    [_LIMITS_UNREPORTED, gen._RULES["each_once"], gen._RULES["business_7"]],
    chain,
    receipts,
    records,
    matched=[
      {
        "receipt_index": 1,
        "entry_id": "ent_1",
        "type": "capture",
        "amount": 3000,
        "currency": "USD",
      }
    ],
    orphans=[],
    phantoms=[
      {
        "receipt_index": 2,
        "entry_id": "ent_2",
        "type": "capture",
        "amount": 2400,
        "currency": "USD",
      }
    ],
    notes=(
      "The ent_2 capture is receipted but appears in no processor record: "
      "the receipt attests movement the processor never executed. The "
      "seq 4 receipt is a late network_ref follow-up for ent_1 (same type "
      "and processing_entry_id), so ent_1 is matched once, not twice, per "
      "Running Totals. The chain verifies cleanly platform-side."
    ),
  )


def _pr3() -> dict:
  """Pair a chain with two returned refunds, only one of them receipted."""
  chain = gen._simple_chain("pr3")
  receipts = [
    chain.issue("authorization", 5400, "2026-11-09T14:53:20Z"),
    chain.issue(
      "capture",
      5400,
      "2026-11-10T02:00:00Z",
      ref={"processing_entry_id": "ent_1"},
    ),
    chain.issue(
      "refund",
      1200,
      "2026-11-12T04:00:00Z",
      ref={"processing_entry_id": "ent_2"},
    ),
    chain.issue(
      "refund_reversal",
      1200,
      "2026-11-16T10:00:00Z",
      ref={"processing_entry_id": "ent_2"},
    ),
    chain.issue(
      "refund",
      900,
      "2026-11-17T04:00:00Z",
      ref={"processing_entry_id": "ent_3"},
    ),
  ]
  records = [
    _record("ent_1", "capture", 5400, "2026-11-10T02:00:00Z"),
    _record("ent_2", "refund", 1200, "2026-11-12T04:00:00Z"),
    _record("ent_2", "refund_reversal", 1200, "2026-11-16T10:00:00Z"),
    _record("ent_3", "refund", 900, "2026-11-17T04:00:00Z"),
    _record("ent_3", "refund_reversal", 900, "2026-11-20T10:00:00Z"),
  ]
  return _fixture(
    "pr3_refund_reversal_without_receipt",
    "A returned refund with no refund_reversal receipt is an orphan",
    [_LIMITS_UNREPORTED, gen._RULES["refund_returned"]],
    chain,
    receipts,
    records,
    matched=[
      {
        "receipt_index": 1,
        "entry_id": "ent_1",
        "type": "capture",
        "amount": 5400,
        "currency": "USD",
      },
      {
        "receipt_index": 2,
        "entry_id": "ent_2",
        "type": "refund",
        "amount": 1200,
        "currency": "USD",
      },
      {
        "receipt_index": 3,
        "entry_id": "ent_2",
        "type": "refund_reversal",
        "amount": 1200,
        "currency": "USD",
      },
      {
        "receipt_index": 4,
        "entry_id": "ent_3",
        "type": "refund",
        "amount": 900,
        "currency": "USD",
      },
    ],
    orphans=[
      {
        "entry_id": "ent_3",
        "type": "refund_reversal",
        "amount": 900,
        "currency": "USD",
        "attribution": ATTRIBUTION_OPEN,
      }
    ],
    phantoms=[],
    notes=(
      "Both refunds were returned after they succeeded. The ent_2 return is "
      "receipted as a refund_reversal and matches. The ent_3 return is not, "
      "so the chain still states refunded as 900 while the processor has "
      "refunded nothing net. A comparison limited to the capture and refund "
      "types would report this pair as clean. The refund and its reversal "
      "have the same entry_id, so a movement is identified by its type and "
      "entry_id together. The chain verifies cleanly platform-side."
    ),
  )


_BUILDERS = (_pr1, _pr2, _pr3)


def build_fixtures() -> dict[str, str]:
  """Return every fixture file name with its exact content."""
  files = {}
  for build in _BUILDERS:
    fixture = build()
    text = json.dumps(fixture, indent=2, ensure_ascii=False) + "\n"
    files[f"{fixture['id']}.json"] = text
  return files


def main(argv: list[str] | None = None) -> int:
  """Write the fixtures, or with --check report whether they are current."""
  parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
  parser.add_argument(
    "--check",
    action="store_true",
    help="Exit non-zero if a committed fixture differs from the output.",
  )
  args = parser.parse_args(argv)

  files = build_fixtures()
  stale = sorted(
    name
    for name, text in files.items()
    if not (FIXTURE_DIR / name).is_file()
    or (FIXTURE_DIR / name).read_text(encoding="utf-8") != text
  )
  extra = sorted(
    p.name for p in FIXTURE_DIR.glob("*.json") if p.name not in files
  )
  if args.check:
    for name in stale:
      sys.stderr.write(f"stale: {name}\n")
    for name in extra:
      sys.stderr.write(f"not generated: {name}\n")
    return 1 if stale or extra else 0

  FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
  for name in stale:
    (FIXTURE_DIR / name).write_text(files[name], encoding="utf-8")
    sys.stdout.write(f"wrote {name}\n")
  for name in extra:
    sys.stderr.write(f"not generated, left in place: {name}\n")
  return 0


if __name__ == "__main__":
  sys.exit(main())
