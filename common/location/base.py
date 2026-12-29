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

"""Shared REST setup and success checks for location operations."""

from framework.base_test import BaseIntegrationTest
from framework.services import rest_endpoint
import httpx


class LocationTestBase(BaseIntegrationTest):
  """Use the common service and check the active operation's version."""

  capability: str
  path: str

  def setUp(self) -> None:
    """Find the common REST binding in discovery."""
    super().setUp()
    if self.server_profile is None:
      self.skipTest("Could not fetch the discovery profile")
    if self.ucp_version < "2026-08-25":
      self.skip_environment(
        f"Set ucp_version to 2026-08-25 or later for {self.capability}"
      )
    endpoint = rest_endpoint(self.server_profile, "dev.ucp.common")
    if not endpoint:
      self.skipTest("The profile lists no REST endpoint for dev.ucp.common")
    self.url = endpoint.rstrip("/") + self.path

  def _post(self, body: dict) -> httpx.Response:
    return self.client.post(self.url, json=body, headers=self.get_headers())

  def _body(self, response: httpx.Response) -> dict:
    try:
      body = response.json()
    except ValueError:
      self.fail(f"{self.path} returned non-JSON: {response.text[:200]}")
    self.assertIsInstance(body, dict, msg="Expected a JSON object")
    return body

  @staticmethod
  def _errors(body: dict) -> list[dict]:
    messages = body.get("messages")
    if not isinstance(messages, list):
      return []
    return [
      m for m in messages if isinstance(m, dict) and m.get("type") == "error"
    ]

  def _success(self, response: httpx.Response) -> dict:
    self.assert_response_status(response, 200)
    body = self._body(response)
    ucp = body.get("ucp")
    self.assertIsInstance(ucp, dict, msg="Missing UCP envelope")
    self.assertEqual(ucp.get("status", "success"), "success", msg="ucp.status")
    self.assertFalse(self._errors(body), msg=f"{self.path} returned an error")
    self.assertEqual(ucp.get("version"), self.ucp_version, msg="ucp.version")
    capabilities = ucp.get("capabilities")
    self.assertIsInstance(capabilities, dict, msg="ucp.capabilities")
    name = self.capability
    entries = capabilities.get(name)
    self.assertIsInstance(entries, list, msg=name)
    self.assertTrue(entries, msg=f"No active {name} version")
    for entry in entries:
      self.assertIsInstance(entry, dict, msg=name)
      self.assertEqual(entry.get("version"), self.ucp_version, msg=name)
    locations = body.get("locations")
    self.assertIsInstance(locations, list, msg="Expected a locations array")
    for location in locations:
      self.assertIsInstance(location, dict, msg="Expected a Location object")
    return body
