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

"""Offline checks for the profile hosting test (no server required)."""

import unittest

from core import protocol_test
import httpx

_METHOD = "test_profile_is_served_without_redirect_and_cacheable"


def _run(status: int, headers: dict[str, str]) -> None:
  def handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(status, headers=headers, json={"ucp": {}})

  case = protocol_test.ProtocolTest(_METHOD)
  case.client = httpx.Client(
    base_url="http://merchant.test", transport=httpx.MockTransport(handler)
  )
  try:
    getattr(case, _METHOD)()
  finally:
    case.client.close()


class ProfileHostingTest(unittest.TestCase):
  """The hosting test passes a cacheable profile and fails the rest."""

  def test_cacheable_profile_passes(self):
    """Public with max-age of 60 or more passes, beside other directives."""
    for value in ("public, max-age=3600", 'Public, Max-Age="60", immutable'):
      with self.subTest(value=value):
        _run(200, {"Cache-Control": value})

  def test_violations_fail(self):
    """A redirect, a missing or short max-age, or a banned directive fails."""
    cases = {
      "redirect": (301, {"Location": "https://other.test/.well-known/ucp"}),
      "no header": (200, {}),
      "not public": (200, {"Cache-Control": "max-age=3600"}),
      "short max-age": (200, {"Cache-Control": "public, max-age=59"}),
      "no max-age": (200, {"Cache-Control": "public"}),
      "no-cache": (200, {"Cache-Control": "public, max-age=60, no-cache"}),
      "no-store": (200, {"Cache-Control": "public, max-age=60, no-store"}),
      "private": (200, {"Cache-Control": "public, private, max-age=60"}),
    }
    for name, (status, headers) in cases.items():
      with self.subTest(name), self.assertRaises(AssertionError):
        _run(status, headers)


if __name__ == "__main__":
  unittest.main()
