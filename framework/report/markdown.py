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


"""Markdown renderer for the shopping requirements coverage report."""

from collections.abc import Iterable, Mapping, Sequence
import re

from framework.outcomes import (
  ERROR,
  FAILED,
  NOT_APPLICABLE,
  NOT_RUN,
  PASSED,
  SKIPPED,
  Outcome,
)
from framework.report.model import (
  KIND_TITLES,
  LABELS,
  PASSED_IN_PART,
  RESULT_LISTS,
  TITLE,
  UNMARKED,
  UPGRADE_INTRO,
  UPGRADE_TITLE,
  VERSIONS_HEADER,
  VERSIONS_INTRO,
  VERSIONS_TITLE,
  CapabilityRow,
  Report,
  Tally,
  _must_with_a_test,
  _rules_of,
  _rules_with_result,
  not_run_by_category,
  results,
  rule_groups,
  upgrade_list,
)
from framework.report.text import (
  _capability_sentence,
  _headline,
  _intro,
  _marker_counts,
  _notes,
  _ordered,
  _outcome_counts,
  _outcome_label,
  _percent,
  _plain,
  _results_headline,
  _rule_header,
  _short_cap,
  _short_id,
  _short_test,
  _source_label,
  _source_url,
  _test_header,
  _test_values,
  _tests_by_kind,
  _version_label,
  _why_not_run,
)
from framework.requirements import Rule

# Characters that Markdown could read as formatting in a table cell.
_MD_SPECIAL = re.compile(r"([\\`*_\[\]<>|&~])")


def to_markdown(report: Report, findings: str | None = None) -> str:
  """Return the report as Markdown that renders on GitHub.

  Args:
    report: The report.
    findings: A link to the findings document, if there is one.

  Returns:
    The Markdown.

  """
  ran = report.outcomes is not None
  lines = [
    f"# {TITLE}",
    "",
    f"> {_intro(report, _md_code)}",
    "",
    f"**{_headline(report)}** {_marker_counts(report, _md_code)}",
  ]
  if ran:
    lines += ["", f"**{_results_headline(report)}** {_outcome_counts(report)}"]
  lines += [
    "",
    "## Summary",
    "",
    "| Capability | Extends | Rules | Testable | Fully checked | Testable MUST "
    "| MUST fully checked | MUST checked in part | MUST without a test "
    "| MUST coverage |",
    "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
  ]
  for row in _ordered(report):
    extends = ", ".join(_short_cap(name) for name in row.capability.extends)
    lines.append(
      _md_tally_row(_short_cap(row.capability.name), extends or "–", row.tally)
    )
  lines.append(
    _md_tally_row("**All rules, each counted once**", "", report.total)
  )
  if len(report.versions) > 1:
    lines += ["", *_md_versions(report)]
  if ran:
    lines += ["", *_md_results(report)]
  for row in _ordered(report):
    lines += ["", *_md_capability(report, row)]
  lines += ["", *_md_tests(report), "", "## Notes", ""]
  lines += [
    f"- **{label}:** {text}"
    for label, text in _notes(report, _md_code, _md_link, findings)
  ]
  return "\n".join(lines) + "\n"


def _md_code(text: str) -> str:
  """Return text as Markdown code."""
  return f"`{text}`"


def _md_link(text: str, href: str) -> str:
  """Return a Markdown link."""
  return f"[{text}]({href})"


def _md_cell(text: str) -> str:
  """Return text for a Markdown table cell."""
  parts = _plain(text).split("`")
  parts[::2] = [part.replace("<", "&lt;") for part in parts[::2]]
  return "`".join(parts).replace("|", "\\|")


def _md_table(
  header: Sequence[str], rows: Iterable[Sequence[str]]
) -> list[str]:
  """Return a Markdown table."""
  lines = [
    "| " + " | ".join(header) + " |",
    "|" + " --- |" * len(header),
  ]
  lines += ["| " + " | ".join(row) + " |" for row in rows]
  return lines


def _md_tally_row(label: str, extends: str, tally: Tally) -> str:
  """Return a summary row."""
  cells = [
    label,
    extends,
    tally.rules,
    tally.testable,
    tally.covered,
    tally.testable_must,
    tally.covered_must,
    tally.partial_must,
    tally.uncovered_must,
    _percent(tally.must_coverage),
  ]
  return "| " + " | ".join(str(cell) for cell in cells) + " |"


def _md_versions(report: Report) -> list[str]:
  """Return the view by release."""
  lines = [
    f"### {VERSIONS_TITLE}",
    "",
    VERSIONS_INTRO,
    "",
    "| " + " | ".join(VERSIONS_HEADER) + " |",
    "| --- |" + " ---: |" * (len(VERSIONS_HEADER) - 1),
  ]
  for row in report.versions:
    cells = [
      _version_label(report, row.version),
      row.testable_must,
      row.covered_must,
      row.partial_must,
      row.uncovered_must,
      _percent(row.must_coverage),
    ]
    lines.append("| " + " | ".join(str(cell) for cell in cells) + " |")
  return lines


def _md_plain(text: str) -> str:
  """Return text, such as a failure message, as Markdown with no formatting."""
  return _MD_SPECIAL.sub(r"\\\1", " ".join(text.split()))


def _md_result(status: str) -> str:
  """Return a result or outcome; failures and errors are bold."""
  label = LABELS[status]
  return f"**{label}**" if status in (FAILED, ERROR) else label


def _md_outcome(outcome: Outcome) -> str:
  """Return a test's outcome, with its category and detail."""
  result = _md_result(outcome.status)
  if outcome.status == SKIPPED:
    result = _outcome_label(outcome)
  return f"{result}: {_md_plain(outcome.detail)}" if outcome.detail else result


def _md_test(
  report: Report, test_id: str, detail: bool = False, gap: str | None = None
) -> str:
  """Return a test's name, its gap for a partly checked rule, and outcome."""
  name = f"`{_short_test(test_id)}`"
  if gap is not None:
    name += f" (in part: {_md_plain(gap)})"
  if report.outcomes is None:
    return name
  outcome = report.outcomes[test_id]
  if detail:
    return f"{name} {_md_outcome(outcome)}"
  return f"{name} {_md_result(outcome.status)}"


def _md_results(report: Report) -> list[str]:
  """Return the results section."""
  lines = [
    "## Results",
    "",
    "| Capability | With a test | Passed | Passed in part | Failed | Error "
    "| Not run | Not applicable | MUST with a test | MUST passed "
    "| MUST passed in part | MUST failed | MUST error | MUST not run "
    "| MUST not applicable |",
    "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: "
    "| ---: | ---: | ---: | ---: | ---: |",
  ]
  for row in _ordered(report):
    counts = results(report, _rules_of(report, row.capability.name))
    lines.append(
      _md_results_row(_short_cap(row.capability.name), row.tally, counts)
    )
  lines.append(
    _md_results_row(
      "**All rules, each counted once**",
      report.total,
      results(report, report.rules),
    )
  )
  upgrades = upgrade_list(report)
  lines += ["", f"### {UPGRADE_TITLE}: {len(upgrades)}", "", UPGRADE_INTRO, ""]
  lines += _md_rules(report, upgrades, "outcomes")
  by_category = not_run_by_category(report, report.rules) or {}
  for title, result in RESULT_LISTS:
    rules = _rules_with_result(report, result)
    lines += ["", f"### {title}: {len(rules)}", ""]
    if result == NOT_RUN and rules:
      lines += [_why_not_run(by_category["all"]), ""]
    lines += _md_rules(report, rules, "outcomes")
  return lines


def _md_results_row(label: str, tally: Tally, counts: Mapping[str, int]) -> str:
  """Return a row of the results table."""
  cells = [
    label,
    tally.covered + tally.partial,
    counts[PASSED],
    counts[PASSED_IN_PART],
    counts[FAILED],
    counts[ERROR],
    counts[NOT_RUN],
    counts[NOT_APPLICABLE],
    _must_with_a_test(tally),
    counts["must_passed"],
    counts["must_passed_in_part"],
    counts["must_failed"],
    counts["must_error"],
    counts["must_not_run"],
    counts["must_not_applicable"],
  ]
  return "| " + " | ".join(str(cell) for cell in cells) + " |"


def _md_capability(report: Report, row: CapabilityRow) -> list[str]:
  """Return a capability's section."""
  groups = rule_groups(report, row.capability.name)
  return [
    f"## {_short_cap(row.capability.name)}",
    "",
    _capability_sentence(report, row, _md_code),
    "",
    f"### Rules fully checked by a test: {len(groups.covered)}",
    "",
    *_md_rules(report, groups.covered, "tests"),
    "",
    f"### Rules checked only in part: {len(groups.partial)}",
    "",
    *_md_rules(report, groups.partial, "tests"),
    "",
    "### Testable MUST and MUST NOT rules without a test: "
    f"{len(groups.uncovered_must)}",
    "",
    *_md_rules(report, groups.uncovered_must, ""),
    "",
    "<details>",
    "<summary>Other testable rules without a test: "
    f"{len(groups.other)}</summary>",
    "",
    *_md_rules(report, groups.other, ""),
    "",
    "</details>",
    "",
    "<details>",
    f"<summary>Not testable by this suite: {len(groups.untestable)}</summary>",
    "",
    *_md_rules(report, groups.untestable, "why"),
    "",
    "</details>",
  ]


def _md_rules(report: Report, rules: Sequence[Rule], extra: str) -> list[str]:
  """Return a table of rules, or "None."; `extra` adds a column.

  Args:
    report: The report.
    rules: The rules.
    extra: "tests" for the tests that cite each rule, with their outcomes
      and the rule's result after a run; "outcomes" for those tests with
      their outcomes' details; "why" for why a rule isn't testable; or ""
      for no extra column. A test that checks the rule only in part shows
      what it leaves out.

  Returns:
    The table's lines.

  """
  if not rules:
    return ["None."]
  with_result = extra == "tests" and report.outcomes is not None
  rows = []
  for rule in rules:
    cells = [_short_id(rule.id), rule.level]
    if with_result:
      cells.append(_md_result(report.result(rule.id)))
    cells.append(_md_cell(rule.clause))
    if extra in ("tests", "outcomes"):
      tests = report.cited_by.get(rule.id, ())
      detail = extra == "outcomes"
      cells.append(
        "<br>".join(
          _md_test(report, t, detail, report.gap(rule.id, t)) for t in tests
        )
      )
    elif extra == "why":
      cells.append(_md_cell(rule.testable_reason))
    url = _source_url(report, rule)
    label = _source_label(rule)
    cells.append(f"[{label}]({url})" if url else label)
    rows.append(cells)
  return _md_table(_rule_header(extra, with_result), rows)


def _md_tests(report: Report) -> list[str]:
  """Return the tests section."""
  with_result = report.outcomes is not None
  lines = ["## Tests"]
  for kind, tests in _tests_by_kind(report):
    if kind == UNMARKED and not tests:
      continue
    marker = "" if kind == UNMARKED else f" (`{kind}`)"
    lines += ["", f"### {KIND_TITLES[kind]}{marker}: {len(tests)}", ""]
    if not tests:
      lines.append("None.")
      continue
    rows = []
    for test in tests:
      values = _test_values(test)
      row = [f"`{values[0]}`", f"`{values[1]}`", *map(_md_cell, values[2:])]
      if with_result:
        row.append(_md_outcome(report.outcomes[test.test_id]))
      rows.append(row)
    lines += _md_table(_test_header(kind, with_result), rows)
  return lines
