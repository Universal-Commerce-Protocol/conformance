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

"""REST Location Lookup duplicates and limits (lookup.md, 2026-08-25, 33-96)."""

from absl.testing import absltest
from common.location.base import LocationTestBase
from framework.decorators import requires_capability
from framework.services import gated_scopes

LOOKUP = "dev.ucp.common.location.lookup"


@requires_capability(LOOKUP)
class LocationLookupTest(LocationTestBase):
  """Look up known canonical IDs that each resolve only to themselves."""

  capability = LOOKUP
  path = "/locations/lookup"

  def setUp(self) -> None:
    """Require usable fixtures without normalizing the IDs sent on the wire."""
    super().setUp()
    if any(
      scope.startswith(f"{LOOKUP}:")
      for scope in gated_scopes(self.server_profile)
    ):
      self.skipTest(f"{LOOKUP} requires a user identity token")
    config = self.conformance_config.get("location")
    ids = config.get("lookup_ids") if isinstance(config, dict) else None
    if (
      not isinstance(ids, list)
      or not ids
      or not all(isinstance(value, str) and value.strip() for value in ids)
      or len(set(ids)) != len(ids)
    ):
      self.skip_no_trigger("location.lookup_ids needs distinct nonblank IDs")
    self.ids = ids
    self.limit = config.get("max_lookup_ids")

  def _check_lookup(self, distinct: list[str], *, over: bool = False) -> None:
    # At the limit, separate repeats. Above it, expose early truncation.
    ids = [distinct[0], *distinct] if over else [*distinct, distinct[0]]
    body = self._success(self._post({"ids": ids}))
    expected = distinct[:-1] if over else distinct
    locations = body["locations"]
    self.assertCountEqual(
      [location.get("id") for location in locations],
      expected,
      msg="Expected each processed location exactly once",
    )
    for location in locations:
      inputs = location.get("inputs")
      path = f"Location {location['id']!r} inputs"
      self.assertIsInstance(inputs, list, msg=path)
      self.assertLen(inputs, 1, msg=path)
      self.assertIsInstance(inputs[0], dict, msg=path)
      self.assertEqual(inputs[0].get("id"), location["id"], msg=path)

    messages = body.get("messages", [])
    self.assertIsInstance(messages, list, msg="Expected a messages array")
    notice = False
    for message in messages:
      self.assertIsInstance(message, dict, msg="Expected a message object")
      code = message.get("code")
      self.assertNotEqual(code, "not_found", msg="All lookup IDs are known")
      if code == "batch_limit_applied":
        self.assertEqual(message.get("type"), "info", msg=code)
        self.assertIn(
          message.get("content_type", "plain"), ("plain", "markdown")
        )
        if "path" in message:
          self.assertIsInstance(message["path"], str, msg=code)
        content = message.get("content")
        self.assertIsInstance(content, str, msg=f"{code} needs a string")
        self.assertTrue(content.strip(), msg=f"{code} needs content")
        notice = True
    if over:
      self.assertTrue(notice, msg="Missing batch_limit_applied")
    else:
      self.assertFalse(notice, msg="Unexpected batch_limit_applied")

  def _check_batch(self, *, over: bool) -> None:
    limit = self.limit
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
      self.skip_no_trigger("location.max_lookup_ids needs a positive integer")
    count = limit + 1 if over else limit
    if len(self.ids) < count:
      self.skip_no_trigger(f"location.lookup_ids needs at least {count} IDs")
    # Put the largest ID first so sorting before truncation drops the wrong ID.
    ids = sorted(self.ids[:count])
    self._check_lookup([ids[-1], *ids[:-1]], over=over)

  def test_duplicate_id(self) -> None:
    """A repeated ID resolves once even without a configured batch limit."""
    self._check_lookup(self.ids[:1])

  def test_at_batch_limit(self) -> None:
    """A duplicate must not push N distinct IDs over the limit."""
    self._check_batch(over=False)

  def test_over_batch_limit(self) -> None:
    """Return the first N distinct IDs and announce the omitted suffix."""
    self._check_batch(over=True)


if __name__ == "__main__":
  absltest.main()
