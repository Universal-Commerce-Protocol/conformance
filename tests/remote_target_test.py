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

"""Tests for the options that point the suite at a server elsewhere."""

import asyncio
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from absl.testing import flagsaver
from framework.agent_profile_server import AgentProfileServer
from framework.base_test import (
  agent_profile_url,
  flag_value,
  is_local_url,
  unsupported_checkout_profile_url,
  unsupported_version_profile_url,
)
from framework.discovery import UcpProfile, resolve_discovery_url
from framework.outcomes import ENVIRONMENT, skip_category
import httpx
import runner
from shopping.base import (
  DEFAULT_SHOPPING_FIXTURES,
  DynamicFixtureContext,
  fixture_paths,
  shopping_rest_endpoint,
)
from shopping.checkout import protocol_test
from ucp_sdk.models.schemas.ucp import PlatformSchema


def run_main(
  *argv: str,
  names: tuple[str, ...] = (),
  dry_run: bool = True,
  default_input: str | None = None,
  probes: tuple[type[unittest.TestCase], ...] = (),
) -> dict:
  """Run the runner with the discovery fetch failing.

  By default it runs one trivial test. A dry run lists the test and returns
  before contacting the server; a real run fetches the discovery profile
  first. The test falls back to `default_input` as a vertical's tests do.
  Flags and environment variables are restored afterwards.

  With `probes`, the runner loads and filters those test classes itself, as
  the specifier `probes` (pass `--suite=probes`), instead of being handed
  the one trivial test. Any other specifier is loaded as usual.

  Returns:
    The exit code, the output, the mock that stood in for the discovery
    fetch, what the tests would read for each of the named flags and the
    mock that wraps the loading of each specifier (`load`, called only with
    `probes`).

  """

  class Probe(unittest.TestCase):
    """A test that needs no server, so the runner has something to run.

    Defined here, not at module level, so that pytest does not collect it
    as a test of its own.
    """

    default_conformance_input = default_input

    def test_nothing(self):
      """Pass."""

  real_load_specifier = runner._load_specifier

  def load_specifier(loader, spec):
    if spec == "probes":
      return unittest.TestSuite(
        loader.loadTestsFromTestCase(probe) for probe in probes
      )
    return real_load_specifier(loader, spec)

  out = io.StringIO()
  fetch = mock.Mock(side_effect=OSError("offline"))
  suite = unittest.TestSuite([Probe("test_nothing")])
  load = mock.Mock(side_effect=load_specifier)
  loading = (
    mock.patch.object(runner, "_load_specifier", load)
    if probes
    else mock.patch.object(runner, "_load_tests", return_value=(suite, []))
  )
  with (
    flagsaver.flagsaver(),
    mock.patch.dict(os.environ),
    mock.patch.object(runner, "fetch_server_profile", fetch),
    loading,
    contextlib.redirect_stdout(out),
    contextlib.redirect_stderr(out),
  ):
    code = runner.main([*(["--dry-run"] if dry_run else []), *argv])
    seen = {name: flag_value(name) for name in names}
  return {
    "code": code,
    "output": out.getvalue(),
    "fetch": fetch,
    "load": load,
    **seen,
  }


def mixed_probes() -> tuple[type[unittest.TestCase], ...]:
  """Return a test without a bundled input and one with it.

  They stand for the core tests and the shopping tests. Defined in a
  function, not at module level, so that pytest does not collect them.
  """

  class CoreProbe(unittest.TestCase):
    """A test with no bundled input, as the core tests are."""

    default_conformance_input = None

    def test_runs(self):
      """Pass."""

  class ShopProbe(unittest.TestCase):
    """A test with a bundled input, as the shopping tests have."""

    default_conformance_input = (
      f"{DEFAULT_SHOPPING_FIXTURES}/conformance_input.json"
    )

    def test_runs(self):
      """Pass."""

  return CoreProbe, ShopProbe


class DiscoveryUrlTest(unittest.TestCase):
  """Tests for finding the server's discovery profile."""

  def test_default(self):
    """Test that the profile is at /.well-known/ucp by default."""
    self.assertEqual(
      resolve_discovery_url("http://localhost:8182/"),
      "http://localhost:8182/.well-known/ucp",
    )

  def test_full_url(self):
    """Test that a full URL is used as it is."""
    self.assertEqual(
      resolve_discovery_url(
        "https://shop.example", "https://profiles.example/ucp.json"
      ),
      "https://profiles.example/ucp.json",
    )

  def test_path(self):
    """Test that a path is taken on the server."""
    self.assertEqual(
      resolve_discovery_url("https://shop.example/", "/.well-known/ucp/v2"),
      "https://shop.example/.well-known/ucp/v2",
    )

  def test_runner_fetches_the_profile_from_the_option(self):
    """Test that the runner fetches, names and passes on the profile URL."""
    run = run_main(
      "--server_url=https://shop.example",
      "--discovery_url=/.well-known/ucp/v2",
      names=("discovery_url",),
      dry_run=False,
    )
    url = "https://shop.example/.well-known/ucp/v2"
    self.assertEqual(run["code"], 0, run["output"])
    run["fetch"].assert_called_once_with(
      "https://shop.example", discovery_url=url
    )
    self.assertIn(f"Discovery Profile: {url}\n", run["output"])
    self.assertIn(f"Warning: Failed to fetch {url}: offline", run["output"])
    self.assertEqual(run["discovery_url"], "/.well-known/ucp/v2")

  def test_runner_default(self):
    """Test that without the option the runner uses /.well-known/ucp."""
    run = run_main("--server_url=https://shop.example", dry_run=False)
    url = "https://shop.example/.well-known/ucp"
    run["fetch"].assert_called_once_with(
      "https://shop.example", discovery_url=url
    )
    self.assertNotIn("Discovery Profile:", run["output"])
    self.assertIn(f"Warning: Failed to fetch {url}: offline", run["output"])


class ShoppingEndpointTest(unittest.TestCase):
  """Tests for finding the shopping service's REST endpoint."""

  def test_rest_entry_listed_second(self):
    """Test that the REST entry is found after another transport's."""
    profile = {
      "ucp": {
        "services": {
          "dev.ucp.shopping": [
            {"transport": "mcp", "endpoint": "https://shop.example/mcp"},
            {"transport": "rest", "endpoint": "https://shop.example/api"},
          ]
        }
      }
    }
    self.assertEqual(
      shopping_rest_endpoint(profile), "https://shop.example/api"
    )

  def test_single_entry(self):
    """Test an entry given on its own rather than in a list."""
    profile = {
      "services": {
        "dev.ucp.shopping": {
          "transport": "rest",
          "endpoint": "https://shop.example/api",
        }
      }
    }
    self.assertEqual(
      shopping_rest_endpoint(profile), "https://shop.example/api"
    )

  def test_no_rest_entry(self):
    """Test that a service with no REST entry is an error."""
    profile = {
      "services": {
        "dev.ucp.shopping": [
          {"transport": "mcp", "endpoint": "https://shop.example/mcp"}
        ]
      }
    }
    with self.assertRaisesRegex(RuntimeError, "endpoint not found"):
      shopping_rest_endpoint(profile)

  def test_no_shopping_service(self):
    """Test that a profile with no shopping service is an error."""
    with self.assertRaisesRegex(RuntimeError, "service not found"):
      shopping_rest_endpoint({"services": {}})


class FlagValueTest(unittest.TestCase):
  """Tests for reading a flag or its environment variable."""

  def test_flag_comes_first(self):
    """Test that a set flag wins over the environment."""
    with (
      flagsaver.flagsaver(discovery_url="https://a.example/ucp"),
      mock.patch.dict(
        os.environ, {"FLAGS_discovery_url": "https://b.example/ucp"}
      ),
    ):
      self.assertEqual(flag_value("discovery_url"), "https://a.example/ucp")

  def test_environment(self):
    """Test that an unset flag falls back to the environment."""
    with (
      flagsaver.flagsaver(discovery_url=None),
      mock.patch.dict(
        os.environ, {"FLAGS_discovery_url": "https://b.example/ucp"}
      ),
    ):
      self.assertEqual(flag_value("discovery_url"), "https://b.example/ucp")

  def test_neither(self):
    """Test that a flag set nowhere has no value."""
    with flagsaver.flagsaver(discovery_url=None), mock.patch.dict(os.environ):
      os.environ.pop("FLAGS_discovery_url", None)
      self.assertIsNone(flag_value("discovery_url"))

  def test_undefined_flag(self):
    """Test that a flag nobody has defined yet is read from the environment."""
    with mock.patch.dict(os.environ, {"FLAGS_defined_later": "value"}):
      self.assertEqual(flag_value("defined_later"), "value")


def write_target(directory: str, data: object) -> None:
  """Write a target file into a folder."""
  (Path(directory) / runner.TARGET_FILE).write_text(
    json.dumps(data), encoding="utf-8"
  )


class TargetDirTest(unittest.TestCase):
  """Tests for reading a server's options from a target folder."""

  def test_load(self):
    """Test the options read, paths resolved and keys ignored."""
    with tempfile.TemporaryDirectory() as directory:
      write_target(
        directory,
        {
          "name": "a shop",
          "server_url": "https://shop.example",
          "discovery_url": "/.well-known/ucp/v2",
          "fixture_config": "fixtures.json",
          "test_data_dir": "/data",
          "webhook_base_url": "",
        },
      )
      target = runner.load_target(directory)
    self.assertEqual(
      target,
      {
        "server_url": "https://shop.example",
        "discovery_url": "/.well-known/ucp/v2",
        "fixture_config": f"{directory}/fixtures.json",
        "test_data_dir": "/data",
      },
    )

  def test_command_line_wins(self):
    """Test that options on the command line override the target's."""
    with tempfile.TemporaryDirectory() as directory:
      write_target(
        directory,
        {
          "server_url": "https://shop.example",
          "discovery_url": "/.well-known/ucp/v2",
        },
      )
      args = runner.parse_args(
        [f"--target_dir={directory}", "--server_url=http://localhost:9"]
      )
    self.assertEqual(args.server_url, "http://localhost:9")
    self.assertEqual(args.discovery_url, "/.well-known/ucp/v2")

  def test_server_url_defaults(self):
    """Test the server URL's fallbacks when no target gives one."""
    with mock.patch.dict(os.environ):
      os.environ.pop("SERVER_URL", None)
      os.environ.pop("UCP_SERVER_URL", None)
      self.assertEqual(
        runner.parse_args([]).server_url, runner.DEFAULT_SERVER_URL
      )
      os.environ["UCP_SERVER_URL"] = "https://env.example"
      self.assertEqual(runner.parse_args([]).server_url, "https://env.example")
      os.environ["SERVER_URL"] = "https://primary-env.example"
      self.assertEqual(
        runner.parse_args([]).server_url, "https://primary-env.example"
      )
      with tempfile.TemporaryDirectory() as directory:
        write_target(directory, {"server_url": "https://shop.example"})
        args = runner.parse_args([f"--target_dir={directory}"])
      self.assertEqual(args.server_url, "https://shop.example")

  def test_bad_targets(self):
    """Test that an unusable target file is a usage error."""
    with tempfile.TemporaryDirectory() as directory:
      cases = {
        "missing": (None, "no target.json in"),
        "not_json": ("{", "cannot read"),
        "list": ([], "is not a JSON object"),
        "number": ({"server_url": 8182}, "server_url is not a string"),
      }
      for name, (data, message) in cases.items():
        with self.subTest(name=name):
          folder = Path(directory) / name
          folder.mkdir()
          if isinstance(data, str):
            (folder / runner.TARGET_FILE).write_text(data, encoding="utf-8")
          elif data is not None:
            write_target(str(folder), data)
          err = io.StringIO()
          with (
            contextlib.redirect_stderr(err),
            self.assertRaises(SystemExit),
          ):
            runner.parse_args([f"--target_dir={folder}"])
          self.assertIn(message, err.getvalue())

  def test_runner_uses_the_target(self):
    """Test a run that takes its server and profile from a target."""
    with tempfile.TemporaryDirectory() as directory:
      write_target(
        directory,
        {
          "server_url": "https://shop.example",
          "discovery_url": "/.well-known/ucp/v2",
          "agent_profile_url": "https://agent.example/profiles/agent.json",
          "webhook_base_url": "https://hooks.example",
        },
      )
      run = run_main(
        f"--target_dir={directory}", names=("discovery_url",), dry_run=False
      )
    self.assertEqual(run["code"], 0, run["output"])
    self.assertIn("Target Server: https://shop.example\n", run["output"])
    self.assertIn(f"Target Folder: {directory}\n", run["output"])
    self.assertNotIn("Note:", run["output"])
    run["fetch"].assert_called_once_with(
      "https://shop.example",
      discovery_url="https://shop.example/.well-known/ucp/v2",
    )
    self.assertEqual(run["discovery_url"], "/.well-known/ucp/v2")


class PublicAddressTest(unittest.TestCase):
  """Tests for the addresses a server on another machine can reach."""

  def test_is_local_url(self):
    """Test which servers count as on this machine."""
    for url in (
      "http://localhost:8182",
      "http://127.0.0.1:8182",
      "http://[::1]:8182",
      "http://0.0.0.0:8182",
      "http://shop.localhost",
    ):
      with self.subTest(url=url):
        self.assertTrue(is_local_url(url))
    for url in ("https://shop.example", "http://192.168.1.20:8182"):
      with self.subTest(url=url):
        self.assertFalse(is_local_url(url))

  def test_profile_webhook_address(self):
    """Test that a webhook base URL replaces the localhost address."""
    template = {
      "webhook": "http://localhost:{webhook_port}/webhooks/test",
      "version": "{ucp_version}",
    }
    local = AgentProfileServer(
      port=0, webhook_port=8284, ucp_version="2026-04-08", profile_dict=template
    )
    public = AgentProfileServer(
      port=0,
      webhook_port=8284,
      ucp_version="2026-04-08",
      profile_dict=template,
      webhook_base_url="https://hooks.example/",
    )
    self.assertEqual(
      local.render_profile(),
      {
        "webhook": "http://localhost:8284/webhooks/test",
        "version": "2026-04-08",
      },
    )
    self.assertEqual(
      public.render_profile(),
      {
        "webhook": "https://hooks.example/webhooks/test",
        "version": "2026-04-08",
      },
    )

  def test_default_profile_template(self):
    """Test the repository's agent profile with a webhook base URL."""
    server = AgentProfileServer(
      port=0, webhook_port=8284, webhook_base_url="https://hooks.example"
    )
    text = json.dumps(server.render_profile())
    self.assertIn(
      "https://hooks.example/webhooks/partners/test_partner/events/order", text
    )
    self.assertNotIn("localhost", text)

  def test_default_profile_is_a_valid_platform_profile(self):
    """Test that the repository's agent profile is a valid platform profile.

    overview/index.md, Profile Structure: a platform profile needs
    `ucp.version`, `ucp.services` and `ucp.payment_handlers`, and the two
    registries MUST be present even when empty. A business that validates
    the profile a request names would refuse every request the suite sends
    otherwise.
    """
    server = AgentProfileServer(
      port=0, webhook_port=8284, ucp_version="2026-04-08"
    )
    ucp = server.render_profile()["ucp"]
    self.assertIsInstance(ucp["services"], dict)
    self.assertIsInstance(ucp["payment_handlers"], dict)
    PlatformSchema(**ucp)

  def test_only_the_loyalty_profile_negotiates_search_loyalty(self):
    """Do not opt other requests into receiving membership data."""
    loyalty = "dev.ucp.common.loyalty"

    async def fetch(server):
      async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server.app),
        base_url="http://testserver",
      ) as client:
        return await client.get("/profiles/agent-loyalty.json")

    for release, path in (
      ("2026-01-23", None),
      ("2026-04-08", "loyalty"),
      ("2026-08-25", "common/extensions/loyalty"),
    ):
      with self.subTest(release=release):
        server = AgentProfileServer(
          port=0, webhook_port=8284, ucp_version=release
        )
        ordinary = server.render_profile()["ucp"]["capabilities"]
        self.assertNotIn(loyalty, ordinary)
        response = asyncio.run(fetch(server))
        self.assertEqual(response.status_code, 200)
        ucp = response.json()["ucp"]
        if path is None:
          self.assertNotIn(loyalty, ucp["capabilities"])
          continue
        PlatformSchema(**ucp)
        (entry,) = ucp["capabilities"][loyalty]
        self.assertEqual(entry["version"], release)
        self.assertEqual(entry["extends"], ["dev.ucp.shopping.catalog.search"])
        self.assertEqual(
          entry["spec"].rstrip("/"),
          f"https://ucp.dev/{release}/specification/{path}",
        )

  def test_agent_profile_url(self):
    """Test the UCP-Agent profile URL, by default and when set."""
    with (
      flagsaver.flagsaver(agent_profile_url=None),
      mock.patch.dict(os.environ),
    ):
      os.environ.pop("FLAGS_agent_profile_url", None)
      self.assertRegex(
        agent_profile_url(), r"^http://localhost:\d+/profiles/agent\.json$"
      )
    with flagsaver.flagsaver(
      agent_profile_url="https://agent.example/profiles/agent.json"
    ):
      self.assertEqual(
        agent_profile_url(), "https://agent.example/profiles/agent.json"
      )

  def test_unsupported_version_profile(self):
    """Test the unsupported-version profile URL and rendered version."""
    server = AgentProfileServer(
      port=0, webhook_port=8284, ucp_version="2026-08-25"
    )
    compatible = server.render_profile()
    unsupported = server.render_profile(
      version=AgentProfileServer.UNSUPPORTED_VERSION
    )
    self.assertEqual(compatible["ucp"]["version"], "2026-08-25")
    self.assertEqual(
      unsupported["ucp"]["version"], AgentProfileServer.UNSUPPORTED_VERSION
    )
    PlatformSchema(**unsupported["ucp"])
    self.assertEqual(server.render_profile(version="")["ucp"]["version"], "")

    async def _fetch_profile():
      transport = httpx.ASGITransport(app=server.app)
      async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
      ) as client:
        return await client.get(
          AgentProfileServer.UNSUPPORTED_VERSION_PROFILE_PATH
        )

    response = asyncio.run(_fetch_profile())
    self.assertEqual(response.status_code, 200)
    served = response.json()
    self.assertEqual(
      served["ucp"]["version"], AgentProfileServer.UNSUPPORTED_VERSION
    )
    PlatformSchema(**served["ucp"])

    with (
      flagsaver.flagsaver(agent_profile_url=None),
      mock.patch.dict(os.environ),
    ):
      os.environ.pop("FLAGS_agent_profile_url", None)
      self.assertRegex(
        unsupported_version_profile_url() or "",
        r"^http://localhost:\d+/profiles/agent-unsupported-version\.json$",
      )
    with flagsaver.flagsaver(
      agent_profile_url="https://agent.example/profiles/agent.json"
    ):
      self.assertEqual(
        unsupported_version_profile_url(),
        "https://agent.example/profiles/agent-unsupported-version.json",
      )
    with flagsaver.flagsaver(
      agent_profile_url="https://agent.example/profiles/shopping-agent.json"
    ):
      self.assertEqual(
        unsupported_version_profile_url(),
        "https://agent.example/profiles/agent-unsupported-version.json",
      )
    for external in (
      "https://external.example/.well-known/ucp",
      "https://agent.example/profiles/agent.json?token=1",
      "https://agent.example/profiles/agent.json#frag",
    ):
      with (
        self.subTest(agent_profile_url=external),
        flagsaver.flagsaver(agent_profile_url=external),
      ):
        self.assertIsNone(unsupported_version_profile_url())

  def test_unsupported_checkout_profile(self):
    """Test the unsupported-checkout profile URL and rendered versions."""
    server = AgentProfileServer(
      port=0, webhook_port=8284, ucp_version="2026-04-08"
    )
    full = server.render_profile()["ucp"]["capabilities"]
    profile = server.render_unsupported_checkout_profile()
    ucp = profile["ucp"]
    self.assertEqual(ucp["version"], "2026-04-08")
    self.assertEqual(list(ucp["capabilities"]), list(full))
    for name, entries in ucp["capabilities"].items():
      expected = (
        AgentProfileServer.UNSUPPORTED_CHECKOUT_VERSION
        if name == "dev.ucp.shopping.checkout"
        else "2026-04-08"
      )
      for entry in entries:
        self.assertEqual(entry["version"], expected, name)
    PlatformSchema(**ucp)

    async def _fetch_profile():
      transport = httpx.ASGITransport(app=server.app)
      async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
      ) as client:
        return await client.get(
          AgentProfileServer.UNSUPPORTED_CHECKOUT_PROFILE_PATH
        )

    response = asyncio.run(_fetch_profile())
    self.assertEqual(response.status_code, 200)
    self.assertEqual(response.json(), profile)

    with flagsaver.flagsaver(
      agent_profile_url="https://agent.example/profiles/agent.json"
    ):
      self.assertEqual(
        unsupported_checkout_profile_url(),
        "https://agent.example/profiles/agent-unsupported-checkout.json",
      )
    with flagsaver.flagsaver(
      agent_profile_url="https://external.example/.well-known/ucp"
    ):
      self.assertIsNone(unsupported_checkout_profile_url())

  def test_runner_notes_for_a_remote_server(self):
    """Test the runner's notes about addresses a remote server lacks."""
    run = run_main("--server_url=https://shop.example")
    self.assertIn("needs --agent_profile_url", run["output"])
    self.assertIn("webhook tests will skip", run["output"])

  def test_runner_passes_the_addresses(self):
    """Test that the runner passes both addresses and makes no notes."""
    run = run_main(
      "--server_url=https://shop.example",
      "--agent_profile_url=https://agent.example/profiles/agent.json",
      "--webhook_base_url=https://hooks.example",
      names=("agent_profile_url", "webhook_base_url"),
    )
    self.assertNotIn("Note:", run["output"])
    self.assertEqual(
      run["agent_profile_url"], "https://agent.example/profiles/agent.json"
    )
    self.assertEqual(run["webhook_base_url"], "https://hooks.example")

  def test_runner_no_notes_for_a_local_server(self):
    """Test that a server on this machine needs no public addresses."""
    run = run_main("--server_url=http://localhost:8182")
    self.assertNotIn("Note:", run["output"])


_FIXTURE_FLAGS = (
  "conformance_input",
  "fixture_config",
  "test_data_dir",
)


@contextlib.contextmanager
def no_fixture_options():
  """Clear the fixture flags and their environment; restore them after."""
  with (
    flagsaver.flagsaver(**dict.fromkeys(_FIXTURE_FLAGS)),
    mock.patch.dict(os.environ),
  ):
    for name in _FIXTURE_FLAGS:
      os.environ.pop(f"FLAGS_{name}", None)
    yield


class FixturePathsTest(unittest.TestCase):
  """Tests for choosing the shopping tests' fixture files."""

  def test_defaults(self):
    """Test that the flower shop's files are used when nothing is set."""
    with no_fixture_options():
      paths = fixture_paths()
    self.assertEqual(
      paths,
      {
        "conformance_input": f"{DEFAULT_SHOPPING_FIXTURES}/"
        "conformance_input.json",
        "fixture_config": f"{DEFAULT_SHOPPING_FIXTURES}/test_fixtures.json",
        "data_dir": DEFAULT_SHOPPING_FIXTURES,
      },
    )

  def test_general_flags(self):
    """Test that the general flags are no longer shadowed by defaults."""
    with (
      no_fixture_options(),
      flagsaver.flagsaver(
        conformance_input="shop/input.json",
        fixture_config="shop/fixtures.json",
        test_data_dir="shop",
      ),
    ):
      paths = fixture_paths()
    self.assertEqual(
      paths,
      {
        "conformance_input": "shop/input.json",
        "fixture_config": "shop/fixtures.json",
        "data_dir": "shop",
      },
    )

  def test_environment(self):
    """Test the runner's environment variables, as pytest runs see them."""
    with no_fixture_options():
      os.environ["FLAGS_fixture_config"] = "shop/fixtures.json"  # noqa: SIM112
      os.environ["FLAGS_test_data_dir"] = "shop"  # noqa: SIM112
      paths = fixture_paths()
    self.assertEqual(paths["fixture_config"], "shop/fixtures.json")
    self.assertEqual(paths["data_dir"], "shop")

  def test_runner_passes_the_options(self):
    """Test that the runner's options reach the tests."""
    fixture = f"{DEFAULT_SHOPPING_FIXTURES}/test_fixtures.json"
    with no_fixture_options():
      run = run_main(
        f"--fixture_config={fixture}",
        f"--test_data_dir={DEFAULT_SHOPPING_FIXTURES}",
        names=("fixture_config", "test_data_dir"),
      )
    self.assertEqual(run["code"], 0, run["output"])
    self.assertEqual(run["fixture_config"], fixture)
    self.assertEqual(run["test_data_dir"], DEFAULT_SHOPPING_FIXTURES)

  def test_runner_gives_every_test_the_default_input(self):
    """Test that without --conformance_input every test reads the bundled one.

    The shopping tests fall back to it themselves; the core tests do not,
    and used to read no input at all.
    """
    default = f"{DEFAULT_SHOPPING_FIXTURES}/conformance_input.json"
    with no_fixture_options():
      run = run_main(names=("conformance_input",), default_input=default)
    self.assertEqual(run["code"], 0, run["output"])
    self.assertEqual(run["conformance_input"], default)

  def test_runner_gives_a_core_run_no_input(self):
    """Test that a run without a vertical's tests reads no bundled input.

    --suite=core is for servers without the shopping vertical, so it must
    not require the flower shop's capabilities.
    """
    with no_fixture_options():
      run = run_main(names=("conformance_input",))
    self.assertEqual(run["code"], 0, run["output"])
    self.assertIsNone(run["conformance_input"])

  def test_runner_filter_keeps_the_default_of_the_whole_suite(self):
    """Test that -k does not change the input a run reads.

    The default comes from the tests --suite selects, not from the ones
    --filter keeps. Here -k keeps only the test that has no bundled input,
    and the run still reads the one the other test in the suite has.
    """
    probes = mixed_probes()
    with no_fixture_options():
      whole = run_main(
        "--suite=probes", names=("conformance_input",), probes=probes
      )
      kept = run_main(
        "--suite=probes",
        "-k",
        "CoreProbe",
        names=("conformance_input",),
        probes=probes,
      )
    self.assertEqual(whole["code"], 0, whole["output"])
    self.assertEqual(kept["code"], 0, kept["output"])
    # -k kept only the test without a bundled input.
    self.assertIn("CoreProbe.test_runs", kept["output"])
    self.assertNotIn("ShopProbe", kept["output"])
    # The input is the one the whole suite has, with or without -k.
    self.assertEqual(
      whole["conformance_input"],
      f"{DEFAULT_SHOPPING_FIXTURES}/conformance_input.json",
    )
    self.assertEqual(kept["conformance_input"], whole["conformance_input"])

  def test_runner_loads_each_specifier_once_with_a_filter(self):
    """Test that -k filters the loaded suite instead of loading it again.

    A second load would also log every specifier that does not resolve a
    second time.
    """
    with no_fixture_options(), self.assertLogs(level="ERROR") as logs:
      run = run_main(
        "--suite=probes,no_such_module",
        "-k",
        "CoreProbe",
        probes=mixed_probes(),
      )
    self.assertEqual(run["code"], 1, run["output"])
    self.assertIn(
      "could not load test specifier(s): no_such_module", run["output"]
    )
    self.assertEqual(
      sorted(call.args[1] for call in run["load"].call_args_list),
      ["no_such_module", "probes"],
    )
    self.assertEqual(
      [record.getMessage() for record in logs.records],
      ["Unknown test specifier: no_such_module"],
    )

  def test_runner_keeps_a_given_input(self):
    """Test that a --conformance_input given on the command line wins."""
    given = f"{DEFAULT_SHOPPING_FIXTURES}/test_fixtures.json"
    with no_fixture_options():
      run = run_main(
        f"--conformance_input={given}",
        names=("conformance_input",),
        default_input=f"{DEFAULT_SHOPPING_FIXTURES}/conformance_input.json",
      )
    self.assertEqual(run["code"], 0, run["output"])
    self.assertEqual(run["conformance_input"], given)

  def test_runner_keeps_an_input_from_the_environment(self):
    """Test that FLAGS_conformance_input wins over the bundled input."""
    given = f"{DEFAULT_SHOPPING_FIXTURES}/test_fixtures.json"
    with no_fixture_options():
      os.environ["FLAGS_conformance_input"] = given  # noqa: SIM112
      run = run_main(
        names=("conformance_input",),
        default_input=f"{DEFAULT_SHOPPING_FIXTURES}/conformance_input.json",
      )
    self.assertEqual(run["code"], 0, run["output"])
    self.assertEqual(run["conformance_input"], given)

  def test_runner_stops_on_missing_paths(self):
    """Test that paths that name nothing stop the run before it starts."""
    with no_fixture_options():
      run = run_main(
        "--conformance_input=nowhere/input.json",
        f"--fixture_config={DEFAULT_SHOPPING_FIXTURES}",
        "--test_data_dir=nowhere",
      )
    self.assertEqual(run["code"], 1)
    for message in (
      "--conformance_input: no such file: nowhere/input.json",
      f"--fixture_config: no such file: {DEFAULT_SHOPPING_FIXTURES}",
      "--test_data_dir: no such directory: nowhere",
    ):
      self.assertIn(message, run["output"])
    run["fetch"].assert_not_called()


class VersionNegotiationTest(unittest.TestCase):
  """Offline tests for ShoppingProtocolTest.test_version_negotiation."""

  VERSION = "2026-04-08"
  ENDPOINT = "https://shop.example/ucp"
  DISCOVERY = {
    "ucp": {
      "version": VERSION,
      "services": {
        "dev.ucp.shopping": [
          {
            "version": VERSION,
            "transport": "rest",
            "endpoint": ENDPOINT,
          }
        ]
      },
    }
  }

  def _wired(
    self,
    *,
    compatible_response: httpx.Response | None = None,
    incompatible_response: httpx.Response | None = None,
  ):
    """Build a wired ShoppingProtocolTest backed by MockTransport."""
    requests: list[httpx.Request] = []

    def _handle(request: httpx.Request) -> httpx.Response:
      requests.append(request)
      if request.method == "GET":
        return httpx.Response(200, json=self.DISCOVERY)
      ucp_agent = request.headers.get("ucp-agent", "")
      if AgentProfileServer.UNSUPPORTED_VERSION_PROFILE_PATH in ucp_agent:
        return incompatible_response or httpx.Response(
          422,
          json={
            "code": "version_unsupported",
            "content": "Protocol version 2099-01-01 is not supported.",
          },
        )
      return compatible_response or httpx.Response(
        201,
        json={"ucp": {"version": self.VERSION}, "id": "chk_1"},
      )

    test = protocol_test.ShoppingProtocolTest("test_version_negotiation")
    test.base_url = "https://shop.example"
    test.discovery_url = "https://shop.example/.well-known/ucp"
    test.conformance_config = {"ucp_version": self.VERSION}
    test.fixture_ctx = DynamicFixtureContext({"test_fixtures": {}})
    test.client = httpx.Client(transport=httpx.MockTransport(_handle))
    return test, requests

  def test_accepts_conformant_version_unsupported_responses(self):
    """Test REST 422, UCP Error Response 422, and resourceless 200 error."""
    ucp_error_body = {
      "ucp": {"version": self.VERSION, "status": "error"},
      "messages": [
        {
          "type": "error",
          "code": "version_unsupported",
          "content": "Version 2099-01-01 is not supported.",
          "severity": "unrecoverable",
        }
      ],
    }
    cases = (
      (
        "rest_422",
        httpx.Response(
          422,
          json={
            "code": "version_unsupported",
            "content": "Protocol version 2099-01-01 is not supported.",
          },
        ),
      ),
      ("ucp_error_422", httpx.Response(422, json=ucp_error_body)),
      ("ucp_error_200", httpx.Response(200, json=ucp_error_body)),
    )
    for label, resp in cases:
      with self.subTest(case=label):
        test, requests = self._wired(incompatible_response=resp)
        with flagsaver.flagsaver(
          agent_profile_url="https://agent.example/profiles/agent.json"
        ):
          test.test_version_negotiation()
        posts = [r for r in requests if r.method == "POST"]
        self.assertEqual(len(posts), 2)
        self.assertNotIn("version=", posts[0].headers["ucp-agent"].lower())
        self.assertNotIn("version=", posts[1].headers["ucp-agent"].lower())
        self.assertIn(
          AgentProfileServer.UNSUPPORTED_VERSION_PROFILE_PATH,
          posts[1].headers["ucp-agent"],
        )

  def test_rejects_non_conformant_incompatible_version_responses(self):
    """Test that URL-echo 400/424, wrong codes, resource 200, and 500 fail."""
    cases = (
      (
        "url_echo_400",
        httpx.Response(
          400,
          json={
            "code": "invalid_profile_url",
            "content": "bad /profiles/agent-unsupported-version.json",
          },
        ),
        "HTTP 400",
      ),
      (
        "url_echo_424",
        httpx.Response(
          424,
          json={
            "code": "profile_unreachable",
            "content": (
              "could not fetch /profiles/agent-unsupported-version.json"
            ),
          },
        ),
        "HTTP 424",
      ),
      (
        "uppercase_code_422",
        httpx.Response(
          422,
          json={
            "ucp": {"version": self.VERSION, "status": "error"},
            "messages": [
              {
                "type": "error",
                "code": "VERSION_UNSUPPORTED",
                "content": "Version 2099-01-01 is not supported.",
                "severity": "unrecoverable",
              }
            ],
          },
        ),
        "version_unsupported",
      ),
      (
        "wrong_rest_code_422",
        httpx.Response(
          422,
          json={
            "code": "profile_malformed",
            "content": "profile version is invalid",
          },
        ),
        "version_unsupported",
      ),
      (
        "resource_bearing_200",
        httpx.Response(
          200,
          json={
            "id": "chk_2",
            "ucp": {"version": self.VERSION, "status": "error"},
            "messages": [
              {
                "type": "error",
                "code": "version_unsupported",
                "content": "Version 2099-01-01 is not supported.",
                "severity": "unrecoverable",
              }
            ],
          },
        ),
        "must not create or return a checkout resource",
      ),
      (
        "missing_error_status_200",
        httpx.Response(
          200,
          json={
            "ucp": {"version": self.VERSION},
            "messages": [
              {
                "type": "error",
                "code": "version_unsupported",
                "content": "Version 2099-01-01 is not supported.",
                "severity": "unrecoverable",
              }
            ],
          },
        ),
        "ucp.status 'error'",
      ),
      (
        "server_error_500",
        httpx.Response(500, json={"detail": "internal error"}),
        "HTTP 500",
      ),
    )
    for label, resp, expected_fragment in cases:
      with self.subTest(case=label):
        test, _ = self._wired(incompatible_response=resp)
        with (
          flagsaver.flagsaver(
            agent_profile_url="https://agent.example/profiles/agent.json"
          ),
          self.assertRaises(AssertionError) as raised,
        ):
          test.test_version_negotiation()
        self.assertIn(expected_fragment, str(raised.exception))

  def test_step_one_verifies_negotiated_version_echo(self):
    """Step 1 fails on mismatched ucp.version or ucp.status == 'error'."""
    for label, body, expected_fragment in (
      (
        "wrong_version",
        {"ucp": {"version": "2026-01-11"}, "id": "chk_1"},
        "negotiated protocol version",
      ),
      (
        "error_status",
        {"ucp": {"version": self.VERSION, "status": "error"}, "id": "chk_1"},
        "ucp.status 'error'",
      ),
    ):
      with self.subTest(case=label):
        test, _ = self._wired(
          compatible_response=httpx.Response(201, json=body)
        )
        with (
          flagsaver.flagsaver(
            agent_profile_url="https://agent.example/profiles/agent.json"
          ),
          self.assertRaises(AssertionError) as raised,
        ):
          test.test_version_negotiation()
        self.assertIn(expected_fragment, str(raised.exception))

  def test_skips_before_step_one_when_profile_is_external(self):
    """External --agent_profile_url skips before creating any checkout."""
    test, requests = self._wired()
    with (
      flagsaver.flagsaver(
        agent_profile_url="https://external.example/.well-known/ucp"
      ),
      self.assertRaises(unittest.SkipTest) as raised,
    ):
      test.test_version_negotiation()
    category, detail = skip_category(str(raised.exception))
    self.assertEqual(category, ENVIRONMENT)
    self.assertIn("--agent_profile_url", detail)
    self.assertEqual(requests, [])


class CapabilityIncompatibleTest(unittest.TestCase):
  """Offline tests for test_checkout_capability_incompatible."""

  VERSION = "2026-04-08"
  DISCOVERY = VersionNegotiationTest.DISCOVERY
  ERROR_BODY = {
    "ucp": {"version": VERSION, "status": "error", "capabilities": {}},
    "messages": [
      {
        "type": "error",
        "code": "capabilities_incompatible",
        "content": "No compatible capabilities in the intersection",
        "severity": "unrecoverable",
      }
    ],
  }

  def _wired(self, response: httpx.Response, server_version: str | None):
    """Build a wired ShoppingProtocolTest backed by MockTransport."""
    requests: list[httpx.Request] = []

    def _handle(request: httpx.Request) -> httpx.Response:
      requests.append(request)
      if request.method == "GET":
        return httpx.Response(200, json=self.DISCOVERY)
      return response

    test = protocol_test.ShoppingProtocolTest(
      "test_checkout_capability_incompatible"
    )
    test.base_url = "https://shop.example"
    test.discovery_url = "https://shop.example/.well-known/ucp"
    test.conformance_config = {"ucp_version": self.VERSION}
    test.fixture_ctx = DynamicFixtureContext({"test_fixtures": {}})
    test.client = httpx.Client(transport=httpx.MockTransport(_handle))
    test._shopping_service_endpoint = None
    test.server_profile = (
      UcpProfile(
        {
          "ucp": {
            "version": server_version,
            "capabilities": {
              "dev.ucp.shopping.checkout": [{"version": server_version}]
            },
          }
        }
      )
      if server_version
      else None
    )
    return test, requests

  def _run(self, response: httpx.Response, server_version="2026-04-08"):
    """Run the test against one canned checkout response."""
    test, requests = self._wired(response, server_version)
    with flagsaver.flagsaver(
      agent_profile_url="https://agent.example/profiles/agent.json"
    ):
      test.test_checkout_capability_incompatible()
    return requests

  def test_accepts_a_resourceless_capabilities_incompatible(self):
    """Test that a 200 UCP Error Response passes and names the profile."""
    requests = self._run(httpx.Response(200, json=self.ERROR_BODY))
    posts = [r for r in requests if r.method == "POST"]
    self.assertEqual(len(posts), 1)
    self.assertIn(
      AgentProfileServer.UNSUPPORTED_CHECKOUT_PROFILE_PATH,
      posts[0].headers["ucp-agent"],
    )

  def test_rejects_non_conformant_responses(self):
    """Test that 201, a checkout id, no error status or a wrong code fail."""
    with_id = {**self.ERROR_BODY, "id": "chk_1"}
    no_status = {**self.ERROR_BODY, "ucp": {"version": self.VERSION}}
    wrong_code = {
      **self.ERROR_BODY,
      "messages": [
        {**self.ERROR_BODY["messages"][0], "code": "version_unsupported"}
      ],
    }
    cases = (
      (
        "created_201",
        httpx.Response(
          201, json={"ucp": {"version": self.VERSION}, "id": "chk_1"}
        ),
        "got 201",
      ),
      ("checkout_id", httpx.Response(200, json=with_id), "must not create"),
      (
        "no_error_status",
        httpx.Response(200, json=no_status),
        "ucp.status 'error'",
      ),
      ("non_dict_ucp", httpx.Response(200, json={"ucp": "x"}), "ucp envelope"),
      (
        "wrong_code",
        httpx.Response(200, json=wrong_code),
        "with code 'capabilities_incompatible'",
      ),
      ("not_json", httpx.Response(200, text="ok"), "JSON object"),
    )
    for label, resp, expected_fragment in cases:
      with self.subTest(case=label):
        with self.assertRaises(AssertionError) as raised:
          self._run(resp)
        self.assertIn(expected_fragment, str(raised.exception))

  def test_gates_to_2026_04_08_semantics(self):
    """Test not-applicable skips before 2026-04-08 and from 2026-08-25."""
    for version, fragment in (
      ("2026-01-23", "introduced in 2026-04-08"),
      ("2026-08-25", "from 2026-08-25"),
    ):
      with self.subTest(version=version):
        test, requests = self._wired(
          httpx.Response(200, json=self.ERROR_BODY), version
        )
        with (
          flagsaver.flagsaver(
            agent_profile_url="https://agent.example/profiles/agent.json"
          ),
          self.assertRaises(unittest.SkipTest) as raised,
        ):
          test.test_checkout_capability_incompatible()
        self.assertIn(fragment, str(raised.exception))
        self.assertEqual(requests, [])

  def test_skips_when_profile_is_external(self):
    """Test that an external --agent_profile_url skips before any request."""
    test, requests = self._wired(
      httpx.Response(200, json=self.ERROR_BODY), "2026-04-08"
    )
    with (
      flagsaver.flagsaver(
        agent_profile_url="https://external.example/.well-known/ucp"
      ),
      self.assertRaises(unittest.SkipTest) as raised,
    ):
      test.test_checkout_capability_incompatible()
    category, detail = skip_category(str(raised.exception))
    self.assertEqual(category, ENVIRONMENT)
    self.assertIn("--agent_profile_url", detail)
    self.assertEqual(requests, [])


if __name__ == "__main__":
  unittest.main()
