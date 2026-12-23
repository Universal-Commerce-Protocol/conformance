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

"""RFC 9421 signature verification for requests the suite receives.

signatures.md, REST Request Verification: the verifier rebuilds the signature
base from the covered components, finds the key whose `kid` equals the
`keyid` parameter, and checks the signature with it. ES256 is the baseline
every verifier supports; Ed25519 is verified too. ECDSA signatures are raw
fixed-width `r||s` (RFC 9421 section 3.3.4), not DER.
"""

import base64
import re
from typing import Any
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from cryptography.hazmat.primitives.asymmetric.utils import (
  encode_dss_signature,
)


class UnsupportedSignatureError(Exception):
  """The signature uses something this verifier does not implement."""


def _b64url(value: str) -> bytes:
  return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _member(dictionary: str, label: str) -> str | None:
  """Return the raw value of `label` in an RFC 8941 dictionary header."""
  match = re.search(
    rf'(?:^|,)\s*{re.escape(label)}=((?:"[^"]*"|[^,])*)', dictionary
  )
  return match.group(1).strip() if match else None


def parse_signature_inputs(value: str) -> list[tuple[str, str, str]]:
  """Return (label, raw params, inner list) for each signature in the header.

  RFC 9421 section 4.3 allows several signatures in one message. A quoted
  parameter value may contain a comma, so members split on unquoted commas.
  """
  members = re.findall(
    r'(?:^|,)\s*([a-z*][a-z0-9_.*-]*)=(\(([^)]*)\)(?:"[^"]*"|[^,])*)', value
  )
  if not members:
    raise ValueError(
      f"Signature-Input is not a signature dictionary: {value!r}"
    )
  return [(label, raw.strip(), inner) for label, raw, inner in members]


def _components_and_keyid(raw: str, inner: str) -> tuple[list[str], str]:
  """Return the covered components and keyid of one signature."""
  if ";" in inner:
    raise UnsupportedSignatureError(f"component parameters in {inner!r}")
  if not re.fullmatch(r'\s*(?:"[^"\\]+"(?:\s+"[^"\\]+")*)?\s*', inner):
    raise ValueError(f"covered components are not quoted strings: {inner!r}")
  keyid = re.search(r';keyid="([^"]*)"', raw)
  if not keyid:
    raise ValueError(f"signature parameters have no keyid: {raw!r}")
  return re.findall(r'"([^"]+)"', inner), keyid.group(1)


def signature_base(
  method: str,
  authority: str,
  path: str,
  headers: dict[str, str],
  components: list[str],
  raw_params: str,
) -> bytes:
  """Build the RFC 9421 section 2.5 signature base."""
  derived = {
    "@method": method.upper(),
    "@authority": authority.lower(),
    "@path": path,
  }
  lower = {k.lower(): v for k, v in headers.items()}
  lines = []
  seen: set[str] = set()
  for name in components:
    if name in seen or name == "@signature-params":
      raise ValueError(f"{name!r} may not be covered here (RFC 9421 2.3, 2.5)")
    seen.add(name)
    if name in derived:
      value = derived[name]
    elif name.startswith("@"):
      raise UnsupportedSignatureError(f"derived component {name!r}")
    elif name in lower:
      value = lower[name].strip()
    else:
      raise ValueError(f"covered header {name!r} is not on the message")
    lines.append(f'"{name}": {value}')
  lines.append(f'"@signature-params": {raw_params}')
  return "\n".join(lines).encode("utf-8")


def request_authority(host: str, base_url: str | None = None) -> str:
  """Return @authority: the public base URL's host if set, else Host.

  Default ports are dropped (RFC 9421 section 2.2.3); without a base URL
  the delivery came to the local plain-HTTP server.
  """
  scheme, authority = "http", host
  if base_url:
    parts = urlsplit(base_url)
    scheme, authority = parts.scheme.lower(), parts.netloc
  authority = authority.lower()
  default = {"http": ":80", "https": ":443"}.get(scheme)
  if default and authority.endswith(default):
    authority = authority.removesuffix(default)
  return authority


def verify(jwk: dict[str, Any], base: bytes, signature: bytes) -> bool:
  """Check `signature` over `base` with a public JWK (ES256 or Ed25519)."""
  kty, crv = jwk.get("kty"), jwk.get("crv")
  try:
    if kty == "EC" and crv == "P-256":
      if len(signature) != 64:
        return False
      key = ec.EllipticCurvePublicNumbers(
        int.from_bytes(_b64url(jwk["x"]), "big"),
        int.from_bytes(_b64url(jwk["y"]), "big"),
        ec.SECP256R1(),
      ).public_key()
      der = encode_dss_signature(
        int.from_bytes(signature[:32], "big"),
        int.from_bytes(signature[32:], "big"),
      )
      key.verify(der, base, ec.ECDSA(hashes.SHA256()))
    elif kty == "OKP" and crv == "Ed25519":
      okp = ed25519.Ed25519PublicKey.from_public_bytes(_b64url(jwk["x"]))
      okp.verify(signature, base)
    else:
      raise UnsupportedSignatureError(f"key type {kty}/{crv}")
  except InvalidSignature:
    return False
  return True


def _verifies(jwk: Any) -> bool:
  """Whether a published JWK may verify signatures (RFC 7517 4.2, 4.3)."""
  if not isinstance(jwk, dict) or jwk.get("use") == "enc":
    return False
  ops = jwk.get("key_ops")
  return ops is None or (isinstance(ops, list) and "verify" in ops)


def verify_message(
  method: str,
  authority: str,
  path: str,
  headers: dict[str, str],
  keys: list[dict[str, Any]],
) -> tuple[bool, str]:
  """Verify a received message against published keys; return (ok, why).

  Passes if any signature in the message verifies. Malformed headers,
  signatures or keys fail with the reason. UnsupportedSignatureError is
  raised only when nothing verified and some signature used a shape this
  verifier does not implement.
  """
  if not isinstance(keys, list):
    return False, f"published keys are not a list: {type(keys).__name__}"
  lower = {k.lower(): v for k, v in headers.items()}
  usable = [k for k in keys if _verifies(k)]
  try:
    members = parse_signature_inputs(lower.get("signature-input", ""))
  except ValueError as exc:
    return False, str(exc)
  failures: list[str] = []
  unsupported: UnsupportedSignatureError | None = None
  for label, raw, inner in members:
    try:
      components, keyid = _components_and_keyid(raw, inner)
      value = _member(lower.get("signature", ""), label)
      if not value or not re.fullmatch(r":[A-Za-z0-9+/=]*:", value):
        failures.append(f"Signature has no byte sequence for {label!r}")
        continue
      key = next((k for k in usable if k.get("kid") == keyid), None)
      if key is None:
        failures.append(f"no published signing key has kid {keyid!r}")
        continue
      base = signature_base(method, authority, path, headers, components, raw)
      signature = base64.b64decode(value[1:-1], validate=True)
      if verify(key, base, signature):
        return True, ""
      failures.append(f"signature does not verify with key {keyid!r}")
    except UnsupportedSignatureError as exc:
      unsupported = exc
    except (ValueError, KeyError, TypeError) as exc:
      failures.append(f"{label}: {type(exc).__name__}: {exc}")
  if unsupported is not None:
    raise unsupported
  return False, "; ".join(failures)
