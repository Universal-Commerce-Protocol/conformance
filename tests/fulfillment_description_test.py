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

from framework.outcomes import NO_TRIGGER
from framework.outcomes import NOT_EXERCISED

# Import the module, not the class, so pytest does not collect the
# conformance test as a test of this file.
from shopping.fulfillment import structure_test
from tests import strict_store

METHOD = "test_option_descriptions_do_not_repeat_title_or_total"


class _DescribedOptionsStore(strict_store.StrictStore):
  """A store whose fulfillment options carry the given descriptions."""

  def __init__(
    self, descriptions: dict[str, object], options: bool = True
  ) -> None:
    super().__init__()
    self.descriptions = descriptions
    self.options = options

  def _apply_fulfillment(self, checkout, fulfillment) -> None:
    super()._apply_fulfillment(checkout, fulfillment)
    methods = (checkout.get("fulfillment") or {}).get("methods") or []
    for method in methods:
      for group in method.get("groups") or []:
        if not self.options:
          group["options"] = []
        for option in group.get("options") or []:
          description = self.descriptions.get(option["id"])
          if description is not None:
            option["description"] = description


def _check(descriptions: dict[str, object], options: bool = True):
  """Return the description check wired to a store with these descriptions."""
  test = strict_store.wired(
    structure_test.FulfillmentStructureTest,
    METHOD,
    _DescribedOptionsStore(descriptions, options),
  )
  return getattr(test, METHOD)


class OptionDescriptionTest(unittest.TestCase):
  """Tests for `test_option_descriptions_do_not_repeat_title_or_total`."""

  def test_skips_as_not_exercised_without_descriptions(self):
    """Options without any description leave the rule unexercised."""
    category, _ = strict_store.skipped(_check({}))
    self.assertEqual(category, NOT_EXERCISED)

  def test_skips_for_lack_of_a_trigger_without_options(self):
    """No options at all means the destination generated nothing."""
    category, _ = strict_store.skipped(_check({}, options=False))
    self.assertEqual(category, NO_TRIGGER)

  def test_passes_for_supplementary_descriptions(self):
    """A description that adds detail passes, even if it names the title."""
    _check(
      {
        "ground": "Arrives in 3 to 5 business days",
        "express": "Express delivery by tomorrow evening",
      }
    )()

  def test_passes_when_only_some_options_have_descriptions(self):
    """One described option is enough to exercise the rule."""
    _check({"ground": {"plain": "Arrives Dec 12-15 via USPS"}})()

  def test_passes_for_a_total_with_added_detail(self):
    """The total with more text is supplementary, not a repeat."""
    _check({"ground": "$5.99 via USPS, arrives in 3 to 5 days"})()

  def test_fails_when_the_description_repeats_the_title(self):
    """A description that is only the title, in any case, fails."""
    message = strict_store.failure(_check({"ground": "  GROUND "}))
    self.assertIn("repeats its title", message)

  def test_fails_when_the_description_repeats_the_total(self):
    """A description that is only the total fails, however it is written."""
    for written in ("599", "5.99", "$5.99", "USD 5.99", "5.99 usd", "5,99"):
      with self.subTest(written=written):
        message = strict_store.failure(_check({"ground": written}))
        self.assertIn("repeats its total", message)

  def test_fails_for_description_objects(self):
    """Each text form of a 2026-08-25 Description object is checked."""
    cases = {
      "plain title": ({"plain": "Ground"}, "repeats its title"),
      "markdown total": ({"markdown": "5.99"}, "repeats its total"),
      "html title": ({"html": "<p>Ground</p>"}, "repeats its title"),
      "second form": (
        {"plain": "Arrives in 3 to 5 days", "markdown": "**$5.99**"},
        None,
      ),
    }
    for name, (description, expected) in cases.items():
      with self.subTest(name=name):
        check = _check({"ground": description})
        if expected is None:
          check()
        else:
          self.assertIn(expected, strict_store.failure(check))

  def test_description_texts_reads_strings_and_objects(self):
    """Plain strings and every Description field are returned."""
    texts = structure_test._description_texts
    self.assertEqual(texts("Ground"), ["Ground"])
    self.assertEqual(
      texts({"plain": "a", "markdown": "*b*", "html": "<b>c</b>"}),
      ["a", "*b*", " c "],
    )
    self.assertEqual(texts(None), [])
    self.assertEqual(texts({"plain": 5}), [])

  def test_total_texts_reads_only_the_total_entry(self):
    """Only the `total` entry of `totals[]` counts as the option's total."""
    option = {
      "totals": [
        {"type": "subtotal", "amount": 500},
        {"type": "total", "amount": 1599},
      ]
    }
    texts = structure_test._total_texts(copy.deepcopy(option), "USD")
    self.assertTrue({"1599", "15.99", "$15.99", "usd 15.99"} <= texts)
    self.assertNotIn("500", texts)
    self.assertEqual(structure_test._total_texts({}), set())

  def test_total_texts_uses_the_currency_exponent(self):
    """Zero- and three-decimal currencies are not divided by 100."""
    option = {"totals": [{"type": "total", "amount": 1500}]}
    jpy = structure_test._total_texts(option, "JPY")
    self.assertIn("¥1500", jpy)
    self.assertIn("1,500", jpy)
    self.assertNotIn("15.00", jpy)
    kwd = structure_test._total_texts(option, "KWD")
    self.assertIn("1.500", kwd)
    self.assertIn("kwd 1.500", kwd)


if __name__ == "__main__":
  unittest.main()
