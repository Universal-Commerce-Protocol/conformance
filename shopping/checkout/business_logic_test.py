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

"""Business logic and totals tests for the UCP Shopping vertical."""

from absl.testing import absltest
from framework.decorators import (
  no_rule,
  partly,
  requires_capability,
  spec_assert,
)
from shopping.base import (
  quantity_unit_machine_identity,
  ShoppingIntegrationTestBase,
)
from ucp_sdk.models.schemas.shopping import checkout as checkout

try:
  from ucp_sdk.models.schemas.shopping.payment import (
    Payment,
  )
except ImportError:
  from ucp_sdk.models.schemas.common.types.payment import (
    Payment,
  )
from ucp_sdk.models.schemas.shopping.types import item_update_request
from ucp_sdk.models.schemas.shopping.types import line_item_update_request

# Rebuild models to resolve forward references
checkout.Checkout.model_rebuild(_types_namespace={"Payment": Payment})

# The release (ucp#451) that made buyer consent a map of reverse-DNS purposes,
# each confirmed with `granted` and `source`. Earlier releases send booleans.
CONSENT_PURPOSE_MAP_VERSION = "2026-08-25"


@requires_capability("dev.ucp.shopping.checkout")
class BusinessLogicTest(ShoppingIntegrationTestBase):
  """Tests for business logic and calculations.

  Validated Paths:
  - POST /checkout-sessions
  - PUT /checkout-sessions/{id}
  - GET /checkout-sessions/{id}
  """

  @spec_assert(
    partly(
      "REQ-SHOPPING-CHECKOUT-0016",  # line total MUST be price x quantity
      "a quantity of 1 with integer prices only, so scale and rounding "
      "aren't checked",
    ),
    "REQ-SHOPPING-CHECKOUT-0134",  # Exactly one "total" MUST be present
  )
  def test_totals_calculation_on_create(self):
    """Test that totals are calculated correctly upon checkout creation.

    Given a request to create a checkout session with a specific item,
    When the checkout is created with an incorrect title/price in the request,
    Then the server should return a checkout where line item totals, subtotal,
    and grand total correctly reflect the database price, ignoring client
    input.
    """
    expected_price = self.fixture_ctx.get_test_price()

    # Create checkout (client cannot send title/price per schema). The server
    # should use the authoritative price from its DB (which matches our config).
    response_json = self.create_checkout_session(select_fulfillment=False)
    checkout_obj = checkout.Checkout(**response_json)

    # Verify Line Item Calculations
    line_item = checkout_obj.line_items[0]
    li_subtotal = next(
      (t.amount for t in line_item.totals if t.type == "subtotal"), 0
    )
    li_total = next(
      (t.amount for t in line_item.totals if t.type == "total"), 0
    )

    self.assertEqual(
      li_subtotal,
      expected_price,
      f"Line item subtotal should match DB price {expected_price}",
    )
    self.assertEqual(
      li_total,
      expected_price,
      f"Line item total should match DB price {expected_price}",
    )

    # Verify Totals Breakdown
    self.assert_totals_consistent(checkout_obj, expected_price)

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0134",  # Exactly one "total" MUST be present
  )
  def test_totals_recalculation_on_update(self):
    """Test that totals are recalculated correctly upon checkout update.

    Given an existing checkout session with 1 item,
    When the line item quantity is updated to 2,
    Then the server should return the updated checkout with a total amount of
    2 * price.
    """
    response_json = self.create_checkout_session(select_fulfillment=False)
    checkout_obj = checkout.Checkout(**response_json)
    checkout_id = checkout_obj.id

    expected_price = self.fixture_ctx.get_test_price()

    # Update quantity to 2.
    item_update = item_update_request.ItemUpdateRequest(
      id=checkout_obj.line_items[0].item.id,
    )
    line_item_update = line_item_update_request.LineItemUpdateRequest(
      id=checkout_obj.line_items[0].id,
      item=item_update,
      quantity=2,
    )
    update_payload = self.checkout_update_payload(
      checkout_obj, line_items=[line_item_update]
    )

    response = self.client.put(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      json=update_payload,
      headers=self.get_headers(),
    )
    self.assert_response_status(response, 200)

    updated_checkout = checkout.Checkout(**response.json())
    expected_total = expected_price * 2
    self.assert_totals_consistent(updated_checkout, expected_total)

  @no_rule(
    "buyer_consent.md: the business advertises each purpose and segment"
    " (buyer_consent.json requires granted, source and description) and the"
    " platform confirms by echoing them; the test checks that shape and that"
    " a confirm leaves the advertised set unchanged, which the page describes"
    " without a keyword. Completeness (REQ-SHOPPING-BUYER-CONSENT-0005) is"
    " not observable over the wire"
  )
  @requires_capability("dev.ucp.shopping.buyer_consent")
  def test_buyer_consent(self):
    """Test that buyer consent is exchanged in the shape of the target release.

    From 2026-08-25 (ucp#451) consent is a map of reverse-DNS purposes that the
    business advertises and the platform confirms; see
    `_check_consent_advertise_and_confirm`.

    For 2026-04-08:
    Given a checkout creation payload including buyer consent preferences
    (marketing=True, analytics=False),
    When the checkout session is created,
    Then the returned checkout object should correctly reflect these consent
    values.
    """
    if self.ucp_version >= CONSENT_PURPOSE_MAP_VERSION:
      self._check_consent_advertise_and_confirm()
      return

    create_payload = self.create_checkout_payload()

    # Consent is sent as a plain mapping: in newer SDK releases
    # `buyer_consent.Consent` is a `TypeAliasType`
    # (dict[ReverseDomainName, ConsentPurpose]) and cannot be instantiated
    # with keyword arguments, so a dict keeps this test working across
    # SDK versions.
    consent_dict = {
      "marketing": True,
      "analytics": False,
      "sale_of_data": False,
    }

    create_payload_dict = create_payload.model_dump(
      mode="json", by_alias=True, exclude_none=True
    )
    create_payload_dict["buyer"] = {
      "first_name": "Consent",
      "last_name": "Tester",
      "email": "consent@example.com",
      "consent": consent_dict,
    }

    response = self.client.post(
      self.get_shopping_url("/checkout-sessions"),
      json=create_payload_dict,
      headers=self.get_headers(),
    )
    self.assert_response_status(response, [200, 201])
    checkout_id = checkout.Checkout(**response.json()).id

    response = self.client.get(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      headers=self.get_headers(),
    )
    self.assert_response_status(response, 200)

    checkout_obj = checkout.Checkout(**response.json())
    self.assertTrue(checkout_obj.buyer, "Buyer info missing")

    # buyer is types.buyer.Buyer, consent is in extra fields
    consent_data = getattr(checkout_obj.buyer, "consent", None)
    self.assertTrue(consent_data, "Consent info missing")

    if isinstance(consent_data, dict):
      self.assertTrue(
        consent_data.get("marketing"),
        f"Marketing consent not persisted. Resp: {consent_data}",
      )
      self.assertFalse(
        consent_data.get("analytics"),
        f"Analytics consent not persisted. Resp: {consent_data}",
      )
    else:
      self.assertTrue(
        getattr(consent_data, "marketing", False),
        f"Marketing consent not persisted. Resp: {consent_data}",
      )
      self.assertFalse(
        getattr(consent_data, "analytics", True),
        f"Analytics consent not persisted. Resp: {consent_data}",
      )

  def _check_consent_advertise_and_confirm(self):
    """Check the 2026-08-25 advertise and confirm flow for buyer consent.

    Given a checkout created with a buyer and no consent (requirement 3: a
    business ignores purposes it has not advertised, so a platform has nothing
    to send yet),
    When the platform confirms every advertised purpose and segment with
    `granted` and `source` (requirement 2), changing one purpose to a
    platform-sourced choice,
    Then the checkout still advertises the same purposes and segments in the
    response shape, and the changed purpose holds either that choice with
    `source: "platform"` or a business-sourced value.

    Whether a business must record a platform-sourced confirm is not settled
    by the extension (ucp#1113), so recording is not required here.
    """
    buyer = {
      "first_name": "Consent",
      "last_name": "Tester",
      "email": "consent@example.com",
    }
    created = self.create_checkout_session(
      buyer=buyer, select_fulfillment=False
    )
    advertised = (created.get("buyer") or {}).get("consent")
    if not advertised:
      self.skip_not_exercised(
        "the business advertises dev.ucp.shopping.buyer_consent but the"
        " checkout response carries no buyer.consent options to confirm"
      )
    self._assert_consent_advertised(advertised, "create response")

    # Echo every advertised key; the platform states a buyer choice for one.
    purpose = sorted(advertised)[0]
    choice = not advertised[purpose]["granted"]
    confirm = {
      key: self._consent_confirm_entry(value)
      for key, value in advertised.items()
    }
    confirm[purpose]["granted"] = choice
    confirm[purpose]["source"] = "platform"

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
      "buyer": {**buyer, "consent": confirm},
    }
    if created.get("payment"):
      update_payload["payment"] = {
        "instruments": created["payment"].get("instruments") or []
      }
    response = self.client.put(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      json=update_payload,
      headers=self.get_headers(),
    )
    self.assert_response_status(response, 200)
    updated = (response.json().get("buyer") or {}).get("consent")
    self.assertTrue(
      updated, "buyer.consent is missing from the response to the confirm"
    )
    self._assert_consent_advertised(updated, "update response")

    response = self.client.get(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      headers=self.get_headers(),
    )
    self.assert_response_status(response, 200)
    current = (response.json().get("buyer") or {}).get("consent")
    self.assertTrue(
      current, "buyer.consent is missing after the platform confirmed it"
    )
    self._assert_consent_advertised(current, "read after confirm")

    self.assertEqual(
      set(current),
      set(advertised),
      "The advertised purposes changed after a confirm that echoed them",
    )
    for key, value in advertised.items():
      self.assertEqual(
        set(current[key].get("segments") or {}),
        set(value.get("segments") or {}),
        f"The advertised segments of {key} changed after a confirm that"
        " echoed them",
      )

    recorded = current[purpose]
    if recorded["source"] == "platform":
      self.assertEqual(
        recorded["granted"],
        choice,
        f"{purpose} reports source 'platform' but not the granted value the"
        f" platform confirmed. Resp: {recorded}",
      )

  def _assert_consent_advertised(self, consent, where):
    """Assert a consent map has the response shape of buyer_consent.json."""
    self.assertIsInstance(consent, dict, f"buyer.consent in {where}")
    for key, purpose in consent.items():
      self._assert_consent_value(purpose, f"{key} in {where}")
      if "segments" not in purpose:
        continue
      segments = purpose["segments"]
      self.assertIsInstance(
        segments, dict, f"{key}.segments in {where} is not an object"
      )
      for segment_key, segment in segments.items():
        self._assert_consent_value(segment, f"{segment_key} in {where}")

  def _assert_consent_value(self, value, label):
    """Assert one advertised purpose or segment carries its required fields."""
    self.assertIsInstance(value, dict, f"{label} is not an object")
    self.assertIsInstance(
      value.get("granted"), bool, f"{label} has no boolean granted"
    )
    self.assertIn(
      value.get("source"),
      ("business", "platform"),
      f"{label} has no valid source",
    )
    self.assertIsInstance(
      value.get("description"), str, f"{label} has no description"
    )

  @staticmethod
  def _consent_confirm_entry(advertised):
    """Echo an advertised purpose as a confirm: granted, source, segments."""
    entry = {"granted": advertised["granted"], "source": advertised["source"]}
    if advertised.get("segments"):
      entry["segments"] = {
        key: {"granted": segment["granted"], "source": segment["source"]}
        for key, segment in advertised["segments"].items()
      }
    return entry

  @no_rule(
    "checkout/index.md, Update Checkout: the request 'will replace the "
    "existing checkout session state on the business side', with no "
    "keyword"
  )
  def test_buyer_info_persistence(self):
    """Test that buyer information is persisted on update.

    Given an existing checkout session,
    When the session is updated with new buyer details (email, name),
    Then the retrieved checkout session should reflect these updated buyer
    details.
    """
    response_json = self.create_checkout_session(select_fulfillment=False)
    checkout_obj = checkout.Checkout(**response_json)
    checkout_id = checkout_obj.id

    # Update with buyer info. The shared payload helper carries the rest of
    # the checkout over, and copes with a checkout that has no `payment`
    # member, which the schema leaves optional.
    update_payload = self.checkout_update_payload(
      checkout_obj,
      buyer={
        "email": "test@example.com",
        "first_name": "Test",
        "last_name": "User",
      },
    )

    response = self.client.put(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      json=update_payload,
      headers=self.get_headers(),
    )
    self.assert_response_status(response, 200)

    # GET and verify
    response = self.client.get(
      self.get_shopping_url(f"/checkout-sessions/{checkout_id}"),
      headers=self.get_headers(),
    )
    checkout_obj = checkout.Checkout(**response.json())
    self.assertTrue(checkout_obj.buyer, "Buyer info missing")
    self.assertEqual(
      checkout_obj.buyer.email, "test@example.com", "Email mismatch"
    )
    self.assertEqual(
      checkout_obj.buyer.first_name, "Test", "First name mismatch"
    )

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0003",  # compare quantity_unit machine identities
    "REQ-SHOPPING-CHECKOUT-0005",  # reject unreconcilable unit with error
  )
  def test_quantity_unit_machine_identity_comparison_and_mismatch_rejection(
    self,
  ) -> None:
    """Business compares `quantity_unit` identities and rejects mismatches.

    Given a checkout session with an item whose authoritative sale basis has
    machine identity `(unit, scale)`,
    When the platform updates the line with the same `(unit, scale)` and a
    different `display_text`, then updates it with an incompatible `(unit,
    scale)` (e.g., hours instead of count),
    Then the matching update succeeds without new errors and updates the
    quantity, while the mismatched update is rejected with a recoverable error
    and leaves the line at its previous authoritative state.
    """
    sku = (
      self.fixture_ctx.get_measured_item_sku()
      or self.fixture_ctx.get_test_sku()
    )
    created = self.create_checkout_session(
      item_id=sku, quantity=1, select_fulfillment=False
    )
    checkout_id = created["id"]
    lines = created.get("line_items") or []
    self.assertTrue(lines, f"checkout has no line_items: {created}")
    before_line = lines[0]
    before_item = before_line.get("item")
    self.assertIsInstance(
      before_item, dict, f"checkout line_items[0].item is invalid: {created}"
    )
    raw_qu = before_item.get("quantity_unit")
    auth_identity = quantity_unit_machine_identity(raw_qu)
    self.assertIsNotNone(
      auth_identity,
      f"checkout line_items[0].item.quantity_unit is malformed: {raw_qu!r}",
    )
    auth_unit, auth_scale = auth_identity

    # 1. Explicit assertion with matching (unit, scale) and alternate
    #    display_text MUST match and apply the updated quantity.
    matching_payload = self.checkout_update_payload(
      checkout.Checkout(**created)
    )
    matching_payload["line_items"][0]["quantity"] = 2
    matching_payload["line_items"][0]["item"]["quantity_unit"] = {
      "unit": auth_unit,
      "scale": auth_scale,
      "display_text": "alt-unit-label",
    }
    url = self.get_shopping_url(f"/checkout-sessions/{checkout_id}")
    matching_resp = self.client.put(
      url, json=matching_payload, headers=self.get_headers()
    )
    self.assert_response_status(matching_resp, 200)
    matching_checkout = self.checkout_from(
      matching_resp, "Update Checkout with matching quantity_unit"
    )

    # 2. Assertion with an incompatible unit identity MUST be rejected with a
    #    recoverable error and leave the line at its previous state.
    mismatch_unit = "HUR" if auth_unit != "HUR" else "LTR"
    mismatch_payload = self.checkout_update_payload(
      checkout.Checkout(**matching_checkout)
    )
    mismatch_payload["line_items"][0]["quantity"] = 3
    mismatch_payload["line_items"][0]["item"]["quantity_unit"] = {
      "unit": mismatch_unit,
      "scale": 1,
      "display_text": "hr" if mismatch_unit == "HUR" else "0.1 L",
    }
    mismatch_resp = self.client.put(
      url, json=mismatch_payload, headers=self.get_headers()
    )
    self.assertTrue(
      mismatch_resp.status_code == 200
      or 400 <= mismatch_resp.status_code < 500,
      "Expected HTTP 200 or 4xx for mismatched quantity_unit update, got "
      f"HTTP {mismatch_resp.status_code}: {mismatch_resp.text[:500]}",
    )
    try:
      mismatch_body = mismatch_resp.json()
    except ValueError:
      mismatch_body = mismatch_resp.text

    after_mismatch_checkout = None
    if not (
      isinstance(mismatch_body, dict)
      and isinstance(mismatch_body.get("line_items"), list)
    ):
      get_resp = self.client.get(url, headers=self.get_headers())
      self.assert_response_status(get_resp, 200)
      after_mismatch_checkout = self.checkout_from(
        get_resp, "Get Checkout after mismatched quantity_unit"
      )

    self.assert_quantity_unit_comparison(
      before_line,
      matching_checkout,
      mismatch_body,
      baseline_messages=created.get("messages"),
      after_mismatch_checkout=after_mismatch_checkout,
      expected_matching_qty=2,
      where=f"PUT /checkout-sessions/{checkout_id}",
    )

  @spec_assert(
    partly(
      "REQ-SHOPPING-CHECKOUT-0015",  # include quantity_unit when != ('C62', 0)
      "checks Create Checkout lines only; cart and order lines are not checked",
    ),
  )
  def test_measured_item_echoes_non_default_quantity_unit(self) -> None:
    """Line includes `item.quantity_unit` when sale basis != ('C62', 0).

    Given a declared `measured_item_sku` whose sale basis differs from the
    default `("C62", 0)`,
    When a checkout session is created for that item,
    Then the returned line item carries a valid non-default
    `item.quantity_unit` with non-empty `display_text`.
    """
    sku = self.require_trigger("measured_item_sku")
    created = self.create_checkout_session(
      item_id=sku, select_fulfillment=False
    )
    lines = created.get("line_items") or []
    self.assertTrue(lines, f"checkout has no line_items: {created}")
    self.assert_non_default_quantity_unit(
      lines[0], where=f"checkout line_items[0] ({sku!r})"
    )

  @spec_assert(
    partly(
      "REQ-SHOPPING-CHECKOUT-0019",  # include unit_price when pricing != sale
      "checks Create Checkout lines only; cart and order lines are not checked",
    ),
  )
  def test_line_item_includes_unit_price_when_pricing_basis_differs(
    self,
  ) -> None:
    """Line includes `item.unit_price` when pricing basis != sale basis.

    Given a declared `unit_price_item_sku` whose transactional pricing basis
    differs from its sale basis,
    When a checkout session is created for that item,
    Then the returned line item carries a valid `item.unit_price` whose
    pricing basis differs from its sale basis.
    """
    sku = self.require_trigger("unit_price_item_sku")
    created = self.create_checkout_session(
      item_id=sku, select_fulfillment=False
    )
    lines = created.get("line_items") or []
    self.assertTrue(lines, f"checkout has no line_items: {created}")
    self.assert_line_pricing_basis_unit_price(
      lines[0],
      created.get("currency"),
      where=f"checkout line_items[0] ({sku!r})",
    )


if __name__ == "__main__":
  absltest.main()
