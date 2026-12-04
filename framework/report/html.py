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


"""Self-contained HTML renderer for the requirements coverage report."""

from collections.abc import Iterable, Mapping, Sequence
import html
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
  RULE_RESULTS,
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
  _must_applicable,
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
  _intro,
  _marker_parts,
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

# Single-pass inline code or bold so `**...**` inside code stays literal.
_INLINE = re.compile(r"`([^`]+)`|\*\*([^*]+)\*\*")
_CSS = """
body { font: 14px/1.45 -apple-system, "Segoe UI", Roboto, Helvetica, Arial,
  sans-serif; color: #1f2328; max-width: 1200px; margin: 0 auto;
  padding: 24px; }
h1 { font-size: 26px; margin: 0 0 8px; }
h2 { border-bottom: 1px solid #d0d7de; padding-bottom: 4px; margin-top: 36px; }
h3 { margin-top: 28px; }
code { font: 12px ui-monospace, SFMono-Regular, Menlo, monospace;
  background: #f6f8fa; padding: 1px 4px; border-radius: 4px; }
a { color: #0969da; }
.note { color: #59636e; }
nav a { margin-right: 16px; }
.cards { display: flex; flex-wrap: wrap; gap: 12px; margin: 20px 0; }
.card { flex: 1 1 0; min-width: 180px; border: 1px solid #d0d7de;
  border-radius: 8px; padding: 12px 16px; }
.card .big { font-size: 26px; font-weight: 600; }
table { border-collapse: collapse; width: 100%; margin: 8px 0 16px; }
th, td { border: 1px solid #d0d7de; padding: 4px 8px; text-align: left;
  vertical-align: top; }
th { background: #f6f8fa; }
td.num { text-align: right; white-space: nowrap; }
td.id, td.level, td.result, td.cov { white-space: nowrap; }
tr.total td { font-weight: 600; background: #f6f8fa; }
.bar { display: inline-block; width: 90px; height: 10px; border-radius: 5px;
  background: #eaeef2; vertical-align: middle; overflow: hidden; }
.bar span { display: block; height: 100%; background: #1a7f37; }
.stack { display: inline-flex; width: 90px; height: 10px; border-radius: 5px;
  background: #eaeef2; vertical-align: middle; overflow: hidden; }
.stack .pass { background: #1a7f37; }
.stack .part { background: #1b7c83; }
.stack .fail { background: #cf222e; }
.stack .err { background: #bc4c00; }
.stack .skip { background: #bf8700; }
.stack .na { background: #8c959f; }
.r-passed { color: #1a7f37; }
.r-passed_in_part { color: #1b7c83; }
.r-failed, .r-error { color: #cf222e; font-weight: 600; }
.r-skipped, .r-not_run { color: #9a6700; }
.r-not_applicable { color: #59636e; }
details { margin: 10px 0; }
summary { cursor: pointer; font-weight: 600; }
"""


def to_html(report: Report, findings: str | None = None) -> str:
  """Return the report as one HTML page with no external resources.

  Args:
    report: The report.
    findings: A link to the findings document, if there is one.

  Returns:
    The HTML.

  """
  total = report.total
  ran = report.outcomes is not None
  sections = [
    ("summary", "Summary"),
    *([("results", "Results")] if ran else []),
    ("capabilities", "Capabilities"),
    ("tests", "Tests"),
    ("notes", "Notes"),
  ]
  nav = "".join(
    f'<a href="#{anchor}">{title}</a>' for anchor, title in sections
  )
  head = [
    "<!DOCTYPE html>",
    '<html lang="en">',
    "<head>",
    '<meta charset="utf-8">',
    '<meta name="viewport" content="width=device-width, initial-scale=1">',
    f"<title>{TITLE}</title>",
    f"<style>{_CSS}</style>",
    "</head>",
    "<body>",
    f"<h1>{TITLE}</h1>",
    f'<p class="note">{_intro(report, _html_code)}</p>',
    '<div class="cards">',
    _card(
      f"{total.covered_must} / {total.testable_must}",
      "testable MUST and MUST NOT rules are fully checked by a test "
      f"({_percent(total.must_coverage)})",
    ),
    *(
      [
        _card(
          str(total.partial_must),
          "more testable MUST and MUST NOT rules are checked only in part",
        )
      ]
      if total.partial_must
      else []
    ),
    _card(
      f"{total.covered} / {total.testable}",
      "testable rules are fully checked by a test",
    ),
    _card(str(total.rules), "rules in the catalog"),
    _card(
      str(len(report.tests)),
      "shopping tests: " + ", ".join(_marker_parts(report, _html_code)),
    ),
    *([_results_card(report)] if ran else []),
    "</div>",
    f"<nav>{nav}</nav>",
    '<h2 id="summary">Summary</h2>',
    _html_summary(report),
    *([_html_versions(report)] if len(report.versions) > 1 else []),
    *(['<h2 id="results">Results</h2>', _html_results(report)] if ran else []),
    '<h2 id="capabilities">Capabilities</h2>',
  ]
  body = [_html_capability(report, row) for row in _ordered(report)]
  notes = "".join(
    f"<li><strong>{label}:</strong> {text}</li>"
    for label, text in _notes(report, _html_code, _html_link, findings)
  )
  tail = [
    _html_tests(report),
    '<h2 id="notes">Notes</h2>',
    f"<ul>{notes}</ul>",
    "</body>",
    "</html>",
  ]
  return "\n".join([*head, *body, *tail]) + "\n"


def _html_code(text: str) -> str:
  """Return text as HTML code."""
  return f"<code>{html.escape(text)}</code>"


def _html_link(text: str, href: str) -> str:
  """Return an HTML link."""
  return f'<a href="{html.escape(href)}">{html.escape(text)}</a>'


def _html_text(text: str) -> str:
  """Return text as HTML, keeping its code spans and bold."""
  escaped = html.escape(_plain(text), quote=False)

  def _replace(match: re.Match[str]) -> str:
    code, bold = match.groups()
    if code is not None:
      return f"<code>{code}</code>"
    return f"<strong>{bold}</strong>"

  return _INLINE.sub(_replace, escaped)


def _html_table(header: Sequence[str], rows: Iterable[Sequence[str]]) -> str:
  """Return an HTML table; the cells are HTML already."""
  lines = [
    "<table>",
    "<tr>" + "".join(f"<th>{h}</th>" for h in header) + "</tr>",
  ]
  lines += ["<tr>" + "".join(row) + "</tr>" for row in rows]
  lines.append("</table>")
  return "\n".join(lines)


def _card(big: str, label: str) -> str:
  """Return a headline number with its label."""
  return f'<div class="card"><div class="big">{big}</div>{label}</div>'


def _anchor(name: str) -> str:
  """Return the HTML ID of a capability's section."""
  return "cap-" + _short_cap(name).replace(".", "-")


def _html_summary(report: Report) -> str:
  """Return the summary table."""
  header = [
    "Capability",
    "Extends",
    "Rules",
    "Testable",
    "Fully checked",
    "Testable MUST",
    "MUST fully checked",
    "MUST checked in part",
    "MUST without a test",
    "MUST coverage",
  ]
  rows = []
  for row in _ordered(report):
    name = row.capability.name
    label = _html_link(_short_cap(name), f"#{_anchor(name)}")
    extends = ", ".join(_short_cap(parent) for parent in row.capability.extends)
    rows.append(
      _html_tally_cells(label, html.escape(extends or "–"), row.tally)
    )
  total = _html_tally_cells("All rules, each counted once", "", report.total)
  table = _html_table(header, rows)
  return table.replace("</table>", f'<tr class="total">{total}</tr>\n</table>')


def _html_tally_cells(label: str, extends: str, tally: Tally) -> str:
  """Return a summary row's cells."""
  share = tally.must_coverage
  width = 0 if share is None else round(100 * share)
  numbers = "".join(
    f'<td class="num">{value}</td>'
    for value in (
      tally.rules,
      tally.testable,
      tally.covered,
      tally.testable_must,
      tally.covered_must,
      tally.partial_must,
      tally.uncovered_must,
    )
  )
  bar = f'<span class="bar"><span style="width: {width}%"></span></span>'
  return (
    f"<td>{label}</td><td>{extends}</td>{numbers}"
    f'<td class="cov">{bar} {_percent(share)}</td>'
  )


def _html_versions(report: Report) -> str:
  """Return the view by release."""
  rows = []
  for row in report.versions:
    share = row.must_coverage
    width = 0 if share is None else round(100 * share)
    numbers = "".join(
      f'<td class="num">{value}</td>'
      for value in (
        row.testable_must,
        row.covered_must,
        row.partial_must,
        row.uncovered_must,
      )
    )
    bar = f'<span class="bar"><span style="width: {width}%"></span></span>'
    rows.append(
      f"<td>{html.escape(_version_label(report, row.version))}</td>"
      f'{numbers}<td class="cov">{bar} {_percent(share)}</td>'
    )
  return "\n".join(
    [
      f"<h3>{VERSIONS_TITLE}</h3>",
      f"<p>{VERSIONS_INTRO}</p>",
      _html_table(VERSIONS_HEADER, rows),
    ]
  )


def _html_result(status: str) -> str:
  """Return a result or outcome, colored by the stylesheet."""
  return f'<span class="r-{status}">{LABELS[status]}</span>'


def _html_outcome(outcome: Outcome, detail: bool = True) -> str:
  """Return a test's outcome, with its detail unless asked not to.

  A skipped test's category follows its label.
  """
  label = _outcome_label(outcome) if outcome.status == SKIPPED else None
  result = (
    f'<span class="r-{outcome.status}">{html.escape(label)}</span>'
    if label
    else _html_result(outcome.status)
  )
  if detail and outcome.detail:
    return f"{result}: {html.escape(outcome.detail)}"
  return result


def _html_test(
  report: Report, test_id: str, detail: bool = False, gap: str | None = None
) -> str:
  """Return a test's name, its gap for a partly checked rule, and outcome."""
  name = _html_code(_short_test(test_id))
  if gap is not None:
    name += f" (in part: {html.escape(gap)})"
  if report.outcomes is None:
    return name
  return f"{name} {_html_outcome(report.outcomes[test_id], detail)}"


def _results_card(report: Report) -> str:
  """Return the headline card for the results."""
  counts = results(report, report.rules) or dict.fromkeys(
    (*RULE_RESULTS, *(f"must_{result}" for result in RULE_RESULTS)), 0
  )
  not_applicable = counts["must_not_applicable"]
  passed_in_part = counts["must_passed_in_part"]
  return _card(
    f"{counts['must_passed']} / {_must_applicable(report.total, counts)}",
    "testable MUST and MUST NOT rules with a test passed"
    + (f" ({passed_in_part} more passed in part)" if passed_in_part else "")
    + f": {counts['must_failed']} failed"
    + (f", {counts['must_error']} error" if counts["must_error"] else "")
    + f", {counts['must_not_run']} not run"
    + (f", {not_applicable} more not applicable" if not_applicable else ""),
  )


def _html_results(report: Report) -> str:
  """Return the results section, after its heading."""
  header = [
    "Capability",
    "With a test",
    "Passed",
    "Passed in part",
    "Failed",
    "Error",
    "Not run",
    "Not applicable",
    "MUST with a test",
    "MUST passed",
    "MUST passed in part",
    "MUST failed",
    "MUST error",
    "MUST not run",
    "MUST not applicable",
    "MUST results",
  ]
  rows = []
  for row in _ordered(report):
    name = row.capability.name
    label = _html_link(_short_cap(name), f"#{_anchor(name)}")
    counts = results(report, _rules_of(report, name))
    rows.append(_html_results_cells(label, row.tally, counts))
  total = _html_results_cells(
    "All rules, each counted once",
    report.total,
    results(report, report.rules),
  )
  table = _html_table(header, rows).replace(
    "</table>", f'<tr class="total">{total}</tr>\n</table>'
  )
  upgrades = upgrade_list(report)
  parts = [
    f"<p><strong>{_results_headline(report)}</strong> "
    f"{_outcome_counts(report)}</p>",
    table,
    f"<h3>{UPGRADE_TITLE}: {len(upgrades)}</h3>",
    f'<p class="note">{UPGRADE_INTRO}</p>',
    _html_rules(report, upgrades, "outcomes"),
  ]
  by_category = not_run_by_category(report, report.rules) or {}
  for title, result in RESULT_LISTS:
    rules = _rules_with_result(report, result)
    parts.append(f"<h3>{title}: {len(rules)}</h3>")
    if result == NOT_RUN and rules:
      parts.append(f'<p class="note">{_why_not_run(by_category["all"])}</p>')
    parts.append(_html_rules(report, rules, "outcomes"))
  return "\n".join(parts)


def _html_results_cells(
  label: str, tally: Tally, counts: Mapping[str, int]
) -> str:
  """Return a results row's cells, ending with a bar of the MUST results."""
  with_a_test = _must_with_a_test(tally)
  numbers = "".join(
    f'<td class="num">{value}</td>'
    for value in (
      tally.covered + tally.partial,
      counts[PASSED],
      counts[PASSED_IN_PART],
      counts[FAILED],
      counts[ERROR],
      counts[NOT_RUN],
      counts[NOT_APPLICABLE],
      with_a_test,
      counts["must_passed"],
      counts["must_passed_in_part"],
      counts["must_failed"],
      counts["must_error"],
      counts["must_not_run"],
      counts["must_not_applicable"],
    )
  )
  spans = "".join(
    f'<span class="{css}" style="width: '
    f'{round(100 * counts[key] / with_a_test)}%"></span>'
    for key, css in (
      ("must_passed", "pass"),
      ("must_passed_in_part", "part"),
      ("must_failed", "fail"),
      ("must_error", "err"),
      ("must_not_run", "skip"),
      ("must_not_applicable", "na"),
    )
    if with_a_test and counts[key]
  )
  return (
    f"<td>{label}</td>{numbers}"
    f'<td class="cov"><span class="stack">{spans}</span></td>'
  )


def _html_capability(report: Report, row: CapabilityRow) -> str:
  """Return a capability's section."""
  groups = rule_groups(report, row.capability.name)
  sections = [
    ("Rules fully checked by a test", groups.covered, "tests", True),
    ("Rules checked only in part", groups.partial, "tests", True),
    (
      "Testable MUST and MUST NOT rules without a test",
      groups.uncovered_must,
      "",
      True,
    ),
    ("Other testable rules without a test", groups.other, "", False),
    ("Not testable by this suite", groups.untestable, "why", False),
  ]
  parts = [
    f'<section id="{_anchor(row.capability.name)}">',
    f"<h3>{html.escape(_short_cap(row.capability.name))}</h3>",
    f"<p>{_capability_sentence(report, row, _html_code)}</p>",
  ]
  for title, rules, extra, expanded in sections:
    is_open = " open" if expanded else ""
    parts += [
      f"<details{is_open}><summary>{title} ({len(rules)})</summary>",
      _html_rules(report, rules, extra),
      "</details>",
    ]
  parts.append("</section>")
  return "\n".join(parts)


def _html_rules(report: Report, rules: Sequence[Rule], extra: str) -> str:
  """Return a table of rules, or "None."; `extra` adds a column.

  Args:
    report: The report.
    rules: The rules.
    extra: As for `framework.report.markdown._md_rules`.

  Returns:
    The table.

  """
  if not rules:
    return "<p>None.</p>"
  with_result = extra == "tests" and report.outcomes is not None
  rows = []
  for rule in rules:
    cells = [
      f'<td class="id">{html.escape(_short_id(rule.id))}</td>',
      f'<td class="level">{html.escape(rule.level)}</td>',
    ]
    if with_result:
      result = _html_result(report.result(rule.id))
      cells.append(f'<td class="result">{result}</td>')
    cells.append(f"<td>{_html_text(rule.clause)}</td>")
    if extra in ("tests", "outcomes"):
      tests = report.cited_by.get(rule.id, ())
      detail = extra == "outcomes"
      names = "<br>".join(
        _html_test(report, t, detail, report.gap(rule.id, t)) for t in tests
      )
      cells.append(f"<td>{names}</td>")
    elif extra == "why":
      cells.append(f"<td>{_html_text(rule.testable_reason)}</td>")
    url = _source_url(report, rule)
    label = _source_label(rule)
    source = _html_link(label, url) if url else html.escape(label)
    cells.append(f"<td>{source}</td>")
    rows.append(cells)
  return _html_table(_rule_header(extra, with_result), rows)


def _html_tests(report: Report) -> str:
  """Return the tests section."""
  with_result = report.outcomes is not None
  parts = ['<h2 id="tests">Tests</h2>']
  for kind, tests in _tests_by_kind(report):
    if kind == UNMARKED and not tests:
      continue
    marker = "" if kind == UNMARKED else f" ({_html_code(kind)})"
    parts.append(f"<h3>{KIND_TITLES[kind]}{marker}: {len(tests)}</h3>")
    if not tests:
      parts.append("<p>None.</p>")
      continue
    rows = []
    for test in tests:
      values = _test_values(test)
      cells = [_html_code(values[0]), _html_code(values[1])]
      cells += [_html_text(value) for value in values[2:]]
      if with_result:
        cells.append(_html_outcome(report.outcomes[test.test_id]))
      rows.append([f"<td>{cell}</td>" for cell in cells])
    parts.append(_html_table(_test_header(kind, with_result), rows))
  return "\n".join(parts)
