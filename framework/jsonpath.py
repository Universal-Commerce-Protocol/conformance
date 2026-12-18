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

"""Checks that a string is a valid JSONPath query, as RFC 9535 defines one.

UCP points at a part of a response with a JSONPath query: the `path` of a
message is "an RFC 9535 JSONPath expression relative to the root of the UCP
response object". `parse` says whether a string is such a query, without
applying it to a JSON value.

RFC 9535 (section 2.1) calls a query valid when it:

* is well-formed, which is to say it conforms to the RFC's formal grammar;
* keeps the integers of its index and slice selectors within the I-JSON
  range, -(2**53)+1 to (2**53)-1;
* uses its function extensions in a well-typed way (section 2.4.3).

`parse` checks all three, with these limits:

* it knows the five functions the RFC defines (`count`, `length`, `match`,
  `search` and `value`) and reports any other name, since the types of a
  function it does not know cannot be checked;
* it does not look at the regular expression given to `match` or `search`:
  the RFC makes one that is not an I-Regexp a non-match, not an invalid
  query;
* a query nested deeper than the interpreter's recursion limit allows, far
  beyond any real one, is reported instead of checked.

The private functions follow the grammar, each named for the production it
reads. Each takes the query and an offset into it, and returns the offset
after what it read.
"""

import re
from typing import NamedTuple

__all__ = ["JsonPathError", "Query", "parse"]

_BLANK = " \t\n\r"
_NAME_RE = re.compile(
  r"[A-Za-z_\u0080-\uD7FF\uE000-\U0010FFFF]"
  r"[0-9A-Za-z_\u0080-\uD7FF\uE000-\U0010FFFF]*"
)
_INT_RE = re.compile(r"0|-?[1-9][0-9]*")
_NUMBER_RE = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][-+]?[0-9]+)?")
_FUNCTION_NAME_RE = re.compile(r"[a-z][a-z_0-9]*")
_HEX4_RE = re.compile(r"[0-9A-Fa-f]{4}")
_ESCAPES = {
  "b": "\b",
  "f": "\f",
  "n": "\n",
  "r": "\r",
  "t": "\t",
  "/": "/",
  "\\": "\\",
}
_COMPARISONS = ("==", "!=", "<=", ">=", "<", ">")
_MAX_INT = 2**53 - 1

# The functions RFC 9535 defines (sections 2.4.4 to 2.4.8): the declared
# types of each one's parameters, then of its result.
_FUNCTIONS = {
  "length": (("value",), "value"),
  "count": (("nodes",), "value"),
  "match": (("value", "value"), "logical"),
  "search": (("value", "value"), "logical"),
  "value": (("nodes",), "value"),
}
# What may stand where each declared type is expected (section 2.4.3): a
# literal; a query, "singular" when it can select one node at most; a
# function, named here by the type of its result; or a logical expression
# that is none of these, "expression". A comparison takes what a ValueType
# parameter takes, and a test what a LogicalType parameter takes.
_ACCEPTED = {
  "value": frozenset({"literal", "singular", "value"}),
  "nodes": frozenset({"singular", "query", "nodes"}),
  "logical": frozenset({"singular", "query", "nodes", "logical", "expression"}),
}
_EXPECTED = {
  "value": "a literal, a query for a single node or a function that returns "
  "a value",
  "nodes": "a query",
  "logical": "a query, a function that returns a logical result or a "
  "comparison",
}


class JsonPathError(ValueError):
  """Why a string is not a valid RFC 9535 JSONPath query."""


class Query(NamedTuple):
  """What the syntax of a valid query says about it.

  Attributes:
    singular: Whether it is a singular query (RFC 9535, section 2.3.5.1):
      every segment is one name or one index, so it selects one node at
      most.
    root_member: The member of the root its first segment names, such as
      `buyer` for `$.buyer.email`; None when that segment is anything else.

  """

  singular: bool
  root_member: str | None


def parse(query: str) -> Query:
  """Check that a string is a valid RFC 9535 JSONPath query.

  Args:
    query: The string, such as `$.line_items[0].quantity`.

  Returns:
    What the query's syntax says about it.

  Raises:
    JsonPathError: If the string is not a valid query. The message says
      what is wrong and at which offset.

  """
  if not query.startswith("$"):
    raise JsonPathError("it does not start with the root identifier '$'")
  try:
    pos, singular, root_member = _segments(query, 1)
  except RecursionError:
    raise JsonPathError("it is nested too deeply to check") from None
  if pos < len(query):
    raise JsonPathError(f"unexpected {query[pos]!r} at offset {pos}")
  return Query(singular, root_member)


def _blank(text: str, pos: int) -> int:
  """Read `S`, optional blank space."""
  while pos < len(text) and text[pos] in _BLANK:
    pos += 1
  return pos


def _segments(text: str, pos: int) -> tuple[int, bool, str | None]:
  """Read `segments`, each a `child-segment` or a `descendant-segment`.

  Returns:
    The offset after the last segment, whether the segments are those of a
    singular query, and the member the first one names, if it names one.

  """
  singular = True
  root_member = None
  first = True
  while True:
    start = _blank(text, pos)
    selection: tuple[str, object] = ("other", None)
    tight = False
    if text.startswith("..", start):
      if text.startswith("[", start + 2):
        pos, _, _ = _bracketed_selection(text, start + 2)
      elif text.startswith("*", start + 2):
        pos = start + 3
      else:
        pos, _ = _member_name_shorthand(text, start + 2, allow_bracket=True)
    elif text.startswith(".", start):
      tight = True
      if text.startswith("*", start + 1):
        pos = start + 2
      else:
        pos, name = _member_name_shorthand(text, start + 1)
        selection = ("name", name)
    elif text.startswith("[", start):
      pos, selection, tight = _bracketed_selection(text, start)
    else:
      return pos, singular, root_member
    if first and selection[0] == "name":
      root_member = str(selection[1])
    first = False
    singular = singular and tight and selection[0] in ("name", "index")


def _member_name_shorthand(
  text: str, pos: int, *, allow_bracket: bool = False
) -> tuple[int, str]:
  """Read `member-name-shorthand`, the name after a dot."""
  name = _NAME_RE.match(text, pos)
  if name is None:
    expected = (
      "a member name, '*' or '['" if allow_bracket else "a member name or '*'"
    )
    raise JsonPathError(f"expected {expected} at offset {pos}")
  return name.end(), name.group()


def _bracketed_selection(
  text: str, pos: int
) -> tuple[int, tuple[str, object], bool]:
  """Read `bracketed-selection`, one or more selectors in brackets.

  Returns:
    The offset after the closing bracket; what is selected, as `_selector`
    describes one selector, ("other", None) for several; and whether no
    blank space pads the brackets, as in the segments of a singular query.

  """
  inner = _blank(text, pos + 1)
  tight = inner == pos + 1
  pos, selection = _selector(text, inner)
  while True:
    end = _blank(text, pos)
    if text.startswith("]", end):
      return end + 1, selection, tight and end == pos
    if not text.startswith(",", end):
      raise JsonPathError(f"expected ',' or ']' at offset {end}")
    pos, _ = _selector(text, _blank(text, end + 1))
    selection = ("other", None)


def _selector(text: str, pos: int) -> tuple[int, tuple[str, object]]:
  """Read `selector`: a name, a wildcard, an index, a slice or a filter.

  Returns:
    The offset after the selector, and the selector as ("name", its name),
    ("index", its value) or ("other", None).

  """
  if text.startswith(("'", '"'), pos):
    pos, name = _string_literal(text, pos)
    return pos, ("name", name)
  if text.startswith("*", pos):
    return pos + 1, ("other", None)
  if text.startswith("?", pos):
    pos, _ = _logical_expr(text, _blank(text, pos + 1))
    return pos, ("other", None)
  pos, start = _int(text, pos)
  colon = _blank(text, pos)
  if not text.startswith(":", colon):
    if start is None:
      raise JsonPathError(f"expected a selector at offset {pos}")
    return pos, ("index", start)
  # `slice-selector`: [start S] ":" S [end S] [":" [S step]]
  pos, _ = _int(text, _blank(text, colon + 1))
  colon = _blank(text, pos)
  if text.startswith(":", colon):
    pos = colon + 1
    step_end, step = _int(text, _blank(text, pos))
    if step is not None:
      pos = step_end
  return pos, ("other", None)


def _int(text: str, pos: int) -> tuple[int, int | None]:
  """Read `int`, if one is there, and check it is in the I-JSON range."""
  digits = _INT_RE.match(text, pos)
  if digits is None:
    return pos, None
  value = int(digits.group())
  if abs(value) > _MAX_INT:
    raise JsonPathError(
      f"the integer at offset {pos} is outside the range -(2**53)+1 to "
      "(2**53)-1"
    )
  return digits.end(), value


def _string_literal(text: str, pos: int) -> tuple[int, str]:
  """Read `string-literal`; return the string it stands for as well."""
  quote = text[pos]
  start = pos
  pos += 1
  chars = []
  while pos < len(text):
    char = text[pos]
    if char == quote:
      return pos + 1, "".join(chars)
    if char == "\\":
      pos, char = _escape(text, pos, quote)
    elif ord(char) < 0x20 or 0xD800 <= ord(char) <= 0xDFFF:
      raise JsonPathError(
        f"the string literal at offset {start} holds {char!r} unescaped"
      )
    else:
      pos += 1
    chars.append(char)
  raise JsonPathError(f"the string literal at offset {start} is not closed")


def _escape(text: str, pos: int, quote: str) -> tuple[int, str]:
  """Read the escape at a backslash, in a string delimited by `quote`."""
  char = text[pos + 1 : pos + 2]
  if char == quote:
    return pos + 2, quote
  if char in _ESCAPES:
    return pos + 2, _ESCAPES[char]
  if char != "u":
    raise JsonPathError(f"invalid escape '\\{char}' at offset {pos}")
  end, code = _hex4(text, pos + 2)
  if 0xD800 <= code <= 0xDBFF and text.startswith("\\u", end):
    low_end, low = _hex4(text, end + 2)
    if 0xDC00 <= low <= 0xDFFF:
      pair = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)
      return low_end, chr(pair)
  if 0xD800 <= code <= 0xDFFF:
    raise JsonPathError(
      f"the escape at offset {pos} is half of a surrogate pair"
    )
  return end, chr(code)


def _hex4(text: str, pos: int) -> tuple[int, int]:
  """Read the four hexadecimal digits of a Unicode escape."""
  digits = _HEX4_RE.match(text, pos)
  if digits is None:
    raise JsonPathError(f"expected four hexadecimal digits at offset {pos}")
  return digits.end(), int(digits.group(), 16)


def _logical_expr(text: str, pos: int) -> tuple[int, str]:
  """Read `logical-expr`: `basic-expr`s joined by `&&` and `||`.

  The two operators differ in precedence, which matters to a query's
  result and not to its validity, so they are read alike.

  Returns:
    The offset after the expression, and what it is: the kind of its one
    test (see `_operand`), or "expression" for anything more.

  """
  pos, kind = _basic_expr(text, pos)
  while True:
    after = _blank(text, pos)
    if not text.startswith(("&&", "||"), after):
      break
    pos, _ = _basic_expr(text, _blank(text, after + 2))
    kind = "expression"
  return pos, kind


def _basic_expr(text: str, pos: int) -> tuple[int, str]:
  """Read `basic-expr`: a `paren-expr`, `comparison-expr` or `test-expr`.

  Returns:
    The offset after the expression, and what it is, as `_logical_expr`
    returns it.

  """
  negated = text.startswith("!", pos)
  if negated:
    pos = _blank(text, pos + 1)
  if text.startswith("(", pos):
    pos, _ = _logical_expr(text, _blank(text, pos + 1))
    pos = _blank(text, pos)
    if not text.startswith(")", pos):
      raise JsonPathError(f"expected ')' at offset {pos}")
    return pos + 1, "expression"
  start = pos
  pos, kind = _operand(text, start)
  operator_at = _blank(text, pos)
  operator = next(
    (op for op in _COMPARISONS if text.startswith(op, operator_at)), None
  )
  if operator is None:
    # `test-expr`: whether a query selects anything, or a function's result.
    if kind not in _ACCEPTED["logical"]:
      raise JsonPathError(
        f"what starts at offset {start} is a value, not a test: expected "
        f"{_EXPECTED['logical']}"
      )
    return pos, "expression" if negated else kind
  if negated:
    raise JsonPathError(
      f"'!' before the comparison at offset {start}: it negates a test or "
      "a parenthesized expression"
    )
  right = _blank(text, operator_at + len(operator))
  pos, right_kind = _operand(text, right)
  for side, side_kind in ((start, kind), (right, right_kind)):
    if side_kind not in _ACCEPTED["value"]:
      raise JsonPathError(
        f"what starts at offset {side} cannot be compared: expected "
        f"{_EXPECTED['value']}"
      )
  return pos, "expression"


def _operand(text: str, pos: int) -> tuple[int, str]:
  """Read a `literal`, a `filter-query` or a `function-expr`.

  Returns:
    The offset after it, and its kind: "literal"; "singular" for a singular
    query and "query" for any other; or, for a function, the declared type
    of its result ("value", "logical" or "nodes").

  """
  if text.startswith(("'", '"'), pos):
    pos, _ = _string_literal(text, pos)
    return pos, "literal"
  if text.startswith(("@", "$"), pos):
    pos, singular, _ = _segments(text, pos + 1)
    return pos, "singular" if singular else "query"
  number = _NUMBER_RE.match(text, pos)
  if number is not None:
    return number.end(), "literal"
  name = _FUNCTION_NAME_RE.match(text, pos)
  if name is not None and text.startswith("(", name.end()):
    return _function_expr(text, pos, name.group())
  if name is not None and name.group() in ("true", "false", "null"):
    return name.end(), "literal"
  raise JsonPathError(
    f"expected a query, a literal or a function at offset {pos}"
  )


def _function_expr(text: str, start: int, name: str) -> tuple[int, str]:
  """Read `function-expr` from its name on, and check it is well-typed.

  Returns:
    The offset after the closing parenthesis, and the declared type of the
    function's result.

  """
  if name not in _FUNCTIONS:
    raise JsonPathError(
      f"{name}() at offset {start} is not a function RFC 9535 defines"
    )
  parameters, result = _FUNCTIONS[name]
  pos = _blank(text, start + len(name) + 1)
  count = 0
  while not text.startswith(")", pos):
    if count:
      if not text.startswith(",", pos):
        raise JsonPathError(f"expected ',' or ')' at offset {pos}")
      pos = _blank(text, pos + 1)
    argument = pos
    pos, kind = _function_argument(text, argument)
    declared = parameters[count] if count < len(parameters) else None
    if declared is not None and kind not in _ACCEPTED[declared]:
      raise JsonPathError(
        f"the argument of {name}() at offset {argument} is not "
        f"{_EXPECTED[declared]}"
      )
    count += 1
    pos = _blank(text, pos)
  if count != len(parameters):
    raise JsonPathError(
      f"{name}() at offset {start} takes {len(parameters)} argument(s), "
      f"not {count}"
    )
  return pos + 1, result


def _function_argument(text: str, pos: int) -> tuple[int, str]:
  """Read `function-argument`.

  A literal, a query or a function that the next argument or the closing
  parenthesis follows is an argument by itself. Anything else is read as a
  `logical-expr`, which a lone literal is not.

  Returns:
    The offset after the argument, and its kind, as `_logical_expr` returns
    it or "literal".

  """
  if not text.startswith(("!", "("), pos):
    end, kind = _operand(text, pos)
    if text.startswith((",", ")"), _blank(text, end)):
      return end, kind
  return _logical_expr(text, pos)
