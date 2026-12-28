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

"""Discovery and capability inspection for UCP servers."""

from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin
import httpx

# Where servers publish their discovery profile (overview/index.md).
DISCOVERY_PATH = "/.well-known/ucp"


@dataclass(frozen=True)
class Capability:
  """Represents a discovered capability.

  `extends` lists the capabilities an extension applies to, as the profile
  advertises them: the discount extension may extend cart, checkout or both
  (discount.md, Discovery).
  """

  name: str
  version: str
  spec: str | None = None
  schema_url: str | None = None
  extends: tuple[str, ...] = ()


def _extends(cap: dict[str, Any]) -> tuple[str, ...]:
  """Return a capability entry's `extends` as a tuple of non-blank names."""
  value = cap.get("extends")
  if isinstance(value, str):
    stripped = value.strip()
    return (stripped,) if stripped else ()
  if isinstance(value, list):
    return tuple(
      name.strip() for name in value if isinstance(name, str) and name.strip()
    )
  return ()


def _merge_extends(
  existing: tuple[str, ...], added: tuple[str, ...]
) -> tuple[str, ...]:
  """Combine `extends` tuples while preserving order and removing duplicates."""
  if not existing:
    return tuple(dict.fromkeys(added))
  return tuple(dict.fromkeys((*existing, *added)))


# Capabilities the specification renamed, keyed by their current name. A
# server that advertises a former name supports the capability all the same,
# so tests can cite the current name and still run against older releases.
FORMER_NAMES: dict[str, tuple[str, ...]] = {
  # Moved from the shopping vertical to the common payment specification in
  # the 2026-08-25 release.
  "dev.ucp.common.payment.ap2_mandate": ("dev.ucp.shopping.ap2_mandate",),
}


class UcpProfile:
  """Represents an advertised server profile from /.well-known/ucp."""

  def __init__(self, raw_data: dict[str, Any]):
    """Initialize UcpProfile from raw discovery JSON."""
    self.raw = raw_data
    ucp_section = (
      raw_data.get("ucp") if isinstance(raw_data.get("ucp"), dict) else raw_data
    )

    # Extract version
    version_val = ucp_section.get("version")
    if isinstance(version_val, dict):
      version_val = version_val.get("root")
    self.ucp_version: str = "" if version_val is None else str(version_val)

    # Extract capabilities
    self.capabilities: dict[str, Capability] = {}
    caps_data = ucp_section.get("capabilities", {})

    if isinstance(caps_data, list):
      for cap in caps_data:
        if isinstance(cap, dict):
          name = cap.get("name")
          if name:
            self._record_capability(name, cap)
    elif isinstance(caps_data, dict):
      for name, cap_list in caps_data.items():
        items = cap_list if isinstance(cap_list, list) else [cap_list]
        for cap in items:
          if isinstance(cap, dict):
            self._record_capability(name, cap)

    # Extract payment handlers
    self.payment_handlers: set[str] = set()

    ucp_payment = ucp_section.get("payment")
    raw_payment = raw_data.get("payment")
    handlers_data = (
      ucp_section.get("payment_handlers")
      or (
        ucp_payment.get("handlers") if isinstance(ucp_payment, dict) else None
      )
      or raw_data.get("payment_handlers")
      or (raw_payment.get("handlers") if isinstance(raw_payment, dict) else {})
    )

    if isinstance(handlers_data, list):
      for h in handlers_data:
        if isinstance(h, dict):
          if h.get("id"):
            self.payment_handlers.add(str(h["id"]))
          if h.get("name"):
            self.payment_handlers.add(str(h["name"]))
    elif isinstance(handlers_data, dict):
      for key, h_list in handlers_data.items():
        self.payment_handlers.add(str(key))
        items = h_list if isinstance(h_list, list) else [h_list]
        for h in items:
          if isinstance(h, dict):
            if h.get("id"):
              self.payment_handlers.add(str(h["id"]))
            if h.get("name"):
              self.payment_handlers.add(str(h["name"]))

    # Extract services
    self.services: dict[str, list[dict[str, Any]]] = {}
    services_data = ucp_section.get("services", {})
    if isinstance(services_data, dict):
      for svc_name, svc_items in services_data.items():
        self.services[svc_name] = (
          svc_items if isinstance(svc_items, list) else [svc_items]
        )

  def _record_capability(self, name: str, cap: dict[str, Any]) -> None:
    """Keep the latest advertised version and same-version merged `extends`."""
    version = cap.get("version")
    if isinstance(version, dict):
      version = version.get("root")
    version_str = "" if version is None else str(version)
    current = self.capabilities.get(name)
    cap_extends = _extends(cap)
    if current is None or version_str > current.version:
      self.capabilities[name] = Capability(
        name=name,
        version=version_str,
        spec=cap.get("spec"),
        schema_url=cap.get("schema"),
        extends=tuple(dict.fromkeys(cap_extends)),
      )
    elif version_str == current.version:
      self.capabilities[name] = Capability(
        name=name,
        version=version_str,
        spec=cap.get("spec") or current.spec,
        schema_url=cap.get("schema") or current.schema_url,
        extends=_merge_extends(current.extends, cap_extends),
      )

  def supports_capability(
    self, capability_name: str, min_version: str | None = None
  ) -> bool:
    """Check if the server advertises a capability.

    A capability counts as advertised under its current name or any former
    name listed in FORMER_NAMES. Optionally checks a minimum version.
    """
    names = (capability_name, *FORMER_NAMES.get(capability_name, ()))
    for name in names:
      capability = self.capabilities.get(name)
      if capability is None:
        continue
      if not (min_version and capability.version < min_version):
        return True
    return False

  def extension_extends(self, extension: str, capability: str) -> bool:
    """Whether the profile advertises `extension` as extending `capability`.

    Args:
      extension: The extension's name, such as "dev.ucp.shopping.discount".
      capability: The capability it would extend, such as
        "dev.ucp.shopping.cart".

    Returns:
      True when the extension is advertised with `capability` among its
      `extends`; False when it isn't advertised or doesn't extend it.

    """
    ext_names = (extension, *FORMER_NAMES.get(extension, ()))
    cap_names = {capability, *FORMER_NAMES.get(capability, ())}
    for name in ext_names:
      entry = self.capabilities.get(name)
      if entry is not None and any(
        target in cap_names for target in entry.extends
      ):
        return True
    return False

  def supports_payment_handler(self, handler_id: str) -> bool:
    """Check if the server supports a payment handler by ID or name."""
    return handler_id in self.payment_handlers


def resolve_discovery_url(
  base_url: str, discovery_url: str | None = None
) -> str:
  """Return the URL of the server's discovery profile.

  Servers publish their profile at /.well-known/ucp. A server that serves a
  different profile there, such as one for an older release, can be tested
  with the profile at discovery_url instead: a full URL, or a path on
  base_url.
  """
  base = base_url.rstrip("/")
  if not discovery_url:
    return base + DISCOVERY_PATH
  return urljoin(base + "/", discovery_url)


def fetch_server_profile(
  base_url: str, timeout: float = 10.0, discovery_url: str | None = None
) -> UcpProfile:
  """Fetch and parse the discovery profile from the target server.

  Args:
    base_url: The server's base URL.
    timeout: Seconds to wait for the response.
    discovery_url: Where the profile is, if not at base_url/.well-known/ucp.
      See resolve_discovery_url.

  """
  endpoint = resolve_discovery_url(base_url, discovery_url)
  with httpx.Client(timeout=timeout) as client:
    response = client.get(endpoint)
    response.raise_for_status()
    return UcpProfile(response.json())
