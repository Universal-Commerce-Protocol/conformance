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

"""Unit tests for RFC 9421 request signing and profile key publication."""

import base64
import os
from pathlib import Path
import re
import socket
import tempfile
from unittest import mock

from absl.testing import absltest, flagsaver
from common.payments import ap2_test as ap2_test_mod
from common.payments import terms_test as terms_test_mod
from common.payments.ap2_support import Ap2AgentProfileServer, ap2_release
from common.payments.terms_support import (
  PT_CAPABILITY,
  TermsAgentProfileServer,
)
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
from cryptography.hazmat.primitives.asymmetric.utils import (
  encode_dss_signature,
)
from framework.agent_profile_server import (
  AgentProfileServer,
  profile_keys_field,
)
from framework import base_test as base_test_mod
from framework.content_digest import add_content_digest, compute_content_digest
from framework.request_signing import (
  SIGNATURE_HEADER,
  SIGNATURE_INPUT_HEADER,
  build_signature_base,
  generate_signing_key,
  jwk_thumbprint,
  load_signing_key,
  make_signing_hook,
  public_jwk,
  sign_bytes,
  sign_request,
)
import httpx
import runner


def _b64url_decode(value: str) -> bytes:
  return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _free_port() -> int:
  with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
    sock.bind(("127.0.0.1", 0))
    return sock.getsockname()[1]


def _verify_signed_request(
  request: httpx.Request,
  jwk: dict,
  *,
  tamper_body: bytes | None = None,
  tamper_method: str | None = None,
  tamper_path: str | None = None,
  tamper_authority: str | None = None,
  tamper_header: tuple[str, str] | None = None,
) -> tuple[list[str], str, bytes]:
  """Independently verify an RFC 9421 signed httpx.Request against a JWK."""
  sig_input = request.headers[SIGNATURE_INPUT_HEADER]
  sig_header = request.headers[SIGNATURE_HEADER]

  input_match = re.fullmatch(
    r'sig1=(\(([^)]*)\);created=(\d+);keyid="([^"]+)")', sig_input
  )
  if not input_match:
    raise AssertionError(f"Malformed Signature-Input: {sig_input!r}")
  raw_params = input_match.group(1)
  components = re.findall(r'"([^"]+)"', input_match.group(2))
  keyid = input_match.group(4)
  if keyid != jwk["kid"]:
    raise InvalidSignature(f"kid mismatch: {keyid!r} != {jwk['kid']!r}")

  sig_match = re.fullmatch(r"sig1=:([A-Za-z0-9+/=]+):", sig_header)
  if not sig_match:
    raise AssertionError(f"Malformed Signature: {sig_header!r}")
  raw_sig = base64.b64decode(sig_match.group(1))

  body = request.content if tamper_body is None else tamper_body
  if body and "content-digest" in request.headers:
    expected_digest = compute_content_digest(body)
    if request.headers["content-digest"] != expected_digest:
      raise InvalidSignature("Content-Digest mismatch")

  raw_target = request.url.raw_path.decode("ascii")
  if "?" in raw_target:
    path_part, query_part = raw_target.split("?", 1)
    query = f"?{query_part}" if query_part else None
  else:
    path_part, query = raw_target, None
  path = (path_part or "/") if tamper_path is None else tamper_path
  method = (
    request.method.upper() if tamper_method is None else tamper_method.upper()
  )
  authority = (
    (request.headers.get("host") or request.url.netloc.decode("ascii")).lower()
    if tamper_authority is None
    else tamper_authority
  )

  def _resolve(name: str) -> str | None:
    if name == "@method":
      return method
    if name == "@authority":
      return authority
    if name == "@path":
      return path
    if name == "@query":
      return query
    if tamper_header is not None and name == tamper_header[0].lower():
      return tamper_header[1]
    values = request.headers.get_list(name)
    return ", ".join(v.strip() for v in values) if values else None

  base = build_signature_base(components, raw_params, _resolve)

  if jwk["kty"] == "OKP" and jwk["crv"] == "Ed25519":
    pub = ed25519.Ed25519PublicKey.from_public_bytes(_b64url_decode(jwk["x"]))
    pub.verify(raw_sig, base)
  elif jwk["kty"] == "EC":
    if jwk["crv"] == "P-256":
      curve, hash_cls, size = ec.SECP256R1(), hashes.SHA256, 32
    elif jwk["crv"] == "P-384":
      curve, hash_cls, size = ec.SECP384R1(), hashes.SHA384, 48
    else:
      raise AssertionError(f"Unexpected curve: {jwk['crv']}")
    if len(raw_sig) != size * 2:
      raise InvalidSignature(f"Expected {size * 2}-byte raw r||s signature")
    pub = ec.EllipticCurvePublicNumbers(
      int.from_bytes(_b64url_decode(jwk["x"]), "big"),
      int.from_bytes(_b64url_decode(jwk["y"]), "big"),
      curve,
    ).public_key()
    r = int.from_bytes(raw_sig[:size], "big")
    s = int.from_bytes(raw_sig[size:], "big")
    pub.verify(encode_dss_signature(r, s), base, ec.ECDSA(hash_cls()))
  else:
    raise AssertionError(f"Unexpected JWK kty: {jwk['kty']}")

  return components, keyid, raw_sig


class RequestSigningTest(absltest.TestCase):
  """Tests for RFC 9421 signing, key loading, and verification."""

  def test_sign_and_verify_all_supported_algorithms(self):
    """Signs POST requests with ES256, ES384, and EdDSA in raw encoding."""
    expected_lengths = {"ES256": 64, "ES384": 96, "EdDSA": 64}
    for alg, expected_len in expected_lengths.items():
      with self.subTest(algorithm=alg):
        key = generate_signing_key(algorithm=alg)
        req = httpx.Request(
          "POST",
          "https://merchant.example/checkout-sessions",
          json={"line_items": [{"id": "item_1", "quantity": 2}]},
          headers={
            "UCP-Agent": 'profile="https://platform.example/profiles/agent.json"',
            "Idempotency-Key": "550e8400-e29b-41d4-a716-446655440000",
          },
        )
        add_content_digest(req)
        sign_request(req, key, created=1700000000)

        self.assertNotIn("alg=", req.headers[SIGNATURE_INPUT_HEADER])
        components, keyid, raw_sig = _verify_signed_request(req, key.jwk)
        self.assertEqual(keyid, key.kid)
        self.assertEqual(len(raw_sig), expected_len)
        self.assertEqual(
          components,
          [
            "@method",
            "@authority",
            "@path",
            "ucp-agent",
            "idempotency-key",
            "content-digest",
            "content-type",
          ],
        )

  def test_get_request_omits_body_components_and_covers_query(self):
    """GET with query string covers @query and omits content-digest."""
    key = generate_signing_key()
    req = httpx.Request(
      "GET",
      "https://merchant.example/catalog/items?limit=10&cursor=abc",
      headers={
        "UCP-Agent": 'profile="http://localhost:8285/profiles/agent.json"'
      },
    )
    sign_request(req, key, created=1700000001)
    components, _, _ = _verify_signed_request(req, key.jwk)
    self.assertEqual(
      components, ["@method", "@authority", "@path", "@query", "ucp-agent"]
    )
    self.assertNotIn("Content-Digest", req.headers)

  def test_percent_encoded_path_signed_as_raw_path(self):
    """Percent-encoded characters like %2F stay encoded in @path."""
    key = generate_signing_key()
    req = httpx.Request(
      "GET",
      "https://merchant.example/orders/ord%2F123%20alpha",
      headers={
        "UCP-Agent": 'profile="http://localhost:8285/profiles/agent.json"'
      },
    )
    sign_request(req, key, created=1700000002)
    _verify_signed_request(req, key.jwk)
    with self.assertRaises(InvalidSignature):
      _verify_signed_request(req, key.jwk, tamper_path="/orders/ord/123 alpha")

  def test_repeated_headers_joined_per_rfc9421(self):
    """Repeated header fields are joined with ', ' in the signature base."""
    key = generate_signing_key()
    req = httpx.Request(
      "GET",
      "https://merchant.example/orders/1",
      headers=[
        ("UCP-Agent", 'profile="http://localhost:8285/profiles/agent.json"'),
        ("X-Custom", "  first  "),
        ("X-Custom", "second"),
      ],
    )
    sign_request(req, key, created=1700000003, extra_components=("x-custom",))
    components, _, _ = _verify_signed_request(req, key.jwk)
    self.assertIn("x-custom", components)

  def test_content_type_not_injected_when_absent(self):
    """Body without Content-Type is not mutated to add Content-Type."""
    key = generate_signing_key()
    req = httpx.Request(
      "POST",
      "https://merchant.example/raw",
      content=b"plain-bytes",
    )
    sign_request(req, key, created=1700000004)
    self.assertNotIn("Content-Type", req.headers)
    components, _, _ = _verify_signed_request(req, key.jwk)
    self.assertIn("content-digest", components)
    self.assertNotIn("content-type", components)

  def test_negative_controls_reject_tampering_and_wrong_key(self):
    """Tampering with body, method, path, authority, header, or key fails."""
    key = generate_signing_key()
    other_key = generate_signing_key(kid=key.kid)
    req = httpx.Request(
      "POST",
      "https://merchant.example/checkout-sessions",
      json={"total": 100},
      headers={
        "UCP-Agent": 'profile="http://localhost:8285/profiles/agent.json"',
        "Idempotency-Key": "idem-1",
      },
    )
    sign_request(req, key, created=1700000005)
    _verify_signed_request(req, key.jwk)

    cases = [
      ("body", {"tamper_body": b'{"total":999}'}),
      ("method", {"tamper_method": "PUT"}),
      ("path", {"tamper_path": "/checkout-sessions/evil"}),
      ("authority", {"tamper_authority": "evil.example"}),
      ("header", {"tamper_header": ("idempotency-key", "idem-2")}),
    ]
    for label, kwargs in cases:
      with self.subTest(tampered=label), self.assertRaises(InvalidSignature):
        _verify_signed_request(req, key.jwk, **kwargs)

    with self.assertRaises(InvalidSignature):
      _verify_signed_request(req, other_key.jwk)

  def test_ec_fixed_width_padding_for_leading_zero_bytes(self):
    """EC coordinates and r||s values stay fixed width with leading zeros."""
    key = generate_signing_key(algorithm="ES256")
    # Force decode_dss_signature to return r and s with leading zero bytes.
    with mock.patch(
      "framework.request_signing.decode_dss_signature",
      return_value=(1, 2),
    ):
      raw = sign_bytes(key.private_key, b"test-base")
    self.assertEqual(len(raw), 64)
    self.assertEqual(raw[:31], b"\x00" * 31)
    self.assertEqual(raw[31], 1)
    self.assertEqual(raw[32:63], b"\x00" * 31)
    self.assertEqual(raw[63], 2)

    # Force EC public coordinates with leading zero bytes.
    fake_priv = mock.MagicMock(spec=ec.EllipticCurvePrivateKey)
    fake_priv.curve = ec.SECP256R1()
    fake_priv.public_key.return_value.public_numbers.return_value = (
      mock.MagicMock(x=1, y=2)
    )
    jwk = public_jwk(fake_priv, kid="pad-test")
    self.assertEqual(len(_b64url_decode(jwk["x"])), 32)
    self.assertEqual(len(_b64url_decode(jwk["y"])), 32)

  def test_generated_keys_use_distinct_rfc7638_thumbprint_kids(self):
    """Two generated keys get distinct RFC 7638 thumbprints as their kid."""
    k1 = generate_signing_key()
    k2 = generate_signing_key()
    self.assertEqual(k1.kid, jwk_thumbprint(k1.jwk))
    self.assertEqual(k2.kid, jwk_thumbprint(k2.jwk))
    self.assertNotEqual(k1.kid, k2.kid)

  def test_skip_signing_and_caller_supplied_headers_preserved(self):
    """Supports opt-out via extension and preserves caller signature headers."""
    key = generate_signing_key()

    unsigned = httpx.Request(
      "GET",
      "https://merchant.example/orders/1",
      extensions={"skip_signing": True},
    )
    sign_request(unsigned, key)
    self.assertNotIn(SIGNATURE_HEADER, unsigned.headers)
    self.assertNotIn(SIGNATURE_INPUT_HEADER, unsigned.headers)

    custom_sig = httpx.Request(
      "GET",
      "https://merchant.example/orders/1",
      headers={"Signature": "sig1=:bad=:"},
    )
    sign_request(custom_sig, key)
    self.assertEqual(custom_sig.headers[SIGNATURE_HEADER], "sig1=:bad=:")
    self.assertNotIn(SIGNATURE_INPUT_HEADER, custom_sig.headers)

    custom_input = httpx.Request(
      "GET",
      "https://merchant.example/orders/1",
      headers={"Signature-Input": 'sig1=("@method");keyid="bad"'},
    )
    sign_request(custom_input, key)
    self.assertNotIn(SIGNATURE_HEADER, custom_input.headers)

  def test_load_signing_key_inline_and_file_and_rejects_mismatches(self):
    """Loads standing keys from PEM string or file and validates metadata."""
    generated = generate_signing_key(kid="standing-key-1", algorithm="ES256")
    pem = generated.private_key.private_bytes(
      serialization.Encoding.PEM,
      serialization.PrivateFormat.PKCS8,
      serialization.NoEncryption(),
    ).decode("utf-8")

    # Inline PEM with RFC 9421 alg alias and matching JWK.
    loaded = load_signing_key(
      {
        "kid": "standing-key-1",
        "alg": "ecdsa-p256-sha256",
        "private_key_pem": pem,
        "jwk": generated.jwk,
      }
    )
    self.assertEqual(loaded.kid, "standing-key-1")
    self.assertEqual(loaded.jwk, generated.jwk)

    # Default kid when omitted uses RFC 7638 thumbprint.
    default_loaded = load_signing_key({"private_key_pem": pem})
    self.assertEqual(default_loaded.kid, jwk_thumbprint(default_loaded.jwk))
    self.assertNotIn("private_key", repr(default_loaded))

    # Relative private_key_path resolved against base_dir.
    with tempfile.TemporaryDirectory() as tmp:
      tmp_path = Path(tmp)
      key_file = tmp_path / "agent.pem"
      key_file.write_text(pem, encoding="utf-8")
      key_file.chmod(0o600)
      from_file = load_signing_key(
        {"kid": "file-key", "private_key_path": "agent.pem"},
        base_dir=tmp_path,
      )
      self.assertEqual(from_file.kid, "file-key")
      self.assertEqual(from_file.jwk["x"], generated.jwk["x"])

    # Mismatched JWK x coordinate is rejected.
    bad_jwk = dict(
      generated.jwk, x="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    )
    with self.assertRaisesRegex(ValueError, "jwk.x"):
      load_signing_key({"private_key_pem": pem, "jwk": bad_jwk})

    # Mismatched kid vs jwk.kid is rejected.
    with self.assertRaisesRegex(ValueError, "kid"):
      load_signing_key(
        {"kid": "other", "private_key_pem": pem, "jwk": generated.jwk}
      )

    # Mismatched algorithm is rejected.
    with self.assertRaisesRegex(ValueError, "alg"):
      load_signing_key({"private_key_pem": pem, "alg": "EdDSA"})

    # Both private_key_pem and private_key_path rejected.
    with self.assertRaisesRegex(ValueError, "not both"):
      load_signing_key(
        {"private_key_pem": pem, "private_key_path": "agent.pem"}
      )

    # Invalid kid characters rejected.
    with self.assertRaisesRegex(ValueError, "Invalid signing key id"):
      load_signing_key({"kid": 'bad"kid', "private_key_pem": pem})

    # Unsupported RSA key rejected.
    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    rsa_pem = rsa_key.private_bytes(
      serialization.Encoding.PEM,
      serialization.PrivateFormat.PKCS8,
      serialization.NoEncryption(),
    ).decode("utf-8")
    with self.assertRaisesRegex(ValueError, "Unsupported private key type"):
      load_signing_key({"private_key_pem": rsa_pem})


class AgentProfileSigningKeysTest(absltest.TestCase):
  """Tests for version-aware signing key publication on AgentProfileServer."""

  def test_profile_keys_field_by_version(self):
    """Uses signing_keys before 2026-08-25 and keys from 2026-08-25 onward."""
    self.assertEqual(profile_keys_field("2026-04-08"), "signing_keys")
    self.assertEqual(profile_keys_field("2026-08-25"), "keys")
    self.assertEqual(profile_keys_field("2027-01-01"), "keys")
    self.assertEqual(profile_keys_field("draft"), "keys")

  def test_unsupported_version_profile_keeps_merchants_key_field(self):
    """A 2026-04-08 server's 2099-01-01 profile still publishes signing_keys."""
    key = generate_signing_key()
    server = AgentProfileServer(
      port=0,
      webhook_port=8284,
      ucp_version="2026-04-08",
      signing_keys=[key.jwk],
    )
    rendered = server.render_profile(
      version=AgentProfileServer.UNSUPPORTED_VERSION
    )
    self.assertEqual(rendered["ucp"]["version"], "2099-01-01")
    self.assertEqual(rendered["signing_keys"], [key.jwk])
    self.assertNotIn("keys", rendered)

  def test_live_profile_server_and_client_hook_roundtrip(self):
    """Signed client request verifies against live AgentProfileServer JWK."""
    for version, expected_field in (
      ("2026-04-08", "signing_keys"),
      ("2026-08-25", "keys"),
    ):
      with self.subTest(ucp_version=version):
        key = generate_signing_key()
        port = _free_port()
        server = AgentProfileServer(
          port=port,
          webhook_port=8284,
          ucp_version=version,
          signing_keys=[key.jwk],
        )
        server.start()
        try:
          resp = httpx.get(
            f"http://localhost:{port}{AgentProfileServer.PROFILE_PATH}"
          )
          self.assertEqual(resp.status_code, 200)
          profile = resp.json()
          self.assertIn(expected_field, profile)
          published_jwk = profile[expected_field][0]
        finally:
          server.stop()

        captured: list[httpx.Request] = []

        def handler(
          request: httpx.Request, sink: list[httpx.Request] = captured
        ) -> httpx.Response:
          sink.append(request)
          return httpx.Response(200)

        with httpx.Client(
          transport=httpx.MockTransport(handler),
          event_hooks={"request": [add_content_digest, make_signing_hook(key)]},
        ) as client:
          client.post(
            "http://merchant.test/checkout-sessions",
            json={"item": "roses"},
            headers={
              "UCP-Agent": (
                f'profile="http://localhost:{port}'
                f'{AgentProfileServer.PROFILE_PATH}"'
              ),
              "Idempotency-Key": "idem-live-1",
            },
          )

        self.assertLen(captured, 1)
        _verify_signed_request(captured[0], published_jwk)

  def test_ap2_profile_server_publishes_signing_keys_and_capabilities(self):
    """Ap2AgentProfileServer publishes request-signing keys with AP2 fields."""
    for version, expected_field in (
      ("2026-04-08", "signing_keys"),
      ("2026-08-25", "keys"),
    ):
      with self.subTest(ucp_version=version):
        key = generate_signing_key()
        port = _free_port()
        server = Ap2AgentProfileServer(
          port=port,
          webhook_port=8284,
          ucp_version=version,
          webhook_base_url="https://hooks.example",
          signing_keys=[key.jwk],
        )
        server.start()
        try:
          resp = httpx.get(
            f"http://localhost:{port}{Ap2AgentProfileServer.AP2_PROFILE_PATH}"
          )
          self.assertEqual(resp.status_code, 200)
          profile = resp.json()
        finally:
          server.stop()

        ap2 = ap2_release(version)
        self.assertIsNotNone(ap2)
        keys = profile[expected_field]
        self.assertIn(key.jwk, keys)
        self.assertIn(Ap2AgentProfileServer.AP2_PLATFORM_KEY, keys)
        caps = profile["ucp"]["capabilities"]
        self.assertIn("dev.ucp.shopping.checkout", caps)
        self.assertIn(ap2["capability"], caps)
        self.assertEqual(
          caps[ap2["capability"]][0]["extends"], "dev.ucp.shopping.checkout"
        )
        self.assertIn("https://hooks.example", str(profile))

    # Unsupported release still publishes signing keys via render_profile().
    key = generate_signing_key()
    unsupported = Ap2AgentProfileServer(
      port=0,
      webhook_port=8284,
      ucp_version="2099-01-01",
      signing_keys=[key.jwk],
    ).render_ap2_profile()
    self.assertEqual(unsupported["keys"], [key.jwk])
    self.assertNotIn(
      "dev.ucp.common.payment.ap2_mandate", unsupported["ucp"]["capabilities"]
    )

    # Without request signing, AP2 platform key and capabilities remain intact.
    plain = Ap2AgentProfileServer(
      port=0,
      webhook_port=8284,
      ucp_version="2026-08-25",
    ).render_ap2_profile()
    self.assertEqual(plain["keys"], [Ap2AgentProfileServer.AP2_PLATFORM_KEY])
    self.assertIn(
      "dev.ucp.common.payment.ap2_mandate", plain["ucp"]["capabilities"]
    )

  def test_terms_profile_server_publishes_signing_keys_and_capabilities(self):
    """TermsAgentProfileServer publishes request-signing keys with terms."""
    key = generate_signing_key()
    port = _free_port()
    server = TermsAgentProfileServer(
      port=port,
      webhook_port=8284,
      ucp_version="2026-08-25",
      webhook_base_url="https://hooks.example",
      signing_keys=[key.jwk],
    )
    server.start()
    try:
      resp = httpx.get(
        f"http://localhost:{port}{TermsAgentProfileServer.TERMS_PROFILE_PATH}"
      )
      self.assertEqual(resp.status_code, 200)
      profile = resp.json()
    finally:
      server.stop()

    self.assertEqual(profile["keys"], [key.jwk])
    caps = profile["ucp"]["capabilities"]
    self.assertIn("dev.ucp.shopping.checkout", caps)
    self.assertIn(PT_CAPABILITY, caps)
    self.assertEqual(
      caps[PT_CAPABILITY][0]["extends"],
      ["dev.ucp.shopping.checkout", "dev.ucp.shopping.order"],
    )
    self.assertIn("https://hooks.example", str(profile))

    # Earlier release without Payment Terms still publishes signing_keys.
    earlier = TermsAgentProfileServer(
      port=0,
      webhook_port=8284,
      ucp_version="2026-04-08",
      signing_keys=[key.jwk],
    ).render_terms_profile()
    self.assertEqual(earlier["signing_keys"], [key.jwk])
    self.assertNotIn(PT_CAPABILITY, earlier["ucp"]["capabilities"])

    # Without request signing, no key array is added and terms remain intact.
    plain = TermsAgentProfileServer(
      port=0,
      webhook_port=8284,
      ucp_version="2026-08-25",
    ).render_terms_profile()
    self.assertNotIn("keys", plain)
    self.assertIn(PT_CAPABILITY, plain["ucp"]["capabilities"])

  def test_ap2_and_terms_suites_forward_signing_key_to_agent_server(self):
    """Ap2MandateTest and PaymentTermsTest start servers with signing_keys."""

    class _Ap2Probe(ap2_test_mod.Ap2MandateTest):
      def test_noop(self):
        pass

    class _TermsProbe(terms_test_mod.PaymentTermsTest):
      def test_noop(self):
        pass

    cases = (
      (
        _Ap2Probe,
        Ap2AgentProfileServer,
        Ap2AgentProfileServer.AP2_PROFILE_PATH,
      ),
      (
        _TermsProbe,
        TermsAgentProfileServer,
        TermsAgentProfileServer.TERMS_PROFILE_PATH,
      ),
    )
    for probe_cls, server_cls, path in cases:
      with self.subTest(suite=probe_cls.__name__):
        key = generate_signing_key()
        port = _free_port()
        probe = probe_cls("test_noop")
        probe.conformance_config = {"ucp_version": "2026-08-25"}
        probe.signing_key = key
        with flagsaver.flagsaver(
          mock_agent_port=port,
          webhook_base_url="https://hooks.example",
        ):
          probe._start_agent_server()
          try:
            self.assertIsInstance(probe.agent_server, server_cls)
            resp = httpx.get(f"http://localhost:{port}{path}")
            self.assertEqual(resp.status_code, 200)
            profile = resp.json()
            self.assertIn(key.jwk, profile["keys"])
            self.assertIn("https://hooks.example", str(profile))
          finally:
            probe.doCleanups()


class SigningConfigurationTest(absltest.TestCase):
  """Tests for flag, env var, and runner wiring."""

  def test_env_var_false_leaves_signing_disabled_with_parsed_flags(self):
    """FLAGS_sign_requests=false keeps signing off when flags are parsed."""
    with (
      flagsaver.flagsaver(sign_requests=None),
      mock.patch.dict(os.environ, {"FLAGS_sign_requests": "false"}),
    ):
      self.assertFalse(base_test_mod._bool_flag_enabled("sign_requests"))

    with (
      flagsaver.flagsaver(sign_requests=None),
      mock.patch.dict(os.environ, {"FLAGS_sign_requests": "true"}),
    ):
      self.assertTrue(base_test_mod._bool_flag_enabled("sign_requests"))

    with (
      flagsaver.flagsaver(sign_requests=None),
      mock.patch.dict(os.environ, {"FLAGS_sign_requests": "maybe"}),
      self.assertRaises(ValueError),
    ):
      base_test_mod._bool_flag_enabled("sign_requests")

  def test_resolve_signing_key_off_by_default_and_on_with_flag_or_config(self):
    """Signing is off by default and activates via flag or conformance_input."""

    class _Probe(base_test_mod.BaseIntegrationTest):
      def test_noop(self):
        pass

    probe = _Probe("test_noop")
    probe.conformance_config = {}

    with (
      flagsaver.flagsaver(sign_requests=None),
      mock.patch.dict(os.environ, {}, clear=False),
    ):
      os.environ.pop("FLAGS_sign_requests", None)
      self.assertIsNone(probe._resolve_signing_key())

    with flagsaver.flagsaver(sign_requests=True):
      k1 = probe._resolve_signing_key()
      k2 = probe._resolve_signing_key()
      self.assertIsNotNone(k1)
      # Process-wide generated key is reused across tests in one run.
      self.assertIs(k1, k2)

    standing = generate_signing_key(kid="cfg-key")
    pem = standing.private_key.private_bytes(
      serialization.Encoding.PEM,
      serialization.PrivateFormat.PKCS8,
      serialization.NoEncryption(),
    ).decode("utf-8")
    probe.conformance_config = {
      "signing_key": {"kid": "cfg-key", "private_key_pem": pem}
    }
    with flagsaver.flagsaver(sign_requests=None):
      resolved = probe._resolve_signing_key()
      self.assertIsNotNone(resolved)
      self.assertEqual(resolved.kid, "cfg-key")

  def test_runner_parses_sign_requests_flag(self):
    """Runner accepts --sign_requests and --sign-requests."""
    self.assertFalse(runner.parse_args([]).sign_requests)
    self.assertTrue(runner.parse_args(["--sign_requests"]).sign_requests)
    self.assertTrue(runner.parse_args(["--sign-requests"]).sign_requests)


if __name__ == "__main__":
  absltest.main()
