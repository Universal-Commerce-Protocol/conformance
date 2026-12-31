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

"""Structural conformance for the order-event webhook contract (order.md).

The 2026-04-08 order specification pins a delivery contract for order-event
webhooks beyond "an event arrives" (which webhook_test.py already covers):

  * Required headers follow Standard Webhooks: ``Webhook-Id`` (unique event
    identifier) and ``Webhook-Timestamp`` (unix event timestamp) — order.md
    "Order Event Webhook", Required Headers.
  * The body is the FULL order entity: the same current-state snapshot as Get
    Order. Businesses MUST send the "Order created" event with a fully
    populated order entity and MUST send the full entity on updates, never an
    incremental delta — order.md "Events" and its Business guidelines. The
    schema's required properties (order.json) are the floor for "fully
    populated".
  * Deliveries MUST be signed. The signing ENVELOPE is checked (headers,
    digest, signed components), and the signature value is verified against
    the ``keys[]`` (``signing_keys[]`` before 2026-08-25) of the profile
    ``UCP-Agent`` names: ``UCP-Agent``
    (business profile URL), ``Signature``, ``Signature-Input`` and
    ``Content-Digest`` headers, with
    the SHA-256 ``Content-Digest`` matching the raw body — order.md "Webhook
    Signature Verification". Because the ``UCP-Agent`` header is required on
    webhook deliveries, ``ucp-agent`` is a required signed component
    (signatures.md, REST Request Signing component table, footnote **).

The signature tests fail when a delivery carries none of the signature
headers, because order.md states signing as a MUST and a delivery has already
arrived by then; the update-event test needs the server to update an order,
which the specification defines no operation for, so it sends the request the
fixtures declare (`order_update_request`) and skips, naming the trigger,
without one.
"""

import base64
import hashlib
import re
import time
from typing import Any

from absl.testing import absltest
from framework import http_signatures
from framework.base_test import FLAGS, flag_value
from framework.decorators import (
  VERSION_RE,
  no_rule,
  outside_catalog,
  partly,
  requires_capability,
  spec_assert,
)
from framework.mock_webhook_server import MockWebhookServer
from shopping.base import ShoppingIntegrationTestBase

_ORDER_CAPABILITY = "dev.ucp.shopping.order"

# order.json "required" — the floor for a "fully populated order entity"
_ORDER_REQUIRED = (
  "ucp",
  "id",
  "checkout_id",
  "permalink_url",
  "line_items",
  "fulfillment",
  "currency",
  "totals",
)

# order.md "Webhook Signature Verification" Required Headers (lowercase)
_SIGNATURE_HEADERS = (
  "ucp-agent",
  "signature",
  "signature-input",
  "content-digest",
)


@requires_capability(_ORDER_CAPABILITY)
class WebhookStructureTest(ShoppingIntegrationTestBase):
  """Order-event webhook contract: headers, full entity, signing."""

  def setUp(self) -> None:
    """Start the webhook receiver."""
    super().setUp()
    self.skip_unless_webhooks_reachable()
    port = FLAGS.mock_webhook_port if FLAGS.is_parsed() else 8284
    self.webhook_server = MockWebhookServer(port=port)
    self.webhook_server.start()

  def tearDown(self) -> None:
    """Stop the receiver."""
    if hasattr(self, "webhook_server"):
      self.webhook_server.stop()
    super().tearDown()

  # ── shared drivers ──────────────────────────────────────────────────────
  def _events_for(self, order_id: str) -> list[dict[str, Any]]:
    """All captured deliveries whose payload is the given order.

    A delivery whose body has no ``id`` at all (a delta rather than the full
    entity) cannot be matched here; callers surface that case explicitly so
    the deviation reads "not a full entity", not "nothing delivered".
    """
    return [
      e
      for e in self.webhook_server.events
      if isinstance(e.get("payload"), dict)
      and e["payload"].get("id") == order_id
    ]

  def _idless_deliveries(self) -> int:
    """Deliveries whose dict body carries no id (delta-shaped)."""
    return sum(
      1
      for e in self.webhook_server.events
      if isinstance(e.get("payload"), dict) and "id" not in e["payload"]
    )

  def _wait_for_events(self, order_id: str, count: int) -> list[dict[str, Any]]:
    """Poll (up to 5s) until `count` deliveries for the order arrived."""
    for _ in range(50):
      events = self._events_for(order_id)
      if len(events) >= count:
        return events
      time.sleep(0.1)
    return self._events_for(order_id)

  def _place_order(self) -> tuple[str, str, dict[str, Any]]:
    """Create + complete a checkout; return (checkout_id, order_id, event).

    The returned event is the first delivery for the order — the "Order
    created" event the business MUST send (order.md Business guidelines).
    """
    checkout_data = self.create_checkout_session(headers=self.get_headers())
    checkout_id = checkout_data["id"]
    complete_response = self.complete_checkout_session(checkout_id)
    order_id = complete_response["order"]["id"]
    events = self._wait_for_events(order_id, 1)
    if not events and self._idless_deliveries():
      self.fail(
        "webhook delivery arrived without an order id in the body - a delta "
        "rather than the full order entity (order.md Events: deliveries are "
        "fully populated order objects, never deltas)"
      )
    self.assertTrue(
      events,
      "no order-event webhook delivered for the completed order "
      "(order.md: MUST send 'Order created' event)",
    )
    return checkout_id, order_id, events[0]

  def _assert_full_order_entity(
    self, payload: dict[str, Any], checkout_id: str, order_id: str
  ) -> None:
    """Assert the payload is the fully populated order entity for our order."""
    missing = [k for k in _ORDER_REQUIRED if payload.get(k) is None]
    self.assertFalse(
      missing,
      "webhook body is not a fully populated order entity; missing "
      f"required order properties {missing} (order.md: the payload is the "
      "same current-state snapshot as Get Order)",
    )
    self.assertTrue(
      payload["line_items"],
      "webhook order entity carries no line_items",
    )
    self.assertEqual(payload["id"], order_id)
    self.assertEqual(
      payload["checkout_id"],
      checkout_id,
      "webhook order entity does not reference the originating checkout",
    )

  # ── order.md "Order Event Webhook": Standard Webhooks headers ───────────
  @no_rule(
    "order/index.md, Order Event Webhook: a 'Required Headers' table lists "
    "Webhook-Id and Webhook-Timestamp (unix), with no keyword"
  )
  def test_delivery_carries_standard_webhook_headers(self) -> None:
    """Every delivery carries Webhook-Id and a unix Webhook-Timestamp."""
    _, _, event = self._place_order()
    headers = event["headers"]
    self.assertTrue(
      headers.get("webhook-id"),
      "delivery is missing the required Webhook-Id header",
    )
    timestamp = headers.get("webhook-timestamp", "")
    self.assertRegex(
      timestamp,
      r"^\d+$",
      "Webhook-Timestamp must be a unix timestamp",
    )
    # The spec requires a unix timestamp but sets no skew bound; assert the
    # value parses into the unix-seconds era rather than inventing a window
    # (a millisecond value or a date string fails, clock skew does not).
    self.assertTrue(
      1_000_000_000 <= int(timestamp) <= 4_000_000_000,
      f"Webhook-Timestamp {timestamp} does not parse as unix seconds",
    )

  @spec_assert(
    "REQ-SHOPPING-ORDER-0018",  # retries keep Webhook-Id and Webhook-Timestamp
    "REQ-SHOPPING-ORDER-0025",  # MUST retry failed webhook deliveries
    "REQ-SHOPPING-ORDER-0026",  # same rule as 0018, in Business guidelines
  )
  def test_transient_failure_retries_preserve_event_identity(self) -> None:
    """A failed delivery is retried as the same webhook event."""
    # The receiver refuses each order's first attempt. It counts per order,
    # so a business that is still retrying an earlier test's order cannot
    # use up the refusal meant for this one.
    self.webhook_server.failures_before_success = 1

    checkout_data = self.create_checkout_session(headers=self.get_headers())
    checkout_id = checkout_data["id"]
    complete_response = self.complete_checkout_session(checkout_id)
    order_id = complete_response["order"]["id"]
    deliveries = self._wait_for_events(order_id, 2)

    self.assertGreaterEqual(
      len(deliveries),
      2,
      "failed webhook delivery was not retried (order.md: MUST retry failed "
      "webhook deliveries)",
    )
    self.assertEqual(deliveries[0]["response_status"], 500)
    self.assertEqual(deliveries[1]["response_status"], 200)
    self.assertTrue(
      deliveries[0]["headers"].get("webhook-id"),
      "delivery is missing the required Webhook-Id header",
    )
    self.assertEqual(
      len({delivery["headers"].get("webhook-id") for delivery in deliveries}),
      1,
      "retry attempts must preserve the Webhook-Id of the original event",
    )
    self.assertTrue(
      deliveries[0]["headers"].get("webhook-timestamp"),
      "delivery is missing the required Webhook-Timestamp header",
    )
    self.assertEqual(
      len(
        {
          delivery["headers"].get("webhook-timestamp")
          for delivery in deliveries
        }
      ),
      1,
      "retry attempts must preserve the Webhook-Timestamp of the original "
      "event",
    )
    self.assertTrue(
      all(
        delivery["payload"] == deliveries[0]["payload"]
        for delivery in deliveries
      ),
      "retry attempts must carry the same full order entity",
    )

  # ── order.md "Events": fully populated order entity ─────────────────────
  @spec_assert(
    "REQ-SHOPPING-ORDER-0008",  # full entity on every response, delivery too
    "REQ-SHOPPING-ORDER-0023",  # MUST send "Order created" with full entity
  )
  def test_order_created_event_is_full_order_entity(self) -> None:
    """The 'Order created' delivery body is the full order entity."""
    checkout_id, order_id, event = self._place_order()
    self._assert_full_order_entity(event["payload"], checkout_id, order_id)

  @spec_assert(
    "REQ-SHOPPING-ORDER-0008",  # full entity on every response, delivery too
    "REQ-SHOPPING-ORDER-0024",  # full order entity on updates, not deltas
  )
  def test_update_event_is_full_order_entity(self) -> None:
    """An update delivery is the full current-state snapshot, not a delta.

    The order is updated with the request the fixtures declare for it (the
    sample server's ships the order). Every delivery that shows the order
    changed is checked as a fully populated order entity, so that a delta
    followed by the full entity does not pass. What the update is does not
    matter here: the rule is about the entity an update delivery carries.
    """
    checkout_id, order_id, _ = self._place_order()
    _, updates = self.trigger_order_update(
      order_id, lambda: self._events_for(order_id)
    )
    for update in updates:
      self._assert_full_order_entity(update["payload"], checkout_id, order_id)

  @spec_assert(
    partly(
      "REQ-SHOPPING-ORDER-0001",  # MUST include every line item that existed
      "across the update the fixtures declare (a shipment on the sample "
      "server); no edit or exchange that replaces a line is driven",
    ),
  )
  def test_update_keeps_every_line_item(self) -> None:
    """An order update drops none of the order's line items.

    Given a completed order and its line items as Get Order returns them,
    When the business updates the order with the request the fixtures
    declare,
    Then every update delivery, and Get Order afterwards, still carries each
    of those line items by id.
    """
    _, order_id, _ = self._place_order()
    before, updates = self.trigger_order_update(
      order_id, lambda: self._events_for(order_id)
    )
    ids = [li.get("id") for li in before.get("line_items") or []]
    self.assertTrue(ids, "Get Order returned the order with no line_items")
    self.assertTrue(all(ids), "Get Order returned a line item with no id")
    after = self.get_order(order_id)
    views = [("Get Order after the update", after)] + [
      (f"update delivery {i + 1}", u["payload"]) for i, u in enumerate(updates)
    ]
    for where, view in views:
      kept = {li.get("id") for li in view.get("line_items") or []}
      lost = [i for i in ids if i not in kept]
      self.assertFalse(
        lost,
        f"{where} dropped line items {lost} the order had before the update "
        "(order/index.md Key Concepts: line items MUST include all that ever "
        "existed on the order)",
      )

  # ── order.md "Webhook Signature Verification" ───────────────────────────
  def _signed_event(self) -> dict[str, Any]:
    """Place an order and return its delivery, failing if it is unsigned.

    A delivery with NONE of the signature headers means the business does not
    sign webhook payloads, which order.md states as a MUST. The delivery has
    already arrived by this point, because _place_order fails when none does,
    so there is no question of the capability being absent: the business sent
    an unsigned one. That is the violation, not a reason to stand down.
    """
    _, _, event = self._place_order()
    present = [h for h in _SIGNATURE_HEADERS if event["headers"].get(h)]
    self.assertTrue(
      present,
      "webhook delivery carried none of the RFC 9421 signature headers "
      f"{list(_SIGNATURE_HEADERS)}, so it is not signed the way order.md "
      "Webhook Signature Verification requires. Any further failure in this "
      "module has the same root cause.",
    )
    return event

  @spec_assert(
    "REQ-SHOPPING-ORDER-0021",  # UCP-Agent header with the profile URL
    partly(
      "REQ-SHOPPING-ORDER-0016",  # payloads MUST be signed, stated since 01-11
      "that a signature is present and the Content-Digest matches the body; "
      "the signature is not verified against the signing_keys[] of the "
      "business, so authenticity is checked only as far as the headers",
    ),
    partly(
      "REQ-SHOPPING-ORDER-0022",  # sign payloads with RFC 9421 headers
      "the RFC 9421 headers, their shape and the Content-Digest; "
      "cryptographic verification against the business's signing keys is not "
      "checked",
    ),
  )
  def test_signed_delivery_carries_required_headers_and_digest(self) -> None:
    """A signed delivery carries all four headers; the digest matches."""
    event = self._signed_event()
    headers = event["headers"]
    missing = [h for h in _SIGNATURE_HEADERS if not headers.get(h)]
    self.assertFalse(
      missing,
      f"signed delivery is missing required headers: {missing} "
      "(order.md Webhook Signature Verification)",
    )
    agent = headers["ucp-agent"]
    match = re.search(r'profile="([^"]+)"', agent)
    self.assertIsNotNone(
      match,
      f"UCP-Agent is not an RFC 8941 dictionary with profile=: {agent!r}",
    )
    profile_url = match.group(1).split("?")[0].rstrip("/")
    self.assertTrue(
      profile_url.endswith("/.well-known/ucp"),
      "UCP-Agent profile URL must point at the business's /.well-known/ucp "
      f"(signatures.md UCP-Agent parsing): {agent!r}",
    )
    digest_match = re.search(
      r"sha-256=:([A-Za-z0-9+/=]+):", headers["content-digest"]
    )
    self.assertIsNotNone(
      digest_match,
      f"Content-Digest is not sha-256 (RFC 9530): "
      f"{headers['content-digest']!r}",
    )
    expected = hashlib.sha256(event["raw_body"]).digest()
    self.assertEqual(
      base64.b64decode(digest_match.group(1)),
      expected,
      "Content-Digest does not match the SHA-256 of the raw delivery body",
    )

  @spec_assert(
    "REQ-SHOPPING-ORDER-0016",  # payloads MUST be signed by the business
    "REQ-SHOPPING-ORDER-0022",  # MUST sign payloads per signatures.md
  )
  def test_signature_verifies_with_published_key(self) -> None:
    """The delivery's signature verifies with a key the business publishes.

    Given an order-event delivery,
    When its signature base is rebuilt from the covered components and the
    key whose kid equals keyid is taken from the keys[] (2026-08-25 on) or
    signing_keys[] (2026-04-08) of the profile its UCP-Agent names,
    Then the signature verifies with that key.
    """
    event = self._signed_event()
    headers = event["headers"]
    match = re.search(r'profile="([^"]+)"', headers.get("ucp-agent", ""))
    self.assertIsNotNone(
      match, f"UCP-Agent has no profile URL: {headers.get('ucp-agent')!r}"
    )
    profile = self.client.get(match.group(1))
    self.assert_response_status(profile, 200)
    profile_doc = profile.json()
    self.assertIsInstance(profile_doc, dict, "the profile is not a JSON object")
    keys = profile_doc.get("keys") or profile_doc.get("signing_keys") or []
    self.assertIsInstance(
      keys, list, f"keys[] / signing_keys[] is not a list: {keys!r}"
    )
    self.assertTrue(
      keys,
      f"the profile at {match.group(1)} publishes no keys[] or "
      "signing_keys[], so no "
      "platform can verify its webhooks (order.md Webhook Signature "
      "Verification)",
    )
    try:
      ok, why = http_signatures.verify_message(
        "POST",
        http_signatures.request_authority(
          headers.get("host", ""), flag_value("webhook_base_url")
        ),
        "/" + event["path"],
        headers,
        keys,
      )
    except http_signatures.UnsupportedSignatureError as exc:
      self.skip_not_exercised(f"a signature this suite can't verify: {exc}")
    self.assertTrue(
      ok,
      f"webhook signature does not verify: {why} "
      f"(Signature-Input {headers.get('signature-input')!r})",
    )

  @outside_catalog(
    "signatures.md, REST Request Signing, Signed Components (a page the "
    "catalog doesn't cover): ucp-agent is a required signed component if "
    "the UCP-Agent header is present (footnote **)"
  )
  def test_signature_covers_ucp_agent(self) -> None:
    """The signed components include ucp-agent (binds signer identity).

    signatures.md's REST signing component table requires ``ucp-agent``
    whenever the UCP-Agent header is present, and order.md requires that
    header on every webhook delivery — so a conformant webhook signature
    always covers it (along with the always-required derived components and
    the body components).
    """
    event = self._signed_event()
    signature_input = event["headers"].get("signature-input", "")
    match = re.search(r"\(([^)]*)\)", signature_input)
    self.assertIsNotNone(
      match,
      f"Signature-Input has no component list: {signature_input!r}",
    )
    components = re.findall(r'"([^"]+)"', match.group(1))
    for required in (
      "@method",
      "@authority",
      "@path",
      "content-digest",
      "content-type",
    ):
      self.assertIn(
        required,
        components,
        f"webhook signature does not cover {required!r} "
        f"(signatures.md signed-component table): {signature_input!r}",
      )
    # signatures.md's component table requires ucp-agent whenever the header
    # is present. order.md's example once omitted it; ucp#659 fixed the
    # example on main, so a missing ucp-agent is no longer let through when
    # the server is on that text.
    self._assert_components_covered(components, ("ucp-agent",), signature_input)

  @outside_catalog(
    "signatures.md, REST Request Signing, Signed Components (a page the "
    "catalog doesn't cover): webhook-id and webhook-timestamp are required "
    "signed components if the header is present (footnote ‡), added on main "
    "by ucp#659 after v2026-08-25 was published"
  )
  def test_signature_covers_webhook_event_headers(self) -> None:
    """The signed components include webhook-id and webhook-timestamp.

    signatures.md, Signed Components, footnote (double dagger): webhook-id
    and webhook-timestamp are required signed components if the header is
    present, because webhook deliveries carry no Idempotency-Key and these
    two headers are the only per-event replay signal. order.md requires both
    headers on every delivery (checked by
    test_delivery_carries_standard_webhook_headers), so a conformant
    signature covers both.
    """
    event = self._signed_event()
    signature_input = event["headers"].get("signature-input", "")
    match = re.search(r"\(([^)]*)\)", signature_input)
    self.assertIsNotNone(
      match,
      f"Signature-Input has no component list: {signature_input!r}",
    )
    components = re.findall(r'"([^"]+)"', match.group(1))
    required = tuple(
      header
      for header in ("webhook-id", "webhook-timestamp")
      if event["headers"].get(header)
    )
    self.assertTrue(
      required,
      "delivery carries neither Webhook-Id nor Webhook-Timestamp, so there "
      "is no event header for the signature to cover",
    )
    self._assert_components_covered(components, required, signature_input)

  def _assert_components_covered(
    self,
    components: list[str],
    required: tuple[str, ...],
    signature_input: str,
  ) -> None:
    """Fail if the signature leaves out a required component.

    ucp#659 is on main but in no published release yet, so a server that
    still implements v2026-08-25 or earlier is not graded against it: the
    test is skipped as not applicable for that server instead. Only a
    server that advertises a newer version (or none) is failed. Like
    skip_unless_server_implements, this stands aside when version gating
    is off or the server's profile is not known.
    """
    missing = [c for c in required if c not in components]
    if missing and not self._graded_on_ucp659():
      self.skip_not_applicable(
        f"webhook signature does not cover {missing}, and the server "
        f"implements {self.advertised_release(_ORDER_CAPABILITY)}; ucp#659 "
        "added this coverage on main after v2026-08-25"
      )
    self.assertFalse(
      missing,
      f"webhook signature does not cover {missing} "
      f"(signatures.md signed-component table): {signature_input!r}",
    )

  def _graded_on_ucp659(self) -> bool:
    """Whether the server implements text newer than v2026-08-25."""
    gating = flag_value("version_gating")
    if (gating is not None and str(gating).strip().lower() == "off") or (
      self.server_profile is None
    ):
      return True
    advertised = self.advertised_release(_ORDER_CAPABILITY)
    if not advertised or not VERSION_RE.match(advertised):
      return True
    return advertised > "2026-08-25"


if __name__ == "__main__":
  absltest.main()
