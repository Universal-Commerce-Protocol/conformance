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

"""REST Location Search constraints (specification/common/location, 2026-08-25).

See search.md lines 85-107, 121-124, 198-203 and 256-265, rest.md lines
170-187 and 227-240, and index.md lines 282-297.
"""

from absl.testing import absltest
from framework.base_test import BaseIntegrationTest
from framework.decorators import requires_capability
from framework.services import rest_endpoint
import httpx

SEARCH = "dev.ucp.common.location.search"
AMENITIES = ["dev.ucp.amenity.wi_fi", "dev.ucp.amenity.parking"]
STANDARD_FILTERS = {"amenities", "hours", "items"}


def _errors(body: dict) -> list[dict]:
  messages = body.get("messages")
  if not isinstance(messages, list):
    return []
  return [
    m for m in messages if isinstance(m, dict) and m.get("type") == "error"
  ]


@requires_capability(SEARCH)
class LocationSearchTest(BaseIntegrationTest):
  """Check that a business honors search constraints or rejects them."""

  def setUp(self) -> None:
    """Find the common REST binding in discovery."""
    super().setUp()
    if self.server_profile is None:
      self.skipTest("Could not fetch the discovery profile")
    if self.ucp_version < "2026-08-25":
      self.skip_environment(
        "Set ucp_version to 2026-08-25 or later for Location Search"
      )
    endpoint = rest_endpoint(self.server_profile, "dev.ucp.common")
    if not endpoint:
      self.skipTest("The profile lists no REST endpoint for dev.ucp.common")
    self.url = endpoint.rstrip("/") + "/locations/search"

  def _search(self, body: dict) -> httpx.Response:
    return self.client.post(self.url, json=body, headers=self.get_headers())

  def _body(self, response: httpx.Response) -> dict:
    try:
      body = response.json()
    except ValueError:
      self.fail(f"Location Search returned non-JSON: {response.text[:200]}")
    self.assertIsInstance(body, dict, msg="Expected a JSON object")
    return body

  def _locations(self, response: httpx.Response) -> list[dict]:
    self.assert_response_status(response, 200)
    body = self._body(response)
    ucp = body.get("ucp")
    self.assertIsInstance(ucp, dict, msg="Missing UCP envelope")
    self.assertEqual(ucp.get("status", "success"), "success", msg="ucp.status")
    self.assertFalse(_errors(body), msg="Location Search returned an error")
    self.assertEqual(ucp.get("version"), self.ucp_version, msg="ucp.version")
    capabilities = ucp.get("capabilities")
    self.assertIsInstance(capabilities, dict, msg="ucp.capabilities")
    entries = capabilities.get(SEARCH)
    self.assertIsInstance(entries, list, msg=SEARCH)
    self.assertTrue(entries, msg=f"No active {SEARCH} version")
    for entry in entries:
      self.assertIsInstance(entry, dict, msg=SEARCH)
      self.assertEqual(entry.get("version"), self.ucp_version, msg=SEARCH)
    locations = body.get("locations")
    self.assertIsInstance(locations, list, msg="Expected a locations array")
    for location in locations:
      self.assertIsInstance(location, dict, msg="Expected a Location object")
    return locations

  def _assert_invalid_request(self, response: httpx.Response) -> None:
    self.assert_response_status(response, 400)
    body = self._body(response)
    # The binding does not define a single diagnostic code or wording.
    # Check for a diagnostic, not whether its advice is useful.
    fields = ("detail", "content", "message", "error")
    details = [body.get(key) for key in fields]
    details.extend(m.get("content") for m in _errors(body))
    for detail in details:
      if isinstance(detail, dict):
        detail = detail.get("plain")
      if isinstance(detail, str) and detail.strip():
        return
    self.fail("HTTP 400 has no recognizable diagnostic for the search")

  def _check_rejection(self, body: dict) -> None:
    # A business that rejects every request must fail the browse control.
    self._locations(self._search({}))
    self._assert_invalid_request(self._search(body))

  def test_amenities_match_every_location(self) -> None:
    """Each result must offer every requested amenity under its exact key."""
    response = self._search({"filters": {"amenities": AMENITIES}})
    if response.status_code == 400:
      self._assert_invalid_request(response)
      self.skip_not_exercised("The business rejected the amenities filter")
    locations = self._locations(response)
    if not locations:
      self.skip_not_exercised("No locations matched the amenities filter")
    for index, location in enumerate(locations):
      amenities = location.get("amenities")
      path = f"locations[{index}].amenities"
      self.assertIsInstance(amenities, dict, msg=path)
      for key in AMENITIES:
        self.assertIn(key, amenities, msg=f"{path} must include {key}")

  def test_unsupported_filter(self) -> None:
    """A known unsupported filter key must cause an invalid request error."""
    config = self.conformance_config.get("location")
    key = config.get("unsupported_filter") if isinstance(config, dict) else None
    if not isinstance(key, str) or not key.strip():
      self.skip_no_trigger("location.unsupported_filter")
    key = key.strip()
    if key in STANDARD_FILTERS or key.startswith("dev.ucp.amenity."):
      self.skip_no_trigger("location.unsupported_filter must be a custom key")
    self._check_rejection({"filters": {key: True}})

  def test_distance_without_center(self) -> None:
    """A distance bound needs an explicit center."""
    self._check_rejection({"distance": {"max": 100}})


if __name__ == "__main__":
  absltest.main()
