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

"""Unit tests for the Ask tests.

The sample server advertises no Ask capability, so a run against it skips
every test of `common/ask/ask_test.py`. Here each of them runs against a
scripted business served through `httpx.MockTransport`: one that follows the
rule the test checks, and ones that break it, each in its own way. No
server or socket is needed.
"""

import io
import json
from pathlib import Path
import tempfile
from typing import Any
import unittest
from unittest import mock

from absl.testing import flagsaver
from common.ask import ask_test
from framework.agent_profile_server import AgentProfileServer
from framework.base_test import BaseIntegrationTest
from framework.discovery import UcpProfile
from framework.outcomes import (
  CAPABILITY,
  ENVIRONMENT,
  NOT_EXERCISED,
  OTHER,
  PASSED,
  SKIPPED,
  Outcome,
  RecordingResult,
  skip_category,
)
import httpx
from tests.strict_store import failure

ASK = ask_test.ASK
ORIGIN = "https://store.example"
ENDPOINT = f"{ORIGIN}/ucp"
RELEASE = "2026-08-25"
POLICY = {
  "type": "refund_policy",
  "url": f"{ORIGIN}/policies/refunds",
  "title": "Refund Policy",
}
# The value of `links` that leaves the member out of the response.
NO_LINKS = object()

TESTS = (
  "test_answer_carries_plain_text",
  "test_response_carries_the_ucp_envelope",
  "test_question_the_business_cannot_answer_gets_an_answer",
  "test_unrecognized_id_is_still_answered",
  "test_links_carry_a_type_and_an_https_url",
  "test_request_without_a_query_is_refused",
  "test_reused_idempotency_key_with_another_body_conflicts",
  "test_duplicate_request_returns_the_first_response",
)


def profile(*capabilities: str, service: str = "dev.ucp.common") -> UcpProfile:
  """Return the profile of a business with one REST service."""
  return UcpProfile(
    {
      "ucp": {
        "version": RELEASE,
        "services": {
          service: [
            {"version": RELEASE, "transport": "rest", "endpoint": ENDPOINT}
          ]
        },
        "capabilities": {name: [{"version": RELEASE}] for name in capabilities},
      }
    }
  )


class Business:
  """A scripted business that answers questions, behind MockTransport.

  As built without options it follows every rule the Ask tests check. Each
  option makes it break one, or follow it in another way the rule allows.
  """

  def __init__(
    self,
    *,
    answer: str = "full",
    envelope: str = "ok",
    cannot_answer: str = "answered",
    unknown_id: str = "answered",
    links: Any = (POLICY,),
    missing_query: str = "400",
    repeat: str = "cached",
    mismatch: str = "409",
    rate_limit: int | None = None,
  ) -> None:
    """Script the business.

    Args:
      answer: The `answer` of a response: `full` (plain and markdown),
        `plain`, `no_plain`, `blank`, `not_text`, `markdown_not_text`, or
        `missing` for a response without one.
      envelope: The `ucp` member: `ok`, `missing`, `no_version`,
        `bad_version`, or `error` for a `status` of `error`.
      cannot_answer: What a question about a made-up thing gets: `answered`,
        `404`, or `empty` for a 200 without an answer.
      unknown_id: What a request with `ids` gets: `answered`, `404` or `400`.
      links: The `links` of a response, or `NO_LINKS` to leave them out.
      missing_query: What a request without `query` gets: `400`, `422`,
        `500`, or `answered`.
      repeat: What a repeated key with the same body gets: `cached` (the
        first response), `anew` (a new answer, worded differently),
        `new_conversation` (the same words in a new conversation),
        `constant` (the same response, made anew, with no conversation), or
        `409`.
      mismatch: What a repeated key with another body gets: `409`, `422`,
        or `answered`.
      rate_limit: How many requests it processes before it answers 429.

    """
    self.answer = answer
    self.envelope = envelope
    self.cannot_answer = cannot_answer
    self.unknown_id = unknown_id
    self.links = links
    self.missing_query = missing_query
    self.repeat = repeat
    self.mismatch = mismatch
    self.rate_limit = rate_limit
    # Every request to the Ask endpoint: its idempotency key and its body.
    self.requests: list[tuple[str | None, dict[str, Any]]] = []
    # The first request and response each idempotency key was used for.
    self.first: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    self.answers = 0

  def client(self) -> httpx.Client:
    """Return a client whose every request lands in this business."""
    return httpx.Client(transport=httpx.MockTransport(self.handle))

  def bodies(self) -> list[dict[str, Any]]:
    """Return the bodies of the requests received, in order."""
    return [body for _, body in self.requests]

  def handle(self, request: httpx.Request) -> httpx.Response:
    """Answer one request."""
    if request.url.path != "/ucp/ask":
      return httpx.Response(404, json={"detail": "no such path"})
    body = json.loads(request.content or b"{}")
    key = request.headers.get("idempotency-key")
    self.requests.append((key, body))
    if self.rate_limit is not None and len(self.requests) > self.rate_limit:
      return self._refused(429, "rate_limited")
    if "query" not in body:
      return self._without_query()
    if key in self.first:
      first_body, first_response = self.first[key]
      if body != first_body and self.mismatch != "answered":
        return self._refused(int(self.mismatch), "idempotency_conflict")
      if body == first_body and self.repeat == "cached":
        return httpx.Response(200, json=first_response)
      if body == first_body and self.repeat == "409":
        return self._refused(409, "idempotency_conflict")
    if "ucp-conformance-" in body["query"] and self.cannot_answer != "answered":
      if self.cannot_answer == "404":
        return self._refused(404, "not_found")
      return httpx.Response(200, json={"ucp": self._envelope()})
    if body.get("ids") and self.unknown_id != "answered":
      return self._refused(int(self.unknown_id), "not_found")
    response = self._answered()
    if key is not None:
      self.first.setdefault(key, (body, response))
    return httpx.Response(200, json=response)

  def _envelope(self, status: str | None = None) -> dict[str, Any]:
    envelope: dict[str, Any] = {
      "version": RELEASE,
      "capabilities": {ASK: [{"version": RELEASE}]},
    }
    if status:
      envelope["status"] = status
    return envelope

  def _refused(self, status: int, code: str) -> httpx.Response:
    return httpx.Response(
      status,
      json={
        "ucp": self._envelope("error"),
        "messages": [
          {
            "type": "error",
            "code": code,
            "content": code,
            "severity": "unrecoverable",
          }
        ],
      },
    )

  def _without_query(self) -> httpx.Response:
    if self.missing_query == "answered":
      return httpx.Response(200, json=self._answered())
    return self._refused(int(self.missing_query), "invalid_request")

  def _answered(self) -> dict[str, Any]:
    """Return the body of an answer, as the options shape it."""
    self.answers += 1
    plain = "Returns are accepted within 30 days of delivery."
    if self.repeat == "anew":
      plain += f" (Answer {self.answers}.)"
    answer: Any = {
      "full": {"plain": plain, "markdown": f"**{plain}**"},
      "plain": {"plain": plain},
      "no_plain": {"markdown": plain},
      "blank": {"plain": "  "},
      "not_text": {"plain": 30},
      "markdown_not_text": {"plain": plain, "markdown": [plain]},
      "missing": None,
    }[self.answer]
    response: dict[str, Any] = {}
    envelope = {
      "ok": self._envelope(),
      "missing": None,
      "no_version": {"capabilities": {ASK: [{"version": RELEASE}]}},
      "bad_version": {"version": "v1"},
      "error": self._envelope("error"),
    }[self.envelope]
    if envelope is not None:
      response["ucp"] = envelope
    if answer is not None:
      response["answer"] = answer
    if self.repeat != "constant":
      response["conversation"] = {"id": f"conv_{self.answers}"}
    if self.links is not NO_LINKS:
      response["links"] = (
        list(self.links) if isinstance(self.links, tuple) else self.links
      )
    return response


def wired(
  method: str, business: Business, query: str = ask_test.DEFAULT_QUERY
) -> ask_test.AskTest:
  """Return an Ask test whose requests land in a business.

  The test's `setUp` is not run: it would look for a server. The caller
  calls the test method itself.
  """
  test = ask_test.AskTest(method)
  test.client = business.client()
  test.ask_url = f"{ENDPOINT}/ask"
  test.query = query
  test.other_query = (
    ask_test.OTHER_QUERY
    if query != ask_test.OTHER_QUERY
    else ask_test.DEFAULT_QUERY
  )
  return test


def run(
  method: str,
  server_profile: UcpProfile,
  business: Business,
  conformance_input: dict[str, Any] | None = None,
) -> Outcome:
  """Run one Ask test from its `setUp` on; return its outcome.

  The run takes the conformance input from a file, as a run against a server
  does. The profile is the one given, the agent server isn't started, and
  the client the test builds lands in the business.
  """
  real_client = httpx.Client

  def client(**options: Any) -> httpx.Client:
    return real_client(
      transport=httpx.MockTransport(business.handle), **options
    )

  with tempfile.TemporaryDirectory() as directory:
    path = Path(directory) / "conformance_input.json"
    path.write_text(
      json.dumps({"ucp_version": RELEASE, **(conformance_input or {})}),
      encoding="utf-8",
    )
    with (
      flagsaver.flagsaver(server_url=ORIGIN, conformance_input=str(path)),
      mock.patch.object(BaseIntegrationTest, "server_profile", server_profile),
      mock.patch.object(BaseIntegrationTest, "_start_agent_server"),
      mock.patch.object(httpx, "Client", client),
    ):
      result = unittest.TextTestRunner(
        stream=io.StringIO(), resultclass=RecordingResult
      ).run(unittest.TestSuite([ask_test.AskTest(method)]))
  (outcome,) = result.outcomes.values()
  return outcome


class SetUpTest(unittest.TestCase):
  """What the tests need from the profile and the conformance input."""

  def test_every_test_passes_against_a_business_that_follows_the_rules(
    self,
  ) -> None:
    """Each test runs from `setUp` on and passes."""
    for method in TESTS:
      with self.subTest(method=method):
        outcome = run(method, profile(ASK), Business())
        self.assertEqual(outcome.status, PASSED, outcome.detail)

  def test_a_business_without_ask_skips_every_test(self) -> None:
    """No request goes out when the profile doesn't advertise Ask."""
    business = Business()
    for method in TESTS:
      with self.subTest(method=method):
        outcome = run(method, profile("dev.ucp.shopping.checkout"), business)
        self.assertEqual(
          (outcome.status, outcome.category), (SKIPPED, CAPABILITY)
        )
    self.assertEqual(business.requests, [])

  def test_ask_without_a_common_rest_endpoint_skips(self) -> None:
    """The tests need the REST endpoint of the common service."""
    business = Business()
    outcome = run(TESTS[0], profile(ASK, service="dev.ucp.shopping"), business)
    self.assertEqual(
      outcome,
      Outcome(
        SKIPPED, "The profile lists no REST endpoint for dev.ucp.common", OTHER
      ),
    )
    self.assertEqual(business.requests, [])

  def test_the_question_comes_from_the_conformance_input(self) -> None:
    """`ask.query` replaces the default question."""
    business = Business()
    run(TESTS[0], profile(ASK), business)
    self.assertEqual(business.bodies(), [{"query": ask_test.DEFAULT_QUERY}])

    business = Business()
    asked = {"ask": {"query": "Do you ship to Canada?"}}
    outcome = run(TESTS[0], profile(ASK), business, asked)
    self.assertEqual(outcome.status, PASSED, outcome.detail)
    self.assertEqual(business.bodies(), [{"query": "Do you ship to Canada?"}])

  def test_the_second_question_differs_from_a_configured_one(self) -> None:
    """A configured question equal to the second one doesn't hide a conflict."""
    business = Business()
    asked = {"ask": {"query": ask_test.OTHER_QUERY}}
    outcome = run(
      "test_reused_idempotency_key_with_another_body_conflicts",
      profile(ASK),
      business,
      asked,
    )
    self.assertEqual(outcome.status, PASSED, outcome.detail)
    self.assertEqual(
      business.bodies(),
      [{"query": ask_test.OTHER_QUERY}, {"query": ask_test.DEFAULT_QUERY}],
    )


class AgentProfileTest(unittest.TestCase):
  """The profile the suite's agent serves to the business under test."""

  def test_the_agent_declares_ask(self) -> None:
    """A business that negotiates capabilities then answers its questions.

    Without the declaration such a business returns the core error result,
    an HTTP 200 without `answer`, and every test that needs an answer would
    fail it.
    """
    capabilities = AgentProfileServer(
      port=0, webhook_port=8284, ucp_version=RELEASE
    ).render_profile()["ucp"]["capabilities"]
    self.assertIn(ASK, capabilities)
    self.assertEqual(capabilities[ASK][0]["name"], ASK)
    self.assertEqual(capabilities[ASK][0]["version"], RELEASE)


class RateLimitTest(unittest.TestCase):
  """A request the server rate-limits skips the test that sent it."""

  def test_a_429_skips_every_test_instead_of_failing_it(self) -> None:
    """The first request of each test is limited."""
    for method in TESTS:
      with self.subTest(method=method):
        outcome = run(method, profile(ASK), Business(rate_limit=0))
        self.assertEqual(
          (outcome.status, outcome.category), (SKIPPED, ENVIRONMENT)
        )
        self.assertIn("HTTP 429", outcome.detail)

  def test_a_429_on_the_second_request_skips_too(self) -> None:
    """A limit hit midway proves neither a conflict nor a cached repeat."""
    for method in (
      "test_reused_idempotency_key_with_another_body_conflicts",
      "test_duplicate_request_returns_the_first_response",
    ):
      with self.subTest(method=method):
        test = wired(method, Business(rate_limit=1))
        with self.assertRaises(unittest.SkipTest) as skipped:
          getattr(test, method)()
        category, _ = skip_category(str(skipped.exception))
        self.assertEqual(category, ENVIRONMENT)


class AnswerTestsTest(unittest.TestCase):
  """The tests of what an answer carries."""

  PLAIN = "test_answer_carries_plain_text"
  ENVELOPE = "test_response_carries_the_ucp_envelope"

  def test_plain_text_alone_or_with_another_encoding_passes(self) -> None:
    """`plain` is enough, and `markdown` may come with it."""
    for answer in ("full", "plain"):
      with self.subTest(answer=answer):
        wired(
          self.PLAIN, Business(answer=answer)
        ).test_answer_carries_plain_text()

  def test_an_answer_without_plain_text_fails(self) -> None:
    """A missing, blank or non-text `plain` fails, and so does no answer."""
    for answer, named in (
      ("no_plain", "`answer.plain`"),
      ("blank", "`answer.plain` is empty"),
      ("not_text", "`answer.plain`"),
      ("missing", "`answer`"),
      ("markdown_not_text", "`answer.markdown`"),
    ):
      with self.subTest(answer=answer):
        test = wired(self.PLAIN, Business(answer=answer))
        self.assertIn(named, failure(test.test_answer_carries_plain_text))

  def test_an_envelope_with_a_release_version_passes(self) -> None:
    """The envelope the specification's examples show passes."""
    wired(self.ENVELOPE, Business()).test_response_carries_the_ucp_envelope()

  def test_a_missing_or_malformed_envelope_fails(self) -> None:
    """No `ucp`, no version, a version that is no date, or an error status."""
    for envelope, named in (
      ("missing", "`ucp`"),
      ("no_version", "`ucp.version`"),
      ("bad_version", "`ucp.version`"),
      ("error", "`ucp.status`"),
    ):
      with self.subTest(envelope=envelope):
        test = wired(self.ENVELOPE, Business(envelope=envelope))
        self.assertIn(
          named, failure(test.test_response_carries_the_ucp_envelope)
        )


class UnansweredTestsTest(unittest.TestCase):
  """The tests of a question, or an identifier, the business doesn't know."""

  CANNOT = "test_question_the_business_cannot_answer_gets_an_answer"
  UNKNOWN_ID = "test_unrecognized_id_is_still_answered"

  def test_an_answer_to_a_question_about_a_made_up_thing_passes(self) -> None:
    """The question names a thing made up for the run."""
    business = Business()
    wired(
      self.CANNOT, business
    ).test_question_the_business_cannot_answer_gets_an_answer()
    (body,) = business.bodies()
    self.assertRegex(
      body["query"], r"^What does ucp-conformance-[0-9a-f]{12} weigh\?$"
    )

  def test_a_refusal_or_an_empty_response_fails(self) -> None:
    """A 404, and a 200 without an answer, are not answers."""
    for posture, named in (
      ("404", "Expected status [200], got 404"),
      ("empty", "`answer`"),
    ):
      with self.subTest(cannot_answer=posture):
        test = wired(self.CANNOT, Business(cannot_answer=posture))
        self.assertIn(
          named,
          failure(test.test_question_the_business_cannot_answer_gets_an_answer),
        )

  def test_an_answer_despite_an_unknown_id_passes(self) -> None:
    """The request carries the question and one made-up identifier."""
    business = Business()
    wired(self.UNKNOWN_ID, business).test_unrecognized_id_is_still_answered()
    (body,) = business.bodies()
    self.assertEqual(body["query"], ask_test.DEFAULT_QUERY)
    self.assertEqual(len(body["ids"]), 1)
    self.assertRegex(body["ids"][0], r"^ucp-conformance-[0-9a-f]{12}$")

  def test_an_error_for_an_unknown_id_fails(self) -> None:
    """A 404 or a 400 for the identifier fails the request it came with."""
    for status in ("404", "400"):
      with self.subTest(unknown_id=status):
        test = wired(self.UNKNOWN_ID, Business(unknown_id=status))
        self.assertIn(
          f"Expected status [200], got {status}",
          failure(test.test_unrecognized_id_is_still_answered),
        )


class LinksTestTest(unittest.TestCase):
  """The test of what each link carries."""

  LINKS = "test_links_carry_a_type_and_an_https_url"

  def links_test(self, links: Any) -> ask_test.AskTest:
    """Return the links test, wired to a business that returns `links`."""
    return wired(self.LINKS, Business(links=links))

  def test_links_with_a_type_and_an_https_url_pass(self) -> None:
    """A title and an id are optional; the scheme may be in capitals."""
    bare = {"type": "faq", "url": "HTTPS://store.example/faq"}
    self.links_test([POLICY, bare]).test_links_carry_a_type_and_an_https_url()

  def test_an_answer_without_links_skips(self) -> None:
    """There is nothing to check, and the skip says how to get links."""
    for links in (NO_LINKS, []):
      with self.subTest(links=links):
        test = self.links_test(links)
        with self.assertRaises(unittest.SkipTest) as skipped:
          test.test_links_carry_a_type_and_an_https_url()
        category, detail = skip_category(str(skipped.exception))
        self.assertEqual(category, NOT_EXERCISED)
        self.assertIn("set `ask.query`", detail)

  def test_a_link_that_breaks_the_schema_fails(self) -> None:
    """Each link is checked, not only the first."""
    for broken, named in (
      ({"type": "faq"}, "`url`"),
      ({"url": POLICY["url"]}, "`type`"),
      ({"type": 7, "url": POLICY["url"]}, "`type`"),
      (
        {"type": "faq", "url": "http://store.example/faq"},
        "is not an HTTPS URL",
      ),
      ({"type": "faq", "url": "/policies/refunds"}, "is not an HTTPS URL"),
      ({"type": "faq", "url": 7}, "`url`"),
      (POLICY["url"], "A link is not an object"),
    ):
      with self.subTest(link=broken):
        test = self.links_test([POLICY, broken])
        self.assertIn(
          named, failure(test.test_links_carry_a_type_and_an_https_url)
        )

  def test_links_that_are_not_a_list_fail(self) -> None:
    """An object or a null in place of the array is not "no links"."""
    for links in ({"refund_policy": POLICY}, None):
      with self.subTest(links=links):
        test = self.links_test(links)
        self.assertIn(
          "`links`", failure(test.test_links_carry_a_type_and_an_https_url)
        )


class RefusalTestTest(unittest.TestCase):
  """The test of a request without `query`."""

  REFUSED = "test_request_without_a_query_is_refused"

  def test_a_400_or_a_422_passes(self) -> None:
    """The request sent is an empty object."""
    for status in ("400", "422"):
      with self.subTest(missing_query=status):
        business = Business(missing_query=status)
        wired(self.REFUSED, business).test_request_without_a_query_is_refused()
        self.assertEqual(business.bodies(), [{}])

  def test_an_answer_or_another_status_fails(self) -> None:
    """A 200 with an answer, and a 500."""
    for posture, named in (
      ("answered", "Expected status [400, 422], got 200"),
      ("500", "Expected status [400, 422], got 500"),
    ):
      with self.subTest(missing_query=posture):
        test = wired(self.REFUSED, Business(missing_query=posture))
        self.assertIn(
          named, failure(test.test_request_without_a_query_is_refused)
        )


class IdempotencyTestsTest(unittest.TestCase):
  """The two tests of a repeated `Idempotency-Key`."""

  CONFLICT = "test_reused_idempotency_key_with_another_body_conflicts"
  DUPLICATE = "test_duplicate_request_returns_the_first_response"

  def test_a_409_for_another_body_passes(self) -> None:
    """Both requests carry one key, and their bodies differ."""
    business = Business()
    wired(
      self.CONFLICT, business
    ).test_reused_idempotency_key_with_another_body_conflicts()
    (first_key, first), (second_key, second) = business.requests
    self.assertTrue(first_key)
    self.assertEqual(first_key, second_key)
    self.assertNotEqual(first, second)

  def test_an_answer_or_another_error_for_another_body_fails(self) -> None:
    """Answering the second question, or refusing it with a 422."""
    for posture, got in (("answered", 200), ("422", 422)):
      with self.subTest(mismatch=posture):
        test = wired(self.CONFLICT, Business(mismatch=posture))
        self.assertIn(
          f"Expected status [409], got {got}",
          failure(test.test_reused_idempotency_key_with_another_body_conflicts),
        )

  def test_the_cached_response_for_a_repeat_passes(self) -> None:
    """Both requests carry one key and one body, and one answer was made."""
    business = Business()
    wired(
      self.DUPLICATE, business
    ).test_duplicate_request_returns_the_first_response()
    (first_key, first), (second_key, second) = business.requests
    self.assertTrue(first_key)
    self.assertEqual((first_key, first), (second_key, second))
    self.assertEqual(business.answers, 1)

  def test_a_new_answer_for_a_repeat_fails(self) -> None:
    """Other words, a second conversation, or a conflict for the repeat."""
    for posture, named in (
      ("anew", "The repeat did not return the first response"),
      ("new_conversation", "The repeat did not return the first response"),
      ("409", "The repeat got another status than the first request"),
    ):
      with self.subTest(repeat=posture):
        test = wired(self.DUPLICATE, Business(repeat=posture))
        self.assertIn(
          named,
          failure(test.test_duplicate_request_returns_the_first_response),
        )

  def test_a_business_whose_answers_never_vary_passes_without_a_cache(
    self,
  ) -> None:
    """The limit the test's docstring states: nothing differs, so it passes."""
    business = Business(repeat="constant")
    wired(
      self.DUPLICATE, business
    ).test_duplicate_request_returns_the_first_response()
    self.assertEqual(business.answers, 2)


if __name__ == "__main__":
  unittest.main()
