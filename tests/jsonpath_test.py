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

"""Unit tests for the RFC 9535 JSONPath check (no server required).

The valid queries are the examples of RFC 9535 itself, table by table, and
the paths the UCP specification uses. The invalid ones are what the RFC
calls not well-typed, and strings its grammar has no place for, each with
the reason the check gives.
"""

import unittest

from framework import jsonpath

# Queries the RFC gives as examples, by the table they come from. The
# comparisons of Table 11 are not queries by themselves, so each is put in
# a filter here.
RFC_EXAMPLES = {
  "Table 2 and 3, the bookstore and the root": (
    "$",
    "$.store.book[*].author",
    "$..author",
    "$.store.*",
    "$.store..price",
    "$..book[2]",
    "$..book[2].author",
    "$..book[2].publisher",
    "$..book[-1]",
    "$..book[0,1]",
    "$..book[:2]",
    # cspell:disable-next-line
    "$..book[?@.isbn]",
    "$..book[?@.price<10]",
    "$..*",
  ),
  "Tables 5 to 9, selectors": (
    "$.o['j j']",
    "$.o['j j']['k.k']",
    '$.o["j j"]["k.k"]',
    '$["\'"]["@"]',
    "$[*]",
    "$.o[*]",
    "$.o[*, *]",
    "$.a[*]",
    "$[1]",
    "$[-2]",
    "$[1:3]",
    "$[5:]",
    "$[1:5:2]",
    "$[5:1:-2]",
    "$[::-1]",
  ),
  "Table 11, comparisons": (
    "$[?$.absent1 == $.absent2]",
    "$[?$.absent1 <= $.absent2]",
    "$[?$.absent == 'g']",
    "$[?$.absent1 != $.absent2]",
    "$[?1 <= 2]",
    "$[?1 > 2]",
    "$[?13 == '13']",
    "$[?'a' <= 'b']",
    "$[?$.obj == $.arr]",
    "$[?$.obj != 17]",
    "$[?$.obj < $.arr]",
    "$[?1 >= $.arr]",
    "$[?true <= true]",
    "$[?true > true]",
  ),
  "Table 12, filters": (
    "$.a[?@.b == 'kilo']",
    "$.a[?(@.b == 'kilo')]",
    "$.a[?@>3.5]",
    "$.a[?@.b]",
    "$[?@.*]",
    "$[?@[?@.b]]",
    "$.o[?@<3, ?@<3]",
    '$.a[?@<2 || @.b == "k"]',
    '$.a[?match(@.b, "[jk]")]',
    '$.a[?search(@.b, "[jk]")]',
    "$.o[?@>1 && @<4]",
    "$.o[?@.u || @.x]",
    "$.a[?@.b == $.x]",
    "$.a[?@ == @]",
  ),
  "Table 14, well-typed functions": (
    "$[?length(@) < 3]",
    "$[?count(@.*) == 1]",
    "$[?match(@.timezone, 'Europe/.*')]",
    '$[?value(@..color) == "red"]',
  ),
  "Tables 15 to 18, segments, null and normalized paths": (
    "$[0, 3]",
    "$[0:2, 5]",
    "$[0, 0]",
    "$..j",
    "$..[0]",
    "$..[*]",
    "$..o",
    "$.o..[*, *]",
    "$.a..[0, 1]",
    "$.a[0]",
    "$.a.d",
    "$.b[?@]",
    "$.b[?@==null]",
    "$.c[?@.d==null]",
    "$.null",
    "$[-3]",
    "$.a.b[1:2]",
    '$["\\u000B"]',
    '$["\\u0061"]',
  ),
}

# Paths the UCP specification itself writes, in messages and in examples.
UCP_PATHS = (
  "$.buyer.email",
  "$.buyer.phone_number",
  "$.line_items[0]",
  "$.line_items[0].quantity",
  "$.line_items[0].item.quantity_unit",
  "$.actions['com.example.identity.student_verification'][0]",
  "$.fulfillment.methods[0].groups[0].selected_option_id",
  "$.products[?@.category=='electronics']",
  "$.totals[?(@.type=='subtotal')]",
)

# What the grammar allows that a looser reading might not.
VALID_BY_THE_GRAMMAR = (
  # Blank space before a segment, around selectors and inside a slice.
  "$ .buyer",
  "$\t.buyer\n[ 'email' ]",
  "$.line_items [0]",
  "$[ 0 , 1 ]",
  "$.line_items[1 : 3]",
  "$[ 0 :2: 1 ]",
  "$[:]",
  "$[::]",
  "$[?@.a  ==\t1]",
  "$[? @.a]",
  "$[?( @.a )]",
  "$[?count( @.* ) == 1]",
  # Names: any character from U+0080 up, surrogates aside.
  "$.café",
  "$.日本語",
  "$.\U0001f600",
  "$._private.x9",
  # String literals: either quote, and every escape the RFC lists.
  "$['a\\'b']",
  '$["a\\"b"]',
  "$['a\"b']",
  '$["a\'b"]',
  "$['\\b\\f\\n\\r\\t\\/\\\\']",
  "$['\\uD83D\\uDE00']",
  "$['\\ud83d\\ude00']",
  "$['']",
  "$['\U0001f600']",
  # Integers up to the I-JSON limits.
  "$[9007199254740991]",
  "$[-9007199254740991]",
  "$[0:9007199254740991:-9007199254740991]",
  # Filters: literals alone, numbers in full, negation and grouping.
  "$[?1==1]",
  "$[?length('abc')==3]",
  "$[?@.a == -0]",
  "$[?@.a == 1.5e-3]",
  "$[?@.a == 1E3]",
  "$[?@.a == null || @.b != false]",
  "$[?!@.a]",
  "$[?!(@.a == 1)]",
  "$[?@.a && (@.b || !@.c)]",
  "$[?@['a b'] == \"x\"]",
  "$[?@[0] == $['a'][1]]",
  "$[?count(@..*) > length(@.name)]",
  "$[?match(@.a, $.pattern)]",
  "$[?length(value(@..color)) == 3]",
)

# Strings that are no valid query, each with part of the reason given.
INVALID = {
  # Not JSONPath at all.
  "": "does not start with the root identifier",
  "buyer.email": "does not start with the root identifier",
  "/line_items/0/quantity": "does not start with the root identifier",
  "@.a": "does not start with the root identifier",
  # Leading and trailing blank space, and blank space inside a segment.
  " $.a": "does not start with the root identifier",
  "$.a ": "unexpected ' ' at offset 3",
  "$. a": "expected a member name",
  "$.. a": "expected a member name",
  "$\u00a0.a": "unexpected '\\xa0' at offset 1",
  # Segments.
  "$$": "unexpected '$' at offset 1",
  "$a": "unexpected 'a' at offset 1",
  "$.": "expected a member name",
  "$..": "expected a member name",
  "$.a.": "expected a member name",
  "$.line_items.0": "expected a member name",
  "$.line-items": "unexpected '-' at offset 6",
  "$.a b": "unexpected ' ' at offset 3",
  "$.line_items[0]]": "unexpected ']' at offset 15",
  # Selectors.
  "$[]": "expected a selector at offset 2",
  "$[0": "expected ',' or ']' at offset 3",
  "$[0,]": "expected a selector at offset 4",
  "$[,0]": "expected a selector at offset 2",
  "$[0 1]": "expected ',' or ']' at offset 4",
  "$[first]": "expected a selector at offset 2",
  "$[(@.length-1)]": "expected a selector at offset 2",
  "$[01]": "expected ',' or ']' at offset 3",
  "$[-0]": "expected a selector at offset 2",
  "$[1.0]": "expected ',' or ']' at offset 3",
  "$[1:2:3:4]": "expected ',' or ']' at offset 7",
  "$[::-0]": "expected ',' or ']' at offset 4",
  "$[9007199254740992]": "outside the range",
  "$[-9007199254740992]": "outside the range",
  "$[0:1:9007199254740992]": "outside the range",
  # String literals.
  "$['a'": "expected ',' or ']' at offset 5",
  "$['a": "the string literal at offset 2 is not closed",
  "$['a' 'b']": "expected ',' or ']' at offset 6",
  "$['a\\qb']": "invalid escape '\\q' at offset 4",
  "$['a\\\"b']": "invalid escape '\\\"' at offset 4",
  '$["a\\\'b"]': "invalid escape '\\'' at offset 4",
  "$['\\u12']": "expected four hexadecimal digits at offset 5",
  "$['\\uD800']": "half of a surrogate pair",
  "$['\\uDC00']": "half of a surrogate pair",
  "$['\\uD800\\u1234']": "half of a surrogate pair",
  "$['\ud800']": "unescaped",
  "$['a\tb']": "unescaped",
  # Filters.
  "$[?]": "expected a query, a literal or a function at offset 3",
  "$[?@.a ==]": "expected a query, a literal or a function at offset 9",
  "$[?@.a = 1]": "expected ',' or ']' at offset 7",
  "$[?@.a =~ /x/]": "expected ',' or ']' at offset 7",
  "$[?@.a === 1]": "expected a query, a literal or a function at offset 9",
  "$[?@.a == 01]": "expected ',' or ']' at offset 11",
  "$[?@.a == 1.]": "expected ',' or ']' at offset 11",
  "$[?@.a == .5]": "expected a query, a literal or a function at offset 10",
  "$[?@.a == TRUE]": "expected a query, a literal or a function at offset 10",
  "$[?@.a &&]": "expected a query, a literal or a function at offset 9",
  "$[?@.a & @.b]": "expected ',' or ']' at offset 7",
  "$[?(@.a]": "expected ')' at offset 7",
  "$[?()]": "expected a query, a literal or a function at offset 4",
  "$[?true]": "is a value, not a test",
  "$[?'a']": "is a value, not a test",
  "$[?@.* == 1]": "what starts at offset 3 cannot be compared",
  "$[?1 == @..a]": "what starts at offset 8 cannot be compared",
  "$[?@[ 0 ] == 1]": "what starts at offset 3 cannot be compared",
  "$[?!@.a == 1]": "'!' before the comparison at offset 4",
  "$[?(@.a) == 1]": "expected ',' or ']' at offset 9",
  # Functions: the RFC's own "not well-typed" examples (Table 14), a wrong
  # number of arguments, and a blank before the parenthesis.
  "$[?length(@.*) < 3]": "the argument of length() at offset 10 is not",
  "$[?count(1) == 1]": "the argument of count() at offset 9 is not a query",
  "$[?match(@.timezone, 'Europe/.*') == true]": "cannot be compared",
  "$[?value(@..color)]": "is a value, not a test",
  "$[?length(@.a)]": "is a value, not a test",
  "$[?length() == 1]": "length() at offset 3 takes 1 argument(s), not 0",
  "$[?length(@.a, @.b) == 1]": "takes 1 argument(s), not 2",
  "$[?match(@.a)]": "match() at offset 3 takes 2 argument(s), not 1",
  "$[?match(@.a, 'x',)]": "expected a query, a literal or a function",
  "$[?count(@.a == 1) == 1]": "the argument of count() at offset 9",
  "$[?length(!@.a) == 1]": "the argument of length() at offset 10",
  "$[?count (@.*) == 1]": "expected a query, a literal or a function",
  "$[?length(@.a": "expected ',' or ')' at offset 13",
}

# RFC 9535, Table 14: functions that stand for extensions. The check knows
# only the functions the RFC defines, and says so.
UNKNOWN_FUNCTIONS = (
  "$[?count(foo(@.*)) == 1]",
  "$[?bar(@.a)]",
  "$[?bnl(@.*)]",
  "$[?blt(1==1)]",
  "$[?blt(1)]",
  "$[?bal(1)]",
)


class ParseTest(unittest.TestCase):
  """`jsonpath.parse` accepts what RFC 9535 calls valid, and only that."""

  def test_the_rfc_examples_are_valid(self):
    """Every example query of the RFC parses."""
    for table, queries in RFC_EXAMPLES.items():
      for query in queries:
        with self.subTest(table=table, query=query):
          jsonpath.parse(query)

  def test_the_paths_of_the_ucp_specification_are_valid(self):
    """So do the paths the specification's own messages carry."""
    for query in UCP_PATHS:
      with self.subTest(query=query):
        jsonpath.parse(query)

  def test_what_the_grammar_allows_is_valid(self):
    """Blank space, wide characters, escapes, limits and full filters."""
    for query in VALID_BY_THE_GRAMMAR:
      with self.subTest(query=query):
        jsonpath.parse(query)

  def test_invalid_queries_are_refused_with_the_reason(self):
    """Each string fails, and the error says what is wrong with it."""
    for query, reason in INVALID.items():
      with self.subTest(query=query):
        with self.assertRaises(jsonpath.JsonPathError) as refused:
          jsonpath.parse(query)
        self.assertIn(reason, str(refused.exception))

  def test_a_function_the_rfc_does_not_define_is_refused(self):
    """Its types are unknown, so its use cannot be called well-typed."""
    for query in UNKNOWN_FUNCTIONS:
      with self.subTest(query=query):
        with self.assertRaises(jsonpath.JsonPathError) as refused:
          jsonpath.parse(query)
        self.assertIn(
          "is not a function RFC 9535 defines", str(refused.exception)
        )

  def test_a_query_nested_too_deeply_is_refused_not_crashed_on(self):
    """Thousands of nested filters or parentheses end in the same error."""
    for query in (
      "$" + "[?@" * 5000 + "]" * 5000,
      "$[?" + "(" * 5000 + "@.a" + ")" * 5000 + "]",
    ):
      with self.assertRaises(jsonpath.JsonPathError) as refused:
        jsonpath.parse(query)
      self.assertEqual(
        str(refused.exception), "it is nested too deeply to check"
      )

  def test_a_long_flat_query_is_checked(self):
    """Length alone is no nesting."""
    self.assertTrue(jsonpath.parse("$" + ".a[0]" * 5000).singular)


class QueryTest(unittest.TestCase):
  """What `parse` returns about a valid query."""

  def test_the_member_of_the_root_a_query_starts_at(self):
    """The name of the first segment, however it is written."""
    for query, member in (
      ("$.buyer.email", "buyer"),
      ("$['buyer'].email", "buyer"),
      ('$["line_items"][0]', "line_items"),
      ("$ [ 'buyer' ]", "buyer"),
      ("$['a\\'b']", "a'b"),
      # cspell:disable-next-line
      ("$['\\u0062uyer']", "buyer"),
      ("$['\\uD83D\\uDE00']", "\U0001f600"),
      ("$.café", "café"),
    ):
      with self.subTest(query=query):
        self.assertEqual(jsonpath.parse(query).root_member, member)

  def test_a_query_that_starts_elsewhere_names_no_member(self):
    """The root itself, an index, several selectors or a descendant."""
    for query in (
      "$",
      "$[0].buyer",
      "$.*",
      "$[*]",
      "$['buyer', 'context']",
      "$..buyer",
      "$[?@.buyer]",
      "$[0:1]",
    ):
      with self.subTest(query=query):
        self.assertIsNone(jsonpath.parse(query).root_member)

  def test_a_singular_query_has_one_name_or_index_per_segment(self):
    """As the grammar's `singular-query` has it, blank space included."""
    for query in (
      "$",
      "$.a",
      "$.a.b[0]['c'][-1]",
      "$ .a [0]",
      '$["a"]',
    ):
      with self.subTest(query=query):
        self.assertTrue(jsonpath.parse(query).singular)
    for query in (
      "$.*",
      "$[*]",
      "$..a",
      "$.a[0, 1]",
      "$.a[0:1]",
      "$.a[?@.b]",
      "$.a[ 0 ]",
      "$[ 'a' ]",
    ):
      with self.subTest(query=query):
        self.assertFalse(jsonpath.parse(query).singular)

  def test_dot_segment_error_does_not_suggest_bracket(self):
    """Single-dot errors say member name or '*', while '..' includes '['."""
    with self.assertRaises(jsonpath.JsonPathError) as single:
      jsonpath.parse("$.[0]")
    self.assertIn("expected a member name or '*'", str(single.exception))
    self.assertNotIn("'['", str(single.exception))

    with self.assertRaises(jsonpath.JsonPathError) as descendant:
      jsonpath.parse("$..!")
    self.assertIn(
      "expected a member name, '*' or '['", str(descendant.exception)
    )


if __name__ == "__main__":
  unittest.main()
