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

"""Offline checks for the profile redirect test (no server required)."""

import asyncio
from collections.abc import Callable
import re
import threading
import time
import unittest
from unittest import mock

from absl.testing import flagsaver
from framework.agent_profile_server import AgentProfileServer
from framework.discovery import UcpProfile
from framework.outcomes import (
  ENVIRONMENT,
  NOT_EXERCISED,
  is_not_applicable,
  skip_category,
)
import httpx
from shopping.base import DynamicFixtureContext
from shopping.checkout import protocol_test

_METHOD = "test_profile_redirect_is_not_followed"
_AGENT = "https://agent.example"
_SHOP = "https://shop.example"


class ProfileRedirectTest(unittest.TestCase):
  """The redirect test fails a business that follows, and no other."""

  def setUp(self):
    """Render the suite's profile server without starting it."""
    super().setUp()
    self.server = AgentProfileServer(
      port=0, webhook_port=8284, ucp_version="2026-04-08"
    )
    # Every profile URL fetched, in order.
    self.fetched: list[httpx.URL] = []

  def _fetch(self, url: str, *, follow: bool) -> httpx.Response:
    """Fetch a URL of the suite's profile server, as a business would."""

    async def _get() -> httpx.Response:
      async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=self.server.app),
        follow_redirects=follow,
      ) as client:
        return await client.get(url)

    response = asyncio.run(_get())
    self.fetched += [r.url for r in (*response.history, response)]
    return response

  def _run(
    self,
    business: Callable[[str], httpx.Response],
    *,
    version: str = "2026-04-08",
    agent_profile_url: str = f"{_AGENT}/profiles/agent.json",
    wait: float = 0.05,
  ) -> list[httpx.Request]:
    """Run the check against a business; return the requests it sent.

    `business` answers Create Checkout, given the profile URL it names.
    """
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
      requests.append(request)
      match = re.search(r'profile="([^"]+)"', request.headers["ucp-agent"])
      return business(match.group(1))

    case = protocol_test.ShoppingProtocolTest(_METHOD)
    case.conformance_config = {"ucp_version": "2026-04-08"}
    case.fixture_ctx = DynamicFixtureContext({"test_fixtures": {}})
    case.agent_server = self.server
    case.server_profile = UcpProfile({"ucp": {"version": version}})
    case.get_shopping_url = lambda path: _SHOP + path
    case.client = httpx.Client(transport=httpx.MockTransport(handler))
    with (
      case.client,
      flagsaver.flagsaver(agent_profile_url=agent_profile_url),
      mock.patch.object(protocol_test, "PROFILE_FETCH_WAIT", wait),
    ):
      getattr(case, _METHOD)()
    return requests

  def _assert_skips(self, category: str, *args, **kwargs) -> None:
    with self.assertRaises(unittest.SkipTest) as skipped:
      self._run(*args, **kwargs)
    self.assertEqual(skip_category(str(skipped.exception))[0], category)

  def test_a_business_that_stops_at_the_redirect_passes(self):
    """The answer isn't checked, only whether the redirect is followed."""
    for status in (201, 200, 400, 424, 503):
      with self.subTest(status=status):
        self.fetched.clear()

        def business(url: str, status: int = status) -> httpx.Response:
          self.assertEqual(self._fetch(url, follow=False).status_code, 302)
          return httpx.Response(status, json={})

        (request,) = self._run(business)
        self.assertEqual(str(request.url), f"{_SHOP}/checkout-sessions")
        self.assertEqual(len(self.fetched), 1)

  def test_a_business_that_follows_the_redirect_fails(self):
    """Following fails whether the business accepts or refuses the request."""
    for status in (201, 400):
      with self.subTest(status=status):

        def business(url: str, status: int = status) -> httpx.Response:
          profile = self._fetch(url, follow=True)
          self.assertEqual(profile.json(), self.server.render_profile())
          return httpx.Response(status, json={})

        with self.assertRaisesRegex(AssertionError, "MUST NOT follow"):
          self._run(business)

  def test_a_slow_background_fetch_that_follows_fails(self):
    """A business may answer 503 first, and be slow at each fetch."""
    threads = []

    def follow_slowly(url: str) -> None:
      time.sleep(0.1)
      redirect = self._fetch(url, follow=False)
      time.sleep(0.1)
      self._fetch(
        str(redirect.url.join(redirect.headers["location"])), follow=False
      )

    def business(url: str) -> httpx.Response:
      threads.append(threading.Thread(target=follow_slowly, args=(url,)))
      threads[-1].start()
      return httpx.Response(503, headers={"Retry-After": "1"})

    try:
      with self.assertRaisesRegex(AssertionError, "MUST NOT follow"):
        self._run(business, wait=5)
    finally:
      for thread in threads:
        thread.join()

  def test_a_profile_that_is_never_fetched_skips(self):
    """A business may refuse the URL without fetching it."""
    self._assert_skips(NOT_EXERCISED, lambda _: httpx.Response(400, json={}))

  def test_a_fetch_left_over_from_another_run_does_not_count(self):
    """Each run has its own URLs, so a late fetch can't fail the next one."""
    with self.assertRaises(AssertionError):
      self._run(
        lambda url: (self._fetch(url, follow=True), httpx.Response(201))[1]
      )
    old = str(self.fetched[-1])

    def business(url: str) -> httpx.Response:
      self._fetch(old, follow=False)
      self._fetch(url, follow=False)
      return httpx.Response(201, json={})

    self._run(business)

  def test_an_external_profile_url_skips_before_any_request(self):
    """The suite can't serve a redirect from a profile hosted elsewhere."""
    self._assert_skips(
      ENVIRONMENT,
      lambda _: self.fail("no request expected"),
      agent_profile_url="https://external.example/.well-known/ucp",
    )

  def test_an_older_release_is_not_applicable(self):
    """2026-01-23 has no fetching rules; the check starts at 2026-04-08."""
    with self.assertRaises(unittest.SkipTest) as skipped:
      self._run(
        lambda _: self.fail("no request expected"), version="2026-01-23"
      )
    self.assertTrue(is_not_applicable(str(skipped.exception)))

  def test_the_redirect_works_behind_a_tunnel_with_a_path(self):
    """The Location is relative, so a path prefix stays in place."""
    response = self._fetch(
      f"{_AGENT}{AgentProfileServer.REDIRECTING_PROFILE_PATH}".format(
        token="t"
      ),
      follow=False,
    )
    tunneled = httpx.URL(f"{_AGENT}/tunnel/profiles/redirecting/t/agent.json")
    self.assertEqual(
      str(tunneled.join(response.headers["location"])),
      f"{_AGENT}/tunnel/profiles/redirecting/t/target.json",
    )


if __name__ == "__main__":
  unittest.main()
