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

"""Ask tests: the REST binding of `dev.ucp.common.ask`.

Each test checks a rule of the Ask specification (specification/common/ask
in the 2026-08-25 release) that a platform can observe from outside: an item
of the REST binding's Conformance list, another MUST of the pages, or a
`required` of the schemas. The tests send questions and read the responses.
They check the shape of a response and the status of a refused request,
never what an answer says, so they run against a business with any catalog
and any policies.

A business that negotiates capabilities answers a question only for a
platform whose profile declares Ask. The profile this suite serves does.

Not covered here: the read-only boundary (an `ask` request changes no cart,
checkout or order), which needs a second capability to observe; the MCP
binding; conversations; and the `dev.ucp.common.ask:read` scope.
"""

import re
from typing import Any
import uuid
from absl.testing import absltest
from framework.base_test import BaseIntegrationTest
from framework.decorators import requires_capability
from framework.services import rest_endpoint
import httpx

ASK = "dev.ucp.common.ask"
COMMON_SERVICE = "dev.ucp.common"
# A question any business can take: the specification asks for an answer
# even when the business cannot address the question.
DEFAULT_QUERY = "What is your return policy?"
OTHER_QUERY = "Which payment methods do you accept?"
# An answer is generated, so it may take longer than reading a resource.
ANSWER_TIMEOUT = 60.0
# `ucp.version`: a release date (ucp.json, `version`).
RELEASE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# A link's `url` (common/types/https_url).
HTTPS_URL = re.compile(r"^[hH][tT][tT][pP][sS]://")


def made_up_name() -> str:
  """Return a name no business holds, new on every call."""
  return f"ucp-conformance-{uuid.uuid4().hex[:12]}"


@requires_capability(ASK)
class AskTest(BaseIntegrationTest):
  """What a business returns for a question, and for a request it refuses.

  Validated Paths:
  - POST /ask
  """

  def setUp(self) -> None:
    """Read the REST endpoint of the common service and the question to ask."""
    super().setUp()
    if self.server_profile is None:
      self.skipTest("Could not fetch the discovery profile")
    endpoint = rest_endpoint(self.server_profile, COMMON_SERVICE)
    if endpoint is None:
      self.skipTest(f"The profile lists no REST endpoint for {COMMON_SERVICE}")
    self.ask_url = endpoint.rstrip("/") + "/ask"
    config = self.conformance_config.get("ask") or {}
    query = config.get("query") if isinstance(config, dict) else None
    self.query = query if isinstance(query, str) and query else DEFAULT_QUERY
    # A second question, for a request whose body must differ from the first.
    self.other_query = (
      OTHER_QUERY if self.query != OTHER_QUERY else DEFAULT_QUERY
    )

  def ask(
    self, body: dict[str, Any], headers: dict[str, str] | None = None
  ) -> httpx.Response:
    """POST one request to the Ask endpoint.

    A 429 skips the test: a request the server did not process shows
    nothing about the rule under test.
    """
    response = self.client.post(
      self.ask_url,
      json=body,
      headers=headers or self.get_headers(),
      timeout=ANSWER_TIMEOUT,
    )
    if response.status_code == 429:
      self.skip_environment(
        "the server rate-limited the request (HTTP 429); run the Ask tests"
        " again later, or raise the limit for the machine that runs them"
      )
    return response

  def body_of(self, response: httpx.Response) -> dict[str, Any]:
    """Return a response's JSON object; fail the test when it has none."""
    try:
      body = response.json()
    except ValueError:
      body = None
    self.assertIsInstance(
      body, dict, msg="The response body is not a JSON object"
    )
    return body

  def answered(self, response: httpx.Response) -> dict[str, Any]:
    """Check that a response is an answer; return its body.

    REST binding, Conformance 3 and 4: an implementation MUST return HTTP 200
    for every well-formed, authorized, in-limits request, and MUST return a
    populated `answer` for every Ask business outcome. Answer: a Business
    MUST include `plain` in every `answer`.
    """
    self.assert_response_status(response, 200)
    body = self.body_of(response)
    answer = body.get("answer")
    self.assertIsInstance(answer, dict, msg="`answer`")
    plain = answer.get("plain")
    self.assertIsInstance(plain, str, msg="`answer.plain`")
    self.assertTrue(plain.strip(), msg="`answer.plain` is empty")
    return body

  def test_answer_carries_plain_text(self) -> None:
    """Every answer carries its plain-text form.

    Answer: a Business MUST include `plain`, the answer as plain text, in
    every `answer`, and MAY add `markdown` or `html` as other encodings of
    the same answer. Each encoding is a string (common/types/description).
    """
    answer = self.answered(self.ask({"query": self.query}))["answer"]
    for encoding in ("markdown", "html"):
      if encoding in answer:
        self.assertIsInstance(answer[encoding], str, msg=f"`answer.{encoding}`")

  def test_response_carries_the_ucp_envelope(self) -> None:
    """An answer comes inside the `ucp` envelope, with the version.

    The Ask schema (`ask_response`) requires `ucp`. The envelope requires
    `version`, a release date such as `2026-08-25`, and its `status`, when
    given on a successful response, is `success`.
    """
    envelope = self.answered(self.ask({"query": self.query})).get("ucp")
    self.assertIsInstance(envelope, dict, msg="`ucp`")
    version = envelope.get("version")
    self.assertIsInstance(version, str, msg="`ucp.version`")
    self.assertRegex(version, RELEASE, msg="`ucp.version`")
    self.assertEqual(
      envelope.get("status", "success"), "success", msg="`ucp.status`"
    )

  def test_question_the_business_cannot_answer_gets_an_answer(self) -> None:
    """A question the business cannot address is answered, not refused.

    REST binding, Conformance 4: an implementation MUST return a populated
    `answer` for every Ask business outcome. A "can't answer" outcome is a
    populated `answer` that states the limitation, not an omitted field, an
    error code, or a non-2xx status. The question names a thing made up for
    this run, so no business holds it. What the answer says is not checked.
    """
    self.answered(self.ask({"query": f"What does {made_up_name()} weigh?"}))

  def test_unrecognized_id_is_still_answered(self) -> None:
    """An identifier the business does not recognize fails no request.

    REST binding, Conformance 3: an implementation MUST return HTTP 200 for
    every well-formed, authorized, in-limits request. Scoping a Question: a
    Business that does not recognize an identifier, or declines to use it,
    still answers what it can, and MAY note the unresolved reference with an
    informational message.
    """
    self.answered(self.ask({"query": self.query, "ids": [made_up_name()]}))

  def test_links_carry_a_type_and_an_https_url(self) -> None:
    """Each link names its type and an HTTPS page.

    Links: `url` is required on every link. The link schema
    (common/types/link) requires `type`, a string, and `url`, an HTTPS URL.
    The test needs an answer with links: `ask.query` in the conformance
    input names a question whose answer links a page.
    """
    body = self.answered(self.ask({"query": self.query}))
    if "links" not in body or body["links"] == []:
      self.skip_not_exercised(
        f"the answer to {self.query!r} carried no links; set `ask.query` in"
        " the conformance input to a question whose answer links a page"
      )
    links = body["links"]
    self.assertIsInstance(links, list, msg="`links`")
    for index, link in enumerate(links):
      with self.subTest(link=index):
        self.assertIsInstance(link, dict, msg="A link is not an object")
        self.assertIsInstance(link.get("type"), str, msg="`type`")
        url = link.get("url")
        self.assertIsInstance(url, str, msg="`url`")
        self.assertRegex(
          url, HTTPS_URL, msg=f"`url` {url!r} is not an HTTPS URL"
        )

  def test_request_without_a_query_is_refused(self) -> None:
    """A request that leaves out `query` is refused, not answered.

    REST binding, Conformance 2: an implementation MUST validate request
    bodies against the Ask schema, and `ask_request` requires `query`.
    Transport Errors: a request that misses a required parameter is a 400.
    A 422 is accepted too, as for other invalid requests in this suite.
    """
    self.assert_response_status(self.ask({}), [400, 422])

  def test_reused_idempotency_key_with_another_body_conflicts(self) -> None:
    """A key reused with a different request body is a conflict.

    REST binding, Specific Header Requirements: when `Idempotency-Key` is
    present, the Business MUST return `409 Conflict` if the key is reused
    with a mismatched body.
    """
    headers = self.get_headers(idempotency_key=str(uuid.uuid4()))
    self.answered(self.ask({"query": self.query}, headers))
    second = self.ask({"query": self.other_query}, headers)
    self.assert_response_status(second, 409)

  def test_duplicate_request_returns_the_first_response(self) -> None:
    """A repeated request with the same key returns the first result.

    REST binding, Specific Header Requirements: when `Idempotency-Key` is
    present, the Business MUST return the cached result for a duplicate key
    whose request body matches the original, without appending a second
    turn. An answer is generated, so a business that answers the repeat anew
    may word it differently or issue a second `conversation`. A business
    whose answers never vary passes without a cache: the test proves a
    missing cache only where the two responses differ.
    """
    headers = self.get_headers(idempotency_key=str(uuid.uuid4()))
    first = self.ask({"query": self.query}, headers)
    original = self.answered(first)
    second = self.ask({"query": self.query}, headers)
    self.assertEqual(
      second.status_code,
      first.status_code,
      msg="The repeat got another status than the first request",
    )
    self.assertEqual(
      self.body_of(second),
      original,
      msg="The repeat did not return the first response",
    )


if __name__ == "__main__":
  absltest.main()
