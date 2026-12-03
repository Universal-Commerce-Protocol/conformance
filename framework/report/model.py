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


"""Data model, report building, result aggregation, and JSON serialization."""

import collections
from collections.abc import Iterable, Mapping, Sequence
import dataclasses
from types import MappingProxyType
from typing import Any

from framework.decorators import MARKER_KINDS
from framework.discovery import UcpProfile
from framework.marker_check import LoadedTest, in_scope
from framework.outcomes import (
  CAPABILITY,
  ENVIRONMENT,
  ERROR,
  FAILED,
  NO_TRIGGER,
  NOT_APPLICABLE,
  NOT_EXERCISED,
  NOT_RUN,
  OTHER,
  PASSED,
  SKIP_CATEGORIES,
  SKIPPED,
  STATUSES,
  Outcome,
)
from framework.requirements import Capability, Catalog, Rule
from framework.versions import rule_applies

# 2: "covered" counts rules a test checks fully; rules checked only in part
# are counted and listed apart. Version 2 also has the view by release
# (`versions`) and each rule's `since` and `versions`.
# 3: the `not_applicable` test outcome and rule result, for rules the version
# the server implements doesn't state.
# 4: each skipped test's `category`, each not-run rule's `not_run_category`,
# the `not_run_by_category` counts and the `upgrade_list`.
# 5: `error` as a rule result of its own, apart from `failed`, when a test
# raised an unexpected exception and none failed an assertion; `error` and
# `must_error` in `results`.
# 6: `passed_in_part` as a rule result of its own when only `partly` tests
# passed (including when a full test didn't run), keeping `passed`
# conservative; `passed_in_part` and `must_passed_in_part` in `results`.
FORMAT_VERSION = 6
JSON_FILE = "matrix.json"
MARKDOWN_FILE = "matrix.md"
HTML_FILE = "matrix.html"
# The findings document, next to the catalog directory.
FINDINGS_FILE = "findings.md"
TITLE = "Shopping requirements coverage"
# The levels of an absolute requirement or prohibition.
MUST_LEVELS = frozenset({"MUST", "MUST NOT", "SHALL", "SHALL NOT"})
UNMARKED = "unmarked"
ID_PREFIX = "REQ-SHOPPING-"
CAPABILITY_PREFIX = "dev.ucp.shopping."
SPEC_PAGES = "docs/specification/shopping/"
SPEC_REPO = "https://github.com/Universal-Commerce-Protocol/ucp"
KIND_TITLES = {
  "spec_assert": "Tests that cite rules",
  "no_rule": "Behavior the spec states without a keyword",
  "scenario": "Checks of one store's data or features",
  "outside_catalog": "Rules on pages outside the catalog",
  "older_version": "Checks of an older release",
  UNMARKED: "Tests without a marker",
}
# The result of a rule no test cites.
NO_TEST = "no_test"
# The result of a rule where only `partly` tests passed (no full check passed).
PASSED_IN_PART = "passed_in_part"
# The results of a rule with a test, in the order the report lists them.
RULE_RESULTS = (
  PASSED,
  PASSED_IN_PART,
  FAILED,
  ERROR,
  NOT_RUN,
  NOT_APPLICABLE,
)
# The lists under the results table, with their titles.
RESULT_LISTS = (
  ("Rules that failed", FAILED),
  ("Rules whose tests hit an error", ERROR),
  ("Rules whose tests didn't run", NOT_RUN),
  ("Rules that passed only in part", PASSED_IN_PART),
  ("Rules the version the server implements doesn't state", NOT_APPLICABLE),
)
# Why a rule wasn't run, when its tests give different reasons: the first of
# these that any of them gives. A trigger the merchant can declare comes
# first, then the run's environment, then a reason without a category, which
# wants a look; a server that didn't exercise the rule or doesn't advertise
# a capability leaves nothing to do.
NOT_RUN_PRECEDENCE = (NO_TRIGGER, ENVIRONMENT, OTHER, NOT_EXERCISED, CAPABILITY)
# The rules a server should act on: those that failed, and those not run
# because the fixtures declare no trigger for them.
UPGRADE_TITLE = "Upgrade list"
UPGRADE_INTRO = (
  "The rules that failed, and the rules not run because the fixtures "
  "declare no trigger for their tests."
)
# How well a rule is covered: some test checks it fully; its tests all check
# it only in part (`partly`); or no test cites it.
FULL = "full"
PARTIAL = "partial"
NONE = "none"
# The view by release, under the summary.
VERSIONS_TITLE = "By release"
VERSIONS_INTRO = (
  "The testable MUST and MUST NOT rules each release states, rules removed "
  "since included, and how many a test checks."
)
VERSIONS_HEADER = (
  "Version",
  "Testable MUST stated",
  "MUST fully checked",
  "MUST checked in part",
  "MUST without a test",
  "MUST coverage",
)
# How the report writes test outcomes and rule results.
LABELS = {
  PASSED: "passed",
  PASSED_IN_PART: "passed in part",
  FAILED: "failed",
  ERROR: "error",
  SKIPPED: "skipped",
  NOT_APPLICABLE: "not applicable",
  NOT_RUN: "not run",
  NO_TEST: "no test",
}


@dataclasses.dataclass(frozen=True)
class Tally:
  """Counts for a set of rules.

  Attributes:
    rules: How many rules there are.
    testable: How many of them this suite can test.
    testable_must: How many of the testable rules are MUST or MUST NOT.
    covered: How many testable rules some test checks fully.
    covered_must: How many testable MUST and MUST NOT rules some test checks
      fully.
    partial: How many testable rules are cited only by tests that check them
      in part.
    partial_must: How many testable MUST and MUST NOT rules are cited only
      by tests that check them in part.

  """

  rules: int
  testable: int
  testable_must: int
  covered: int
  covered_must: int
  partial: int = 0
  partial_must: int = 0

  @property
  def uncovered_must(self) -> int:
    """Return how many testable MUST and MUST NOT rules no test cites."""
    return self.testable_must - self.covered_must - self.partial_must

  @property
  def must_coverage(self) -> float | None:
    """Return the share of testable MUST and MUST NOT rules checked fully."""
    if not self.testable_must:
      return None
    return self.covered_must / self.testable_must


@dataclasses.dataclass(frozen=True)
class CapabilityRow:
  """One capability's line in the report.

  Attributes:
    capability: The capability.
    tally: The counts for its rules.

  """

  capability: Capability
  tally: Tally


@dataclasses.dataclass(frozen=True)
class VersionRow:
  """One version's line in the report's view by release.

  Attributes:
    version: A release, or `DRAFT` for the catalog's own version.
    testable_must: How many testable rules that version states as MUST or
      MUST NOT, rules removed since included.
    covered_must: How many of them some test checks fully.
    partial_must: How many of them are cited only by tests that check them
      in part.

  """

  version: str
  testable_must: int
  covered_must: int
  partial_must: int = 0

  @property
  def uncovered_must(self) -> int:
    """Return how many of the version's testable MUST rules no test cites."""
    return self.testable_must - self.covered_must - self.partial_must

  @property
  def must_coverage(self) -> float | None:
    """Return the share of the version's testable MUST rules checked fully."""
    if not self.testable_must:
      return None
    return self.covered_must / self.testable_must


@dataclasses.dataclass(frozen=True)
class TestRow:
  """One shopping test in the report.

  Attributes:
    test_id: The test's ID, as the runner reports it.
    module: The module the test is defined in.
    kind: Its marker's kind, or "unmarked".
    rule_ids: The rules its `spec_assert` marker cites.
    reason: For the other kinds, its marker's reason.
    version: For `older_version`, the release the test checks.
    capabilities: The capabilities the test requires.
    gaps: The rules it checks only in part, each with what it leaves out.

  """

  test_id: str
  module: str
  kind: str
  rule_ids: tuple[str, ...]
  reason: str
  version: str
  capabilities: tuple[str, ...]
  gaps: tuple[tuple[str, str], ...] = ()


@dataclasses.dataclass(frozen=True)
class Report:
  """The coverage report.

  Attributes:
    spec_commit: The specification commit the catalog was built from.
    capabilities: One row per capability, in the catalog's order.
    total: The counts for all rules, each rule counted once.
    rules: Every rule, by ID. Sentences the review found are not rules are
      left out.
    cited_by: For each rule at least one test cites, those tests' IDs.
    tests: Every shopping test, by ID.
    not_rules: How many catalog sentences the review found are not rules.
    outcomes: After a run, each shopping test's outcome, by test ID; None
      when the tests weren't run.
    target: The server the tests ran against, if known.
    gaps: For each rule a test cites only in part, keyed by the rule's ID
      and the test's ID, what that test leaves unchecked.
    versions: For each version the catalog's history covers, oldest first,
      the testable MUST and MUST NOT rules it states and their coverage.
    inapplicable: After a run, the IDs of the rules the version the server
      implements doesn't state; see `framework.versions`.

  """

  spec_commit: str
  capabilities: tuple[CapabilityRow, ...]
  total: Tally
  rules: tuple[Rule, ...]
  cited_by: Mapping[str, tuple[str, ...]]
  tests: tuple[TestRow, ...]
  not_rules: int = 0
  outcomes: Mapping[str, Outcome] | None = None
  target: str = ""
  gaps: Mapping[tuple[str, str], str] = dataclasses.field(
    default_factory=lambda: MappingProxyType({})
  )
  versions: tuple[VersionRow, ...] = ()
  inapplicable: frozenset[str] = frozenset()

  def markers(self) -> dict[str, int]:
    """Return how many tests carry each kind of marker, or none."""
    counts = collections.Counter(test.kind for test in self.tests)
    return {kind: counts[kind] for kind in (*MARKER_KINDS, UNMARKED)}

  def gap(self, rule_id: str, test_id: str) -> str | None:
    """Return what a test leaves unchecked of a rule it cites in part.

    Args:
      rule_id: The rule's ID.
      test_id: The test's ID.

    Returns:
      The gap, or None when the test checks the rule fully or doesn't cite
      it.

    """
    return self.gaps.get((rule_id, test_id))

  def coverage(self, rule_id: str) -> str:
    """Return how well tests cover a rule: `FULL`, `PARTIAL` or `NONE`."""
    return _coverage(rule_id, self.cited_by.get(rule_id, ()), self.gaps)

  def result(self, rule_id: str) -> str | None:
    """Return a rule's result, from the outcomes of the tests that cite it.

    A rule the version the server implements doesn't state is not
    applicable: it neither passes nor fails, whatever its tests did. Any
    other rule failed when any test that cites it failed an assertion, and
    hit an error when none failed and one raised an unexpected exception.
    Otherwise it passed when at least one test that checks it fully passed,
    passed in part when only `partly` tests passed (including when a full
    test didn't run), and wasn't run when none of them passed.

    Args:
      rule_id: The rule's ID.

    Returns:
      `PASSED`, `PASSED_IN_PART`, `FAILED`, `ERROR`, `NOT_RUN` or
      `NOT_APPLICABLE`, or `NO_TEST` when no test cites the rule; None when
      the tests weren't run.

    """
    if self.outcomes is None:
      return None
    tests = self.cited_by.get(rule_id, ())
    if not tests:
      return NO_TEST
    if rule_id in self.inapplicable:
      return NOT_APPLICABLE
    statuses = {self.outcomes[test_id].status for test_id in tests}
    if FAILED in statuses:
      return FAILED
    if ERROR in statuses:
      return ERROR
    if any(
      self.outcomes[test_id].status == PASSED
      for test_id in tests
      if (rule_id, test_id) not in self.gaps
    ):
      return PASSED
    if PASSED in statuses:
      return PASSED_IN_PART
    return NOT_RUN

  def not_run_category(self, rule_id: str) -> str | None:
    """Return why a rule wasn't run, from its tests' skip categories.

    The first of `NOT_RUN_PRECEDENCE` that any of the rule's tests gives: a
    rule one test could run with a trigger is `NO_TRIGGER`, whatever the
    others say.

    Args:
      rule_id: The rule's ID.

    Returns:
      One of `SKIP_CATEGORIES`, or None when the rule's result isn't
      `NOT_RUN`.

    """
    if self.result(rule_id) != NOT_RUN:
      return None
    categories = {
      self.outcomes[test_id].category or OTHER
      for test_id in self.cited_by.get(rule_id, ())
      if self.outcomes[test_id].status in (SKIPPED, NOT_RUN)
    }
    return next(
      (category for category in NOT_RUN_PRECEDENCE if category in categories),
      OTHER,
    )

  def test_counts(self) -> dict[str, int] | None:
    """Return how many tests had each outcome; None if they weren't run."""
    if self.outcomes is None:
      return None
    counts = collections.Counter(
      outcome.status for outcome in self.outcomes.values()
    )
    return {status: counts[status] for status in STATUSES}


@dataclasses.dataclass(frozen=True)
class RuleGroups:
  """A capability's rules, grouped as the report shows them.

  Attributes:
    covered: The testable rules some test checks fully.
    uncovered_must: The testable MUST and MUST NOT rules no test cites.
    other: The other testable rules no test cites.
    untestable: The rules this suite cannot test.
    partial: The testable rules cited only by tests that check them in part.

  """

  covered: tuple[Rule, ...]
  uncovered_must: tuple[Rule, ...]
  other: tuple[Rule, ...]
  untestable: tuple[Rule, ...]
  partial: tuple[Rule, ...] = ()


def build(
  catalog: Catalog,
  tests: Iterable[LoadedTest],
  outcomes: Mapping[str, Outcome] | None = None,
  target: str = "",
  profile: UcpProfile | None = None,
) -> Report:
  """Build the report for the shopping tests among the loaded tests.

  Args:
    catalog: The requirements catalog.
    tests: The loaded tests; those outside the shopping suite are ignored.
    outcomes: After a run, the tests' outcomes by test ID. A shopping test
      without one didn't run.
    target: The server the tests ran against.
    profile: The server's discovery profile, which says which version it
      implements. Without it, the rules a not-applicable test cites are the
      ones taken as not stated.

  Returns:
    The report.

  """
  rows = sorted(
    (_test_row(test) for test in tests if in_scope(test.module)),
    key=lambda row: row.test_id,
  )
  cited_by: dict[str, list[str]] = collections.defaultdict(list)
  gaps: dict[tuple[str, str], str] = {}
  # Removed rules count only in the view by release.
  removed_cited: dict[str, list[str]] = collections.defaultdict(list)
  removed_gaps: dict[tuple[str, str], str] = {}
  for row in rows:
    for rule_id in dict.fromkeys(row.rule_ids):
      status = catalog.status(rule_id)
      if status == "rule":
        cited_by[rule_id].append(row.test_id)
      elif status == "removed":
        removed_cited[rule_id].append(row.test_id)
    for rule_id, gap in row.gaps:
      status = catalog.status(rule_id)
      if status == "rule":
        gaps[(rule_id, row.test_id)] = gap
      elif status == "removed":
        removed_gaps[(rule_id, row.test_id)] = gap
  coverage = {
    rule_id: _coverage(rule_id, tests, gaps)
    for rule_id, tests in cited_by.items()
  }
  removed_coverage = {
    rule_id: _coverage(rule_id, tests, removed_gaps)
    for rule_id, tests in removed_cited.items()
  }
  rules = tuple(rule for rule in catalog.rules.values() if rule.is_rule)
  removed = tuple(rule for rule in catalog.removed.values() if rule.is_rule)
  inapplicable: frozenset[str] = frozenset()
  if outcomes is not None:
    missing = Outcome(NOT_RUN, "no outcome was recorded", OTHER)
    outcomes = MappingProxyType(
      {row.test_id: outcomes.get(row.test_id, missing) for row in rows}
    )
    inapplicable = _inapplicable(catalog, rules, cited_by, outcomes, profile)
  return Report(
    spec_commit=catalog.spec_commit,
    capabilities=tuple(
      CapabilityRow(
        capability,
        _tally(
          [rule for rule in rules if capability.name in rule.capabilities],
          coverage,
        ),
      )
      for capability in _capabilities(catalog, rules)
    ),
    total=_tally(rules, coverage),
    rules=rules,
    cited_by=MappingProxyType(
      {rule_id: tuple(ids) for rule_id, ids in sorted(cited_by.items())}
    ),
    tests=tuple(rows),
    not_rules=len(catalog.rules) - len(rules),
    outcomes=outcomes,
    target=target,
    gaps=MappingProxyType(dict(sorted(gaps.items()))),
    versions=tuple(
      _version_row(
        version, (*rules, *removed), {**coverage, **removed_coverage}
      )
      for version in catalog.versions
    ),
    inapplicable=inapplicable,
  )


def rule_groups(report: Report, capability: str) -> RuleGroups:
  """Group one capability's rules for the report's drill-down.

  Args:
    report: The report.
    capability: The capability's name.

  Returns:
    Its rules, grouped.

  """
  rules = _rules_of(report, capability)
  testable = [rule for rule in rules if rule.testable]
  not_cited = [rule for rule in testable if rule.id not in report.cited_by]
  return RuleGroups(
    covered=tuple(r for r in testable if report.coverage(r.id) == FULL),
    uncovered_must=tuple(r for r in not_cited if r.level in MUST_LEVELS),
    other=tuple(r for r in not_cited if r.level not in MUST_LEVELS),
    untestable=tuple(rule for rule in rules if not rule.testable),
    partial=tuple(r for r in testable if report.coverage(r.id) == PARTIAL),
  )


def results(report: Report, rules: Iterable[Rule]) -> dict[str, int] | None:
  """Count how the testable rules with a test fared, among some rules.

  Args:
    report: The report.
    rules: The rules to look at; only the testable ones with a test count.

  Returns:
    How many passed, failed or weren't run, then the same for the MUST and
    MUST NOT rules alone, keyed `must_passed` and so on; None when the tests
    weren't run.

  """
  if report.outcomes is None:
    return None
  keys = [*RULE_RESULTS, *(f"must_{result}" for result in RULE_RESULTS)]
  counts = dict.fromkeys(keys, 0)
  for rule in rules:
    if not rule.testable or rule.id not in report.cited_by:
      continue
    result = report.result(rule.id)
    counts[result] += 1
    if rule.level in MUST_LEVELS:
      counts[f"must_{result}"] += 1
  return counts


def not_run_by_category(
  report: Report, rules: Iterable[Rule]
) -> dict[str, dict[str, int]] | None:
  """Count why the testable rules with a test weren't run, among some rules.

  Args:
    report: The report.
    rules: The rules to look at; only the testable ones with a test whose
      result is `NOT_RUN` count.

  Returns:
    For `"all"` of them and for the `"must"` ones, how many weren't run for
    each of `SKIP_CATEGORIES`; None when the tests weren't run.

  """
  if report.outcomes is None:
    return None
  counts = {
    "all": dict.fromkeys(SKIP_CATEGORIES, 0),
    "must": dict.fromkeys(SKIP_CATEGORIES, 0),
  }
  for rule in rules:
    if not rule.testable or rule.id not in report.cited_by:
      continue
    category = report.not_run_category(rule.id)
    if category is None:
      continue
    counts["all"][category] += 1
    if rule.level in MUST_LEVELS:
      counts["must"][category] += 1
  return counts


def upgrade_list(report: Report) -> list[Rule]:
  """Return the rules the server should act on, in the catalog's order.

  The testable rules with a test that failed, and those not run because the
  fixtures declare no trigger for their tests: declaring one makes the test
  run. Rules not run for other reasons, and rules the server's version
  doesn't state, are left out.

  Args:
    report: The report, after a run.

  Returns:
    The rules; none when the tests weren't run.

  """
  if report.outcomes is None:
    return []
  return [
    rule
    for rule in report.rules
    if rule.testable
    and rule.id in report.cited_by
    and (
      report.result(rule.id) == FAILED
      or report.not_run_category(rule.id) == NO_TRIGGER
    )
  ]


def to_json(report: Report) -> dict[str, Any]:
  """Return the report as the object written to `matrix.json`.

  The fields about the run are null when the tests weren't run.
  """
  return {
    "format": FORMAT_VERSION,
    "spec_commit": report.spec_commit,
    "totals": _tally_json(report.total),
    "versions": [_version_json(row) for row in report.versions],
    "not_rules": report.not_rules,
    "markers": report.markers(),
    "run": _run_json(report),
    "capabilities": [
      {
        "name": row.capability.name,
        "kind": row.capability.kind,
        "extends": list(row.capability.extends),
        **_tally_json(row.tally),
        "results": results(report, _rules_of(report, row.capability.name)),
        "not_run_by_category": not_run_by_category(
          report, _rules_of(report, row.capability.name)
        ),
      }
      for row in report.capabilities
    ],
    "rules": [
      {
        "id": rule.id,
        "level": rule.level,
        "clause": rule.clause,
        "capabilities": list(rule.capabilities),
        "source_file": rule.source_file,
        "line": rule.line,
        "link": rule.link,
        "since": rule.since,
        "versions": list(rule.versions),
        "testable": rule.testable,
        "testable_reason": rule.testable_reason,
        "tests": list(report.cited_by.get(rule.id, ())),
        "coverage": report.coverage(rule.id),
        "gaps": {
          test_id: gap
          for test_id in report.cited_by.get(rule.id, ())
          if (gap := report.gap(rule.id, test_id)) is not None
        },
        "result": report.result(rule.id),
        "not_run_category": report.not_run_category(rule.id)
        if report.outcomes is not None
        else None,
      }
      for rule in report.rules
    ],
    "tests": [
      {
        "id": test.test_id,
        "module": test.module,
        "marker": test.kind,
        "rules": list(test.rule_ids),
        "partial": dict(test.gaps),
        "reason": test.reason,
        "version": test.version,
        "capabilities": list(test.capabilities),
        "outcome": _outcome_json(report, test.test_id),
      }
      for test in report.tests
    ],
  }


# Building.


def _capabilities(catalog: Catalog, rules: Sequence[Rule]) -> list[Capability]:
  """Return the index's capabilities, then any other a rule belongs to."""
  listed = list(catalog.capabilities)
  names = {capability.name for capability in listed}
  others = {name for rule in rules for name in rule.capabilities} - names
  return listed + [Capability(name) for name in sorted(others)]


def _inapplicable(
  catalog: Catalog,
  rules: Sequence[Rule],
  cited_by: Mapping[str, Sequence[str]],
  outcomes: Mapping[str, Outcome],
  profile: UcpProfile | None,
) -> frozenset[str]:
  """Return the IDs of the rules the server's version doesn't state.

  With the server's profile, each rule is compared with the version the
  server advertises for its capability. Without it, a rule is taken as not
  stated when a test that cites it was skipped as not applicable: such a
  test cites no rule the server's version states.
  """
  if profile is not None:
    return frozenset(
      rule.id for rule in rules if not rule_applies(rule, catalog, profile)
    )
  return frozenset(
    rule_id
    for rule_id, tests in cited_by.items()
    if any(outcomes[test_id].status == NOT_APPLICABLE for test_id in tests)
  )


def _coverage(
  rule_id: str,
  tests: Iterable[str],
  gaps: Mapping[tuple[str, str], str],
) -> str:
  """Return a rule's coverage from the tests that cite it and their gaps."""
  tests = list(tests)
  if not tests:
    return NONE
  if any((rule_id, test_id) not in gaps for test_id in tests):
    return FULL
  return PARTIAL


def _tally(rules: Sequence[Rule], coverage: Mapping[str, str]) -> Tally:
  """Count rules, testable rules and testable MUSTs, and how they're covered.

  Args:
    rules: The rules to count.
    coverage: The coverage of each rule a test cites, by rule ID.

  Returns:
    The counts.

  """
  testable = [rule for rule in rules if rule.testable]
  must = [rule for rule in testable if rule.level in MUST_LEVELS]

  def count(group: Sequence[Rule], level: str) -> int:
    return sum(coverage.get(rule.id) == level for rule in group)

  return Tally(
    rules=len(rules),
    testable=len(testable),
    testable_must=len(must),
    covered=count(testable, FULL),
    covered_must=count(must, FULL),
    partial=count(testable, PARTIAL),
    partial_must=count(must, PARTIAL),
  )


def _must_with_a_test(tally: Tally) -> int:
  """Return how many testable MUSTs some test cites, fully or in part."""
  return tally.covered_must + tally.partial_must


def _must_applicable(tally: Tally, counts: Mapping[str, int]) -> int:
  """Return how many testable MUSTs with a test the server's version states."""
  return _must_with_a_test(tally) - counts["must_not_applicable"]


def _tally_json(tally: Tally) -> dict[str, int]:
  """Return a tally's counts as JSON, with the uncovered MUSTs."""
  return {
    "rules": tally.rules,
    "testable": tally.testable,
    "testable_must": tally.testable_must,
    "covered": tally.covered,
    "covered_must": tally.covered_must,
    "partial": tally.partial,
    "partial_must": tally.partial_must,
    "uncovered_must": tally.uncovered_must,
  }


def _version_row(
  version: str, rules: Sequence[Rule], coverage: Mapping[str, str]
) -> VersionRow:
  """Count the testable MUST rules a version states, and their coverage.

  Args:
    version: A release, or `DRAFT`.
    rules: The rules to look at: the catalog's and the removed ones.
    coverage: The coverage of each rule a test cites, by rule ID.

  Returns:
    The version's row. A rule counts at the level the version states it.

  """
  stated = [
    rule
    for rule in rules
    if rule.testable and rule.level_in(version) in MUST_LEVELS
  ]
  return VersionRow(
    version=version,
    testable_must=len(stated),
    covered_must=sum(coverage.get(rule.id) == FULL for rule in stated),
    partial_must=sum(coverage.get(rule.id) == PARTIAL for rule in stated),
  )


def _version_json(row: VersionRow) -> dict[str, Any]:
  """Return a version's row as JSON, with the uncovered MUSTs."""
  return {
    "version": row.version,
    "testable_must": row.testable_must,
    "covered_must": row.covered_must,
    "partial_must": row.partial_must,
    "uncovered_must": row.uncovered_must,
  }


def _test_row(test: LoadedTest) -> TestRow:
  """Describe a loaded test for the report."""
  marker = test.marker
  return TestRow(
    test_id=test.test_id,
    module=test.module,
    kind=marker.kind if marker else UNMARKED,
    rule_ids=marker.rule_ids if marker else (),
    reason=marker.reason if marker else "",
    version=marker.version if marker else "",
    capabilities=tuple(sorted(test.capabilities)),
    gaps=marker.gaps if marker else (),
  )


def _run_json(report: Report) -> dict[str, Any] | None:
  """Return the run's target and counts as JSON, or None without a run."""
  if report.outcomes is None:
    return None
  return {
    "target": report.target,
    "tests": report.test_counts(),
    "results": results(report, report.rules),
    "not_run_by_category": not_run_by_category(report, report.rules),
    "upgrade_list": [rule.id for rule in upgrade_list(report)],
  }


def _outcome_json(report: Report, test_id: str) -> dict[str, Any] | None:
  """Return a test's outcome as JSON, or None without a run.

  A skipped test, or one that didn't run, has a category; the others have
  null.
  """
  if report.outcomes is None:
    return None
  outcome = report.outcomes[test_id]
  category = None
  if outcome.status in (SKIPPED, NOT_RUN):
    category = outcome.category or OTHER
  return {
    "status": outcome.status,
    "detail": outcome.detail,
    "category": category,
  }


def _rules_of(report: Report, capability: str) -> list[Rule]:
  """Return the rules that belong to a capability."""
  return [rule for rule in report.rules if capability in rule.capabilities]


def _rules_with_result(report: Report, result: str) -> list[Rule]:
  """Return the testable rules with a test that have the given result."""
  return [
    rule
    for rule in report.rules
    if rule.testable
    and rule.id in report.cited_by
    and report.result(rule.id) == result
  ]
