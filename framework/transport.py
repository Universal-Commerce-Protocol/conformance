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

"""Transport security probes shared across REST bindings.

Every shopping REST binding states the same Transport Security rule: all
REST endpoints MUST be served over HTTPS with TLS 1.3 as the minimum
version. `probe_tls` asks a host two questions: does a TLS 1.3 handshake
complete, and is a handshake capped at TLS 1.2 refused? A server meets
"minimum TLS version 1.3" only when both answers are yes.
"""

import dataclasses
import ipaddress
import socket
import ssl
from urllib.parse import urlsplit

_LOCAL_HOSTS = frozenset({"localhost", "0.0.0.0"})


def is_local_url(url: str) -> bool:
  """Return whether `url` points at a loopback or local address."""
  try:
    host = (urlsplit(url).hostname or "").rstrip(".").lower()
  except ValueError:
    return False
  if not host:
    return False
  if host in _LOCAL_HOSTS or host.endswith(".localhost"):
    return True
  try:
    return ipaddress.ip_address(host).is_loopback
  except ValueError:
    return False


@dataclasses.dataclass(frozen=True)
class TlsProbe:
  """What two handshakes with a host found.

  Attributes:
    host: The host probed.
    port: The port probed.
    tls13: Whether a handshake that offers only TLS 1.3 completed.
    tls13_detail: The version negotiated, or the error the handshake raised.
    tls12_refused: Whether a handshake capped at TLS 1.2 failed, as it must
      when 1.3 is the minimum.
    tls12_detail: The version negotiated when it wasn't refused, or the
      error that refused it.

  """

  host: str
  port: int
  tls13: bool
  tls13_detail: str
  tls12_refused: bool
  tls12_detail: str

  @property
  def minimum_is_1_3(self) -> bool:
    """Whether the host serves TLS 1.3 and nothing older."""
    return self.tls13 and self.tls12_refused


def _handshake(
  host: str,
  port: int,
  minimum: ssl.TLSVersion,
  maximum: ssl.TLSVersion,
  timeout: float,
) -> str:
  """Complete a TLS handshake within a version window; return the version.

  The certificate is not verified here: the question is which protocol
  versions the host speaks, and the suite's HTTP client verifies the
  certificate on every request it makes.
  """
  context = ssl.create_default_context()
  context.check_hostname = False
  context.verify_mode = ssl.CERT_NONE
  context.minimum_version = minimum
  context.maximum_version = maximum
  with (
    socket.create_connection((host, port), timeout=timeout) as sock,
    context.wrap_socket(sock, server_hostname=host) as tls,
  ):
    return tls.version() or "unknown"


def probe_tls(host: str, port: int = 443, timeout: float = 10.0) -> TlsProbe:
  """Probe a host for TLS 1.3 support and for refusing TLS 1.2 and older.

  Args:
    host: The host to connect to.
    port: The port, 443 by default.
    timeout: Seconds to allow each connection.

  Returns:
    The outcome of the TLS 1.3 probe and, when it succeeds, the TLS <= 1.2
    refusal probe.

  """
  try:
    version = _handshake(
      host, port, ssl.TLSVersion.TLSv1_3, ssl.TLSVersion.TLSv1_3, timeout
    )
    tls13, tls13_detail = version == "TLSv1.3", f"negotiated {version}"
  except (ssl.SSLError, OSError) as error:
    return TlsProbe(
      host,
      port,
      False,
      f"handshake failed: {error}",
      False,
      "skipped because TLS 1.3 handshake failed",
    )
  if not tls13:
    return TlsProbe(
      host,
      port,
      False,
      tls13_detail,
      False,
      "skipped because TLS 1.3 handshake did not negotiate TLSv1.3",
    )
  try:
    version = _handshake(
      host,
      port,
      ssl.TLSVersion.MINIMUM_SUPPORTED,
      ssl.TLSVersion.TLSv1_2,
      timeout,
    )
    tls12_refused, tls12_detail = False, f"negotiated {version}"
  except ssl.SSLError as error:
    tls12_refused, tls12_detail = True, f"refused: {error}"
  except OSError as error:
    # A host that drops the connection on an older client hello refuses too;
    # the detail says how, in case it was a network failure instead.
    tls12_refused, tls12_detail = True, f"connection failed: {error}"
  return TlsProbe(host, port, tls13, tls13_detail, tls12_refused, tls12_detail)
