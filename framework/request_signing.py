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

"""RFC 9421 HTTP Message Signatures support for outgoing conformance requests.

Implements client-side request signing per UCP `signatures.md`:

- Baseline algorithm: ES256 (ECDSA P-256 with raw fixed-width `r||s` encoding
  per RFC 9421 section 3.3.4, not ASN.1/DER). Optional ES384 (P-384) and
  EdDSA (Ed25519) are also supported.
- Public keys are exported as RFC 7517 / RFC 8037 JWKs so the mock
  `AgentProfileServer` can publish them for verifiers.
- `alg` is omitted from `Signature-Input` parameters (derived from the JWK).
- Install `make_signing_hook` as an httpx request event hook after
  `add_content_digest` so outgoing requests are signed transparently.
"""

import base64
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import stat
import time
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from cryptography.hazmat.primitives.asymmetric.utils import (
  decode_dss_signature,
)
from framework.content_digest import (
  CONTENT_DIGEST_HEADER,
  compute_content_digest,
)
import httpx

SIGNATURE_LABEL = "sig1"
SIGNATURE_HEADER = "Signature"
SIGNATURE_INPUT_HEADER = "Signature-Input"
DEFAULT_KEY_ID = "conformance-agent-key"
SUPPORTED_ALGORITHMS = ("ES256", "ES384", "EdDSA")

# Restrict key identifiers to safe structured-field string characters so
# `keyid="<kid>"` never requires escaping. RFC 7638 base64url thumbprints
# match this pattern.
_VALID_KID_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# Mapping from curve name to (cryptography curve class, hash class, coord/r/s
# byte width, JWA alg name).
_EC_CURVES: dict[
  str, tuple[type[ec.EllipticCurve], type[hashes.HashAlgorithm], int, str]
] = {
  "P-256": (ec.SECP256R1, hashes.SHA256, 32, "ES256"),
  "P-384": (ec.SECP384R1, hashes.SHA384, 48, "ES384"),
}

# Accept both JWA algorithm names and RFC 9421 registry identifiers in
# user-supplied conformance_input.json `signing_key.alg`.
_ALG_ALIASES: dict[str, str] = {
  "ES256": "ES256",
  "ecdsa-p256-sha256": "ES256",
  "ES384": "ES384",
  "ecdsa-p384-sha384": "ES384",
  "EdDSA": "EdDSA",
  "ed25519": "EdDSA",
}

PrivateSigningKey = ec.EllipticCurvePrivateKey | ed25519.Ed25519PrivateKey


@dataclass(frozen=True)
class SigningKey:
  """A signing private key paired with its public JWK and key identifier."""

  kid: str
  private_key: PrivateSigningKey = field(repr=False)
  jwk: dict[str, Any]


def _b64url_encode(data: bytes) -> str:
  """Return unpadded base64url encoding of `data`."""
  return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _validate_kid(kid: str) -> str:
  """Validate a key identifier for use in RFC 9421 `keyid` parameters."""
  if not isinstance(kid, str) or not _VALID_KID_RE.match(kid):
    raise ValueError(
      f"Invalid signing key id {kid!r}: must match {_VALID_KID_RE.pattern}"
    )
  return kid


def jwk_thumbprint(jwk: Mapping[str, Any]) -> str:
  """Return the RFC 7638 SHA-256 JWK thumbprint for an EC or OKP key."""
  kty = jwk.get("kty")
  if kty == "EC":
    members = {
      "crv": jwk["crv"],
      "kty": "EC",
      "x": jwk["x"],
      "y": jwk["y"],
    }
  elif kty == "OKP":
    members = {
      "crv": jwk["crv"],
      "kty": "OKP",
      "x": jwk["x"],
    }
  else:
    raise ValueError(f"Unsupported JWK kty for thumbprint: {kty!r}")
  canonical = json.dumps(members, separators=(",", ":"), sort_keys=True).encode(
    "utf-8"
  )
  return _b64url_encode(hashlib.sha256(canonical).digest())


def _ec_curve_info(
  key: ec.EllipticCurvePrivateKey,
) -> tuple[str, type[hashes.HashAlgorithm], int, str]:
  """Return (crv, hash_cls, coord_size, alg) for a supported EC private key."""
  for crv, (curve_cls, hash_cls, size, alg) in _EC_CURVES.items():
    if isinstance(key.curve, curve_cls):
      return crv, hash_cls, size, alg
  raise ValueError(
    f"Unsupported EC curve {key.curve.name!r}; expected P-256 or P-384"
  )


def public_jwk(
  private_key: PrivateSigningKey, kid: str | None = None
) -> dict[str, Any]:
  """Derive the public JWK for `private_key`.

  When `kid` is None, uses the key's RFC 7638 SHA-256 JWK thumbprint so
  generated keys carry a unique identifier across runs.
  """
  if isinstance(private_key, ed25519.Ed25519PrivateKey):
    raw_pub = private_key.public_key().public_bytes(
      serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    jwk: dict[str, Any] = {
      "kty": "OKP",
      "crv": "Ed25519",
      "x": _b64url_encode(raw_pub),
      "use": "sig",
      "alg": "EdDSA",
    }
  elif isinstance(private_key, ec.EllipticCurvePrivateKey):
    crv, _, size, alg = _ec_curve_info(private_key)
    numbers = private_key.public_key().public_numbers()
    jwk = {
      "kty": "EC",
      "crv": crv,
      "x": _b64url_encode(numbers.x.to_bytes(size, "big")),
      "y": _b64url_encode(numbers.y.to_bytes(size, "big")),
      "use": "sig",
      "alg": alg,
    }
  else:
    raise ValueError(
      f"Unsupported private key type: {type(private_key).__name__}"
    )

  resolved_kid = jwk_thumbprint(jwk) if kid is None else _validate_kid(kid)
  return {"kid": resolved_kid, **jwk}


def generate_signing_key(
  *, kid: str | None = None, algorithm: str = "ES256"
) -> SigningKey:
  """Generate a new signing key pair.

  Args:
    kid: Optional key identifier. When omitted, defaults to the key's RFC 7638
      SHA-256 JWK thumbprint so repeated runs against a caching verifier
      trigger key refresh rather than colliding on a stale cached key.
    algorithm: One of `ES256` (default, UCP baseline), `ES384`, or `EdDSA`.

  """
  canonical_alg = _ALG_ALIASES.get(algorithm)
  if canonical_alg == "ES256":
    private_key: PrivateSigningKey = ec.generate_private_key(ec.SECP256R1())
  elif canonical_alg == "ES384":
    private_key = ec.generate_private_key(ec.SECP384R1())
  elif canonical_alg == "EdDSA":
    private_key = ed25519.Ed25519PrivateKey.generate()
  else:
    raise ValueError(
      f"Unsupported signing algorithm {algorithm!r}; expected one of "
      f"{', '.join(SUPPORTED_ALGORITHMS)}"
    )

  jwk = public_jwk(private_key, kid=kid)
  return SigningKey(kid=jwk["kid"], private_key=private_key, jwk=jwk)


def _load_pem_bytes(config: Mapping[str, Any], base_dir: Path | None) -> bytes:
  """Load raw PEM bytes from `private_key_pem` or `private_key_path`."""
  pem_inline = config.get("private_key_pem")
  pem_path = config.get("private_key_path")
  if pem_inline and pem_path:
    raise ValueError(
      "signing_key must specify either private_key_pem or private_key_path, "
      "not both"
    )
  if pem_inline:
    if not isinstance(pem_inline, str):
      raise ValueError("signing_key.private_key_pem must be a string")
    return pem_inline.encode("utf-8")
  if pem_path:
    if not isinstance(pem_path, str):
      raise ValueError("signing_key.private_key_path must be a string")
    path = Path(pem_path).expanduser()
    if not path.is_absolute() and base_dir is not None:
      path = base_dir / path
    if not path.is_file():
      raise FileNotFoundError(f"Signing key file not found: {path}")
    if os.name == "posix":
      mode = stat.S_IMODE(path.stat().st_mode)
      if mode & (stat.S_IRWXG | stat.S_IRWXO):
        logging.warning(
          "Signing key file %s has permissive mode %04o; consider chmod 0600",
          path,
          mode,
        )
    return path.read_bytes()
  raise ValueError(
    "signing_key must specify private_key_pem or private_key_path"
  )


def load_signing_key(
  config: Mapping[str, Any], *, base_dir: Path | None = None
) -> SigningKey:
  """Load a `SigningKey` from a `conformance_input.json` `signing_key` object.

  Args:
    config: Mapping with `private_key_pem` or `private_key_path`, optional
      `kid`, optional `alg`, and optional `jwk` (validated against the private
      key when present).
    base_dir: Optional directory against which a relative `private_key_path`
      is resolved.

  """
  if not isinstance(config, Mapping):
    raise ValueError("signing_key must be a JSON object")

  pem_bytes = _load_pem_bytes(config, base_dir)
  try:
    loaded = serialization.load_pem_private_key(pem_bytes, password=None)
  except TypeError as exc:
    raise ValueError(
      "Encrypted signing key PEM files are not supported; provide an "
      "unencrypted private key"
    ) from exc
  if not isinstance(
    loaded, (ec.EllipticCurvePrivateKey, ed25519.Ed25519PrivateKey)
  ):
    raise ValueError(
      f"Unsupported private key type {type(loaded).__name__}; "
      "expected EC (P-256 / P-384) or Ed25519"
    )

  supplied_jwk = config.get("jwk")
  if supplied_jwk is not None and not isinstance(supplied_jwk, Mapping):
    raise ValueError("signing_key.jwk must be a JSON object")

  cfg_kid = config.get("kid")
  jwk_kid = supplied_jwk.get("kid") if supplied_jwk else None
  if cfg_kid is not None and jwk_kid is not None and cfg_kid != jwk_kid:
    raise ValueError(
      f"signing_key.kid ({cfg_kid!r}) does not match "
      f"signing_key.jwk.kid ({jwk_kid!r})"
    )
  resolved_kid = cfg_kid or jwk_kid
  derived = public_jwk(loaded, kid=resolved_kid)

  cfg_alg = config.get("alg")
  if cfg_alg is not None:
    canonical = _ALG_ALIASES.get(str(cfg_alg))
    if canonical != derived["alg"]:
      raise ValueError(
        f"signing_key.alg ({cfg_alg!r}) does not match private key "
        f"algorithm ({derived['alg']!r})"
      )

  if supplied_jwk is not None:
    check_fields = (
      ("kty", "crv", "x", "y")
      if derived["kty"] == "EC"
      else ("kty", "crv", "x")
    )
    for name in check_fields:
      if name in supplied_jwk and supplied_jwk[name] != derived[name]:
        raise ValueError(
          f"signing_key.jwk.{name} does not match the provided private key"
        )

  return SigningKey(kid=derived["kid"], private_key=loaded, jwk=derived)


def _raw_path_and_query(request: httpx.Request) -> tuple[str, str | None]:
  """Return (`@path`, `@query`) from the encoded request target.

  Uses `url.raw_path` rather than `url.path` so percent-encoded characters
  such as `%2F` stay identical to what goes on the wire.
  """
  raw_target = request.url.raw_path.decode("ascii")
  if "?" in raw_target:
    path_part, query_part = raw_target.split("?", 1)
    query = f"?{query_part}" if query_part else None
  else:
    path_part, query = raw_target, None
  return path_part or "/", query


def _authority(request: httpx.Request) -> str:
  """Return the RFC 9421 section 2.2.3 `@authority` component value."""
  host = request.headers.get("host") or request.url.netloc.decode("ascii")
  authority = host.lower()
  scheme = request.url.scheme.lower()
  if scheme == "https" and authority.endswith(":443"):
    authority = authority[: -len(":443")]
  elif scheme == "http" and authority.endswith(":80"):
    authority = authority[: -len(":80")]
  return authority


def required_components(request: httpx.Request, *, has_body: bool) -> list[str]:
  """Return the ordered RFC 9421 component identifiers UCP requires."""
  _, query = _raw_path_and_query(request)
  components = ["@method", "@authority", "@path"]
  if query is not None:
    components.append("@query")
  if "ucp-agent" in request.headers:
    components.append("ucp-agent")
  if "signature-agent" in request.headers:
    components.append("signature-agent")
  if "idempotency-key" in request.headers:
    components.append("idempotency-key")
  if "webhook-id" in request.headers:
    components.append("webhook-id")
  if "webhook-timestamp" in request.headers:
    components.append("webhook-timestamp")
  if has_body:
    components.append("content-digest")
    if "content-type" in request.headers:
      components.append("content-type")
  return components


def build_signature_base(
  components: Sequence[str],
  raw_params: str,
  resolve: Callable[[str], str | None],
) -> bytes:
  """Build the RFC 9421 section 2.5 signature base bytes."""
  lines: list[str] = []
  for name in components:
    value = resolve(name)
    if value is None:
      raise ValueError(f"Cannot resolve RFC 9421 component: {name!r}")
    lines.append(f'"{name}": {value}')
  lines.append(f'"@signature-params": {raw_params}')
  return "\n".join(lines).encode("utf-8")


def sign_bytes(private_key: PrivateSigningKey, base: bytes) -> bytes:
  """Sign `base` and return raw RFC 9421 signature bytes (`r||s` for ECDSA)."""
  if isinstance(private_key, ed25519.Ed25519PrivateKey):
    return private_key.sign(base)
  _, hash_cls, size, _ = _ec_curve_info(private_key)
  der = private_key.sign(base, ec.ECDSA(hash_cls()))
  r, s = decode_dss_signature(der)
  return r.to_bytes(size, "big") + s.to_bytes(size, "big")


def sign_request(
  request: httpx.Request,
  key: SigningKey,
  *,
  created: int | None = None,
  extra_components: Sequence[str] = (),
) -> None:
  """Sign an outgoing `httpx.Request` in place per RFC 9421.

  No-ops when `request.extensions.get("skip_signing")` is truthy or when the
  caller already supplied `Signature` or `Signature-Input`, so negative tests
  can send unsigned or malformed requests without fighting the hook.
  """
  if request.extensions.get("skip_signing"):
    return
  prev_input = request.extensions.get("_ucp_signed_input")
  cur_input = request.headers.get(SIGNATURE_INPUT_HEADER)
  is_redirect_resign = prev_input is not None and cur_input == prev_input
  if not is_redirect_resign and (
    SIGNATURE_HEADER in request.headers
    or SIGNATURE_INPUT_HEADER in request.headers
  ):
    return

  body = request.read()
  has_body = bool(body)
  if has_body and CONTENT_DIGEST_HEADER not in request.headers:
    request.headers[CONTENT_DIGEST_HEADER] = compute_content_digest(body)

  components = required_components(request, has_body=has_body)
  for name in extra_components:
    lower = name.lower()
    if lower not in components and lower in request.headers:
      components.append(lower)

  timestamp = int(time.time()) if created is None else created
  quoted = " ".join(f'"{c}"' for c in components)
  raw_params = f'({quoted});created={timestamp};keyid="{key.kid}"'

  path, query = _raw_path_and_query(request)
  authority = _authority(request)

  def _resolve(name: str) -> str | None:
    if name == "@method":
      return request.method
    if name == "@authority":
      return authority
    if name == "@path":
      return path
    if name == "@query":
      return query
    values = request.headers.get_list(name)
    if not values:
      return None
    return ", ".join(v.strip() for v in values)

  base = build_signature_base(components, raw_params, _resolve)
  signature = sign_bytes(key.private_key, base)
  sig_input_val = f"{SIGNATURE_LABEL}={raw_params}"
  request.headers[SIGNATURE_INPUT_HEADER] = sig_input_val
  request.headers[SIGNATURE_HEADER] = (
    f"{SIGNATURE_LABEL}=:{base64.b64encode(signature).decode('ascii')}:"
  )
  request.extensions["_ucp_signed_input"] = sig_input_val


def make_signing_hook(key: SigningKey) -> Callable[[httpx.Request], None]:
  """Return an httpx request event hook that signs requests with `key`."""

  def _hook(request: httpx.Request) -> None:
    sign_request(request, key)

  return _hook
