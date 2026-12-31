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

import uuid

from absl.testing import absltest
from framework.agent_profile_server import AgentProfileServer
from framework.base_test import (
  DEFAULT_UCP_VERSION,
  redirecting_profile_url,
  unsupported_checkout_profile_url,
  unsupported_version_profile_url,
)
from framework.decorators import (
  outside_catalog,
  requires_capability,
)
import httpx
from shopping.base import (
  ShoppingIntegrationTestBase,
  describe_messages,
  error_messages,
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

# How long to wait for each profile URL to be fetched, in seconds. A business
# may answer 503 and fetch the profile in the background (overview/index.md,
# Profile Requirements, Fetching).
PROFILE_FETCH_WAIT = 2.0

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

  def _assert_version_unsupported(self, response: httpx.Response) -> None:
    """Assert that a response is a spec-conformant `version_unsupported` error.

    overview/index.md (Error Codes and Request-Time Validation) defines
    `version_unsupported` with REST status 422 and specifies that no resource
    is created. Two resourceless JSON shapes are accepted:

    * HTTP 422 carrying the REST protocol-error shape
      (`{"code": "version_unsupported", "content": "..."}`);
    * HTTP 422 or HTTP 200 carrying a resourceless UCP Error Response
      (`ucp.status == "error"`, `messages[]` containing a valid error
      envelope with `code == "version_unsupported"`).

    Other 4xx codes (such as `400 invalid_profile_url` or `424
    profile_unreachable`), 5xx responses, and resource-bearing checkouts are
    rejected even if the body mentions the word "version".
    """
    self.assertIn(
      response.status_code,
      (422, 200),
      "A request whose profile declares an unsupported version"
      f" ({AgentProfileServer.UNSUPPORTED_VERSION}) must receive HTTP 422"
      " (or a resourceless HTTP 200 UCP Error Response) with code"
      " 'version_unsupported' (overview/index.md, Request-Time Validation);"
      f" got HTTP {response.status_code}: {response.text[:500]}",
    )
    try:
      data = response.json()
    except ValueError:
      data = None
    self.assertIsInstance(
      data,
      dict,
      "A version_unsupported refusal must return a JSON object;"
      f" got HTTP {response.status_code}: {response.text[:500]}",
    )
    self.assertIsNone(
      data.get("id"),
      "A version_unsupported refusal must not create or return a checkout"
      " resource (overview/index.md, Request-Time Validation);"
      f" got id={data.get('id')!r}: {response.text[:500]}",
    )

    if isinstance(data.get("messages"), list):
      errors = error_messages(data)
      self.assertTrue(
        errors,
        "A UCP Error Response for version_unsupported must carry at least one"
        f" messages[] entry of type 'error'; got: {response.text[:500]}",
      )
      self._assert_error_envelope(errors)
      ucp_envelope = data.get("ucp")
      self.assertIsInstance(
        ucp_envelope,
        dict,
        "A UCP Error Response for version_unsupported must carry a ucp"
        f" envelope with status 'error'; got: {response.text[:500]}",
      )
      self.assertEqual(
        ucp_envelope.get("status"),
        "error",
        "Expected ucp.status 'error' on a resourceless version_unsupported"
        f" response; got: {response.text[:500]}",
      )
      self.assertTrue(
        any(m.get("code") == "version_unsupported" for m in errors),
        "Expected a messages[] error with code 'version_unsupported'"
        " (overview/index.md, Error Codes); got:\n"
        f"{describe_messages(errors)}",
      )
      return

    self.assertEqual(
      response.status_code,
      422,
      "An HTTP 200 refusal for version_unsupported must be a resourceless UCP"
      " Error Response carrying ucp.status 'error' and messages[];"
      f" got: {response.text[:500]}",
    )
    self.assertEqual(
      data.get("code"),
      "version_unsupported",
      "Expected REST protocol error code 'version_unsupported' on HTTP 422"
      f" (overview/index.md, Error Codes); got: {response.text[:500]}",
    )
    self.assertTrue(
      isinstance(data.get("content"), str) and data["content"].strip(),
      "Expected a non-empty 'content' description on a 422"
      f" version_unsupported error; got: {response.text[:500]}",
    )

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
    self._assert_version_unsupported(response)

  @outside_catalog(
    "overview/index.md, Request-Time Validation step 3: if capability "
    "negotiation yields no mutually supported version for a capability "
    "required by the requested operation, the business MUST return a "
    "capabilities_incompatible error (Error Codes: REST 200)"
  )
  def test_checkout_capability_incompatible(self):
    """Test that checkout is refused when no checkout version is shared.

    Given a platform profile with a supported protocol version that lists
    dev.ucp.shopping.checkout only at a version no business implements
    (2000-01-01),
    When a checkout creation request references that profile,
    Then the business answers HTTP 200 with a resourceless UCP Error
    Response (`ucp.status` 'error', a `capabilities_incompatible` error
    message) and creates no checkout.
    """
    self.skip_unless_server_implements(
      "2026-04-08",
      "dev.ucp.shopping.checkout",
      what="the capabilities_incompatible error",
    )
    # From 2026-08-25 a platform MUST declare every dev.ucp.* entry at its
    # ucp.version, so this profile is malformed there and the spec leaves the
    # business's answer open (drop the entry, or 422 profile_malformed). A
    # well-formed profile can then only reach this error through an absent
    # capability, which ucp#805 / ucp#1086 still have open.
    self.skip_if_server_implements(
      "2026-08-25",
      "dev.ucp.shopping.checkout",
      what=(
        "every dev.ucp.* entry in a profile carries its ucp.version"
        " (Component Versioning and Release Snapshots), so no well-formed"
        " platform profile lists checkout at a version the server lacks"
      ),
    )
    unsupported_checkout = unsupported_checkout_profile_url()
    if unsupported_checkout is None:
      self.skip_environment(
        "the capabilities_incompatible check needs the suite's profile"
        " server; --agent_profile_url names a profile served elsewhere"
      )

    response = self.client.post(
      self.get_shopping_url("/checkout-sessions"),
      json=self.create_checkout_payload().model_dump(
        mode="json", by_alias=True, exclude_none=True
      ),
      headers=self.get_headers(custom_profile_url=unsupported_checkout),
    )
    self.assert_response_status(response, 200)
    try:
      data = response.json()
    except ValueError:
      data = None
    self.assertIsInstance(
      data,
      dict,
      "A capabilities_incompatible refusal must return a JSON object;"
      f" got HTTP {response.status_code}: {response.text[:500]}",
    )
    self.assertIsNone(
      data.get("id"),
      "A capabilities_incompatible refusal must not create or return a"
      f" checkout; got id={data.get('id')!r}: {response.text[:500]}",
    )
    ucp_envelope = data.get("ucp")
    self.assertIsInstance(
      ucp_envelope,
      dict,
      "A capabilities_incompatible refusal must carry a ucp envelope with"
      f" status 'error'; got: {response.text[:500]}",
    )
    self.assertEqual(
      ucp_envelope.get("status"),
      "error",
      "Expected ucp.status 'error' on a resourceless"
      f" capabilities_incompatible response; got: {response.text[:500]}",
    )
    errors = error_messages(data)
    self._assert_error_envelope(errors)
    self.assertTrue(
      any(m.get("code") == "capabilities_incompatible" for m in errors),
      "Expected a messages[] error with code 'capabilities_incompatible'"
      " (overview/index.md, Error Codes); got:\n"
      f"{describe_messages(errors)}",
    )

  @outside_catalog(
    "overview/index.md (overview.md in 2026-04-08), Profile Requirements, "
    "Fetching rule 2: implementations MUST NOT follow redirects when they "
    "dereference a profile URL"
  )
  def test_profile_redirect_is_not_followed(self):
    """Test that the business doesn't follow a redirect to a profile.

    Given a profile URL that answers 302 to a second URL, where the suite
    serves a valid profile,
    When a checkout creation request references the first URL,
    Then the business never requests the second one.

    A business that follows redirects can be sent from an allowed URL to an
    address it would have refused, such as one on its internal network.

    The test looks only at the requests that reach the suite's profile
    server, not at the answer (Error Codes gives 424 `profile_unreachable`
    for a profile that can't be fetched). A redirect followed more than
    `PROFILE_FETCH_WAIT` seconds after the first URL is fetched isn't caught.
    """
    self.skip_unless_server_implements(
      "2026-04-08", what="that a profile redirect must not be followed"
    )
    token = uuid.uuid4().hex
    profile_url = redirecting_profile_url(token)
    if profile_url is None:
      self.skip_environment(
        "the profile redirect check needs the suite's profile server;"
        " --agent_profile_url names a profile served elsewhere"
      )

    response = self.client.post(
      self.get_shopping_url("/checkout-sessions"),
      json=self.create_checkout_payload().model_dump(
        mode="json", by_alias=True, exclude_none=True
      ),
      headers=self.get_headers(custom_profile_url=profile_url),
    )
    if not self.agent_server.wait_for_redirect_request(
      AgentProfileServer.REDIRECTING_PROFILE_PATH, token, PROFILE_FETCH_WAIT
    ):
      self.skip_not_exercised(
        f"the business answered HTTP {response.status_code} without fetching"
        " the profile (it may accept only HTTPS or pre-approved profile URLs;"
        " see --agent_profile_url)"
      )
    if self.agent_server.wait_for_redirect_request(
      AgentProfileServer.REDIRECT_TARGET_PATH, token, PROFILE_FETCH_WAIT
    ):
      self.fail(
        f"The profile URL {profile_url} answered 302, and the business"
        " requested the redirect's target; it MUST NOT follow redirects when"
        " it fetches a profile (overview/index.md, Profile Requirements,"
        " Fetching)"
      )


if __name__ == "__main__":
  absltest.main()
