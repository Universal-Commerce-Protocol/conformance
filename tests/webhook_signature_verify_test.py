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

"""Offline unit tests for test_signature_verifies_with_published_key."""

import base64
import unittest
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
from absl.testing import flagsaver
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import (
  decode_dss_signature,
)

from framework import http_signatures
from shopping.order import webhook_structure_test

_PROFILE = "https://merchant.example/.well-known/ucp"
_PARAMS = '("@method" "@authority" "@path" "ucp-agent");keyid="k1"'


def _b64url(data: bytes) -> str:
  return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _delivery(authority: str, host: str) -> tuple[dict[str, Any], dict]:
  """Sign a delivery for `authority` and send it with Host `host`."""
  headers = {
    "host": host,
    "ucp-agent": f'profile="{_PROFILE}"',
    "signature-input": f"sig1={_PARAMS}",
  }
  base = http_signatures.signature_base(
    "POST",
    authority,
    "/webhooks/orders",
    headers,
    ["@method", "@authority", "@path", "ucp-agent"],
    _PARAMS,
  )
  key = ec.generate_private_key(ec.SECP256R1())
  r, s = decode_dss_signature(key.sign(base, ec.ECDSA(hashes.SHA256())))
  raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
  headers["signature"] = f"sig1=:{base64.b64encode(raw).decode()}:"
  numbers = key.public_key().public_numbers()
  jwk = {
    "kid": "k1",
    "kty": "EC",
    "crv": "P-256",
    "x": _b64url(numbers.x.to_bytes(32, "big")),
    "y": _b64url(numbers.y.to_bytes(32, "big")),
  }
  event = {"headers": headers, "path": "webhooks/orders", "raw_body": b"{}"}
  return event, jwk


class SignatureVerifiesWithPublishedKeyTest(unittest.TestCase):
  """Run the real test against a captured delivery and a served profile."""

  def _run(
    self, event: dict, profile: Any, webhook_base_url: str | None = None
  ) -> str | None:
    """Return None on pass, or the failure message."""
    name = "test_signature_verifies_with_published_key"
    case = webhook_structure_test.WebhookStructureTest(name)
    client = MagicMock()
    client.get.return_value = httpx.Response(
      200, json=profile, request=httpx.Request("GET", _PROFILE)
    )
    with (
      flagsaver.flagsaver(webhook_base_url=webhook_base_url),
      patch.object(case, "_signed_event", return_value=event),
      patch.object(case, "client", client, create=True),
      patch.object(case, "include_http_bodies", False, create=True),
    ):
      try:
        getattr(case, name)()
      except AssertionError as exc:
        return str(exc)
    return None

  def test_signature_verifies_with_published_key(self):
    """A delivery signed with a published key passes, keys[] or legacy."""
    event, jwk = _delivery("hooks.example:8284", "hooks.example:8284")
    self.assertIsNone(self._run(event, {"keys": [jwk]}))
    self.assertIsNone(self._run(event, {"signing_keys": [jwk]}))

  def test_wrong_key_fails(self):
    """A profile that publishes a different key fails the check."""
    event, _ = _delivery("hooks.example:8284", "hooks.example:8284")
    _, other = _delivery("hooks.example:8284", "hooks.example:8284")
    self.assertIn("does not verify", self._run(event, {"keys": [other]}))

  def test_authority_comes_from_webhook_base_url(self):
    """Behind a tunnel, @authority is the public host without :443."""
    event, jwk = _delivery("hooks.example", "localhost:8284")
    self.assertIsNotNone(self._run(event, {"keys": [jwk]}))
    for url in ("https://hooks.example", "https://hooks.example:443/w"):
      with self.subTest(url=url):
        self.assertIsNone(self._run(event, {"keys": [jwk]}, url))

  def test_malformed_profile_fails_instead_of_raising(self):
    """A non-object profile or non-list keys is a failure, not a crash."""
    event, jwk = _delivery("hooks.example:8284", "hooks.example:8284")
    cases = [
      ([jwk], "not a JSON object"),
      ({"keys": jwk}, "is not a list"),
      ({"keys": 5}, "is not a list"),
      ({"signing_keys": "k"}, "is not a list"),
    ]
    for profile, want in cases:
      with self.subTest(profile=profile):
        self.assertIn(want, self._run(event, profile) or "")


if __name__ == "__main__":
  unittest.main()
