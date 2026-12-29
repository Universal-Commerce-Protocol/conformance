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

"""Server-free controls for REST Location Search."""

from functools import partial
import io
import json
import unittest
from unittest import mock

from absl.testing import flagsaver
from common.location import search_test
from framework import outcomes
from framework.agent_profile_server import AgentProfileServer
from framework.base_test import BaseIntegrationTest
from framework.discovery import UcpProfile
import httpx

ENDPOINT = "https://locations.example/api/common/"
CAPABILITY = "dev.ucp.common.location.search"
VERSION = "2026-08-25"
UCP = {"version": VERSION, "capabilities": {CAPABILITY: [{"version": VERSION}]}}
WI_FI = "dev.ucp.amenity.wi_fi"
PARKING = "dev.ucp.amenity.parking"
FILTERS = {"filters": {"amenities": [WI_FI, PARKING]}}
MATCH = {
  "id": "test",
  "name": "Test store",
  "amenities": {
    WI_FI: {"description": "Wi-Fi"},
    PARKING: {"description": "Parking"},
  },
}
KEY = "com.example.drive_through"
CONFIG = {"location": {"unsupported_filter": KEY}}
AMENITIES = "test_amenities_match_every_location"
UNSUPPORTED = "test_unsupported_filter"
DISTANCE = "test_distance_without_center"


def success(*locations: dict) -> httpx.Response:
  """Return one page, possibly empty."""
  return httpx.Response(200, json={"ucp": UCP, "locations": locations})


class LocationTestCase(unittest.TestCase):
  """Exercise a location operation through discovery and scripted responses."""

  suite: type[BaseIntegrationTest]
  operation: str
  ucp: dict

  def _check(
    self, method, expected, *exchanges, config=None, advertised=True, rest=True
  ):
    common = [{"transport": "mcp", "endpoint": "https://mcp.example"}]
    if rest:
      common.append({"transport": "rest", "endpoint": ENDPOINT})
    services = {
      "dev.ucp.common": common,
      "dev.ucp.shopping": [
        {"transport": "rest", "endpoint": "https://shop.example"}
      ],
    }
    profile = UcpProfile(
      {**(self.ucp if advertised else {}), "services": services}
    )
    requests = []

    def handle(request):
      requests.append(request)
      return exchanges[len(requests) - 1][1]

    case = self.suite(method)
    client = partial(httpx.Client, transport=httpx.MockTransport(handle))
    with (
      flagsaver.flagsaver(server_url="https://store.example"),
      mock.patch.object(BaseIntegrationTest, "server_profile", profile),
      mock.patch.object(case, "_start_agent_server"),
      mock.patch.object(
        case,
        "_load_conformance_config",
        return_value={"ucp_version": VERSION, **(config or {})},
      ),
      mock.patch.object(httpx, "Client", client),
    ):
      result = unittest.TextTestRunner(
        stream=io.StringIO(), resultclass=outcomes.RecordingResult
      ).run(case)
    outcome = result.outcomes[case.id()]
    self.assertEqual(
      outcome.category or outcome.status, expected, outcome.detail
    )
    url = f"{ENDPOINT}locations/{self.operation}"
    for request, (body, _) in zip(requests, exchanges, strict=True):
      self.assertEqual(request.method, "POST")
      self.assertEqual(str(request.url), url)
      self.assertEqual(json.loads(request.content), body)
      self.assertIn("UCP-Agent", request.headers)


class LocationSearchTest(LocationTestCase):
  """Check the search constraints against scripted businesses."""

  suite = search_test.LocationSearchTest
  operation = "search"
  ucp = UCP

  def test_exact_keys_per_location(self):
    """A union across locations, a prefix or an array cannot satisfy the map."""
    self._check(AMENITIES, outcomes.PASSED, (FILTERS, success(MATCH)))
    for locations in (
      [{"amenities": {WI_FI: {}}}, {"amenities": {PARKING: {}}}],
      [MATCH, {"amenities": {WI_FI: {}, PARKING + ".free": {}}}],
      [{"amenities": [WI_FI, PARKING]}],
      [{}],
    ):
      with self.subTest(locations=locations):
        self._check(AMENITIES, outcomes.FAILED, (FILTERS, success(*locations)))

  def test_no_match_or_unsupported_amenities(self):
    """Neither an empty page nor a documented refusal proves filtering."""
    error = {"type": "error", "content": {"plain": "Unsupported amenities."}}
    refusal = httpx.Response(400, json={"messages": [error]})
    direct = httpx.Response(400, json={"content": "Unsupported filter."})
    for response in (success(), refusal, direct):
      self._check(AMENITIES, outcomes.NOT_EXERCISED, (FILTERS, response))

  def test_broken_search(self):
    """A failed or malformed search cannot count as an empty page."""
    failed = {**UCP, "status": "error"}
    errors = [{"type": "error", "content": "Search failed."}]
    for response in (
      httpx.Response(200, text="not JSON"),
      httpx.Response(200, json={"locations": []}),
      httpx.Response(200, json={"ucp": UCP}),
      httpx.Response(
        200,
        json={
          "ucp": {**UCP, "capabilities": {CAPABILITY: []}},
          "locations": [MATCH],
        },
      ),
      httpx.Response(200, json={"ucp": UCP, "locations": {}}),
      httpx.Response(200, json={"ucp": failed, "locations": [MATCH]}),
      httpx.Response(
        200, json={"ucp": UCP, "locations": [], "messages": errors}
      ),
      httpx.Response(400, json={}),
      *(httpx.Response(code) for code in (401, 403, 404, 429, 500)),
    ):
      with self.subTest(response=response):
        self._check(AMENITIES, outcomes.FAILED, (FILTERS, response))

  def test_malformed_capability(self):
    """A nonempty list does not by itself confirm an active search version."""
    for entry in (None, {}, {"version": "2026-04-08"}):
      envelope = {**UCP, "capabilities": {CAPABILITY: [entry]}}
      response = httpx.Response(
        200, json={"ucp": envelope, "locations": [MATCH]}
      )
      self._check(AMENITIES, outcomes.FAILED, (FILTERS, response))

  def test_invalid_search(self):
    """Require a diagnostic and a valid browse before crediting rejection."""
    for method, body, config in (
      (UNSUPPORTED, {"filters": {KEY: True}}, CONFIG),
      (DISTANCE, {"distance": {"max": 100}}, {}),
    ):
      with self.subTest(method=method):
        refusal = {
          "detail": "Unsupported filter" if config else "Missing center"
        }
        rejected = (body, httpx.Response(400, json=refusal))
        self._check(
          method, outcomes.PASSED, ({}, success()), rejected, config=config
        )
        for bad in (
          success(),
          success(MATCH),
          httpx.Response(200, json={"ucp": {**UCP, "status": "error"}}),
          httpx.Response(400, text="Bad Request"),
          httpx.Response(400, json={"detail": " "}),
          httpx.Response(400, json={"messages": [{"type": "error"}]}),
          httpx.Response(422, json={"detail": "Invalid input"}),
        ):
          self._check(
            method, outcomes.FAILED, ({}, success()), (body, bad), config=config
          )
        for broken in (
          httpx.Response(400, json=refusal),
          httpx.Response(200, json={"ucp": UCP}),
          httpx.Response(
            200,
            json={
              "ucp": {**UCP, "capabilities": {CAPABILITY: []}},
              "locations": [MATCH],
            },
          ),
          httpx.Response(
            200, json={"ucp": {**UCP, "status": "error"}, "locations": []}
          ),
        ):
          self._check(method, outcomes.FAILED, ({}, broken), config=config)

  def test_no_custom_trigger(self):
    """Without a known unsupported custom key even the browse is omitted."""
    self._check(UNSUPPORTED, outcomes.NO_TRIGGER)
    for key in ("", "  ", True, "amenities", "items", "hours", WI_FI):
      config = {"location": {"unsupported_filter": key}}
      self._check(UNSUPPORTED, outcomes.NO_TRIGGER, config=config)

  def test_bundled_profile(self):
    """Only filter location capabilities from older bundled profiles."""
    server = AgentProfileServer(port=0, webhook_port=0, ucp_version=VERSION)
    profile = server.render_profile()
    caps = profile["ucp"]["capabilities"]
    older = server.render_profile("2026-04-08")["ucp"]["capabilities"]
    for name in (CAPABILITY, "dev.ucp.common.location.lookup"):
      self.assertEqual(caps[name][0]["version"], VERSION)
      self.assertNotIn(name, older)
    profile["ucp"]["version"] = "2026-04-08"
    custom = AgentProfileServer(port=0, webhook_port=0, profile_dict=profile)
    self.assertEqual(custom.render_profile(), profile)

  def test_no_mutual_version(self):
    """A pre-Location agent cannot negotiate a search."""
    self._check(
      AMENITIES, outcomes.ENVIRONMENT, config={"ucp_version": "2026-04-08"}
    )

  def test_discovery_gates(self):
    """A shopping REST service alone never receives a location search."""
    self._check(AMENITIES, outcomes.CAPABILITY, advertised=False)
    self._check(AMENITIES, outcomes.OTHER, rest=False)
