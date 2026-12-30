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

"""Base integration test class decoupled from specific business verticals."""

from collections.abc import Mapping
import contextlib
import functools
import ipaddress
import json
import logging
import os
from pathlib import Path
from typing import NoReturn
from urllib.parse import quote, quote_plus, unquote, urlsplit, urlunsplit
import uuid
from absl import flags
from absl.testing import absltest
from framework.agent_profile_server import AgentProfileServer
from framework.constants import DEFAULT_UCP_VERSION
from framework.content_digest import add_content_digest
from framework.decorators import VERSION_RE, spec_marker
from framework.discovery import (
  UcpProfile,
  fetch_server_profile,
  resolve_discovery_url,
)
from framework.outcomes import (
  CAPABILITY,
  ENVIRONMENT,
  NO_TRIGGER,
  NOT_APPLICABLE_PREFIX,
  NOT_EXERCISED,
  skip_reason,
)
from framework.request_signing import (
  SigningKey,
  generate_signing_key,
  load_signing_key,
  make_signing_hook,
)
from framework.requirements import Catalog, CatalogError, load_catalog
from framework.versions import MODES as VERSION_GATING_MODES
from framework.versions import advertised_version, applicability
import httpx

# Re-exported so suites can keep importing the default release from the base
# test module they already depend on.
__all__ = [
  "DEFAULT_UCP_VERSION",
  "BaseIntegrationTest",
  "FLAGS",
  "agent_profile_url",
  "flag_value",
  "is_local_http_url",
  "is_local_url",
  "merged_headers",
  "redact_secrets",
  "unsupported_checkout_profile_url",
  "unsupported_version_profile_url",
]

FLAGS = flags.FLAGS


def _define_flag(definer, *args, **kwargs) -> None:
  """Define a flag, tolerating modules that already registered it.

  Each definition is guarded individually: sharing one try/except across a
  block would silently drop every flag after the first duplicate.
  """
  with contextlib.suppress(flags.DuplicateFlagError):
    definer(*args, **kwargs)


# `SERVER_URL` and `SIMULATION_SECRET` keep working as environment variables
# so `uv run pytest` can be configured without flags.
_define_flag(
  flags.DEFINE_string,
  "server_url",
  os.getenv("SERVER_URL"),
  "Base URL of the target UCP server",
)
_define_flag(
  flags.DEFINE_string,
  "simulation_secret",
  os.getenv("SIMULATION_SECRET", str(uuid.uuid4())),
  "Secret that replaces {simulation_secret} in the request the fixtures "
  "declare for updating an order (order_update_request), such as the "
  "sample server's simulation secret",
)
_define_flag(
  flags.DEFINE_integer,
  "mock_webhook_port",
  8284,
  "Port for the mock webhook server",
)
_define_flag(
  flags.DEFINE_integer,
  "mock_agent_port",
  8285,
  "Port for the mock agent profile server",
)
_define_flag(
  flags.DEFINE_bool,
  "verbose_http",
  False,
  "Whether to log HTTP requests and responses",
)
# Merchant-supplied inputs. They default to None so that a value given on the
# command line always wins; a vertical's base class supplies its bundled
# sample fixtures when nothing is given.
_define_flag(
  flags.DEFINE_string,
  "conformance_input",
  None,
  "Path to the conformance input configuration JSON describing the "
  "merchant under test.",
)
_define_flag(
  flags.DEFINE_string,
  "fixture_config",
  None,
  "Path to the test fixtures configuration JSON.",
)
_define_flag(
  flags.DEFINE_string,
  "test_data_dir",
  None,
  "Directory containing CSV test data.",
)
_define_flag(
  flags.DEFINE_string,
  "discovery_url",
  None,
  "URL of the target server's discovery profile, if it is not at "
  "<server_url>/.well-known/ucp: a full URL, or a path on --server_url.",
)


def flag_value(name: str):
  """Return a flag's value, or else its FLAGS_<name> environment variable.

  The runner forwards its options as flags. Pytest parses no flags, so
  pytest runs can set an option in the environment instead, as with
  SERVER_URL; None means neither was given.
  """
  if (
    FLAGS.is_parsed() and name in FLAGS and FLAGS[name].value not in (None, "")
  ):
    return FLAGS[name].value
  return os.environ.get(f"FLAGS_{name}") or None


_define_flag(
  flags.DEFINE_string,
  "agent_profile_url",
  None,
  "Public URL of the test agent's profile, sent in the UCP-Agent header, "
  "for a server that cannot reach this machine's localhost (default: the "
  "local mock agent server).",
)
_define_flag(
  flags.DEFINE_string,
  "webhook_base_url",
  None,
  "Public URL that reaches the local mock webhook server, for a server "
  "that cannot reach this machine's localhost. The agent profile gives "
  "it as the webhook address.",
)
_define_flag(
  flags.DEFINE_enum,
  "version_gating",
  None,
  list(VERSION_GATING_MODES),
  "Whether to skip spec_assert tests whose rules are not stated by the "
  "server's advertised release: 'on' (default) or 'off'.",
)
# Default to None so FLAGS_sign_requests in the environment is still read
# under pytest, where conftest.py parses absl flags at startup.
_define_flag(
  flags.DEFINE_boolean,
  "sign_requests",
  None,
  "Sign outgoing conformance requests per RFC 9421 using a key published on "
  "the mock agent profile server.",
)

_EPHEMERAL_SIGNING_KEY: SigningKey | None = None


def _ephemeral_signing_key() -> SigningKey:
  """Return a process-wide generated ES256 signing key."""
  global _EPHEMERAL_SIGNING_KEY
  if _EPHEMERAL_SIGNING_KEY is None:
    _EPHEMERAL_SIGNING_KEY = generate_signing_key()
  return _EPHEMERAL_SIGNING_KEY


def _bool_flag_enabled(name: str) -> bool:
  """Return whether a tri-state boolean flag or FLAGS_<name> env var is on."""
  value = flag_value(name)
  if value is None:
    return False
  if isinstance(value, bool):
    return value
  normalized = str(value).strip().lower()
  if normalized in ("1", "true", "yes"):
    return True
  if normalized in ("0", "false", "no"):
    return False
  raise ValueError(f"Invalid boolean value for {name}: {value!r}")


def _version_gating_enabled() -> bool:
  """Return whether version gating is enabled via flag or environment."""
  value = flag_value("version_gating")
  return value is None or str(value).strip().lower() != "off"


def merged_headers(
  headers: Mapping[str, str], extra: Mapping[str, str]
) -> dict[str, str]:
  """Return headers with more added, each replacing one of the same name.

  Header names are case-insensitive, so `authorization` in `extra` takes
  the place of an `Authorization` already there instead of riding beside it.
  """
  replaced = {name.lower() for name in extra}
  merged = {
    name: value
    for name, value in headers.items()
    if name.lower() not in replaced
  }
  merged.update(extra)
  return merged


_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})


def is_local_url(url: str) -> bool:
  """Return whether a URL is on this machine, so it can reach localhost."""
  host = (urlsplit(url).hostname or "").rstrip(".")
  if host in _LOCAL_HOSTS or host.endswith(".localhost"):
    return True
  try:
    return ipaddress.ip_address(host).is_loopback
  except ValueError:
    return False


def is_local_http_url(url: str) -> bool:
  """Return whether a URL is plain HTTP on this machine.

  A server under test on this machine is reached over plaintext by the
  run's own arrangement, and a URL it builds from its own address is
  plaintext too.
  """
  return urlsplit(url).scheme == "http" and is_local_url(url)


def agent_profile_url() -> str:
  """Return the test agent's profile URL for the UCP-Agent header."""
  agent_port = FLAGS.mock_agent_port if FLAGS.is_parsed() else 8285
  return (
    flag_value("agent_profile_url")
    or f"http://localhost:{agent_port}{AgentProfileServer.PROFILE_PATH}"
  )


def unsupported_version_profile_url() -> str | None:
  """Return the URL of the suite's profile declaring an unsupported version.

  It is the agent profile URL with the profile's path swapped, so it stays
  reachable through whatever address `--agent_profile_url` gave for the
  suite's profile server. None when that URL has a query or fragment, or
  when its path does not end in the suite's profile path (that is, when the
  profile comes from somewhere else).
  """
  return _suite_profile_url(AgentProfileServer.UNSUPPORTED_VERSION_PROFILE_PATH)


def unsupported_checkout_profile_url() -> str | None:
  """Return the URL of the suite's profile listing an unsupported checkout.

  Built and limited like `unsupported_version_profile_url`.
  """
  return _suite_profile_url(
    AgentProfileServer.UNSUPPORTED_CHECKOUT_PROFILE_PATH
  )


def _suite_profile_url(profile_path: str) -> str | None:
  """Return the agent profile URL with its path swapped for `profile_path`."""
  parsed = urlsplit(agent_profile_url())
  if parsed.query or parsed.fragment:
    return None
  for path in (
    AgentProfileServer.PROFILE_PATH,
    AgentProfileServer.LEGACY_PROFILE_PATH,
  ):
    if parsed.path.endswith(path):
      new_path = parsed.path[: -len(path)] + profile_path
      return urlunsplit(parsed._replace(path=new_path))
  return None


# How much of a body a log line or a failure report shows.
BODY_LIMIT = 4096
# Headers worth showing with a request; credentials are never shown.
SHOWN_REQUEST_HEADERS = (
  "ucp-agent",
  "idempotency-key",
  "request-id",
  "content-type",
)
REDACTED_HEADERS = (
  "authorization",
  "signature",
  "signature-input",
  "simulation-secret",
  "x-api-key",
)
# What a log line or a failure report shows in place of a credential.
REDACTED = "<redacted>"


def _run_secrets() -> tuple[str, ...]:
  """Return the secrets of this run that no log line or report may show.

  The simulation secret: the fixtures' `order_update_request` can carry it
  in the URL or the body as well as in a header (`{simulation_secret}`).
  """
  if not FLAGS.is_parsed():
    return ()
  secret = FLAGS["simulation_secret"].value
  return (secret,) if isinstance(secret, str) and secret else ()


def _secret_forms(secret: str) -> list[str]:
  """Return a secret as it can be written on the wire, longest form first.

  As it is, percent-encoded as in a URL or a form, and escaped as in a JSON
  string.
  """
  forms = {
    secret,
    quote(secret, safe=""),
    quote_plus(secret),
    json.dumps(secret)[1:-1],
    json.dumps(secret, ensure_ascii=False)[1:-1],
  }
  return sorted(forms, key=len, reverse=True)


def redact_secrets(text: str) -> str:
  """Return text with the run's simulation secret shown as `<redacted>`.

  Credential headers are never shown (`REDACTED_HEADERS`). This covers the
  rest of an exchange, its URL and both bodies, and any message that quotes
  a response.
  """
  for secret in _run_secrets():
    for form in _secret_forms(secret):
      text = text.replace(form, REDACTED)
    # A URL percent-encodes only the characters it has to, which need not
    # match any form above. If decoding still finds the secret, the text is
    # shown decoded, without it.
    decoded = unquote(text)
    if secret in decoded:
      text = decoded.replace(secret, REDACTED)
  return text


class _RedactingFilter(logging.Filter):
  """Keeps the run's secrets out of the records of a library's logger."""

  def filter(self, record: logging.LogRecord) -> bool:
    """Redact the record's message; the record itself is always kept."""
    try:
      message = record.getMessage()
    except Exception:  # pylint: disable=broad-exception-caught
      return True
    redacted = redact_secrets(message)
    if redacted != message:
      record.msg, record.args = redacted, ()
    return True


_REDACTING_FILTER = _RedactingFilter()


def _set_httpx_logging(verbose: bool) -> None:
  """Set up httpx's own logger for a run.

  httpx logs the method and URL of each request at INFO, which
  --verbose_http turns on. That URL is the one sent, so the filter keeps the
  simulation secret out of the line, as `describe_request` keeps it out of
  the suite's own.
  """
  httpx_logger = logging.getLogger("httpx")
  httpx_logger.setLevel(logging.INFO if verbose else logging.WARNING)
  httpx_logger.addFilter(_REDACTING_FILTER)


def _clip(text: str, limit: int = BODY_LIMIT) -> str:
  """Return text cut to `limit` characters, saying how much was cut."""
  if len(text) <= limit:
    return text
  return f"{text[:limit]}… ({len(text) - limit} more characters)"


def _body_text(content: bytes | None) -> str:
  """Return a body as text, pretty-printed when it is JSON."""
  if not content:
    return ""
  text = content.decode("utf-8", errors="replace")
  try:
    return json.dumps(json.loads(text), indent=2, ensure_ascii=False)
  except ValueError:
    return text


def describe_request(
  request: httpx.Request, *, include_body: bool = True
) -> str:
  """Render a request for the log: line, shown headers, body.

  The simulation secret is shown as `<redacted>` wherever it was sent: in
  the URL, in a shown header or in the body (see `redact_secrets`).
  """
  lines = [f"> {request.method} {redact_secrets(str(request.url))}"]
  for name, value in request.headers.items():
    lower = name.lower()
    if lower in REDACTED_HEADERS:
      lines.append(f"> {name}: {REDACTED}")
    elif lower in SHOWN_REQUEST_HEADERS:
      lines.append(f"> {name}: {redact_secrets(value)}")
  if not include_body:
    return "\n".join(lines)
  try:
    body = _body_text(request.content)
  except httpx.RequestNotRead:
    body = "(body not read)"
  if body:
    # Redacted before it is cut, so that the cut cannot leave the start of
    # a secret showing.
    lines.append(_clip(redact_secrets(body)))
  return "\n".join(lines)


def describe_response(
  response: httpx.Response, *, include_body: bool = True
) -> str:
  """Render a response for the log: status, content type, body.

  The simulation secret is shown as `<redacted>` in the request's URL and
  in a body that repeats it (see `redact_secrets`).
  """
  request = response.request
  url = redact_secrets(str(request.url))
  lines = [f"< {response.status_code} for {request.method} {url}"]
  content_type = response.headers.get("content-type")
  if content_type:
    lines.append(f"< Content-Type: {content_type}")
  if not include_body:
    return "\n".join(lines)
  try:
    body = _body_text(response.content)
  except httpx.ResponseNotRead:
    body = "(body not read)"
  if body:
    lines.append(_clip(redact_secrets(body)))
  return "\n".join(lines)


def describe_exchange(
  response: httpx.Response | None,
  request: httpx.Request | None = None,
  *,
  include_body: bool = True,
) -> str:
  """Render a test's last request and response for its failure report.

  When a request was sent without receiving a response (for example on a
  timeout or connection error), renders the request followed by
  `< (no response)`. Returns an empty string when nothing was sent.
  """
  if response is not None:
    sent = describe_request(response.request, include_body=include_body)
    received = describe_response(response, include_body=include_body)
    return f"{sent}\n{received}"
  if request is not None:
    sent = describe_request(request, include_body=include_body)
    return f"{sent}\n< (no response)"
  return ""


@functools.cache
def _catalog() -> Catalog | None:
  """Return the catalog, or None (with one warning) if it can't be loaded."""
  try:
    return load_catalog()
  except CatalogError as error:
    logging.warning("Could not load the requirements catalog: %s", error)
    return None


class BaseIntegrationTest(absltest.TestCase):
  """Agnostic foundation for all UCP protocol and capability tests."""

  server_profile: UcpProfile | None = None
  include_http_bodies = True

  # Headers that make the test's requests user-authenticated, such as
  # `Authorization: Bearer <token>`. None for a test that acts for no
  # particular user; a test that acts for one sets them (see
  # `get_headers`), and they ride on every request it sends from then on.
  user_headers: dict[str, str] | None = None
  signing_key: SigningKey | None = None
  # Suites that serve extra agent profiles override this with a subclass.
  AGENT_SERVER_CLASS: type[AgentProfileServer] = AgentProfileServer

  # Conformance input used when --conformance_input is not given. A vertical's
  # base class points this at its bundled sample fixture. It is resolved here,
  # before the agent profile server starts, so the agent advertises the
  # release the merchant declares.
  default_conformance_input: str | None = None

  def setUp(self) -> None:
    """Set up test environment, HTTP client, and mock agent server.

    Everything that can skip the test runs before any resource is created,
    and each resource is registered with `addCleanup`: unittest skips
    `tearDown()` when `setUp()` raises (including `SkipTest`), but always
    runs the cleanups.
    """
    super().setUp()
    server_url = (
      FLAGS.server_url if FLAGS.is_parsed() else os.getenv("SERVER_URL")
    )
    if not server_url:
      self.skip_environment(
        "no --server_url flag or SERVER_URL variable names the server"
      )
    self.base_url = server_url.rstrip("/")
    self.discovery_url = resolve_discovery_url(
      self.base_url, flag_value("discovery_url")
    )

    self._verbose_http = bool(flag_value("verbose_http"))
    _set_httpx_logging(self._verbose_http)
    # The last HTTP request/response on the test's client, for failure reports.
    self._last_request: httpx.Request | None = None
    self._last_response: httpx.Response | None = None

    # Merchant-declared conformance input.
    self.conformance_config = self._load_conformance_config()

    # Lazily cache server discovery profile across tests
    if BaseIntegrationTest.server_profile is None:
      try:
        BaseIntegrationTest.server_profile = fetch_server_profile(
          self.base_url, discovery_url=self.discovery_url
        )
      except Exception as e:  # pylint: disable=broad-exception-caught
        logging.warning("Could not pre-fetch %s: %s", self.discovery_url, e)

    # Capability filtering check from @requires_capability decorator
    self._verify_required_capabilities()

    # Version check from a @spec_assert marker: the rules the test cites
    # must be stated by the version the server implements.
    self._verify_rules_apply()

    self.signing_key = self._resolve_signing_key()
    request_hooks = [add_content_digest]
    if self.signing_key is not None:
      request_hooks.append(make_signing_hook(self.signing_key))
    request_hooks.append(self._note_request)

    # Every request with a body carries an RFC 9530 Content-Digest, and
    # optionally an RFC 9421 signature when signing is enabled.
    self.client = httpx.Client(
      base_url=self.base_url,
      timeout=15.0,
      event_hooks={
        "request": request_hooks,
        "response": [self._note_response],
      },
    )
    self.addCleanup(self.client.close)

    self._start_agent_server()

  def _note_request(self, request: httpx.Request) -> None:
    """Keep the request for failure reports; log it under --verbose_http."""
    self._last_request = request
    self._last_response = None
    if self._verbose_http:
      logging.info(
        "HTTP request\n%s",
        describe_request(request, include_body=self.include_http_bodies),
      )

  def _note_response(self, response: httpx.Response) -> None:
    """Keep the response for the failure report; log it under --verbose_http.

    The body is read here so that it is available to both; every test
    reads it anyway.
    """
    response.read()
    self._last_response = response
    if self._verbose_http:
      logging.info(
        "HTTP response\n%s",
        describe_response(response, include_body=self.include_http_bodies),
      )

  def describe_last_exchange(self) -> str:
    """Return the test's last request and response, for its failure report.

    `RecordingResult` appends this to a failure or error, so that an
    in-band refusal answered with HTTP 200 and a KeyError further down
    shows the response that caused it, while a timeout or connection error
    shows the unanswered request instead of an earlier response.
    """
    return describe_exchange(
      getattr(self, "_last_response", None),
      getattr(self, "_last_request", None),
      include_body=self.include_http_bodies,
    )

  @property
  def ucp_version(self) -> str:
    """The UCP release the merchant declares in its conformance input."""
    return self.conformance_config.get("ucp_version", DEFAULT_UCP_VERSION)

  def _conformance_input_path(self) -> Path | None:
    """Return the resolved conformance input path, if configured and present."""
    config_path = (
      flag_value("conformance_input") or self.default_conformance_input
    )
    if not config_path:
      return None
    path = Path(config_path)
    if not path.exists():
      return None
    return path

  def _load_conformance_config(self) -> dict:
    """Load the merchant's conformance input JSON, if one is configured."""
    config_path = (
      flag_value("conformance_input") or self.default_conformance_input
    )
    if not config_path:
      return {}
    path = Path(config_path)
    if not path.exists():
      logging.warning("Conformance input not found at %s", config_path)
      return {}
    with path.open(encoding="utf-8") as f:
      return json.load(f)

  def _resolve_signing_key(self) -> SigningKey | None:
    """Return the RFC 9421 signing key for this test, or None when disabled."""
    signing_cfg = self.conformance_config.get("signing_key")
    if signing_cfg is not None:
      input_path = self._conformance_input_path()
      base_dir = input_path.parent if input_path is not None else None
      key = load_signing_key(signing_cfg, base_dir=base_dir)
      logging.info("RFC 9421 request signing enabled (kid=%s)", key.kid)
      return key
    if _bool_flag_enabled("sign_requests"):
      key = _ephemeral_signing_key()
      logging.info(
        "RFC 9421 request signing enabled with generated key (kid=%s)",
        key.kid,
      )
      return key
    return None

  def _verify_required_capabilities(self) -> None:
    """Verify that the server supports capabilities required by class/method."""
    required_caps = set()
    if hasattr(self, "_required_capabilities"):
      required_caps.update(self._required_capabilities)
    test_method = getattr(self, self._testMethodName, None)
    if test_method and hasattr(test_method, "_required_capabilities"):
      required_caps.update(test_method._required_capabilities)

    if self.server_profile is not None:
      for cap_name, min_ver in required_caps:
        if not self.server_profile.supports_capability(cap_name, min_ver):
          self.skipTest(
            skip_reason(
              CAPABILITY, f"'{cap_name}' (min_version: {min_ver or 'any'})"
            )
          )

  def _verify_rules_apply(self) -> None:
    """Skip the test if the server's version states none of its rules.

    Only a test that cites rules with `spec_assert` can be skipped here, and
    only when the server's profile is known and version gating is enabled
    (`--version_gating=off` or `FLAGS_version_gating=off` turns it off). The
    skip reason starts with the not-applicable prefix, so the runner records
    it apart from other skips. A catalog that can't be loaded is logged once,
    not fatal: the marker check reports it when asked.
    """
    if not _version_gating_enabled():
      return
    marker = spec_marker(self)
    if marker is None or self.server_profile is None:
      return
    catalog = _catalog()
    if catalog is None:
      return
    result = applicability(marker, catalog, self.server_profile)
    if not result.applies:
      self.skipTest(result.skip_reason)

  def advertised_release(self, *capabilities: str) -> str | None:
    """Return the version the server advertises for the capabilities.

    The version of the first of them it offers, else its profile's own;
    None when it advertises none, or when its profile is not known.
    """
    if self.server_profile is None:
      return None
    return advertised_version(self.server_profile, capabilities)

  def server_implements(self, release: str, *capabilities: str) -> bool:
    """Return whether the server implements a release, or a later one.

    For behavior a release introduced on a page the catalog doesn't cover,
    where no rule carries the version and `spec_assert` can't decide. The
    version compared is the one the server advertises for the first of the
    capabilities it offers, else its profile's own. A server that advertises
    no version, or one that isn't a release date, is taken to implement the
    current specification, as `framework.versions` takes it.

    When the server's profile is not known, nothing is known to be
    implemented and the answer is False. That suits a caller that acts on
    True, such as one that skips for a credential only the newer release
    asks for. A test that doesn't apply to an older server must not skip on
    a bare False: it calls `skip_unless_server_implements`, which stands
    aside when the profile is not known or version gating is off, as the
    version check of `spec_assert` tests does.

    Args:
      release: A release date, such as "2026-08-25".
      *capabilities: The capabilities the behavior belongs to.

    Returns:
      True when the server's version is `release` or later; False when it
      is earlier, or when the server's profile is not known.

    """
    if self.server_profile is None:
      return False
    advertised = self.advertised_release(*capabilities)
    if not advertised or not VERSION_RE.match(advertised):
      return True
    return advertised >= release

  def _start_agent_server(self) -> None:
    agent_port = FLAGS.mock_agent_port if FLAGS.is_parsed() else 8285
    webhook_port = FLAGS.mock_webhook_port if FLAGS.is_parsed() else 8284
    signing_keys = (
      [self.signing_key.jwk] if self.signing_key is not None else None
    )
    self.agent_server = self.AGENT_SERVER_CLASS(
      port=agent_port,
      webhook_port=webhook_port,
      ucp_version=self.ucp_version,
      webhook_base_url=flag_value("webhook_base_url"),
      signing_keys=signing_keys,
    )
    self.agent_server.start()
    self.addCleanup(self.agent_server.stop)

  # Skips that say why. Each category is counted by the runner's summary and
  # the coverage report; see `framework.outcomes`.

  def skip_no_trigger(self, needed: str) -> NoReturn:
    """Skip because the fixtures declare no trigger for what the test needs.

    Args:
      needed: What the test needs the fixtures to declare, such as "a known
        customer with two stored addresses".

    """
    self.skipTest(skip_reason(NO_TRIGGER, needed))

  def skip_environment(self, why: str) -> NoReturn:
    """Skip because of the run's own settings or surroundings.

    Args:
      why: What stops the test, and how to lift it, such as a server that
        can't reach this machine's localhost.

    """
    self.skipTest(skip_reason(ENVIRONMENT, why))

  def skip_not_exercised(self, what: str) -> NoReturn:
    """Skip because the server's responses gave the test nothing to check.

    For a rule that applies only when the server uses an optional feature,
    or only to data the responses didn't carry.

    Args:
      what: What the responses lacked, such as "the server emits no
        discount allocations[]".

    """
    self.skipTest(skip_reason(NOT_EXERCISED, what))

  def skip_not_applicable(self, why: str) -> NoReturn:
    """Skip because the server's version doesn't state what the test checks.

    A `spec_assert` test is skipped this way before it starts, from the
    rules it cites. This is for a test of a rule on a page the catalog
    doesn't cover, which has to decide for itself (see
    `skip_unless_server_implements`). The runner records it as not
    applicable, an outcome that never counts against the server.

    Args:
      why: The version the server implements and what it doesn't state,
        such as "the server implements 2026-04-08, which doesn't state the
        rule (introduced in 2026-08-25)".

    """
    self.skipTest(f"{NOT_APPLICABLE_PREFIX} {why}")

  def skip_unless_server_implements(
    self, release: str, *capabilities: str, what: str
  ) -> None:
    """Skip as not applicable if the server's version predates a release.

    The version check of a test whose rule is on a page the catalog doesn't
    cover: no rule carries the release that introduced it, so the test
    names the release. Like the check `spec_assert` tests get before they
    start (`_verify_rules_apply`), it stands aside when version gating is
    off (`--version_gating=off` or `FLAGS_version_gating=off`) or the
    server's profile is not known, and the test runs.

    Call it before anything else that can skip the test, `require_trigger`
    included, so that a server the rule doesn't bind is recorded as not
    applicable whatever its fixtures declare.

    Args:
      release: The release that introduced the rule, such as "2026-08-25".
      *capabilities: The capabilities the rule belongs to (see
        `server_implements`).
      what: What the release introduced, worded to follow "which doesn't
        state", such as "that stored user state needs a user-authenticated
        request".

    """
    if not _version_gating_enabled() or self.server_profile is None:
      return
    if self.server_implements(release, *capabilities):
      return
    self.skip_not_applicable(
      f"the server implements {self.advertised_release(*capabilities)}, "
      f"which doesn't state {what} (introduced in {release})"
    )

  def skip_if_server_implements(
    self, release: str, *capabilities: str, what: str
  ) -> None:
    """Skip as not applicable if the server implements a release or later.

    The upper-bound twin of `skip_unless_server_implements`, for a check
    that a later release made impossible or undefined. It stands aside the
    same way: with version gating off, or when the server's profile is not
    known, the test runs.

    Args:
      release: The first release the check no longer applies to, such as
        "2026-08-25".
      *capabilities: The capabilities the check belongs to (see
        `server_implements`).
      what: What the release changed, worded to follow "where", such as
        "every dev.ucp.* entry carries the profile's ucp.version".

    """
    if not _version_gating_enabled() or self.server_profile is None:
      return
    if not self.server_implements(release, *capabilities):
      return
    self.skip_not_applicable(
      f"the server implements {self.advertised_release(*capabilities)}, "
      f"where {what} (from {release})"
    )

  def reached_over_local_http(self) -> bool:
    """Return whether the server under test is on this machine, in plaintext.

    Such a server is reached over `http://localhost` by the run's own
    arrangement. What it then cannot show, such as an `https://` URL built
    from its own address, is a limit of the environment, not its failure.
    """
    base_url = getattr(self, "base_url", None)
    return isinstance(base_url, str) and is_local_http_url(base_url)

  def skip_unless_webhooks_reachable(self) -> None:
    """Skip if the server can't reach the mock webhook server.

    A server on another machine can't deliver to this machine's localhost,
    so its webhook tests need --webhook_base_url: a public address, such as
    a tunnel, that reaches the mock webhook server.
    """
    if not is_local_url(self.base_url) and not flag_value("webhook_base_url"):
      self.skip_environment(
        "the server is not on this machine, so it cannot deliver webhooks to "
        "localhost: pass --webhook_base_url with a public address, such as a "
        "tunnel, that reaches the mock webhook server's port"
      )

  def _transport_headers(
    self,
    *,
    idempotency_key: str | None = None,
    request_id: str | None = None,
    custom_profile_url: str | None = None,
  ) -> dict[str, str]:
    """Return the base transport headers before any user headers are merged."""
    profile_url = custom_profile_url or agent_profile_url()
    return {
      "UCP-Agent": f'profile="{profile_url}"',
      "idempotency-key": idempotency_key or str(uuid.uuid4()),
      "request-id": request_id or str(uuid.uuid4()),
      "Content-Type": "application/json",
    }

  def get_headers(
    self,
    idempotency_key: str | None = None,
    request_id: str | None = None,
    custom_profile_url: str | None = None,
  ) -> dict[str, str]:
    """Generate standard UCP transport headers.

    If `self.user_headers` is set, those headers are merged last and replace
    any existing header of the same name regardless of case.
    """
    headers = self._transport_headers(
      idempotency_key=idempotency_key,
      request_id=request_id,
      custom_profile_url=custom_profile_url,
    )
    if self.user_headers:
      headers = merged_headers(headers, self.user_headers)
    return headers

  def credential_free_headers(self) -> dict[str, str]:
    """Return the transport headers with every credential left out.

    What remains names the platform (UCP-Agent) and the request
    (Idempotency-Key, Request-Id, Content-Type); nothing authenticates it,
    neither the platform nor a user the test acts for. Built from the base
    transport headers directly so any default header overridden by
    `self.user_headers` is restored rather than stripped.
    """
    dropped = {
      "request-signature",
      "signature",
      "signature-input",
      "authorization",
      "x-api-key",
    }
    return {
      name: value
      for name, value in self._transport_headers().items()
      if name.lower() not in dropped
    }

  def assert_response_status(
    self, response: httpx.Response, expected_code: int | list[int]
  ) -> None:
    """Verify that an HTTP response has the expected status code."""
    expected = (
      [expected_code] if isinstance(expected_code, int) else expected_code
    )
    body = f". Response: {response.text}" if self.include_http_bodies else ""
    self.assertIn(
      response.status_code,
      expected,
      msg=(
        f"Expected status {expected}, got {response.status_code} for"
        f" {response.request.method} {response.request.url}{body}"
      ),
    )
