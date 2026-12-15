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


def parse_signature_input(value: str) -> tuple[str, str, list[str], str]:
  """Return (label, raw params, components, keyid) of the first signature."""
  match = re.match(r"\s*([a-z*][a-z0-9_.*-]*)=(\(([^)]*)\)[^,]*)", value)
  if not match:
    raise ValueError(
      f"Signature-Input is not a signature dictionary: {value!r}"
    )
  label, raw, inner = match.group(1), match.group(2).strip(), match.group(3)
  if ";" in inner:
    raise UnsupportedSignatureError(f"component parameters in {inner!r}")
  components = re.findall(r'"([^"]+)"', inner)
  keyid = re.search(r';keyid="([^"]*)"', raw)
  if not keyid:
    raise ValueError(f"Signature-Input has no keyid: {value!r}")
  return label, raw, components, keyid.group(1)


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
  for name in components:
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


def verify_message(
  method: str,
  authority: str,
  path: str,
  headers: dict[str, str],
  keys: list[dict[str, Any]],
) -> tuple[bool, str]:
  """Verify a received message against published keys; return (ok, why)."""
  lower = {k.lower(): v for k, v in headers.items()}
  label, raw, components, keyid = parse_signature_input(
    lower.get("signature-input", "")
  )
  value = _member(lower.get("signature", ""), label)
  if not value or not re.fullmatch(r":[A-Za-z0-9+/=]*:", value):
    return False, f"Signature has no byte sequence for {label!r}"
  key = next((k for k in keys if k.get("kid") == keyid), None)
  if key is None:
    return False, f"no published signing key has kid {keyid!r}"
  base = signature_base(method, authority, path, headers, components, raw)
  if not verify(key, base, base64.b64decode(value[1:-1])):
    return False, f"signature does not verify with key {keyid!r}"
  return True, ""
