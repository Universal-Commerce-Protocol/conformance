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

"""Regression tests for merchant-independent create idempotency conflicts."""

import copy
import json
import unittest
from unittest.mock import patch

import httpx
from shopping.checkout import idempotency_test


class IdempotencyFixtureTest(unittest.TestCase):
  """Exercise the real test against a server that ignores omitted currency."""

  def test_conflict_changes_quantity_without_mutating_original(self):
    """Only quantity changes, regardless of currency or initial quantity."""
    for currency in ("USD", "EUR", "eur"):
      for quantity in (1, 2):
        with self.subTest(currency=currency, quantity=quantity):
          case = idempotency_test.IdempotencyTest("test_idempotency_create")
          case.conformance_config = {
            "currency": currency,
            "ucp_version": "2026-04-08",
          }
          payload = case.create_checkout_payload(quantity=quantity)
          original = payload.model_dump(
            mode="json", by_alias=True, exclude_none=True
          )
          requests = []
          keys = []
          first_body = None

          def handler(request, requests=requests, keys=keys):
            nonlocal first_body
            body = json.loads(request.content)
            requests.append(body)
            keys.append(request.headers["Idempotency-Key"])
            canonical = copy.deepcopy(body)
            canonical.pop("currency", None)
            if first_body is None:
              first_body = canonical
            status = 201 if canonical == first_body else 409
            return httpx.Response(status, json={"id": "chk"})

          with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            patch.object(case, "client", client, create=True),
            patch.object(case, "create_checkout_payload", return_value=payload),
            patch.object(
              case,
              "get_shopping_url",
              return_value="https://store.test/checkout-sessions",
            ),
            patch.object(
              case,
              "get_headers",
              side_effect=lambda idempotency_key: {
                "Idempotency-Key": idempotency_key
              },
            ),
          ):
            case.test_idempotency_create()

          self.assertEqual(len(requests), 3)
          self.assertEqual(len(set(keys)), 1)
          self.assertEqual(requests[0], original)
          self.assertEqual(requests[1], original)
          expected = copy.deepcopy(original)
          expected["line_items"][0]["quantity"] += 1
          self.assertEqual(requests[2], expected)
          self.assertEqual(
            payload.model_dump(mode="json", by_alias=True, exclude_none=True),
            original,
          )


if __name__ == "__main__":
  unittest.main()
