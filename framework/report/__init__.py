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


"""Build the requirements coverage report from the catalog and the markers.

The runner writes the report with `--requirements_report=<dir>`.
For each capability, the report counts the rules, the testable rules and the
testable MUST and MUST NOT rules, and how many of those a test checks fully,
or only in part (`partly` in a `spec_assert` marker). It also lists every rule
with the tests that cite it, and every shopping test with its marker.

With `--dry-run`, the report reads only the catalog and the tests' markers,
so it needs no server, and it says which rules have a test. After a run, it
also gives each test's outcome and each rule's result: passed, failed, not
run, or no test.

The report is written three ways: `matrix.json` for tools, `matrix.md` to
read on GitHub, and `matrix.html`, one page with no external resources.
"""

from collections.abc import Iterable, Mapping
import json
import os
from pathlib import Path

from framework.discovery import UcpProfile
from framework.marker_check import LoadedTest
from framework.outcomes import Outcome
from framework.report.html import to_html
from framework.report.markdown import to_markdown
from framework.report.model import (
  CAPABILITY_PREFIX,
  FINDINGS_FILE,
  FORMAT_VERSION,
  FULL,
  HTML_FILE,
  ID_PREFIX,
  JSON_FILE,
  KIND_TITLES,
  LABELS,
  MARKDOWN_FILE,
  MUST_LEVELS,
  NO_TEST,
  NONE,
  NOT_RUN_PRECEDENCE,
  PARTIAL,
  PASSED_IN_PART,
  RESULT_LISTS,
  RULE_RESULTS,
  SPEC_PAGES,
  SPEC_REPO,
  TITLE,
  UNMARKED,
  UPGRADE_INTRO,
  UPGRADE_TITLE,
  VERSIONS_HEADER,
  VERSIONS_INTRO,
  VERSIONS_TITLE,
  CapabilityRow,
  Report,
  RuleGroups,
  Tally,
  TestRow,
  VersionRow,
  build,
  not_run_by_category,
  results,
  rule_groups,
  to_json,
  upgrade_list,
)
from framework.report.text import summary
from framework.requirements import DEFAULT_CATALOG_DIR, load_catalog

__all__ = [
  "CAPABILITY_PREFIX",
  "FINDINGS_FILE",
  "FORMAT_VERSION",
  "FULL",
  "HTML_FILE",
  "ID_PREFIX",
  "JSON_FILE",
  "KIND_TITLES",
  "LABELS",
  "MARKDOWN_FILE",
  "MUST_LEVELS",
  "NONE",
  "NOT_RUN_PRECEDENCE",
  "NO_TEST",
  "PARTIAL",
  "PASSED_IN_PART",
  "RESULT_LISTS",
  "RULE_RESULTS",
  "SPEC_PAGES",
  "SPEC_REPO",
  "TITLE",
  "UNMARKED",
  "UPGRADE_INTRO",
  "UPGRADE_TITLE",
  "VERSIONS_HEADER",
  "VERSIONS_INTRO",
  "VERSIONS_TITLE",
  "CapabilityRow",
  "Report",
  "RuleGroups",
  "Tally",
  "TestRow",
  "VersionRow",
  "build",
  "generate",
  "not_run_by_category",
  "prepare",
  "results",
  "rule_groups",
  "summary",
  "to_html",
  "to_json",
  "to_markdown",
  "upgrade_list",
  "write",
]


def write(
  report: Report,
  directory: str | Path,
  findings: str | Path | None = None,
) -> list[Path]:
  """Write the report's files to a directory, creating it if need be.

  Args:
    report: The report.
    directory: Where to write it.
    findings: The findings document to link to, if there is one.

  Returns:
    The paths written: `matrix.json`, `matrix.md` and `matrix.html`.

  """
  out = Path(directory)
  out.mkdir(parents=True, exist_ok=True)
  href = None
  if findings:
    relative = os.path.relpath(Path(findings).resolve(), out.resolve())
    href = Path(relative).as_posix()
  texts = {
    JSON_FILE: json.dumps(to_json(report), indent=2, ensure_ascii=False) + "\n",
    MARKDOWN_FILE: to_markdown(report, href),
    HTML_FILE: to_html(report, href),
  }
  paths = []
  for name, text in texts.items():
    path = out / name
    path.write_text(text, encoding="utf-8")
    paths.append(path)
  return paths


def generate(
  tests: Iterable[LoadedTest],
  directory: str | Path,
  catalog_dir: str | Path | None = None,
  outcomes: Mapping[str, Outcome] | None = None,
  target: str = "",
  profile: UcpProfile | None = None,
) -> str:
  """Build the report for the loaded tests, write it, and describe it.

  Args:
    tests: The loaded tests.
    directory: Where to write the report.
    catalog_dir: The catalog directory; by default this repository's. The
      findings document beside it, if any, is linked from the report.
    outcomes: After a run, the tests' outcomes by test ID.
    target: The server the tests ran against.
    profile: The server's discovery profile, if it was fetched.

  Returns:
    A few lines for the console.

  Raises:
    CatalogError: If the catalog cannot be loaded.
    OSError: If the report cannot be written.

  """
  catalog_root = Path(catalog_dir or DEFAULT_CATALOG_DIR).resolve()
  report = build(load_catalog(catalog_root), tests, outcomes, target, profile)
  findings = catalog_root.parent / FINDINGS_FILE
  paths = write(report, directory, findings if findings.is_file() else None)
  return summary(report, paths)


def prepare(
  directory: str | Path, catalog_dir: str | Path | None = None
) -> None:
  """Check, before the tests run, that the report can be built and written.

  Args:
    directory: Where the report will be written; it is created if need be.
    catalog_dir: The catalog directory; by default this repository's.

  Raises:
    CatalogError: If the catalog cannot be loaded.
    OSError: If the directory cannot be created.

  """
  load_catalog(Path(catalog_dir or DEFAULT_CATALOG_DIR).resolve())
  Path(directory).mkdir(parents=True, exist_ok=True)
