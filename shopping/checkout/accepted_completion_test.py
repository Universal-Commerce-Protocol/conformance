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

"""Conformance tests for a checkout in `complete_in_progress`.

checkout/index.md defines `complete_in_progress` as "the Complete Checkout
request was accepted and the Business is processing the order", and states
two rules for the Business while a checkout has that status:

- Status Values: "The response **MUST NOT** contain `order`."
  (REQ-SHOPPING-CHECKOUT-0021)
- Accepted completion, and Update Checkout in rest.md: "If the Business
  receives a new Update Checkout request, it **MUST** leave the Checkout
  unchanged and return the current Checkout with a recoverable error
  Message." (REQ-SHOPPING-CHECKOUT-0028, REQ-SHOPPING-CHECKOUT-0245)

Both are MUSTs since 2026-08-25. No test checks them today: the suite polls
an accepted completion until it settles, but never looks at the in-progress
responses themselves.

Each test gets a checkout ready and completes it. A business that completes
synchronously never answers `complete_in_progress`, so both tests skip as
not exercised there; that is the common case, and the sample server's.

The update test sends a new Update Checkout on purpose. The Platform MUST
NOT do that, but the spec states what the Business does when it gets one,
so the suite plays a platform that breaks the rule to check it. The update
asks for one more of every line item, so "unchanged" is visible in the
quantities: the update response and a later Get Checkout must still carry
the quantities the in-progress checkout had.

Deliberately not asserted:

- The checkout's `status` after the update. Processing goes on, so a later
  read may show `completed` or `canceled`; the rule is that the update
  changes nothing, not that the status stands still.
- A particular error `code` or `path`. The rule names neither.
- An update that arrives after the checkout settled. A business that
  answers it as an update to a completed checkout is outside this rule,
  so the test skips as not exercised when a 4xx refusal whose body is
  not the `complete_in_progress` checkout, or an HTTP 200 Error
  Response, is followed by a Get Checkout that shows the checkout left
  `complete_in_progress`, and when the update itself answers HTTP 200
  with the unchanged `completed` or `canceled` checkout and an
  unrecoverable error message. HTTP 5xx, a non-JSON HTTP 200, and a 4xx
  whose body is the `complete_in_progress` checkout fail instead of
  skipping.
"""

import time
from typing import Any

from absl.testing import absltest
from framework.decorators import spec_assert
from shopping.base import ShoppingIntegrationTestBase
from shopping.base import describe_messages
from shopping.base import error_messages

IN_PROGRESS = "complete_in_progress"


def line_quantities(body: Any) -> dict[str, Any]:
  """Return each line item's quantity, by line item id."""
  if not isinstance(body, dict):
    return {}
  return {
    line["id"]: line.get("quantity")
    for line in body.get("line_items") or []
    if isinstance(line, dict) and line.get("id")
  }


def recoverable_errors(body: Any) -> list[dict[str, Any]]:
  """Return the error messages with `severity: "recoverable"`."""
  return [m for m in error_messages(body) if m.get("severity") == "recoverable"]


class AcceptedCompletionTest(ShoppingIntegrationTestBase):
  """What a business answers while a completion is in progress.

  Validated Paths:
  - POST /checkout-sessions
  - PUT /checkout-sessions/{id}
  - POST /checkout-sessions/{id}/complete
  - GET /checkout-sessions/{id}
  """

  def _complete_in_progress(self) -> dict[str, Any]:
    """Complete a ready checkout; return it if the answer is in progress.

    Skips as not exercised when the business answers anything other than
    `complete_in_progress`, such as a synchronous `completed`.
    """
    created = self.create_checkout_session(buyer=self.DEFAULT_BUYER)
    checkout_id = created["id"]
    ready = self.ensure_buyer(created)
    response = self.attempt_complete_checkout(checkout_id)
    self.assert_response_status(response, 200)
    body = self.checkout_from(response, "Complete Checkout")
    if body.get("status") != IN_PROGRESS:
      self.skip_not_exercised(
        "Complete Checkout answered status"
        f" {body.get('status')!r}, not 'complete_in_progress' (the checkout"
        f" read back as {ready.get('status')!r} before completion), so there"
        " is no in-progress checkout to check"
      )
    self.assertEqual(
      body.get("id"),
      checkout_id,
      "Complete Checkout answered with a different checkout id",
    )
    return body

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0021",  # complete_in_progress MUST NOT carry order
  )
  def test_in_progress_checkout_carries_no_order(self) -> None:
    """No `complete_in_progress` response carries `order`.

    Given a ready checkout,
    When Complete Checkout is accepted with `complete_in_progress`,
    Then neither that response nor any Get Checkout that still reports
    `complete_in_progress` contains `order`.
    """
    body = self._complete_in_progress()
    checkout_id = body["id"]
    self._assert_no_order(body, "The Complete Checkout response")

    url = self.get_shopping_url(f"/checkout-sessions/{checkout_id}")
    for poll in range(1, self.COMPLETION_POLLS + 1):
      time.sleep(self.COMPLETION_POLL_SECONDS)
      response = self.client.get(url, headers=self.get_headers())
      self.assert_response_status(response, 200)
      read = self.checkout_from(response, "Get Checkout during completion")
      if read.get("status") != IN_PROGRESS:
        break
      self._assert_no_order(read, f"Get Checkout #{poll}")

  def _assert_no_order(self, body: dict[str, Any], where: str) -> None:
    """Fail if an in-progress checkout carries `order`."""
    self.assertNotIn(
      "order",
      body,
      f"{where} reports status 'complete_in_progress' and contains"
      f" `order`: {body.get('order')!r}. While the business is processing"
      " the order the response MUST NOT contain `order`; `order` belongs to"
      " `completed`.",
    )

  @spec_assert(
    "REQ-SHOPPING-CHECKOUT-0028",  # update in progress: unchanged + error
    "REQ-SHOPPING-CHECKOUT-0245",  # the same rule in the REST binding
  )
  def test_update_during_completion_changes_nothing(self) -> None:
    """An Update Checkout during `complete_in_progress` changes nothing.

    Given a checkout whose Complete Checkout was accepted with
    `complete_in_progress`,
    When the platform sends a new Update Checkout that asks for one more of
    every line item,
    Then the business returns the current checkout, with the quantities it
    had, and a recoverable error message; and a later Get Checkout still
    has those quantities.
    """
    body = self._complete_in_progress()
    checkout_id = body["id"]
    before = line_quantities(body)
    if not before:
      self.skip_not_exercised(
        "the complete_in_progress checkout lists no line items with an id"
        " and quantity, so a change to them could not be seen"
      )

    line_items = []
    for line in body["line_items"]:
      if not isinstance(line, dict) or not line.get("id"):
        continue
      entry = {
        "id": line["id"],
        "item": {"id": (line.get("item") or {}).get("id")},
        "quantity": (line.get("quantity") or 0) + 1,
      }
      if line.get("parent_id"):
        entry["parent_id"] = line["parent_id"]
      line_items.append(entry)
    update_payload: dict[str, Any] = {"line_items": line_items}
    # Consent descriptions and links are response-only (ucp_request:
    # "omit"). The session was created with DEFAULT_BUYER, so send that
    # instead of echoing the response's buyer.
    if body.get("buyer"):
      update_payload["buyer"] = dict(self.DEFAULT_BUYER)

    url = self.get_shopping_url(f"/checkout-sessions/{checkout_id}")
    response = self.client.put(
      url, json=update_payload, headers=self.get_headers()
    )
    # A 5xx is a server error, not a settled-checkout refusal. Fail now
    # even if a later Get Checkout would show the checkout already settled.
    if response.status_code >= 500:
      self.assert_response_status(response, 200)
    try:
      answer = response.json()
    except ValueError:
      answer = response.text
    # Only a 4xx whose body is not the in-progress checkout, or an HTTP
    # 200 Error Response, can be a refusal of a checkout that settled
    # before the update arrived. A 4xx that already carries
    # `complete_in_progress` shows the update reached that state. A
    # non-JSON HTTP 200 is not a settled-checkout refusal either.
    in_progress_checkout = (
      isinstance(answer, dict)
      and bool(answer.get("id"))
      and answer.get("status") == IN_PROGRESS
      and (answer.get("ucp") or {}).get("status") != "error"
    )
    settled_refusal = (
      400 <= response.status_code < 500 and not in_progress_checkout
    ) or (
      response.status_code == 200
      and isinstance(answer, dict)
      and (answer.get("ucp") or {}).get("status") == "error"
    )
    if settled_refusal:
      # Processing may have finished before the update arrived, and the
      # business refused an update to a settled checkout, which is
      # another rule.
      read = self.client.get(url, headers=self.get_headers())
      self.assert_response_status(read, 200)
      current = self.checkout_from(read, "Get Checkout after Update Checkout")
      status = current.get("status")
      if status != IN_PROGRESS:
        self.skip_not_exercised(
          f"the checkout reached status {status!r} before the Update"
          " Checkout was answered, so the update did not reach a"
          " complete_in_progress checkout"
        )
    updated = self.checkout_from(
      response,
      "Update Checkout during complete_in_progress (the business MUST"
      " return the current Checkout with a recoverable error Message)",
    )
    # checkout_from accepts any body that looks like a checkout, including
    # a 4xx. The REST binding returns that checkout on HTTP 200.
    self.assert_response_status(response, 200)
    self.assertEqual(
      updated.get("id"),
      checkout_id,
      "Update Checkout answered with a different checkout id",
    )
    self._assert_unchanged(before, updated, "The Update Checkout response")
    if (
      not recoverable_errors(updated)
      and updated.get("status") in ("completed", "canceled")
      and error_messages(updated)
    ):
      # Processing finished as the update arrived. The business answered
      # with the settled checkout and an unrecoverable error, the in-band
      # shape allowed for a terminal session, rather than the recoverable
      # error this rule requires of an in-progress checkout.
      self.skip_not_exercised(
        "Update Checkout answered with the unchanged"
        f" {updated.get('status')!r} checkout and an unrecoverable error"
        " message, so the checkout had settled before the update arrived"
      )
    self.assertTrue(
      recoverable_errors(updated),
      "Update Checkout during complete_in_progress returned no error"
      " message with severity 'recoverable'. The business MUST return the"
      " current Checkout with a recoverable error Message. Messages:\n"
      f"{describe_messages(updated.get('messages') or [])}",
    )

    response = self.client.get(url, headers=self.get_headers())
    self.assert_response_status(response, 200)
    read = self.checkout_from(response, "Get Checkout after the update")
    self._assert_unchanged(before, read, "Get Checkout after the update")

  def _assert_unchanged(
    self, before: dict[str, Any], body: dict[str, Any], where: str
  ) -> None:
    """Fail if the line item quantities differ from the in-progress ones."""
    after = line_quantities(body)
    self.assertEqual(
      after,
      before,
      f"{where} has line item quantities {after}, where the"
      f" complete_in_progress checkout had {before}. An Update Checkout"
      " received during complete_in_progress MUST leave the Checkout"
      " unchanged.",
    )


if __name__ == "__main__":
  absltest.main()
