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

"""Conformance test for the HTTPS resource URLs of a checkout.

ucp#1176 moved the resource URL fields of the schemas to
`common/types/https_url.json`, an absolute HTTPS URL. `continue_url` already
had that rule in prose and is checked elsewhere, so this test looks at the
other URLs a business returns on a checkout.
"""

from typing import Any

from absl.testing import absltest
from framework.base_test import flag_value
from framework.decorators import (
  VERSION_RE,
  outside_catalog,
  requires_capability,
)
from shopping.base import (
  ShoppingIntegrationTestBase,
  absolute_https_url_problems,
)

_CHECKOUT = "dev.ucp.shopping.checkout"


def resource_urls(body: dict[str, Any]) -> list[tuple[str, Any]]:
  """Return each (path, value) of an https_url field a checkout carries."""
  found = [
    (f"links[{i}].url", link.get("url"))
    for i, link in enumerate(body.get("links") or [])
  ] + [
    (f"line_items[{i}].item.image_url", line["item"].get("image_url"))
    for i, line in enumerate(body.get("line_items") or [])
  ]
  found += [
    (f"policies[{i}].url", policy.get("url"))
    for i, policy in enumerate(body.get("policies") or [])
  ]
  for i, message in enumerate(body.get("messages") or []):
    found += [
      (f"messages[{i}].{k}", message.get(k)) for k in ("url", "image_url")
    ]
  found.append(
    ("order.permalink_url", (body.get("order") or {}).get("permalink_url"))
  )
  return [(path, url) for path, url in found if url is not None]


@requires_capability(_CHECKOUT)
class HttpsUrlsTest(ShoppingIntegrationTestBase):
  """Tests that a checkout's resource URLs are absolute HTTPS URLs.

  Validated Paths:
  - POST /checkout-sessions
  - POST /checkout-sessions/{id}/complete
  """

  @outside_catalog(
    "common/types/https_url.json (added by ucp#1176, after the catalog's "
    "commit): links[].url, item.image_url, policies[].url, the warning "
    "message url and image_url, and order.permalink_url are absolute HTTPS "
    "URLs"
  )
  def test_resource_urls_use_https(self) -> None:
    """Test that the URLs a checkout carries are absolute HTTPS URLs.

    Given a checkout created and then completed,
    When either response carries a link, an item image, a policy URL, a
    message URL or an order permalink,
    Then every one of them is an absolute HTTPS URL.
    """
    self._skip_unless_stated()
    created = self.create_checkout_session(
      buyer=self.DEFAULT_BUYER, select_fulfillment=False
    )
    # Judged before completing: the completion helper parses the checkout.
    let_by = self._judge("Create Checkout", created)
    completed = self.complete_checkout_session(created["id"])
    let_by += self._judge("Complete Checkout", completed)
    if not resource_urls(created) + resource_urls(completed):
      self.skip_not_exercised("no checkout response carried a resource URL")
    if let_by:
      self.skip_environment(
        f"the server is reached over plain HTTP on this machine "
        f"({self.base_url}) and builds URLs from that address "
        f"({let_by[0]}), so their scheme can't be checked: serve it over "
        "HTTPS, or test a deployed server"
      )

  def _judge(self, step: str, body: dict[str, Any]) -> list[str]:
    """Fail on a non-HTTPS URL; return the local plain-HTTP ones let by."""
    local_http = self.reached_over_local_http()
    let_by, problems = [], []
    for path, url in resource_urls(body):
      where = f"{step} {path}"
      problems += absolute_https_url_problems(
        url, where=where, local_http_ok=local_http
      )
      if absolute_https_url_problems(url, where=where):
        let_by.append(url)
    self.assert_no_problems(
      problems, "resource URLs MUST be absolute HTTPS URLs (https_url.json)"
    )
    return let_by

  def _skip_unless_stated(self) -> None:
    """Skip for a server on 2026-08-25 or earlier (ucp#1176 is unreleased)."""
    gating = str(flag_value("version_gating") or "on").strip().lower()
    advertised = self.advertised_release(_CHECKOUT)
    if (
      gating != "off"
      and advertised
      and VERSION_RE.match(advertised)
      and advertised <= "2026-08-25"
    ):
      self.skip_not_applicable(
        f"the server implements {advertised}; ucp#1176 made these URLs "
        "HTTPS-only on main after v2026-08-25"
      )


if __name__ == "__main__":
  absltest.main()
