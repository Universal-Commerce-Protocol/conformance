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

"""Unit tests for the RFC 9421 verifier (no server required)."""

import base64

from absl.testing import absltest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from cryptography.hazmat.primitives.asymmetric.utils import (
  decode_dss_signature,
)
from framework import http_signatures

_PARAMS = (
  '("@method" "@authority" "@path" "content-digest" "ucp-agent")'
  ';created=1738617600;keyid="k1"'
)


def _b64url(data: bytes) -> str:
  return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _headers() -> dict[str, str]:
  return {
    "Content-Digest": "sha-256=:abc=:",
    "UCP-Agent": 'profile="https://shop.example/.well-known/ucp"',
    "Signature-Input": f"sig1={_PARAMS}",
  }


def _base(headers: dict[str, str]) -> bytes:
  return http_signatures.signature_base(
    "POST",
    "hooks.example:8284",
    "/webhooks/orders",
    headers,
    ["@method", "@authority", "@path", "content-digest", "ucp-agent"],
    _PARAMS,
  )


def _es256(headers: dict[str, str]) -> tuple[dict[str, str], dict]:
  key = ec.generate_private_key(ec.SECP256R1())
  r, s = decode_dss_signature(
    key.sign(_base(headers), ec.ECDSA(hashes.SHA256()))
  )
  raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
  numbers = key.public_key().public_numbers()
  jwk = {
    "kid": "k1",
    "kty": "EC",
    "crv": "P-256",
    "x": _b64url(numbers.x.to_bytes(32, "big")),
    "y": _b64url(numbers.y.to_bytes(32, "big")),
  }
  signed = dict(headers, Signature=f"sig1=:{base64.b64encode(raw).decode()}:")
  return signed, jwk


def _verify(headers: dict[str, str], keys: list[dict]) -> tuple[bool, str]:
  return http_signatures.verify_message(
    "POST", "hooks.example:8284", "/webhooks/orders", headers, keys
  )


class HttpSignaturesTest(absltest.TestCase):
  """The verifier accepts a good signature and rejects a broken one."""

  def test_signature_base_matches_rfc_9421_layout(self):
    """Each component is one line, and @signature-params comes last."""
    self.assertEqual(
      _base(_headers()).decode(),
      '"@method": POST\n'
      '"@authority": hooks.example:8284\n'
      '"@path": /webhooks/orders\n'
      '"content-digest": sha-256=:abc=:\n'
      '"ucp-agent": profile="https://shop.example/.well-known/ucp"\n'
      f'"@signature-params": {_PARAMS}',
    )

  def test_es256_signature_verifies(self):
    """A raw r||s ES256 signature verifies with its key."""
    headers, jwk = _es256(_headers())
    self.assertEqual(_verify(headers, [jwk]), (True, ""))

  def test_ed25519_signature_verifies(self):
    """An Ed25519 signature verifies with its key."""
    key = ed25519.Ed25519PrivateKey.generate()
    raw = key.sign(_base(_headers()))
    public = key.public_key().public_bytes_raw()
    jwk = {"kid": "k1", "kty": "OKP", "crv": "Ed25519", "x": _b64url(public)}
    headers = dict(
      _headers(), Signature=f"sig1=:{base64.b64encode(raw).decode()}:"
    )
    self.assertEqual(_verify(headers, [jwk]), (True, ""))

  def test_changed_covered_header_fails(self):
    """Changing a covered header after signing breaks the signature."""
    headers, jwk = _es256(_headers())
    headers["Content-Digest"] = "sha-256=:xyz=:"
    ok, why = _verify(headers, [jwk])
    self.assertFalse(ok)
    self.assertIn("does not verify", why)

  def test_other_key_fails(self):
    """A key other than the signer's does not verify the signature."""
    headers, _ = _es256(_headers())
    _, other = _es256(_headers())
    self.assertFalse(_verify(headers, [other])[0])

  def test_unknown_keyid_fails(self):
    """A keyid that no published key carries fails before verifying."""
    headers, jwk = _es256(_headers())
    jwk["kid"] = "k2"
    ok, why = _verify(headers, [jwk])
    self.assertFalse(ok)
    self.assertIn("no published signing key", why)

  def test_component_parameters_are_unsupported(self):
    """A component with parameters is reported, not guessed at."""
    with self.assertRaises(http_signatures.UnsupportedSignatureError):
      http_signatures.parse_signature_input(
        'sig1=("@method" "signature-agent";key="sig1");keyid="k1"'
      )


if __name__ == "__main__":
  absltest.main()
