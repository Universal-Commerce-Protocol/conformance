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

"""Unit tests for framework.transport and BaseIntegrationTest TLS checks."""

import ssl
import unittest
from unittest import mock

from framework import transport
from framework.base_test import BaseIntegrationTest
from shopping.cart import cart_test
from shopping.checkout import protocol_test
from shopping.order import order_test


class LocalUrlTest(unittest.TestCase):
  """`is_local_url` recognizes loopback and local addresses."""

  def test_local_addresses(self) -> None:
    """Loopback IPs, localhost variants, and 0.0.0.0 are local."""
    for url in (
      "http://localhost:8182/.well-known/ucp",
      "http://localhost./api",
      "http://shop.localhost:8182/api",
      "http://127.0.0.1:8182/api",
      "http://127.0.0.2:8182/api",
      "http://[::1]:8182/api",
      "http://[0:0:0:0:0:0:0:1]:8182/api",
      "http://0.0.0.0:8182/api",
    ):
      with self.subTest(url=url):
        self.assertTrue(transport.is_local_url(url))

  def test_non_local_and_invalid_addresses(self) -> None:
    """Deployed hosts and malformed URLs are not local."""
    for url in (
      "http://shop.example/.well-known/ucp",
      "http://localhost.example.com/api",
      "https://192.0.2.1/api",
      "/relative/path",
      "http://[::1/bad",
      "",
    ):
      with self.subTest(url=url):
        self.assertFalse(transport.is_local_url(url))


class ProbeTlsTest(unittest.TestCase):
  """`probe_tls` verifies TLS 1.3 handshake and TLS <= 1.2 refusal."""

  def test_tls_1_3_only_passes(self) -> None:
    """Completing TLS 1.3 and refusing TLS <= 1.2 reports minimum_is_1_3."""
    with mock.patch.object(
      transport,
      "_handshake",
      side_effect=["TLSv1.3", ssl.SSLError("protocol version")],
    ) as handshake:
      result = transport.probe_tls("shop.example", 443, timeout=5.0)
    self.assertTrue(result.minimum_is_1_3)
    self.assertEqual(handshake.call_count, 2)
    self.assertEqual(
      handshake.call_args_list[0].args,
      (
        "shop.example",
        443,
        ssl.TLSVersion.TLSv1_3,
        ssl.TLSVersion.TLSv1_3,
        5.0,
      ),
    )
    self.assertEqual(
      handshake.call_args_list[1].args,
      (
        "shop.example",
        443,
        ssl.TLSVersion.MINIMUM_SUPPORTED,
        ssl.TLSVersion.TLSv1_2,
        5.0,
      ),
    )

  def test_tls_1_2_accepted_fails(self) -> None:
    """Negotiating TLS 1.2 fails the minimum check."""
    with mock.patch.object(
      transport, "_handshake", side_effect=["TLSv1.3", "TLSv1.2"]
    ):
      result = transport.probe_tls("shop.example")
    self.assertTrue(result.tls13)
    self.assertFalse(result.tls12_refused)
    self.assertFalse(result.minimum_is_1_3)
    self.assertIn("TLSv1.2", result.tls12_detail)

  def test_connection_drop_on_tls_1_2_counts_as_refused(self) -> None:
    """Dropping the socket on an older ClientHello counts as refused."""
    with mock.patch.object(
      transport,
      "_handshake",
      side_effect=["TLSv1.3", ConnectionResetError("reset")],
    ):
      result = transport.probe_tls("shop.example")
    self.assertTrue(result.minimum_is_1_3)
    self.assertIn("connection failed", result.tls12_detail)

  def test_tls_1_3_failure_skips_second_probe(self) -> None:
    """When TLS 1.3 fails, probe_tls does not run a second handshake."""
    with mock.patch.object(
      transport, "_handshake", side_effect=OSError("unreachable")
    ) as handshake:
      result = transport.probe_tls("shop.example")
    self.assertFalse(result.tls13)
    self.assertFalse(result.tls12_refused)
    self.assertFalse(result.minimum_is_1_3)
    self.assertEqual(handshake.call_count, 1)


class Host(unittest.TestCase):
  """A stand-in test for calling `assert_tls_minimum_1_3` unbound."""

  def skip_environment(self, why: str) -> None:
    """Mirror BaseIntegrationTest.skip_environment."""
    raise unittest.SkipTest(f"environment: {why}")


def _probe(tls13: bool, tls12_refused: bool) -> transport.TlsProbe:
  """Build a probe result."""
  return transport.TlsProbe(
    "shop.example", 443, tls13, "detail", tls12_refused, "detail"
  )


class AssertTlsMinimum13Test(unittest.TestCase):
  """`assert_tls_minimum_1_3`: skip, fail, or pass by scheme and probe."""

  def check(self, urls: list[str]) -> None:
    """Run the assertion unbound against a fresh host case."""
    BaseIntegrationTest.assert_tls_minimum_1_3(Host(), urls)

  def test_plaintext_on_a_local_address_skips(self) -> None:
    """A local http:// endpoint is an environment limit."""
    with self.assertRaises(unittest.SkipTest) as caught:
      self.check(["http://localhost:8182/.well-known/ucp"])
    self.assertIn("serve the server over HTTPS", str(caught.exception))

  def test_plaintext_elsewhere_fails(self) -> None:
    """A deployed http:// endpoint fails the rule."""
    with self.assertRaises(AssertionError) as caught:
      self.check(["http://shop.example/.well-known/ucp"])
    self.assertIn("not served over HTTPS", str(caught.exception))

  def test_local_plaintext_does_not_mask_non_local_plaintext(self) -> None:
    """A non-local http:// URL still fails even alongside localhost."""
    with self.assertRaises(AssertionError) as caught:
      self.check(
        [
          "http://localhost:8182/.well-known/ucp",
          "http://shop.example/carts",
        ]
      )
    self.assertIn("not served over HTTPS", str(caught.exception))

  def test_malformed_or_hostless_urls_fail(self) -> None:
    """Invalid port or hostless https URL fails cleanly."""
    for bad in ("https://shop.example:badport/api", "https:///missing-host"):
      with self.subTest(url=bad), self.assertRaises(AssertionError):
        self.check([bad])

  def test_tls_1_3_only_passes_and_probes_each_host_once(self) -> None:
    """Two URLs on one host mean one probe; case/trailing dot normalized."""
    with mock.patch.object(
      transport, "probe_tls", return_value=_probe(True, True)
    ) as probed:
      self.check(
        [
          "HTTPS://Shop.Example/.well-known/ucp",
          "https://shop.example./api",
        ]
      )
    probed.assert_called_once_with("shop.example", 443)

  def test_accepting_tls_1_2_fails(self) -> None:
    """A host that still negotiates TLS 1.2 does not meet the minimum."""
    with (
      mock.patch.object(
        transport, "probe_tls", return_value=_probe(True, False)
      ),
      self.assertRaises(AssertionError) as caught,
    ):
      self.check(["https://shop.example/api"])
    self.assertIn("still accepts TLS 1.2", str(caught.exception))

  def test_no_tls_1_3_fails(self) -> None:
    """A host without TLS 1.3 fails before the 1.2 question."""
    with (
      mock.patch.object(
        transport, "probe_tls", return_value=_probe(False, False)
      ),
      self.assertRaises(AssertionError) as caught,
    ):
      self.check(["https://shop.example:8443/api"])
    self.assertIn(
      "does not complete a TLS 1.3 handshake", str(caught.exception)
    )
    self.assertIn("shop.example:8443", str(caught.exception))


class SuiteTlsMethodsTest(unittest.TestCase):
  """Cart, Checkout, and Order TLS tests pass their profile and endpoint."""

  def test_each_capability_test_checks_discovery_and_endpoint(self) -> None:
    """Each suite test passes discovery_url and its REST path to probe_tls."""
    cases = (
      (cart_test.CartTest, "/carts"),
      (protocol_test.ShoppingProtocolTest, "/checkout-sessions"),
      (order_test.OrderTest, "/orders"),
    )
    for cls, suffix in cases:
      with self.subTest(cls=cls.__name__):
        case = cls("test_endpoints_are_served_over_tls_1_3")
        case.discovery_url = "https://shop.example/.well-known/ucp"
        case._shopping_service_endpoint = "https://api.shop.example/ucp/v1"
        with mock.patch.object(
          transport, "probe_tls", return_value=_probe(True, True)
        ) as probed:
          case.test_endpoints_are_served_over_tls_1_3()
        self.assertEqual(
          [call.args for call in probed.call_args_list],
          [("shop.example", 443), ("api.shop.example", 443)],
        )
        self.assertEqual(
          case.get_shopping_url(suffix),
          f"https://api.shop.example/ucp/v1{suffix}",
        )


if __name__ == "__main__":
  unittest.main()
