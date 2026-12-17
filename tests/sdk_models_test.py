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

"""Unit test: every suite module imports on the installed ucp-sdk.

ucp-sdk moved its model modules in 0.5.0 and flattened them in 20260825.0.0.
Only `framework/sdk_models.py` imports `ucp_sdk`, and the rest of the suite
takes its models from there. `pytest tests` loads only some suite modules, so
this imports every module in the repo's top-level packages other than `tests`.
CI runs it on every SDK it tests. A top-level folder without an `__init__.py`
(`platforms/`, `requirements/`, `test_data/` today) is not a package and is
left out. So are the root modules (`runner.py`, `conftest.py`,
`integration_test_utils.py`): they import only from the packages it covers.
"""

import importlib
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parent.parent


class SuiteImportTest(unittest.TestCase):
  """The suite loads on the installed SDK."""

  def test_every_suite_module_imports(self):
    """Each module of every top-level package but `tests` imports."""
    packages = [
      init.parent
      for init in ROOT.glob("*/__init__.py")
      if init.parent.name != "tests"
    ]
    modules = sorted(
      ".".join(path.relative_to(ROOT).with_suffix("").parts)
      for package in packages
      for path in package.rglob("*.py")
    )
    self.assertIn("framework.sdk_models", modules)
    for module in modules:
      with self.subTest(module=module):
        importlib.import_module(module.removesuffix(".__init__"))


if __name__ == "__main__":
  unittest.main()
