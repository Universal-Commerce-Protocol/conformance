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
from common.location.base import LocationTestBase
from framework.decorators import requires_capability
import httpx

SEARCH = "dev.ucp.common.location.search"
AMENITIES = ["dev.ucp.amenity.wi_fi", "dev.ucp.amenity.parking"]
STANDARD_FILTERS = {"amenities", "hours", "items"}


@requires_capability(SEARCH)
class LocationSearchTest(LocationTestBase):
  """Check that a business honors search constraints or rejects them."""

  capability = SEARCH
  path = "/locations/search"

  def _assert_invalid_request(self, response: httpx.Response) -> None:
    self.assert_response_status(response, 400)
    body = self._body(response)
    # The binding does not define a single diagnostic code or wording.
    # Check for a diagnostic, not whether its advice is useful.
    fields = ("detail", "content", "message", "error")
    details = [body.get(key) for key in fields]
    details.extend(m.get("content") for m in self._errors(body))
    for detail in details:
      if isinstance(detail, dict):
        detail = detail.get("plain")
      if isinstance(detail, str) and detail.strip():
        return
    self.fail("HTTP 400 has no recognizable diagnostic for the search")

  def _check_rejection(self, body: dict) -> None:
    # A business that rejects every request must fail the browse control.
    self._success(self._post({}))
    self._assert_invalid_request(self._post(body))

  def test_amenities_match_every_location(self) -> None:
    """Each result must offer every requested amenity under its exact key."""
    response = self._post({"filters": {"amenities": AMENITIES}})
    if response.status_code == 400:
      self._assert_invalid_request(response)
      self.skip_not_exercised("The business rejected the amenities filter")
    locations = self._success(response)["locations"]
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
