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

"""Exercise the gated operation and issuer discovery without a live store."""

import json
import unittest

from common.identity_linking import identity_linking_test
from framework.discovery import UcpProfile
import httpx

SHOP = "https://shop.test"
ISSUER = "https://issuer.test"
REALM = f'Bearer realm="{ISSUER}"'


class GatedOperationTest(unittest.TestCase):
  """Observe what the suite sends and which challenges it accepts."""

  def setUp(self):
    """Serve the gated operation and both metadata documents in memory."""
    self.requests = []
    self.status = 401
    self.challenge = REALM
    self.messages = [{"code": "identity_required"}]
    self.case = identity_linking_test.IdentityLinkingTest()
    self.case.conformance_config = {}
    self.case.config = {"request": {"method": "GET", "path": "/orders/1"}}
    self.case.business_origin = SHOP
    self.case.server_profile = UcpProfile(
      {
        "ucp": {
          "version": "2026-08-25",
          "services": {
            "dev.ucp.shopping": [{"transport": "rest", "endpoint": SHOP}]
          },
        }
      }
    )
    self.case.client = httpx.Client(transport=httpx.MockTransport(self.handle))
    self.addCleanup(self.case.client.close)

  def handle(self, request):
    """Keep metadata requests separate from the operation under test."""
    if request.url == SHOP + "/.well-known/oauth-protected-resource":
      return httpx.Response(200, json={"authorization_servers": [ISSUER]})
    if request.url == ISSUER + "/.well-known/oauth-authorization-server":
      return httpx.Response(200, json={"issuer": ISSUER})
    self.requests.append(request)
    headers = {"WWW-Authenticate": self.challenge} if self.challenge else {}
    return httpx.Response(
      self.status, headers=headers, json={"messages": self.messages}
    )

  def check_missing(self):
    """Run the public missing-token case, including its dispatch logic."""
    self.case.test_missing_token_on_gated_operation_gets_bearer_challenge()

  def test_get_without_token_body_or_error(self):
    """A first request carries no token and needs no error parameter."""
    self.check_missing()
    (request,) = self.requests
    self.assertEqual(request.method, "GET")
    self.assertEqual(request.url, SHOP + "/orders/1")
    self.assertNotIn("Authorization", request.headers)
    self.assertEqual(request.content, b"")

  def test_default_post_preserves_body(self):
    """Existing configurations still use POST when method is omitted."""
    body = {"query": "boots"}
    self.case.config = {"request": {"path": "/catalog/search", "body": body}}
    self.check_missing()
    (request,) = self.requests
    self.assertEqual(request.method, "POST")
    self.assertEqual(request.url, SHOP + "/catalog/search")
    self.assertEqual(json.loads(request.content), body)
    self.assertNotIn("Authorization", request.headers)

  def test_missing_token_rejects_incomplete_responses(self):
    """Changing any one required part of the response must fail the test."""
    for status, challenge, expected in (
      (403, REALM, "got 403"),
      (401, None, "without a Bearer challenge"),
      (401, 'Basic realm="shop"', "without a Bearer challenge"),
      (401, 'Bearer scope="orders"', "no `realm`"),
      (401, f'Bearer realm="{SHOP}"', "`realm`"),
    ):
      with self.subTest(status=status, challenge=challenge):
        self.status, self.challenge = status, challenge
        with self.assertRaisesRegex(AssertionError, expected):
          self.check_missing()

  def test_missing_identity_required_message(self):
    """A challenge alone is insufficient."""
    self.messages = []
    with self.assertRaisesRegex(AssertionError, "identity_required"):
      self.check_missing()

  def test_rejected_token_still_requires_invalid_token(self):
    """The same challenge is incomplete once a token was sent."""
    check = (
      self.case.test_rejected_token_on_gated_operation_gets_bearer_challenge
    )
    with self.assertRaisesRegex(AssertionError, "`error`"):
      check()
    self.challenge = REALM + ', error="invalid_token"'
    check()
    self.assertEqual(len(self.requests), 2)
    for request in self.requests:
      self.assertRegex(request.headers["Authorization"], "^Bearer .+")

  def test_invalid_requests_fail_before_dispatch(self):
    """GET forbids even an empty body. Unsupported verbs must never run."""
    for options, expected in (
      ({"method": "PUT"}, "must be GET or POST"),
      ({"method": "GET", "body": {}}, "Omit identity_linking"),
    ):
      with self.subTest(options=options):
        self.case.config = {"request": {"path": "/orders/1", **options}}
        with self.assertRaisesRegex(AssertionError, expected):
          self.check_missing()
        self.assertEqual(self.requests, [])
