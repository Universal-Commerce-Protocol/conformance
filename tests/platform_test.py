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

"""Unit tests for framework.platform."""

from pathlib import Path
from framework.discovery import UcpProfile
from framework.platform import PlatformProfile


def _server_profile(version: str = "2026-04-08") -> UcpProfile:
  return UcpProfile(
    {
      "ucp": {
        "version": version,
        "capabilities": {
          "dev.ucp.shopping.checkout": [{"version": version}],
        },
      },
      "payment": {
        "handlers": [{"id": "h1", "name": "google_pay"}],
      },
    }
  )


def test_from_yaml_coerces_unquoted_date_min_version(tmp_path: Path) -> None:
  """Unquoted YYYY-MM-DD min_version stays a string for validate()."""
  yaml_path = tmp_path / "platform.yaml"
  yaml_path.write_text(
    "platform: example\n"
    "capabilities:\n"
    "  - name: dev.ucp.shopping.checkout\n"
    "    min_version: 2026-01-11\n"
    "    required: true\n"
    "payment_handlers:\n"
    "  - google_pay\n",
    encoding="utf-8",
  )

  profile = PlatformProfile.from_yaml(yaml_path)

  assert len(profile.required_capabilities) == 1
  assert profile.required_capabilities[0].min_version == "2026-01-11"
  assert isinstance(profile.required_capabilities[0].min_version, str)
  assert profile.validate(_server_profile("2026-04-08")) == []
  assert len(profile.validate(_server_profile("2025-12-01"))) == 1


def test_from_yaml_handles_null_lists_and_platform(tmp_path: Path) -> None:
  """Null YAML keys for platform and lists do not crash."""
  yaml_path = tmp_path / "empty.yaml"
  yaml_path.write_text(
    "platform:\ncapabilities:\npayment_handlers:\n",
    encoding="utf-8",
  )

  profile = PlatformProfile.from_yaml(yaml_path)

  assert profile.platform_name == "unknown"
  assert profile.required_capabilities == []
  assert profile.required_payment_handlers == []
  assert profile.validate(_server_profile()) == []


def test_from_yaml_loads_shipped_google_profile() -> None:
  """The shipped platforms/google.yaml loads cleanly."""
  google_yaml = (
    Path(__file__).resolve().parent.parent / "platforms" / "google.yaml"
  )
  profile = PlatformProfile.from_yaml(google_yaml)

  assert profile.platform_name == "google"
  assert profile.required_payment_handlers == ["google_pay"]
  assert any(
    c.name == "dev.ucp.shopping.checkout" and c.required
    for c in profile.required_capabilities
  )
