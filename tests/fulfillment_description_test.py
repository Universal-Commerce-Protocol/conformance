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

"""Unit tests for the fulfillment option description check.

`test_option_descriptions_do_not_repeat_title_or_total` checks fulfillment.md
`options[].description`: "MUST NOT repeat `title` or `total`". The sample
server returns no option descriptions, so the conformance run has nothing to
compare there. These tests drive the check against a scripted store whose
options carry descriptions, conforming and not.
"""

import copy
import unittest

from shopping import base

# Import the module, not the class, so pytest does not collect the
# conformance test as a test of this file.
from shopping.fulfillment import structure_test
from tests import strict_store


class _DescribedOptionsStore(strict_store.StrictStore):
  """A store whose fulfillment options carry the given descriptions."""

  def __init__(self, descriptions: dict[str, str | None]) -> None:
    super().__init__()
    self.descriptions = descriptions

  def _apply_fulfillment(self, checkout, fulfillment) -> None:
    super()._apply_fulfillment(checkout, fulfillment)
    methods = (checkout.get("fulfillment") or {}).get("methods") or []
    for method in methods:
      for group in method.get("groups") or []:
        for option in group.get("options") or []:
          description = self.descriptions.get(option["id"])
          if description is not None:
            option["description"] = description


def _probe(store) -> structure_test.FulfillmentStructureTest:
  """Return the structure test wired to `store`, with no socket."""

  class Probe(structure_test.FulfillmentStructureTest):
    """A FulfillmentStructureTest driven against a scripted store."""

    def runTest(self):  # noqa: N802
      """Do nothing; the test method is invoked directly."""

  probe = Probe()
  probe.client = store.client()
  probe._shopping_service_endpoint = strict_store.ENDPOINT
  probe.conformance_config = {}
  probe.fixture_ctx = base.DynamicFixtureContext({})
  return probe


class OptionDescriptionTest(unittest.TestCase):
  """Tests for `test_option_descriptions_do_not_repeat_title_or_total`."""

  def run_check(self, descriptions: dict[str, str | None]) -> None:
    """Run the description check against a store with these descriptions."""
    _probe(
      _DescribedOptionsStore(descriptions)
    ).test_option_descriptions_do_not_repeat_title_or_total()

  def test_passes_without_descriptions(self):
    """Options without a description have nothing to check."""
    self.run_check({})

  def test_passes_for_supplementary_descriptions(self):
    """A description that adds detail passes, even if it names the title."""
    self.run_check(
      {
        "ground": "Arrives in 3 to 5 business days",
        "express": "Express delivery by tomorrow evening",
      }
    )

  def test_fails_when_the_description_repeats_the_title(self):
    """A description that is only the title, in any case, fails."""
    with self.assertRaisesRegex(AssertionError, "repeats its title"):
      self.run_check({"ground": "  GROUND "})

  def test_fails_when_the_description_repeats_the_total(self):
    """A description that is only the total fails, in minor or major units."""
    for written in ("599", "5.99"):
      with (
        self.subTest(written=written),
        self.assertRaisesRegex(AssertionError, "repeats its total"),
      ):
        self.run_check({"ground": written})

  def test_total_texts_reads_only_the_total_entry(self):
    """Only the `total` entry of `totals[]` counts as the option's total."""
    option = {
      "totals": [
        {"type": "subtotal", "amount": 500},
        {"type": "total", "amount": 1599},
      ]
    }
    self.assertEqual(
      structure_test._total_texts(copy.deepcopy(option)), {"1599", "15.99"}
    )
    self.assertEqual(structure_test._total_texts({}), set())


if __name__ == "__main__":
  unittest.main()
