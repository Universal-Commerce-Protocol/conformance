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

"""Shopping service discovery and version negotiation tests.

The vertical-agnostic half of protocol conformance lives in
`core/protocol_test.py`. This module covers the assertions that only apply
to a server advertising the shopping vertical.
"""

from absl.testing import absltest
from framework.base_test import (
  DEFAULT_UCP_VERSION,
  unsupported_version_profile_url,
)
from framework.decorators import (
  outside_catalog,
  requires_capability,
)
from shopping.base import (
  ShoppingIntegrationTestBase,
  rest_entry,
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

# Rebuild models to resolve forward references
checkout.Checkout.model_rebuild(_types_namespace={"Payment": Payment})


@requires_capability("dev.ucp.shopping.checkout")
class ShoppingProtocolTest(ShoppingIntegrationTestBase):
  """Shopping service advertisement and version negotiation.

  Validated Paths:
  - GET /.well-known/ucp, or the profile at --discovery_url
  - POST /checkout-sessions
  """

  def _discovery_profile(self) -> dict:
    """Fetch and unwrap the discovery profile."""
    response = self.client.get(self.discovery_url)
    self.assert_response_status(response, 200)
    profile = response.json()
    return profile.get("ucp", profile)

  def _shopping_service(self, ucp_data: dict) -> dict:
    """Return the advertised shopping service entry.

    That is the REST entry if there is one, else the first entry, so that
    the transport checks report a profile with no REST entry.
    """
    shopping_services = ucp_data.get("services", {}).get("dev.ucp.shopping")
    self.assertTrue(
      shopping_services, "Shopping service not found in discovery"
    )
    entries = (
      shopping_services
      if isinstance(shopping_services, list)
      else [shopping_services]
    )
    return rest_entry(entries) or entries[0]

  @outside_catalog(
    "overview/index.md: the advertised shopping service, with its "
    "version, REST transport and endpoint (core discovery rules)"
  )
  def test_shopping_service_advertisement(self):
    """Test that the shopping service is advertised correctly.

    Given the UCP server implements the shopping vertical,
    When the discovery profile is fetched,
    Then a REST shopping service must be advertised with a date-based
    version matching the profile version and a resolvable endpoint.
    """
    ucp_data = self._discovery_profile()
    shopping_service = self._shopping_service(ucp_data)

    declared_version = ucp_data.get("version")
    expected_version = (
      declared_version.get("root", "")
      if isinstance(declared_version, dict)
      else str(declared_version)
    )
    if not expected_version:
      expected_version = self.conformance_config.get(
        "ucp_version", DEFAULT_UCP_VERSION
      )

    # The shopping service entry's version follows the same input-driven
    # rule as the profile version.
    self.assertRegex(
      str(shopping_service.get("version")),
      r"^\d{4}-\d{2}-\d{2}$",
      msg="Shopping service version must be date-based (YYYY-MM-DD)",
    )
    self.assertEqual(shopping_service.get("version"), expected_version)
    self.assertEqual(
      shopping_service.get("transport"),
      "rest",
      "Shopping service must advertise the REST transport",
    )
    self.assertIsNotNone(shopping_service.get("endpoint"))

  @outside_catalog(
    "overview/index.md, Request-Time Validation: the platform declares its "
    "protocol version through the `version` field of the profile the request "
    "references; a request whose profile declares a version the business "
    "does not support MUST get a version_unsupported error"
  )
  def test_version_negotiation(self):
    """Test protocol version negotiation through the agent profile.

    Given a checkout creation request,
    When the UCP-Agent header references the suite's profile, which declares
    the version the server advertises, then the request succeeds (200/201)
    and echoes the negotiated version in `ucp.version`.
    When it references a profile that declares a version no business
    implements (2099-01-01), then the business refuses the request with a
    resourceless `version_unsupported` error (overview/index.md, Error Codes:
    422 over REST; a resourceless HTTP 200 UCP Error Response carrying the
    code is accepted too).

    The UCP-Agent header carries only `profile="<uri>"` (checkout/rest.md,
    Specific Header Requirements, RFC 8941 dictionary); the spec defines no
    `version` parameter on it.
    """
    future_profile = unsupported_version_profile_url()
    if future_profile is None:
      self.skip_environment(
        "the incompatible-version check needs the suite's profile server;"
        " --agent_profile_url names a profile served elsewhere"
      )

    ucp_data = self._discovery_profile()
    shopping_service = self._shopping_service(ucp_data)
    self.assertEqual(
      shopping_service.get("transport"),
      "rest",
      "Shopping service must advertise the REST transport",
    )
    self.assertIsNotNone(
      shopping_service.get("endpoint"),
      "Endpoint not found for shopping service",
    )
    checkout_sessions_url = (
      f"{str(shopping_service.get('endpoint')).rstrip('/')}/checkout-sessions"
    )
    body = self.create_checkout_payload().model_dump(
      mode="json", by_alias=True, exclude_none=True
    )

    # 1. Compatible version: the suite's profile declares the release the
    # server under test targets (conformance input `ucp_version`).
    response = self.client.post(
      checkout_sessions_url, json=body, headers=self.get_headers()
    )
    self.assert_response_status(response, [200, 201])
    answered = response.json()
    self.assertIsInstance(
      answered,
      dict,
      "Expected a JSON checkout object for a compatible version request;"
      f" got: {response.text[:500]}",
    )
    ucp_envelope = answered.get("ucp") or {}
    self.assertNotEqual(
      ucp_envelope.get("status", "success"),
      "error",
      "A request whose profile declares a compatible version"
      f" ({self.ucp_version}) must not return ucp.status 'error';"
      f" got: {response.text[:500]}",
    )
    self.assertEqual(
      ucp_envelope.get("version"),
      self.ucp_version,
      "The business MUST include the negotiated protocol version in every"
      " response (overview/index.md, Request-Time Validation step 4);"
      f" expected {self.ucp_version!r}, got {ucp_envelope.get('version')!r}",
    )

    # 2. Incompatible version: a profile the suite serves that declares a
    # version no business implements yet.
    response = self.client.post(
      checkout_sessions_url,
      json=body,
      headers=self.get_headers(custom_profile_url=future_profile),
    )
    self.assert_version_unsupported(response)


if __name__ == "__main__":
  absltest.main()
