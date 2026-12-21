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

"""Unit tests for the http:// agent profile URL configuration hint."""

import os
import unittest
from unittest import mock

from absl.testing import flagsaver
from framework.base_test import (
  BaseIntegrationTest,
  agent_profile_url,
  http_agent_profile_url_hint,
)
import httpx

_HTTPS_PROFILE = "https://agent.example/profiles/agent.json"
_CUSTOM_HTTP_PROFILE = "http://profiles.example/invalid.json"


def _probe() -> BaseIntegrationTest:
  """Return a base test case that can assert HTTP status codes."""

  class Probe(BaseIntegrationTest):
    def runTest(self):  # noqa: N802
      """Do nothing."""

  return Probe()


def _response(
  *,
  status: int,
  profile_url: str,
  body: dict | None = None,
) -> httpx.Response:
  """Return a response whose request carried `profile_url` in UCP-Agent."""
  request = httpx.Request(
    "POST",
    "https://store.example/ucp/carts",
    headers={"UCP-Agent": f'profile="{profile_url}"'},
  )
  return httpx.Response(
    status,
    json=body
    or {
      "code": "invalid_profile_url",
      "content": "profile URL must use https",
    },
    request=request,
  )


def _default_http_profile() -> str:
  """Return the suite's default http:// agent profile URL."""
  with (
    flagsaver.flagsaver(agent_profile_url=None),
    mock.patch.dict(os.environ),
  ):
    os.environ.pop("FLAGS_agent_profile_url", None)
    return agent_profile_url()


class HttpAgentProfileUrlHintTest(unittest.TestCase):
  """The hint fires only for the suite's own http:// profile URL."""

  def test_http_default_and_400_invalid_profile_url_fails_with_hint(
    self,
  ) -> None:
    """A strict Business refusing the default http URL names the flag."""
    profile = _default_http_profile()
    self.assertTrue(profile.startswith("http://"))
    response = _response(status=400, profile_url=profile)
    probe = _probe()

    with (
      flagsaver.flagsaver(agent_profile_url=None),
      mock.patch.dict(os.environ),
    ):
      os.environ.pop("FLAGS_agent_profile_url", None)
      hint = http_agent_profile_url_hint(response)
      with self.assertRaises(AssertionError) as raised:
        probe.assert_response_status(response, [200, 201])

    self.assertIsNotNone(hint)
    message = str(raised.exception)
    for text in (hint, message):
      self.assertIn("--agent_profile_url", text)
      self.assertIn("http://", text)
      self.assertIn("https://", text)
      self.assertIn("Overview Profile Fetching rule 1", text)
      self.assertIn("invalid_profile_url", text)

  def test_ucp_error_response_code_also_triggers_the_hint(self) -> None:
    """`invalid_profile_url` in messages[] is the same configuration miss."""
    profile = _default_http_profile()
    response = _response(
      status=400,
      profile_url=profile,
      body={
        "ucp": {"status": "error"},
        "messages": [
          {
            "type": "error",
            "code": "invalid_profile_url",
            "content": "HTTPS is required",
            "severity": "unrecoverable",
          }
        ],
      },
    )
    with (
      flagsaver.flagsaver(agent_profile_url=None),
      mock.patch.dict(os.environ),
    ):
      os.environ.pop("FLAGS_agent_profile_url", None)
      hint = http_agent_profile_url_hint(response)
    self.assertIsNotNone(hint)
    self.assertIn("https:// --agent_profile_url", hint)

  def test_https_profile_url_does_not_trigger_the_hint(self) -> None:
    """An https:// --agent_profile_url keeps the ordinary status failure."""
    response = _response(status=400, profile_url=_HTTPS_PROFILE)
    probe = _probe()
    with flagsaver.flagsaver(agent_profile_url=_HTTPS_PROFILE):
      self.assertIsNone(http_agent_profile_url_hint(response))
      with self.assertRaises(AssertionError) as raised:
        probe.assert_response_status(response, [200, 201])
    message = str(raised.exception)
    self.assertIn("Expected status", message)
    self.assertNotIn("Overview Profile Fetching rule 1", message)

  def test_expected_400_does_not_fail_with_the_hint(self) -> None:
    """A test that expects HTTP 400 still passes on invalid_profile_url."""
    profile = _default_http_profile()
    response = _response(status=400, profile_url=profile)
    probe = _probe()
    with (
      flagsaver.flagsaver(agent_profile_url=None),
      mock.patch.dict(os.environ),
    ):
      os.environ.pop("FLAGS_agent_profile_url", None)
      probe.assert_response_status(response, 400)

  def test_custom_http_profile_url_does_not_trigger_the_hint(self) -> None:
    """An intentional invalid profile URL keeps its own status assertion."""
    response = _response(status=400, profile_url=_CUSTOM_HTTP_PROFILE)
    probe = _probe()
    with (
      flagsaver.flagsaver(agent_profile_url=None),
      mock.patch.dict(os.environ),
    ):
      os.environ.pop("FLAGS_agent_profile_url", None)
      self.assertIsNone(http_agent_profile_url_hint(response))
      with self.assertRaises(AssertionError) as raised:
        probe.assert_response_status(response, [200, 201])
    self.assertNotIn("Overview Profile Fetching rule 1", str(raised.exception))

  def test_other_400_codes_do_not_trigger_the_hint(self) -> None:
    """A 400 that is not invalid_profile_url is an ordinary status failure."""
    profile = _default_http_profile()
    response = _response(
      status=400,
      profile_url=profile,
      body={"code": "invalid_request", "content": "missing line_items"},
    )
    probe = _probe()
    with (
      flagsaver.flagsaver(agent_profile_url=None),
      mock.patch.dict(os.environ),
    ):
      os.environ.pop("FLAGS_agent_profile_url", None)
      self.assertIsNone(http_agent_profile_url_hint(response))
      with self.assertRaises(AssertionError) as raised:
        probe.assert_response_status(response, [200, 201])
    self.assertNotIn("Overview Profile Fetching rule 1", str(raised.exception))


if __name__ == "__main__":
  unittest.main()
