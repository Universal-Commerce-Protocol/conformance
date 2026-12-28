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
    headers, jwk = _es256(_headers())
    headers["Signature-Input"] = (
      'sig1=("@method" "signature-agent";key="sig1");keyid="k1"'
    )
    with self.assertRaises(http_signatures.UnsupportedSignatureError):
      _verify(headers, [jwk])

  def test_any_verifying_signature_passes(self):
    """An unsupported first signature does not hide a good second one."""
    headers, jwk = _es256(_headers())
    good = headers["Signature"].removeprefix("sig1=")
    headers["Signature-Input"] = (
      f'other=("@method" "signature-agent";key="x");keyid="z", sig1={_PARAMS}'
    )
    headers["Signature"] = f"other=:AAAA:, sig1={good}"
    self.assertEqual(_verify(headers, [jwk]), (True, ""))

  def test_quoted_comma_in_a_parameter_is_kept(self):
    """A comma inside a quoted parameter does not end the signature."""
    params = _PARAMS + ';nonce="a,b"'
    key = ec.generate_private_key(ec.SECP256R1())
    headers = dict(_headers(), **{"Signature-Input": f"sig1={params}"})
    base = http_signatures.signature_base(
      "POST",
      "hooks.example:8284",
      "/webhooks/orders",
      headers,
      ["@method", "@authority", "@path", "content-digest", "ucp-agent"],
      params,
    )
    r, s = decode_dss_signature(key.sign(base, ec.ECDSA(hashes.SHA256())))
    raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    numbers = key.public_key().public_numbers()
    jwk = {
      "kid": "k1",
      "kty": "EC",
      "crv": "P-256",
      "x": _b64url(numbers.x.to_bytes(32, "big")),
      "y": _b64url(numbers.y.to_bytes(32, "big")),
    }
    headers["Signature"] = f"sig1=:{base64.b64encode(raw).decode()}:"
    self.assertEqual(_verify(headers, [jwk]), (True, ""))

  def test_non_signing_keys_are_skipped(self):
    """A key marked for encryption, or without verify, is not used."""
    headers, jwk = _es256(_headers())
    for marks in ({"use": "enc"}, {"key_ops": ["encrypt"]}, {"key_ops": "x"}):
      with self.subTest(marks=marks):
        ok, why = _verify(headers, [dict(jwk, **marks), "not-a-key"])
        self.assertFalse(ok)
        self.assertIn("no published signing key", why)
    ok, _ = _verify(headers, [dict(jwk, use="sig", key_ops=["verify"])])
    self.assertTrue(ok)

  def test_malformed_input_fails_instead_of_raising(self):
    """Bad headers, base64 or keys are a failed check, not a crash."""
    headers, jwk = _es256(_headers())
    cases = {
      "no Signature-Input": (dict(headers, **{"Signature-Input": ""}), jwk),
      "no keyid": (
        dict(headers, **{"Signature-Input": 'sig1=("@method")'}),
        jwk,
      ),
      "bad base64": (dict(headers, Signature="sig1=:abc:"), jwk),
      "key without y": (headers, {k: v for k, v in jwk.items() if k != "y"}),
      "point off the curve": (headers, dict(jwk, y=jwk["x"])),
    }
    for name, (case_headers, key) in cases.items():
      with self.subTest(case=name):
        ok, why = _verify(case_headers, [key])
        self.assertFalse(ok)
        self.assertTrue(why)

  def test_unquoted_components_fail(self):
    """Components that are not RFC 8941 strings fail, not drop silently."""
    headers, jwk = _es256(_headers())
    for inner in ("(@method)", '("@method" content-digest)', '("")'):
      with self.subTest(inner=inner):
        case = dict(headers, **{"Signature-Input": f'sig1={inner};keyid="k1"'})
        ok, why = _verify(case, [jwk])
        self.assertFalse(ok)
        self.assertIn("not quoted strings", why)

  def test_duplicate_or_signature_params_component_fails(self):
    """RFC 9421 2.5 forbids duplicates; 2.3 forbids covering the params."""
    headers, jwk = _es256(_headers())
    for inner in ('("@method" "@method")', '("@method" "@signature-params")'):
      with self.subTest(inner=inner):
        case = dict(headers, **{"Signature-Input": f'sig1={inner};keyid="k1"'})
        ok, why = _verify(case, [jwk])
        self.assertFalse(ok)
        self.assertIn("may not be covered", why)

  def test_non_list_keys_fail_instead_of_raising(self):
    """A keys value that is not a list is a failed check, not a crash."""
    headers, jwk = _es256(_headers())
    for keys in (jwk, 5, "k1"):
      with self.subTest(keys=keys):
        ok, why = _verify(headers, keys)
        self.assertFalse(ok)
        self.assertIn("not a list", why)

  def test_request_authority(self):
    """The public base URL wins over Host, and default ports are dropped."""
    cases = {
      ("localhost:8284", None): "localhost:8284",
      ("hooks.example:80", None): "hooks.example",
      ("localhost:8284", "https://Hooks.Example:443/w"): "hooks.example",
      ("localhost:8284", "http://hooks.example:80"): "hooks.example",
      ("localhost:8284", "https://hooks.example:8443"): "hooks.example:8443",
      ("localhost:8284", "http://hooks.example:443"): "hooks.example:443",
    }
    for (host, base_url), want in cases.items():
      with self.subTest(host=host, base_url=base_url):
        self.assertEqual(
          http_signatures.request_authority(host, base_url), want
        )


if __name__ == "__main__":
  absltest.main()
