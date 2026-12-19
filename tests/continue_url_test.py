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

"""Unit tests for the `continue_url` format test and what it rests on.

checkout/index.md has `continue_url` be an absolute HTTPS URL. A server on
this machine, reached over `http://localhost` by the run's own arrangement,
builds the URL from that address and so cannot show the rule: the test of
the rule then skips as a limit of the environment. The suite test runs here
against the scripted store in `strict_store.py`, with a `continue_url` of
the kind it is told on its checkouts. No server or fixture file is needed.
"""

import json
from typing import Any
import unittest

from framework.base_test import is_local_http_url
from framework.outcomes import ENVIRONMENT, NOT_EXERCISED, skip_category
import httpx
from shopping import base
from shopping.checkout import lifecycle_test
from tests.strict_store import StrictStore, failure, wired

FORMAT_TEST = "test_continue_url_is_absolute_https_url"

# Where the run reaches the server under test (--server_url).
LOCAL_HTTP = "http://localhost:8182"
DEPLOYED = "https://store.example"


class ContinueUrlStore(StrictStore):
  """A `StrictStore` whose checkouts carry a `continue_url`."""

  def __init__(
    self,
    *,
    continue_url: Any = None,
    statuses: frozenset[str] | set[str] | None = None,
    on_buyer_post: bool = False,
    **options: Any,
  ) -> None:
    """Configure the store.

    Args:
      continue_url: The `continue_url` of a checkout, with the checkout's
        ID in place of `{id}` when it is a string. None for none.
      statuses: The statuses of the checkouts that carry it. None for
        every checkout.
      on_buyer_post: If True, attach `continue_url` only to the Create
        Checkout POST that carries a `buyer`.
      **options: What `StrictStore` takes.

    """
    super().__init__(**options)
    self.continue_url = continue_url
    self.statuses = statuses
    self.on_buyer_post = on_buyer_post

  def handle(self, request: httpx.Request) -> httpx.Response:
    """Answer as `StrictStore` does, with the URL added to a checkout."""
    response = super().handle(request)
    body = json.loads(response.content)
    if self.on_buyer_post:
      asked = json.loads(request.content) if request.content else {}
      if request.method != "POST" or not asked.get("buyer"):
        return response
    if (
      self.continue_url is None
      or "id" not in body
      or (self.statuses is not None and body["status"] not in self.statuses)
    ):
      return response
    url = self.continue_url
    if isinstance(url, str):
      url = url.replace("{id}", body["id"])
    return httpx.Response(
      response.status_code, json={**body, "continue_url": url}
    )


def suite_test(server_url: str, **store_options: Any):
  """Return the format test for a server reached at `server_url`."""
  test = wired(
    lifecycle_test.CheckoutLifecycleTest,
    FORMAT_TEST,
    ContinueUrlStore(**store_options),
  )
  # What setUp would take from --server_url.
  test.base_url = server_url
  return getattr(test, FORMAT_TEST)


class LocalHttpTest(unittest.TestCase):
  """`is_local_http_url` and `reached_over_local_http`."""

  CASES = (
    ("http://localhost:8182", True),
    ("http://localhost", True),
    ("http://127.0.0.1:8182/checkout", True),
    ("http://[::1]:8182", True),
    ("http://shop.localhost", True),
    ("HTTP://LOCALHOST:8182", True),
    ("https://localhost:8443", False),
    ("http://store.example", False),
    ("http://localhost.example.com", False),
    ("https://store.example", False),
    ("ftp://localhost/file", False),
    ("//localhost/checkout", False),
    ("/checkout", False),
    ("", False),
  )

  def test_only_plain_http_on_this_machine_is_local_http(self):
    """An HTTPS server on this machine can show the rule, and must."""
    for url, expected in self.CASES:
      with self.subTest(url=url):
        self.assertIs(is_local_http_url(url), expected)

  def test_a_test_reads_it_from_the_address_the_run_uses(self):
    """`reached_over_local_http` is about `--server_url`."""
    for url, expected in self.CASES[:10]:
      with self.subTest(server_url=url):
        test = wired(
          lifecycle_test.CheckoutLifecycleTest, FORMAT_TEST, StrictStore()
        )
        test.base_url = url

        self.assertIs(test.reached_over_local_http(), expected)


class AbsoluteHttpsUrlProblemsTest(unittest.TestCase):
  """`absolute_https_url_problems`: scheme, host, and a URL at all."""

  def test_an_absolute_https_url_is_no_problem(self):
    """Whatever else it carries: a port, a query, credentials, an IP."""
    for url in (
      "https://business.example.com/checkout-sessions/chk_123",
      "https://store.example",
      "HTTPS://Store.Example/c",
      "https://store.example:8443/c?token=abc#pay",
      "https://user:secret@store.example/c",
      "https://192.0.2.7/c",
      "https://[2001:db8::7]:8443/c",
      "https://store.example/café",
      "https://localhost:8443/checkout/chk_123",
    ):
      with self.subTest(url=url):
        self.assertEqual(base.absolute_https_url_problems(url), [])
        self.assertEqual(
          base.absolute_https_url_problems(url, local_http_ok=True), []
        )

  def test_what_is_wrong_with_a_url_is_said(self):
    """Each problem names what carried the URL and quotes it."""
    for url, complaints in (
      (
        "http://business.example.com/c",
        ["expected the scheme 'https', got 'http'"],
      ),
      ("ftp://business.example.com/c", ["got 'ftp'"]),
      (
        "/checkout-sessions/chk_123",
        ["expected the scheme 'https', got ''", "one that names a host"],
      ),
      ("//store.example/c", ["expected the scheme 'https', got ''"]),
      ("store.example/c", ["got ''", "one that names a host"]),
      ("https:///missing-host", ["one that names a host"]),
      ("https://:443/c", ["one that names a host"]),
      ("https://user@/c", ["one that names a host"]),
      ("https:store.example/c", ["one that names a host"]),
      ("https://[::1/c", ["is no URL (Invalid IPv6 URL)"]),
      ("https://store.example:port/c", ["is no URL (Port could not be"]),
      ("https://store.example:99999/c", ["is no URL (Port out of range"]),
      ("https://store.example/a b", ["holds no blank space"]),
      ("https://store.example/c\n", ["holds no blank space"]),
      (" https://store.example/c", ["holds no blank space"]),
      ("https://store.example/\x00", ["holds no blank space or control"]),
      ("", ["expected an absolute HTTPS URL, got ''"]),
      (None, ["expected an absolute HTTPS URL, got None"]),
      (42, ["expected an absolute HTTPS URL, got 42"]),
      (["https://store.example"], ["expected an absolute HTTPS URL, got ["]),
    ):
      with self.subTest(url=url):
        problems = base.absolute_https_url_problems(url, where="continue_url")
        self.assertEqual(len(problems), len(complaints), problems)
        for problem, complaint in zip(problems, complaints, strict=True):
          self.assertTrue(problem.startswith("continue_url: "), problem)
          self.assertIn(complaint, problem)
          self.assertIn(repr(url), problem)

  def test_plain_http_on_a_local_address_passes_only_when_told(self):
    """The flag lets the scheme of a local URL through, and nothing else."""
    for url in (
      "http://localhost:8182/checkout/chk_123",
      "http://127.0.0.1:8182/checkout/chk_123",
      "http://[::1]:8182/checkout/chk_123",
      "HTTP://shop.localhost/checkout/chk_123",
    ):
      with self.subTest(url=url):
        self.assertEqual(
          base.absolute_https_url_problems(url, local_http_ok=True), []
        )
        problems = base.absolute_https_url_problems(url)
        self.assertEqual(len(problems), 1)
        self.assertIn("expected the scheme 'https', got 'http'", problems[0])
    for url in (
      "",
      "http://business.example.com/checkout/chk_123",
      "http://localhost.example.com/checkout/chk_123",
      "ftp://localhost/checkout/chk_123",
      "/checkout/chk_123",
      "http:///checkout/chk_123",
      "http://localhost:8182/checkout sessions/chk_123",
      "http://localhost:port/checkout",
    ):
      with self.subTest(url=url):
        self.assertTrue(
          base.absolute_https_url_problems(url, local_http_ok=True)
        )


class ContinueUrlFormatSuiteTest(unittest.TestCase):
  """`test_continue_url_is_absolute_https_url`, by where the server is."""

  def _skip(self, server_url, **store_options):
    with self.assertRaises(unittest.SkipTest) as skipped:
      suite_test(server_url, **store_options)()
    return skip_category(str(skipped.exception))

  def test_an_https_url_passes_wherever_the_server_is(self):
    """The rule is checked, and met."""
    for server_url in (DEPLOYED, LOCAL_HTTP):
      with self.subTest(server_url=server_url):
        suite_test(server_url, continue_url="https://store.example/c/{id}")()

  def test_a_url_on_one_checkout_alone_is_checked(self):
    """The URL is optional; the checkout that carries it is the one judged."""
    for statuses in ({"incomplete"}, {"ready_for_complete"}):
      with self.subTest(statuses=statuses):
        suite_test(
          DEPLOYED,
          continue_url="https://store.example/c/{id}",
          statuses=statuses,
        )()
        message = failure(
          suite_test(
            DEPLOYED,
            continue_url="http://store.example/c/{id}",
            statuses=statuses,
          )
        )

        self.assertIn("expected the scheme 'https', got 'http'", message)

  def test_a_local_http_url_from_a_local_http_server_skips(self):
    """Not a pass: the scheme the rule is about could not be checked."""
    for continue_url in (
      "http://localhost:8182/checkout/{id}",
      "http://127.0.0.1:8182/checkout/{id}",
    ):
      with self.subTest(continue_url=continue_url):
        category, detail = self._skip(LOCAL_HTTP, continue_url=continue_url)

        self.assertEqual(category, ENVIRONMENT)
        self.assertEqual(
          detail,
          "the server is reached over plain HTTP on this machine "
          "(http://localhost:8182) and builds its continue_url from that "
          f"address ({continue_url.replace('{id}', 'chk_1')}), so the HTTPS "
          "the URL MUST use can't be checked: serve the server over HTTPS, "
          "or test a deployed one",
        )

  def test_a_local_http_url_from_a_deployed_server_fails(self):
    """A server reached over HTTPS has no such excuse."""
    message = failure(
      suite_test(DEPLOYED, continue_url="http://localhost:8182/c/{id}")
    )

    self.assertIn("A continue_url MUST be an absolute HTTPS URL", message)
    self.assertIn(
      "the continue_url of a checkout without a fulfillment selection: "
      "expected the scheme 'https', got 'http' in "
      "'http://localhost:8182/c/chk_1'",
      message,
    )

  def test_plain_http_on_another_host_fails_a_local_server_too(self):
    """Only a URL on a local address is the run's own arrangement."""
    message = failure(
      suite_test(LOCAL_HTTP, continue_url="http://store.example/c/{id}")
    )

    self.assertIn("expected the scheme 'https', got 'http'", message)

  def test_another_scheme_on_a_local_address_fails(self):
    """Plain HTTP is what the run arranged; nothing else is let through."""
    message = failure(
      suite_test(LOCAL_HTTP, continue_url="ftp://localhost/c/{id}")
    )

    self.assertIn("expected the scheme 'https', got 'ftp'", message)

  def test_a_url_that_is_not_absolute_fails_wherever_the_server_is(self):
    """Relative, without a host, or no URL at all: said in the test's words."""
    for continue_url, complaint in (
      ("/checkout/{id}", "one that names a host"),
      ("https://:443/c/{id}", "one that names a host"),
      ("https://[::1/c/{id}", "is no URL"),
      ("https://store.example/c /{id}", "holds no blank space"),
      ("", "expected an absolute HTTPS URL, got ''"),
      (42, "expected an absolute HTTPS URL, got 42"),
    ):
      for server_url in (DEPLOYED, LOCAL_HTTP):
        with self.subTest(continue_url=continue_url, server_url=server_url):
          message = failure(suite_test(server_url, continue_url=continue_url))

          self.assertIn(complaint, message)

  def test_no_continue_url_is_not_exercised(self):
    """The URL is optional on a checkout that isn't escalated."""
    for server_url in (DEPLOYED, LOCAL_HTTP):
      with self.subTest(server_url=server_url):
        category, detail = self._skip(server_url)

        self.assertEqual(category, NOT_EXERCISED)
        self.assertEqual(
          detail,
          "neither checkout carries a continue_url, which is optional in "
          "their statuses (['incomplete', 'ready_for_complete'])",
        )

  def test_loopback_variants_are_recognized_as_local(self):
    """127.0.0.0/8, trailing-dot localhost, and uncompressed ::1 are local."""
    for url in (
      "http://127.0.0.2:8182/c/1",
      "http://localhost.:8182/c/1",
      "http://[0:0:0:0:0:0:0:1]:8182/c/1",
    ):
      with self.subTest(url=url):
        self.assertTrue(is_local_http_url(url))

  def test_relative_url_on_buyer_post_is_reported_not_pydantic_error(self):
    """A relative continue_url on buyer POST fails cleanly before SDK parse."""
    message = failure(
      suite_test(
        DEPLOYED,
        continue_url="/relative/{id}",
        on_buyer_post=True,
      )
    )
    self.assertIn("a checkout with a buyer (created)", message)
    self.assertIn("one that names a host", message)


if __name__ == "__main__":
  unittest.main()
