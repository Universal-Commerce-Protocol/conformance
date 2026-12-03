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


"""Shared prose, labels, and console summary for coverage reports."""

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
import re

from framework.decorators import MARKER_KINDS
from framework.outcomes import (
  ERROR,
  FAILED,
  NOT_APPLICABLE,
  NOT_RUN,
  OTHER,
  PASSED,
  SKIP_CATEGORIES,
  SKIP_LABELS,
  SKIPPED,
  STATUSES,
  Outcome,
)
from framework.report.model import (
  CAPABILITY_PREFIX,
  FINDINGS_FILE,
  ID_PREFIX,
  LABELS,
  MUST_LEVELS,
  RULE_RESULTS,
  SPEC_PAGES,
  SPEC_REPO,
  UNMARKED,
  UPGRADE_TITLE,
  CapabilityRow,
  Report,
  TestRow,
  _must_applicable,
  _must_with_a_test,
  _rules_of,
  not_run_by_category,
  results,
  upgrade_list,
)
from framework.requirements import DRAFT, Rule

# A Markdown link, with the attribute list that may follow it, as in
# `[RFC 9535](https://www.rfc-editor.org/rfc/rfc9535){ target="_blank" }`.
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)(?:\{[^}]*\})?")


def summary(report: Report, paths: Sequence[Path]) -> str:
  """Return a few lines for the console about a written report."""
  total = report.total
  share = total.must_coverage
  commit = report.spec_commit[:8] or "an unknown commit"
  if len({path.parent for path in paths}) == 1:
    names = ", ".join(path.name for path in paths)
    where = f"{paths[0].parent} ({names})"
  else:
    where = ", ".join(str(path) for path in paths)
  text = (
    f"Requirements report: {where}\n"
    f"  catalog at {commit}: {total.rules} rules, {total.testable} "
    f"testable, {total.testable_must} of them MUST or MUST NOT\n"
    f"  {len(report.tests)} tests cite {len(report.cited_by)} rules; "
    f"{total.covered_must} of the {total.testable_must} testable MUST and "
    f"MUST NOT rules are fully checked by a test"
    + (f" ({share:.0%})" if share is not None else "")
    + (
      f", {total.partial_must} more only in part" if total.partial_must else ""
    )
    + f", {total.uncovered_must} have no test\n"
  )
  counts = results(report, report.rules)
  if counts is not None:
    against = f" against {report.target}" if report.target else ""
    not_applicable = counts["must_not_applicable"]
    text += (
      f"  results{against}: {counts['must_passed']} of the "
      f"{_must_applicable(total, counts)} testable MUST and MUST NOT rules "
      f"with a test passed{_passed_in_part(counts['must_passed_in_part'])}, "
      f"{counts['must_failed']} failed"
      f"{_hit_error(counts['must_error'])}, "
      f"{_not_run(counts['must_not_run'])}"
      + (f", {_not_applicable(not_applicable)}" if not_applicable else "")
      + "\n"
    )
    by_category = not_run_by_category(report, report.rules)
    if by_category and counts["must_not_run"]:
      why = _why_not_run(by_category["must"], "MUST and MUST NOT ")
      text += f"  {why[0].lower()}{why[1:].rstrip('.')}\n"
    upgrades = upgrade_list(report)
    must = sum(rule.level in MUST_LEVELS for rule in upgrades)
    text += (
      f"  {UPGRADE_TITLE.lower()}: {len(upgrades)} rules ({must} MUST or MUST "
      "NOT) failed or lack a trigger\n"
    )
  return text


# Wording shared by the Markdown and the HTML. `code` and `link` format
# code and links for the output; the rest of the wording needs no escaping.


def _intro(report: Report, code: Callable[[str], str]) -> str:
  """Return the sentence that says what the report is."""
  commit = report.spec_commit[:8] or "an unknown commit"
  covered = (
    f"A rule counts as covered when a test's {code('spec_assert')} marker "
    f"cites it as fully checked; one cited only with {code('partly')} "
    "counts as checked in part."
  )
  if report.outcomes is None:
    return (
      f"Built from the requirements catalog at {code(commit)} and the "
      f"shopping tests' markers. {covered} The report says which rules have "
      "a test, not whether the tests pass."
    )
  run = f"a run against {code(report.target)}" if report.target else "a run"
  text = (
    f"Built from the requirements catalog at {code(commit)}, the shopping "
    f"tests' markers and {run}. {covered} A rule passed when at least one "
    "test that checks it fully passed and none failed or hit an error, "
    f"passed in part when only {code('partly')} tests passed, failed when "
    "any of them failed an assertion, hit an error when none failed and one "
    "raised an unexpected exception before checking it, and wasn't run when "
    "none of them ran."
  )
  if report.inapplicable:
    text += (
      " A rule the version the server implements doesn't state is not "
      "applicable, and neither passes nor fails."
    )
  return text


def _headline(report: Report) -> str:
  """Return the sentence with the coverage numbers."""
  total = report.total
  text = (
    f"{total.covered_must} of the {total.testable_must} testable MUST and "
    "MUST NOT rules are fully checked by a test "
    f"({_percent(total.must_coverage)}), and {total.covered} of the "
    f"{total.testable} testable rules."
  )
  if total.partial_must:
    rules = "rule is" if total.partial_must == 1 else "rules are"
    text += (
      f" {total.partial_must} more MUST and MUST NOT {rules} checked only in "
      "part."
    )
  return text


def _marker_parts(report: Report, code: Callable[[str], str]) -> list[str]:
  """Return how many tests carry each kind of marker, as phrases."""
  markers = report.markers()
  return [
    f"{markers['spec_assert']} cite rules",
    *(f"{markers[kind]} {code(kind)}" for kind in MARKER_KINDS[1:]),
    f"{markers[UNMARKED]} unmarked",
  ]


def _marker_counts(report: Report, code: Callable[[str], str]) -> str:
  """Return the sentence with the marker counts."""
  parts = ", ".join(_marker_parts(report, code))
  return f"{len(report.tests)} shopping tests: {parts}."


def _results_headline(report: Report) -> str:
  """Return the sentence with the results for the testable MUSTs."""
  counts = results(report, report.rules) or dict.fromkeys(
    (*RULE_RESULTS, *(f"must_{result}" for result in RULE_RESULTS)), 0
  )
  text = (
    f"Of the {_must_applicable(report.total, counts)} testable MUST and MUST "
    f"NOT rules with a test, {counts['must_passed']} passed"
    f"{_passed_in_part(counts['must_passed_in_part'])}, "
    f"{counts['must_failed']} failed{_hit_error(counts['must_error'])} and "
    f"{_not_run(counts['must_not_run'])}."
    + _not_applicable_sentence(counts["must_not_applicable"])
  )
  by_category = not_run_by_category(report, report.rules)
  if by_category and counts["must_not_run"]:
    text += f" {_why_not_run(by_category['must'], 'MUST and MUST NOT ')}"
  return text


def _outcome_counts(report: Report) -> str:
  """Return the sentence with how many tests had each outcome."""
  counts = report.test_counts() or dict.fromkeys(STATUSES, 0)
  errors = "error" if counts[ERROR] == 1 else "errors"
  return (
    f"Test outcomes: {counts[PASSED]} passed, {counts[FAILED]} failed, "
    f"{counts[ERROR]} {errors}, {counts[SKIPPED]} skipped, "
    f"{counts[NOT_APPLICABLE]} not applicable, {counts[NOT_RUN]} not run."
  )


def _passed_in_part(count: int) -> str:
  """Return how many rules passed only in part, or '' when none did."""
  return f", {count} passed in part" if count else ""


def _hit_error(count: int) -> str:
  """Return how many rules hit an error, or '' when none did."""
  return f", {count} hit an error" if count else ""


def _not_run(count: int) -> str:
  """Return how many rules weren't run, as a phrase."""
  return f"{count} wasn't run" if count == 1 else f"{count} weren't run"


def _why_not_run(counts: Mapping[str, int], levels: str = "") -> str:
  """Return the sentence that breaks down why rules weren't run.

  Args:
    counts: How many rules weren't run for each of `SKIP_CATEGORIES`.
    levels: What the rules are, such as "MUST and MUST NOT ", or "" for
      rules of every level.

  Returns:
    The sentence, such as "The 3 MUST and MUST NOT rules that weren't run,
    by reason: no trigger declared 2, environment 1."; "" when none.

  """
  total = sum(counts.values())
  if not total:
    return ""
  parts = ", ".join(
    f"{SKIP_LABELS[category]} {counts[category]}"
    for category in SKIP_CATEGORIES
    if counts[category]
  )
  rules = f"{levels}rule" if total == 1 else f"{levels}rules"
  verb = "wasn't" if total == 1 else "weren't"
  return f"The {total} {rules} that {verb} run, by reason: {parts}."


def _outcome_label(outcome: Outcome) -> str:
  """Return an outcome's label, with a skip's category in brackets."""
  label = LABELS[outcome.status]
  if outcome.status == SKIPPED and outcome.category not in ("", OTHER):
    return f"{label} ({SKIP_LABELS[outcome.category]})"
  return label


_APPLIES_TAIL = "apply to the version the server implements"


def _not_applicable(count: int) -> str:
  """Return how many rules the server's version doesn't state, as a phrase."""
  verb = "doesn't" if count == 1 else "don't"
  return f"{count} {verb} {_APPLIES_TAIL}"


def _not_applicable_sentence(count: int) -> str:
  """Return the sentence about rules with a test that don't apply, or ""."""
  if not count:
    return ""
  if count == 1:
    return f" 1 more rule with a test doesn't {_APPLIES_TAIL}."
  return f" {count} more rules with a test don't {_APPLIES_TAIL}."


def _capability_sentence(
  report: Report, row: CapabilityRow, code: Callable[[str], str]
) -> str:
  """Return the sentence that introduces a capability's section."""
  capability, tally = row.capability, row.tally
  if capability.kind == "extension" and capability.extends:
    parents = ", ".join(_short_cap(name) for name in capability.extends)
    kind = f"an extension of {parents}"
  elif capability.kind == "extension":
    kind = "an extension"
  else:
    kind = "a capability"
  sentence = (
    f"{code(capability.name)}, {kind}: {tally.rules} rules, "
    f"{tally.testable} of them testable. {tally.covered_must} of its "
    f"{tally.testable_must} testable MUST and MUST NOT rules are fully "
    f"checked by a test ({_percent(tally.must_coverage)})"
    + (f", and {tally.partial_must} more in part" if tally.partial_must else "")
    + "."
  )
  counts = results(report, _rules_of(report, capability.name))
  with_a_test = _must_with_a_test(tally)
  if counts is not None and with_a_test:
    applicable = _must_applicable(tally, counts)
    not_applicable = counts["must_not_applicable"]
    if applicable:
      lead = (
        f"Of the {applicable} with a test"
        if tally.partial_must or not_applicable
        else f"Of those {applicable}"
      )
      sentence += (
        f" {lead}, {counts['must_passed']} passed"
        f"{_passed_in_part(counts['must_passed_in_part'])}, "
        f"{counts['must_failed']} failed{_hit_error(counts['must_error'])} "
        f"and {_not_run(counts['must_not_run'])}."
      )
    sentence += _not_applicable_sentence(not_applicable)
  return sentence


def _notes(
  report: Report,
  code: Callable[[str], str],
  link: Callable[[str, str], str],
  findings: str | None,
) -> list[tuple[str, str]]:
  """Return the notes at the end of the report, as labels and text."""
  commit = report.spec_commit[:8] or "an unknown commit"
  notes = []
  if findings:
    notes.append(
      (
        "Findings",
        f"{link(FINDINGS_FILE, findings)} reviews each claim and lists the "
        "spec and test findings from marking the tests.",
      )
    )
  if report.not_rules == 1:
    left_out = ", and the sentence the review found isn't a rule is left out"
  elif report.not_rules:
    left_out = (
      f", and the {report.not_rules} sentences the review found aren't rules "
      "are left out"
    )
  else:
    left_out = ""
  notes += [
    (
      "IDs",
      f"Rule IDs drop the {code(ID_PREFIX)} prefix. They are stable within "
      "this suite until official IDs are issued in the specification.",
    ),
    (
      "Catalog",
      f"Rules stated in the specification pages under {code(SPEC_PAGES)} at "
      f"{code(commit)}. Keyword sentences in schema field descriptions "
      f"aren't included{left_out}.",
    ),
    (
      "Testable",
      "This suite plays the platform and calls a business over REST, so a "
      "rule is testable when it is on a transport-neutral or REST page and "
      "aimed at the business, as corrected by the review.",
    ),
    ("MUST", "Counts MUST and MUST NOT."),
  ]
  if len(report.versions) > 1:
    notes.append(
      (
        "Releases",
        "The view by release counts the testable MUST and MUST NOT rules "
        "each release states, at the level it states them. A rule only "
        "older releases state is a removed rule: it counts in those "
        f"releases, never in {code(DRAFT)}, the catalog's own version.",
      )
    )
  if report.gaps:
    notes.append(
      (
        "Partial claims",
        f"A test cites a rule with {code('partly')} when its assertions "
        "check only part of it, and says what they leave out. A rule only "
        "such tests cite counts as checked in part, not covered.",
      )
    )
  if report.outcomes is not None:
    notes.append(
      (
        "Results",
        "A rule is reported as passed only when at least one test that checks "
        "it fully passed and none failed or hit an error. When only "
        f"{code('partly')} tests passed (including when a full check was "
        f"skipped), the rule is reported as {code('passed_in_part')} so "
        "headline pass counts stay conservative. A skipped test counts as not "
        "run. An unexpected exception in a test gives the rule result "
        f"{code('error')}, separate from {code('failed')}, unless another "
        "test for the rule failed an assertion: the crash prevented the test "
        "from checking the rule. Because outcomes are recorded per test "
        "method, a failure or error in a test that cites more than one rule "
        "applies to every rule it cites, even if the test stopped at an "
        "earlier assertion. A test is not applicable when the version the "
        "server implements states none of the rules it cites, and a rule is "
        "not applicable when that version doesn't state it: neither counts "
        "for or against the server.",
      )
    )
    notes.append(
      (
        "Skips",
        "A skipped test says why: no trigger declared (the fixtures lack "
        "what it needs), environment (the run's own settings or "
        "surroundings), not exercised (the server's responses gave it "
        "nothing to check), capability not advertised, or another reason. A "
        "rule that wasn't run takes the first of those its tests give, in "
        f"that order. The {UPGRADE_TITLE.lower()} is the rules that failed "
        "plus those not run for want of a trigger: the ones a server can act "
        "on.",
      )
    )
  shared = sum(len(rule.capabilities) > 1 for rule in report.rules)
  if shared:
    rules = "1 rule belongs" if shared == 1 else f"{shared} rules belong"
    notes.append(
      (
        "Shared rules",
        f"{rules} to more than one capability. Each capability counts "
        "them; the total counts each rule once.",
      )
    )
  return notes


def _ordered(report: Report) -> list[CapabilityRow]:
  """Return the capabilities, then the extensions, in the index's order."""
  rows = list(report.capabilities)
  return [row for row in rows if row.capability.kind != "extension"] + [
    row for row in rows if row.capability.kind == "extension"
  ]


def _tests_by_kind(report: Report) -> list[tuple[str, list[TestRow]]]:
  """Return the tests grouped by marker kind, in the kinds' order."""
  return [
    (kind, [test for test in report.tests if test.kind == kind])
    for kind in (*MARKER_KINDS, UNMARKED)
  ]


def _test_header(kind: str, with_result: bool = False) -> list[str]:
  """Return the column titles for tests of one kind."""
  if kind == "spec_assert":
    header = ["Test", "File", "Rules"]
  elif kind == "older_version":
    header = ["Test", "File", "Release", "What changed"]
  elif kind == UNMARKED:
    header = ["Test", "File"]
  else:
    header = ["Test", "File", "Reason"]
  return [*header, "Result"] if with_result else header


def _test_values(test: TestRow) -> list[str]:
  """Return what the report shows for a test, in its columns' order."""
  values = [_short_test(test.test_id), test.module.replace(".", "/") + ".py"]
  if test.kind == "spec_assert":
    partial = {rule_id for rule_id, _ in test.gaps}
    values.append(
      ", ".join(
        _short_id(rule_id) + (" (in part)" if rule_id in partial else "")
        for rule_id in test.rule_ids
      )
    )
  elif test.kind == "older_version":
    values += [test.version, test.reason]
  elif test.kind != UNMARKED:
    values.append(test.reason)
  return values


def _rule_header(extra: str, with_result: bool = False) -> list[str]:
  """Return the column titles for a table of rules."""
  title = {"tests": "Tests", "outcomes": "Tests", "why": "Why not testable"}
  return [
    "Rule",
    "Level",
    *(["Result"] if with_result else []),
    "Text",
    *([title[extra]] if extra in title else []),
    "Source",
  ]


def _short_id(rule_id: str) -> str:
  """Return a rule ID without its common prefix."""
  return rule_id.removeprefix(ID_PREFIX)


def _short_cap(name: str) -> str:
  """Return a capability's name without its common prefix."""
  return name.removeprefix(CAPABILITY_PREFIX)


def _short_test(test_id: str) -> str:
  """Return a test's class and method from its ID."""
  return ".".join(test_id.rsplit(".", 2)[-2:])


def _percent(share: float | None) -> str:
  """Return a share as a percentage, or a dash when there is none."""
  return "–" if share is None else f"{share:.0%}"


def _version_label(report: Report, version: str) -> str:
  """Return a version's label: a release, or the draft with its commit."""
  if version == DRAFT and report.spec_commit:
    return f"{DRAFT} ({report.spec_commit[:8]})"
  return version


def _source_label(rule: Rule) -> str:
  """Return the page and line a rule is on."""
  return f"{rule.source_file.removeprefix(SPEC_PAGES)}:{rule.line}"


def _source_url(report: Report, rule: Rule) -> str:
  """Return a link to a rule's line at the catalog's commit, if known."""
  if not report.spec_commit:
    return ""
  return (
    f"{SPEC_REPO}/blob/{report.spec_commit}/{rule.source_file}"
    f"?plain=1#L{rule.line}"
  )


def _plain(text: str) -> str:
  """Return text on one line, with Markdown links reduced to their text."""
  return " ".join(_LINK.sub(r"\1", text).split())
