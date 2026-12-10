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

"""Unit tests for the webhook signed-component checks (ucp#659)."""

import unittest
from unittest.mock import patch

from absl.testing import flagsaver

from framework.discovery import UcpProfile
from framework.outcomes import NOT_APPLICABLE_PREFIX
from shopping.order import webhook_structure_test

_BASE = '("@method" "@authority" "@path" "ucp-agent" "content-digest"'


def _profile(version: str) -> UcpProfile:
  return UcpProfile(
    {
      "ucp": {
        "version": version,
        "capabilities": {"dev.ucp.shopping.order": [{"version": version}]},
      }
    }
  )


class WebhookSignatureComponentsTest(unittest.TestCase):
  """Run the real tests against a captured delivery with given components."""

  def _run(
    self,
    test_name: str,
    covered: str,
    advertised: str | None,
    headers: dict[str, str] | None = None,
    version_gating: str | None = None,
  ) -> str | None:
    """Return None on pass, or the skip/failure message."""
    case = webhook_structure_test.WebhookStructureTest(test_name)
    event_headers = {
      "signature": "sig1=:AAAA:",
      "signature-input": f"sig1={covered}",
      "webhook-id": "018f8c2a-7b3e-7c1d-9a2b-4e5f6a7b8c9d",
      "webhook-timestamp": "1737000000",
      "ucp-agent": 'profile="https://merchant.example/.well-known/ucp"',
    }
    if headers:
      event_headers.update(headers)
    event = {"headers": event_headers, "payload": {}, "raw_body": b"{}"}
    profile = _profile(advertised) if advertised else None
    with (
      flagsaver.flagsaver(version_gating=version_gating),
      patch.object(case, "_signed_event", return_value=event),
      patch.object(case, "server_profile", profile, create=True),
    ):
      try:
        getattr(case, test_name)()
      except (unittest.SkipTest, AssertionError) as exc:
        return str(exc)
    return None

  def test_covered_event_headers_pass(self):
    """A signature that covers both event headers passes."""
    result = self._run(
      "test_signature_covers_webhook_event_headers",
      _BASE + ' "content-type" "webhook-id" "webhook-timestamp")',
      "2026-04-08",
    )
    self.assertIsNone(result)

  def test_uncovered_event_headers_fail_on_text_after_2026_08_25(self):
    """A server on text newer than v2026-08-25 fails if they are not covered."""
    result = self._run(
      "test_signature_covers_webhook_event_headers",
      _BASE + ' "content-type")',
      "2026-12-01",
    )
    self.assertIsNotNone(result)
    self.assertIn("does not cover ['webhook-id', 'webhook-timestamp']", result)
    self.assertNotIn(NOT_APPLICABLE_PREFIX, result)

  def test_uncovered_event_headers_not_graded_on_published_releases(self):
    """A server on a published release is not applicable, not failed."""
    for advertised in ("2026-04-08", "2026-08-25"):
      result = self._run(
        "test_signature_covers_webhook_event_headers",
        _BASE + ' "content-type")',
        advertised,
      )
      self.assertIsNotNone(result, advertised)
      self.assertIn(NOT_APPLICABLE_PREFIX, result)

  def test_version_gating_off_grades_a_2026_04_08_profile(self):
    """With --version_gating=off, an uncovered 2026-04-08 server fails."""
    uncovered = _BASE + ' "content-type")'
    result = self._run(
      "test_signature_covers_webhook_event_headers",
      uncovered,
      "2026-04-08",
      version_gating="off",
    )
    self.assertIsNotNone(result)
    self.assertIn("does not cover ['webhook-id', 'webhook-timestamp']", result)
    self.assertNotIn(NOT_APPLICABLE_PREFIX, result)

    ucp_agent = self._run(
      "test_signature_covers_ucp_agent",
      '("@method" "@authority" "@path" "content-digest" "content-type")',
      "2026-04-08",
      version_gating="off",
    )
    self.assertIsNotNone(ucp_agent)
    self.assertIn("does not cover ['ucp-agent']", ucp_agent)
    self.assertNotIn(NOT_APPLICABLE_PREFIX, ucp_agent)

  def test_uncovered_event_headers_graded_when_version_unknown(self):
    """A server that advertises no version is taken to be current."""
    result = self._run(
      "test_signature_covers_webhook_event_headers",
      _BASE + ' "content-type")',
      None,
    )
    self.assertIsNotNone(result)
    self.assertIn("does not cover", result)
    self.assertNotIn(NOT_APPLICABLE_PREFIX, result)

  def test_only_event_headers_present_are_required(self):
    """signatures.md footnote (double dagger): required if present."""
    result = self._run(
      "test_signature_covers_webhook_event_headers",
      _BASE + ' "content-type" "webhook-id")',
      "2026-12-01",
      headers={"webhook-timestamp": ""},
    )
    self.assertIsNone(result)

  def test_ucp_agent_omission_is_no_longer_skipped_after_ucp659(self):
    """A missing ucp-agent component fails on text that includes ucp#659."""
    result = self._run(
      "test_signature_covers_ucp_agent",
      '("@method" "@authority" "@path" "content-digest" "content-type")',
      "2026-12-01",
    )
    self.assertIsNotNone(result)
    self.assertIn("does not cover ['ucp-agent']", result)


if __name__ == "__main__":
  unittest.main()
