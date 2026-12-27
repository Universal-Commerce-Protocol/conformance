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

"""Unit tests for the HTTPS resource URL check.

The sample server advertises 2026-04-08, so a run against it skips it.
"""

from typing import Any
import unittest

from absl.testing import flagsaver
from framework.discovery import UcpProfile
from framework.outcomes import ENVIRONMENT, NOT_APPLICABLE_PREFIX, NOT_EXERCISED
import httpx
from shopping.checkout import https_urls_test
from tests.strict_store import ORIGIN, StrictStore, failure, skipped, wired

METHOD = "test_resource_urls_use_https"
FIELDS = ("link", "image", "policy", "message", "permalink")


class UrlStore(StrictStore):
  """A store whose checkouts carry one URL per field, each overridable."""

  def __init__(self, **urls: Any) -> None:
    """Take the URL to return for any field, keyed as in FIELDS."""
    super().__init__()
    self.urls = {f: f"https://store.example/{f}" for f in FIELDS} | urls

  def handle(self, request: httpx.Request) -> httpx.Response:
    """Answer as the strict store, then put this store's URLs in."""
    response = super().handle(request)
    body = response.json()
    if "line_items" in body:
      u = self.urls
      warning = {"type": "warning", "code": "w", "content": "x"}
      body["links"] = [{"type": "terms", "url": u["link"]}] if u["link"] else []
      body["messages"] = (
        [warning | {"url": u["message"]}] if u["message"] else []
      )
      policy = {"type": "returns", "description": "x", "url": u["policy"]}
      body["policies"] = [policy] if u["policy"] else []
      for line in body["line_items"]:
        line["item"]["image_url"] = u["image"]
      if body.get("order"):
        body["order"]["permalink_url"] = u["permalink"]
    return httpx.Response(response.status_code, json=body)


class HttpsUrlsTest(unittest.TestCase):
  """Tests for the check, against stores that keep or break the rule."""

  def check(self, store: StrictStore, version="2027-01-07", base_url=ORIGIN):
    """Return the conformance test, wired to the store."""
    case = wired(https_urls_test.HttpsUrlsTest, METHOD, store)
    case.server_profile = UcpProfile({"ucp": {"version": version}})
    case.base_url = base_url
    return getattr(case, METHOD)

  def test_https_urls_pass(self):
    """Test that HTTPS URLs pass, with the scheme in any case."""
    self.check(UrlStore())()
    self.check(UrlStore(link="HTTPS://Store.example/terms"))()

  def test_non_https_urls_fail(self):
    """Test that each field fails on a URL that is not absolute HTTPS."""
    paths = {
      "link": "links[0].url",
      "image": "line_items[0].item.image_url",
      "policy": "policies[0].url",
      "message": "messages[0].url",
      "permalink": "Complete Checkout order.permalink_url",
    }
    for field, path in paths.items():
      for url in ("http://store.example/x", "https:///x", "/x", 7):
        with self.subTest(field=field, url=url):
          message = failure(self.check(UrlStore(**{field: url})))
          self.assertIn(f"{path}: expected", message)
          self.assertIn(repr(url), message)

  def test_skips(self):
    """Test the skips: older server, no URLs, and a local plain-HTTP run."""
    with self.assertRaisesRegex(unittest.SkipTest, NOT_APPLICABLE_PREFIX):
      self.check(UrlStore(link="http://x.example"), version="2026-08-25")()
    with flagsaver.flagsaver(version_gating="off"):
      failure(
        self.check(UrlStore(link="http://x.example"), version="2026-08-25")
      )
    none = UrlStore(
      link=None, image=None, policy=None, message=None, permalink=None
    )
    self.assertEqual(skipped(self.check(none))[0], NOT_EXERCISED)
    local = "http://localhost:8182"
    store = UrlStore(permalink=f"{local}/orders/1")
    self.assertEqual(skipped(self.check(store, base_url=local))[0], ENVIRONMENT)
    # Over HTTPS, or for a host off this machine, plain HTTP still fails.
    failure(self.check(store))
    failure(self.check(UrlStore(link="http://x.example"), base_url=local))


if __name__ == "__main__":
  unittest.main()
