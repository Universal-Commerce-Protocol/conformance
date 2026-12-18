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

"""Conformance test for consent entries a business never advertised.

buyer-consent.md, normative requirement 3 ("Advertised set is
authoritative"), says: "Businesses MUST ignore purposes and segments in a
request that were not advertised in a prior response." That is
REQ-SHOPPING-BUYER-CONSENT-0010, a MUST since 2026-08-25, and no test sends
an unadvertised purpose or segment today. `test_buyer_consent` echoes only
the advertised keys.

The test creates a checkout with a buyer and reads the consent options the
business advertises. It then confirms every advertised purpose and segment
unchanged, as requirement 2 asks, and adds two entries the business cannot
have advertised: a purpose under the documentation domain `com.example`,
and, under each advertised purpose, a segment under the same domain.

"Ignore" is checked through what the business reports afterwards. The
update must not be refused, and neither the update response nor a later
Get Checkout may list an unadvertised purpose, or an unadvertised segment
under an advertised purpose. A business that rejects the update because of
the extra entries, or that stores and echoes them, has not ignored them.

Deliberately not asserted, because it would be stricter than the rule:

- The advertised values after the confirm. Requirement 3 says nothing
  about them, and whether a business records a platform confirm is still
  open (ucp#1113).
- A warning or error message about the ignored entries. The extension
  names none.
- A checkout that carries no `buyer.consent` at all after the update.
  Such a checkout lists no unadvertised entry, so it does not show one
  being kept. An in-band refusal of the update is not such a checkout:
  it fails, as an HTTP 4xx refusal does.
"""

from absl.testing import absltest
from framework.decorators import requires_capability
from framework.decorators import spec_assert
from shopping.base import build_consent_confirmation
from shopping.base import ShoppingIntegrationTestBase
from ucp_sdk.models.schemas.shopping import checkout as checkout_model

_CONSENT_CAPABILITY = "dev.ucp.shopping.buyer_consent"

# Reverse domain names under the documentation domain that name no consent
# purpose or segment any business advertises.
_UNADVERTISED_PURPOSE = "com.example.ucp_conformance_unadvertised"
_UNADVERTISED_SEGMENT = "com.example.ucp_conformance_unadvertised_channel"

_BUYER = {
  "first_name": "Consent",
  "last_name": "Tester",
  "email": "consent@example.com",
}


def _confirm_entry(advertised: dict) -> dict:
  """Echo an advertised purpose or segment unchanged, as a confirm."""
  entry = {"granted": advertised["granted"], "source": advertised["source"]}
  if isinstance(advertised.get("segments"), dict):
    entry["segments"] = {
      key: {"granted": segment["granted"], "source": segment["source"]}
      for key, segment in advertised["segments"].items()
      if isinstance(segment, dict)
      and "granted" in segment
      and "source" in segment
    }
  return entry


def unadvertised_entries(consent: object) -> list[str]:
  """Return the unadvertised entries a consent map reports, if any."""
  if not isinstance(consent, dict):
    return []
  found = []
  if _UNADVERTISED_PURPOSE in consent:
    found.append(_UNADVERTISED_PURPOSE)
  for key, purpose in consent.items():
    if not isinstance(purpose, dict):
      continue
    segments = purpose.get("segments")
    if isinstance(segments, dict) and _UNADVERTISED_SEGMENT in segments:
      found.append(f"{key}.segments.{_UNADVERTISED_SEGMENT}")
  return found


@requires_capability(_CONSENT_CAPABILITY)
class BuyerConsentUnadvertisedTest(ShoppingIntegrationTestBase):
  """A business ignores consent entries it did not advertise.

  Validated Paths:
  - POST /checkout-sessions
  - PUT /checkout-sessions/{id}
  - GET /checkout-sessions/{id}
  """

  @spec_assert(
    "REQ-SHOPPING-BUYER-CONSENT-0010",  # unadvertised entries MUST be ignored
  )
  def test_unadvertised_consent_entries_are_ignored(self) -> None:
    """Unadvertised purposes and segments are neither refused nor kept.

    Given a checkout whose business advertised its consent options,
    When the platform confirms every advertised entry unchanged and adds a
    purpose and segments the business never advertised,
    Then the update is not refused, and neither its response nor a later
    Get Checkout lists any of the unadvertised entries.
    """
    created = self.create_checkout_session(
      buyer=_BUYER, select_fulfillment=False
    )
    advertised = (created.get("buyer") or {}).get("consent")
    if not isinstance(advertised, dict) or not advertised:
      self.skip_not_exercised(
        "the business advertises dev.ucp.shopping.buyer_consent but the"
        " checkout response carries no buyer.consent options"
      )

    confirm = {
      key: _confirm_entry(value)
      for key, value in advertised.items()
      if isinstance(value, dict) and "granted" in value and "source" in value
    }
    if not confirm:
      self.skip_not_exercised(
        "the checkout response carries buyer.consent but no purpose with"
        " granted and source, so there is no advertised purpose to confirm"
      )
    for entry in confirm.values():
      entry.setdefault("segments", {})[_UNADVERTISED_SEGMENT] = {
        "granted": True,
        "source": "platform",
      }
    confirm[_UNADVERTISED_PURPOSE] = {"granted": True, "source": "platform"}

    # checkout.json marks `id` and `currency` as `ucp_request: "omit"`, so
    # the update carries only fields a platform may send. A line that names
    # a parent keeps it, so a business that expands bundles sees the same
    # lines it returned.
    checkout_id = created["id"]
    line_items = []
    for line_item in created["line_items"]:
      entry = {
        "id": line_item["id"],
        "item": {"id": line_item["item"]["id"]},
        "quantity": line_item["quantity"],
      }
      if line_item.get("parent_id"):
        entry["parent_id"] = line_item["parent_id"]
      line_items.append(entry)
    update_payload = {
      "line_items": line_items,
      "buyer": {**_BUYER, "consent": confirm},
    }
    if created.get("payment"):
      update_payload["payment"] = {
        "instruments": created["payment"].get("instruments") or []
      }

    url = self.get_shopping_url(f"/checkout-sessions/{checkout_id}")
    response = self.client.put(
      url, json=update_payload, headers=self.get_headers()
    )
    self.assertEqual(
      response.status_code,
      200,
      "Update Checkout with unadvertised consent entries must not be"
      f" refused: the business MUST ignore them. Got {response.status_code}:"
      f" {response.text}",
    )
    # An in-band refusal (HTTP 200, `ucp.status: "error"`, no resource)
    # carries no buyer.consent either, so it must fail here rather than
    # pass the checks below.
    updated = self.checkout_from(
      response,
      "Update Checkout with unadvertised consent entries (the business MUST"
      " ignore them, not refuse the update)",
    )
    self.assertEqual(
      updated.get("id"),
      checkout_id,
      "Update Checkout answered with a different checkout id",
    )
    self._assert_ignored(updated, "the update response")

    response = self.client.get(url, headers=self.get_headers())
    self.assert_response_status(response, 200)
    read = self.checkout_from(response, "Get Checkout after the update")
    self._assert_ignored(read, "Get Checkout after the update")

  def _assert_ignored(self, body: dict, where: str) -> None:
    """Fail if the checkout in `body` reports an unadvertised entry."""
    consent = (body.get("buyer") or {}).get("consent")
    kept = unadvertised_entries(consent)
    self.assertFalse(
      kept,
      f"{where} lists consent entries the business never advertised:"
      f" {kept}. Businesses MUST ignore purposes and segments in a request"
      f" that were not advertised in a prior response. Resp: {consent}",
    )


@requires_capability(_CONSENT_CAPABILITY)
class BuyerConsentDependencyTest(ShoppingIntegrationTestBase):
  """A business refuses completion when confirmed consent lacks required data.

  Validated Paths:
  - POST /checkout-sessions
  - PUT /checkout-sessions/{id}
  - POST /checkout-sessions/{id}/complete
  - GET /checkout-sessions/{id}
  """

  @spec_assert(
    "REQ-SHOPPING-BUYER-CONSENT-0003",  # must not complete with unmet dep
    "REQ-SHOPPING-BUYER-CONSENT-0004",  # surface missing dep via error flow
  )
  def test_consent_unmet_dependency_blocks_completion_with_error(self) -> None:
    """Unmet consent data dependency blocks completion and surfaces error.

    Given a checkout whose declared `consent_with_dependency` purpose/segment
    is confirmed while omitting its required `missing_buyer_field`,
    When the platform attempts to complete the checkout,
    Then the checkout does not transition to `completed` (and produces no
    order) and surfaces the missing dependency via standard Error Handling.
    """
    dep = self.require_trigger("consent_with_dependency")
    buyer_base = dict(_BUYER)
    created = self.create_checkout_session(buyer=buyer_base)
    checkout_id = created["id"]
    advertised = (created.get("buyer") or {}).get("consent")
    confirm_consent = build_consent_confirmation(
      advertised,
      grant_purpose=dep["purpose"],
      grant_segment=dep.get("segment"),
    )
    buyer_payload = {**buyer_base, "consent": confirm_consent}
    buyer_payload.pop(dep["missing_buyer_field"], None)

    checkout_obj = checkout_model.Checkout(**created)
    self.update_checkout_session(checkout_obj, buyer=buyer_payload)

    complete_resp = self.attempt_complete_checkout(checkout_id)
    get_resp = self.client.get(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      headers=self.get_headers(),
    )
    after_checkout = get_resp.json() if get_resp.status_code == 200 else None
    self.assert_consent_unmet_dependency_completion(
      complete_resp,
      after_checkout=after_checkout,
      where=f"POST /checkout-sessions/{checkout_id}/complete ({dep!r})",
    )


if __name__ == "__main__":
  absltest.main()
