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

"""Unit tests for framework.discovery: capability extends metadata."""

import unittest

from framework.discovery import UcpProfile

DICT_PROFILE = {
  "ucp": {
    "version": "2026-04-08",
    "capabilities": {
      "dev.ucp.shopping.checkout": [{"version": "2026-04-08"}],
      "dev.ucp.shopping.cart": [{"version": "2026-04-08"}],
      "dev.ucp.shopping.discount": [
        {
          "version": "2026-04-08",
          "extends": ["dev.ucp.shopping.checkout", "dev.ucp.shopping.cart"],
        }
      ],
      "dev.ucp.shopping.fulfillment": [
        {"version": "2026-04-08", "extends": "dev.ucp.shopping.checkout"}
      ],
    },
  }
}

LIST_PROFILE = {
  "ucp": {
    "version": "2026-04-08",
    "capabilities": [
      {"name": "dev.ucp.shopping.checkout", "version": "2026-04-08"},
      {
        "name": "dev.ucp.shopping.discount",
        "version": "2026-04-08",
        "extends": ["dev.ucp.shopping.checkout"],
      },
    ],
  }
}

SPLIT_ENTRIES_PROFILE = {
  "ucp": {
    "version": "2026-08-25",
    "capabilities": {
      "dev.ucp.shopping.discount": [
        {
          "version": "2026-08-25",
          "spec": "https://example.com/spec",
          "schema": "https://example.com/schema.json",
          "extends": "dev.ucp.shopping.checkout",
        },
        {
          "version": "2026-08-25",
          "extends": ["dev.ucp.shopping.cart", "dev.ucp.shopping.checkout"],
        },
      ],
    },
  }
}


class ExtendsTest(unittest.TestCase):
  """What a capability entry's `extends` says, in both profile shapes."""

  def test_dictionary_profile_lists_each_extended_capability(self) -> None:
    """A list of names is kept in order; a bare string counts as one."""
    profile = UcpProfile(DICT_PROFILE)
    self.assertEqual(
      profile.capabilities["dev.ucp.shopping.discount"].extends,
      ("dev.ucp.shopping.checkout", "dev.ucp.shopping.cart"),
    )
    self.assertEqual(
      profile.capabilities["dev.ucp.shopping.fulfillment"].extends,
      ("dev.ucp.shopping.checkout",),
    )
    self.assertEqual(profile.capabilities["dev.ucp.shopping.cart"].extends, ())

  def test_list_profile_is_read_the_same_way(self) -> None:
    """The older list shape yields the same tuples."""
    profile = UcpProfile(LIST_PROFILE)
    self.assertEqual(
      profile.capabilities["dev.ucp.shopping.discount"].extends,
      ("dev.ucp.shopping.checkout",),
    )

  def test_multiple_same_version_entries_merge_extends_and_keep_metadata(
    self,
  ) -> None:
    """Same-version entries merge `extends` and keep existing spec/schema."""
    profile = UcpProfile(SPLIT_ENTRIES_PROFILE)
    discount = profile.capabilities["dev.ucp.shopping.discount"]
    self.assertEqual(
      discount.extends,
      ("dev.ucp.shopping.checkout", "dev.ucp.shopping.cart"),
    )
    self.assertEqual(discount.version, "2026-08-25")
    self.assertEqual(discount.spec, "https://example.com/spec")
    self.assertEqual(discount.schema_url, "https://example.com/schema.json")
    self.assertTrue(
      profile.extension_extends(
        "dev.ucp.shopping.discount", "dev.ucp.shopping.checkout"
      )
    )
    self.assertTrue(
      profile.extension_extends(
        "dev.ucp.shopping.discount", "dev.ucp.shopping.cart"
      )
    )

  def test_older_version_extends_do_not_leak_onto_newer_version(self) -> None:
    """Only the latest version's `extends` apply, in either entry order."""
    for order in (
      [
        {
          "version": "2026-08-25",
          "schema": "https://example.com/2026-08-25.json",
          "extends": "dev.ucp.shopping.cart",
        },
        {
          "version": "2026-04-08",
          "schema": "https://example.com/2026-04-08.json",
          "extends": "dev.ucp.shopping.checkout",
        },
      ],
      [
        {
          "version": "2026-04-08",
          "schema": "https://example.com/2026-04-08.json",
          "extends": "dev.ucp.shopping.checkout",
        },
        {
          "version": "2026-08-25",
          "schema": "https://example.com/2026-08-25.json",
          "extends": "dev.ucp.shopping.cart",
        },
      ],
    ):
      with self.subTest(first_version=order[0]["version"]):
        profile = UcpProfile(
          {
            "ucp": {
              "version": "2026-08-25",
              "capabilities": {"dev.ucp.shopping.discount": order},
            }
          }
        )
        discount = profile.capabilities["dev.ucp.shopping.discount"]
        self.assertEqual(discount.version, "2026-08-25")
        self.assertEqual(
          discount.schema_url, "https://example.com/2026-08-25.json"
        )
        self.assertEqual(discount.extends, ("dev.ucp.shopping.cart",))

  def test_non_string_and_blank_extends_entries_are_ignored(self) -> None:
    """Whitespace-only and non-string entries are filtered out of `extends`."""
    profile = UcpProfile(
      {
        "ucp": {
          "version": "2026-08-25",
          "capabilities": {
            "dev.ucp.shopping.discount": [
              {
                "version": "2026-08-25",
                "extends": [
                  123,
                  True,
                  "   ",
                  "",
                  " dev.ucp.shopping.cart ",
                ],
              }
            ],
            "dev.ucp.shopping.fulfillment": [
              {"version": "2026-08-25", "extends": "   "}
            ],
          },
        }
      }
    )
    self.assertEqual(
      profile.capabilities["dev.ucp.shopping.discount"].extends,
      ("dev.ucp.shopping.cart",),
    )
    self.assertEqual(
      profile.capabilities["dev.ucp.shopping.fulfillment"].extends, ()
    )

  def test_extension_extends(self) -> None:
    """extension_extends is true only for an advertised, matching pair."""
    profile = UcpProfile(LIST_PROFILE)
    discount = "dev.ucp.shopping.discount"
    self.assertTrue(
      profile.extension_extends(discount, "dev.ucp.shopping.checkout")
    )
    self.assertFalse(
      profile.extension_extends(discount, "dev.ucp.shopping.cart")
    )
    self.assertFalse(
      profile.extension_extends("dev.ucp.shopping.nothing", "dev.ucp.x")
    )

  def test_null_payment_and_version_fields_do_not_crash(self) -> None:
    """Profiles with explicit null payment or version fields parse cleanly."""
    profile = UcpProfile(
      {
        "ucp": {
          "version": None,
          "payment": None,
          "capabilities": {},
        },
        "payment": None,
      }
    )
    self.assertEqual(profile.ucp_version, "")
    self.assertEqual(profile.payment_handlers, set())

    nested_null = UcpProfile({"ucp": {"version": {"root": None}}})
    self.assertEqual(nested_null.ucp_version, "")

  def test_supports_capability_checks_all_aliases_for_min_version(self) -> None:
    """supports_capability checks former-name aliases for min_version."""
    profile = UcpProfile(
      {
        "ucp": {
          "version": "2026-08-25",
          "capabilities": {
            "dev.ucp.common.payment.ap2_mandate": [{"version": "2026-04-08"}],
            "dev.ucp.shopping.ap2_mandate": [{"version": "2026-08-25"}],
          },
        }
      }
    )
    self.assertTrue(
      profile.supports_capability(
        "dev.ucp.common.payment.ap2_mandate", min_version="2026-08-25"
      )
    )


if __name__ == "__main__":
  unittest.main()
