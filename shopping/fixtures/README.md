# Shopping fixtures: the keys a server under test declares

The shopping tests take two JSON files and a folder of CSV data about the
server under test. `shopping/fixtures/flower_shop/` holds the set for the
sample server, which is what the runner uses when nothing else is given:

| Option                | File                                       | What it declares                                                                               |
| --------------------- | ------------------------------------------ | ---------------------------------------------------------------------------------------------- |
| `--conformance_input` | `conformance_input.json`                   | The release and capabilities the merchant claims, and the items the error tests use            |
| `--fixture_config`    | `test_fixtures.json`                       | The item, codes, addresses and promotions the tests exercise, including the **triggers** below |
| `--test_data_dir`     | `payment_instruments.csv`, `addresses.csv` | The payment instrument and billing address checkout completion sends                           |

A target folder's `target.json` can give all three (see `--target_dir` in
`runner.py`); each is also readable from a `FLAGS_<option>` environment
variable for pytest runs. `shopping/base.py` reads the files through
`DynamicFixtureContext`; the tests never open them.

## Triggers

A **trigger** is a key of `test_fixtures` that a server may leave out. Each
names a situation a test needs the server to be able to produce. A test asks
for one with `self.require_trigger("<key>")`, which returns the value or
skips the test with the reason `no trigger declared: <key>`. The runner's
summary and the coverage report count such skips as "no trigger declared",
and the report's upgrade list holds the rules whose tests they stopped: to
run them, declare the key.

| Key                              | Shape                                                                                                                                                                                                                                | Tests that need it                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| -------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `valid_discount_code_2`          | A second valid percentage code, with `expected_discount_percentage_2` (`20.0` for 20 %)                                                                                                                                              | `discount_test.test_multiple_discounts_accepted`, `semantics_test.test_codes_replace_previous_set`                                                                                                                                                                                                                                                                                                                                                                                      |
| `valid_fixed_discount_code`      | A fixed-amount code, with `expected_fixed_discount_reduction` in major units (`5.0` for 5.00)                                                                                                                                        | `discount_test.test_fixed_amount_discount`                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `known_customer`                 | `{"full_name", "email", "addresses": [...], "headers": {...}}`: a buyer the server knows, with the addresses it stores for them, in response-schema field names, and, optionally, the `headers` that authenticate that buyer (below) | `fulfillment_test.test_known_customer_new_address`, `webhook_test.test_webhook_order_address_new_address`; with at least one stored address: `fulfillment_test.test_known_customer_one_address`, `fulfillment_test.test_known_user_existing_address_reuse`, `fulfillment_test.test_saved_addresses_need_a_user_authenticated_request`, `webhook_test.test_webhook_order_address_known_customer`; with at least two: `fulfillment_test.test_known_customer_multiple_addresses_selection` |
| `known_customer_without_address` | `{"full_name", "email", "headers": {...}}`: a buyer the server knows but stores no address for, with the same optional `headers`                                                                                                     | `fulfillment_test.test_known_customer_no_address`                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `free_shipping_min_subtotal`     | The subtotal, in major units, above which shipping is free                                                                                                                                                                           | `fulfillment_test.test_free_shipping_on_expensive_order`                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `free_shipping_item_sku`         | The SKU of an item that ships free on its own                                                                                                                                                                                        | `fulfillment_test.test_free_shipping_for_specific_item`                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `dynamic_fulfillment`            | `{"domestic": {"destination", "expected_option_id"}, "international": {...}}`: a destination each, and the fulfillment option the server offers for it                                                                               | `fulfillment_test.test_dynamic_fulfillment`                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `action_item_sku`                | The SKU or item ID of an item (distinct from `valid_item.sku`) whose presence in a cart surfaces an outstanding Action in `actions`; pass `--agent_profile_url` advertising the extension that declares the Action                   | `cart_test.test_outstanding_action_does_not_block_unrelated_cart_update`                                                                                                                                                                                                                                                                                                                                                                                                                |
| `order_update_request`           | `{"method", "url", "headers": {...}, "body"}`: a request that makes the server update a completed order, such as by shipping it, with `{order_id}` and `{simulation_secret}` filled in (see below)                                   | `webhook_test.test_webhook_event_stream`, `webhook_structure_test.test_update_event_is_full_order_entity`, `webhook_structure_test.test_update_keeps_every_line_item`; with `{simulation_secret}` in it: `simulation_url_security_test.test_simulation_endpoint_missing_header`, `simulation_url_security_test.test_simulation_endpoint_incorrect_secret`, `simulation_url_security_test.test_simulation_endpoint_correct_secret`                                                       |
| `bundle_item`                    | The SKU of an item the business returns as a bundle: a parent line plus components that carry `parent_id`                                                                                                                            | `nested_line_items_test.test_update_accepts_a_returned_bundle`                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `custom_total_item_sku`          | The SKU or item ID of an item whose checkout carries a `totals[]` entry of a type outside the well-known set, such as a deposit; needed only when a checkout of the default item carries none                                        | `totals_test.test_unknown_total_types_include_display_text`                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `total_lines_item_sku`           | The SKU or item ID of an item whose checkout carries a `totals[]` entry itemized in `lines[]`; needed only when a checkout of the default item carries none                                                                          | `totals_test.test_sub_lines_sum_equals_parent_amount` (this key or `total_lines_destination`)                                                                                                                                                                                                                                                                                                                                                                                           |
| `total_lines_destination`        | An address, in response-schema field names and with `address_country` at least, for which a checkout carries a `totals[]` entry itemized in `lines[]`, such as a tax that several jurisdictions add to                               | `totals_test.test_sub_lines_sum_equals_parent_amount` (this key or `total_lines_item_sku`)                                                                                                                                                                                                                                                                                                                                                                                              |
| `disclosure_item_sku`            | The SKU or item ID of an item whose checkout carries a warning that has to be displayed with the item and not hidden or dismissed, such as an allergen declaration                                                                   | `validation_test.test_disclosure_item_emits_disclosure_warning`                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `policy_disclosure_item_sku`     | The SKU or item ID of an item with a policy the business requires shown to the buyer, such as a final-sale item: its checkout carries the `policies[]` entry and the disclosure warning that renders it                              | `validation_test.test_policy_disclosure_code_matches_policy_type`                                                                                                                                                                                                                                                                                                                                                                                                                       |

A test that needs more of a declared trigger than its presence, such as a
`known_customer` with two stored addresses, checks that itself and skips
with the key and the shape it needs: `no trigger declared: known_customer
with at least two stored addresses`. So does a test whose declared trigger
does not bring the situation it stands for: an item that is declared as
`total_lines_item_sku` and whose checkout itemizes no total skips the test
with `no trigger declared: a total_lines_item_sku whose checkout carries a
totals[] entry with a lines[] breakdown ...`.

One situation has two triggers, because businesses come to it in different
ways: a total with a `lines[]` breakdown (`total_lines_item_sku`,
`total_lines_destination`). Declare whichever is how the server works. A
test that can use either asks with `self.require_any_trigger(...)`, uses the
first one declared, and without any skips naming them all: `no trigger
declared: total_lines_item_sku or total_lines_destination`. The destination
goes on the checkout as it is declared, with no field defaulted or renamed.

`disclosure_item_sku` and `policy_disclosure_item_sku` are two keys because
a disclosure need not be about a policy, and a response does not say which
kind it carries: an allergen declaration renders none, while the notice on a
final-sale item renders its return policy and takes the policy's `type` for
its `code`. Declare the same SKU for both when the item's disclosure does
render a policy. Both disclosure tests call Create Checkout with no buyer,
destination, or `context`, so the declared SKU must emit its disclosure
unconditionally on bare creation (rather than gating it on a shipping
address, such as jurisdiction-specific notices).

A known customer's `headers` are the credentials that make a request
user-authenticated for that buyer: an object of header names and values,
such as `{"Authorization": "Bearer <token>"}`. A known-customer test sends
them on every request it makes for the buyer. From 2026-08-25 a business MUST
NOT return stored user-specific state unless the request is
user-authenticated (identity linking, Business-Populated Response Values), so
against a server of that release the tests that expect the buyer's stored
addresses back need the credentials, and without them skip with `no trigger
declared: known_customer with headers that authenticate the user ...`. Up to
2026-04-08 no rule speaks of it: without `headers` those tests ask with the
buyer's email alone, which is how the sample server answers. The two tests
that send a new address (`fulfillment_test.test_known_customer_new_address`,
`webhook_test.test_webhook_order_address_new_address`) expect nothing stored
back, and run either way.
`fulfillment_test.test_saved_addresses_need_a_user_authenticated_request`
checks the rule itself against a server of 2026-08-25 or later: it names a
`known_customer` with stored addresses by email, leaves the `headers` out,
and fails if any of those addresses comes back.

The catalog tests have triggers of their own. A business that offers a
catalog without checkout can use all but `unit_price_item_sku`, which
creates a checkout. The catalog tests' other two inputs, a search query and
the lookup batch limit, are in the conformance input (`catalog`, below).

| Key                                | Shape                                                                                                                                                                                                                                                     | Tests that need it                                                                                                                                                                                    |
| ---------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `catalog_product_with_options`     | `{"id", "selected": [{"name", "label"}]}`: the ID of a product with configurable options, and a valid non-default selection of them that at least one of its variants matches, each option named at most once (optional `id` per entry must be non-blank) | `catalog_test.test_get_product_includes_effective_selected_options`                                                                                                                                   |
| `catalog_variant`                  | `{"product_id", "variant_id"}`: the ID of a product and the ID of one of its variants, which differs from it                                                                                                                                              | `catalog_test.test_lookup_and_product_endpoints_are_available`, `catalog_test.test_lookup_supports_product_and_variant_ids`, `catalog_test.test_lookup_returns_product_once_for_multiple_identifiers` |
| `catalog_unit_price_item_sku`      | The ID of an item whose catalog variant carries a display-comparator `unit_price` (e.g., a 50 m cable spool quoted per meter); checkout lines need not echo it (`CHECKOUT-0020`)                                                                          | `catalog_test.test_variant_unit_price_invariants`                                                                                                                                                     |
| `unit_price_item_sku`              | The ID of an item priced on a different transactional basis than its sale basis (such as catch-weight produce priced per pound and sold each): a checkout takes it as `item.id` and MUST echo `item.unit_price`                                           | `catalog_test.test_line_item_echoes_unit_price_when_pricing_basis_differs`                                                                                                                            |
| `catalog_search_default_page_size` | The page size, a whole number of 1 or more, that `/catalog/search` applies to a request without `pagination.limit`                                                                                                                                        | `catalog_test.test_search_without_limit_applies_default_page_size`                                                                                                                                    |
| `catalog_loyalty_claim`            | A non-identifying test claim such as `com.example.store_card` that the business accepts without verifying it on Search. Never use a member number.                                                                                                        | `catalog_test.test_provisional_loyalty_omits_display_id`                                                                                                                                              |

When `dev.ucp.common.loyalty` extends Catalog Search, the REST test sends
`catalog.search_query` with the claim in `context.eligibility`. If the shop
returns the test claim, it must set `provisional: true` for that entry.
Every provisional membership must omit `display_id`, even a masked one.
The test skips as not exercised if the claim is absent and no other
membership is provisional.
Only this test uses `/profiles/agent-loyalty.json`. A tunnel to the suite's
profile server must also serve that path. With an external profile URL
that the suite cannot map to this path, the test skips.

Three other tests need more than the key, and skip saying what.
`catalog_test.test_variant_unit_price_invariants` skips with `no trigger
declared: catalog_unit_price_item_sku naming an item whose catalog variant
carries unit_price` when the lookup returns no such variant: a variant may
carry none. `catalog_test.test_line_item_echoes_unit_price_when_pricing_basis_differs`
skips with `no trigger declared: unit_price_item_sku naming an item a
checkout can be created with ...` when Create Checkout returns no line for
the item. `catalog_test.test_search_without_limit_applies_default_page_size`
needs a `catalog.search_query` that matches more products than the default
page holds, since only a page that was cut shows the default at work, and
otherwise skips with `no trigger declared: a catalog.search_query that
matches more products than catalog_search_default_page_size ...`.

`DynamicFixtureContext.TRIGGERS` lists the keys with the getter that reads
each (`get_known_customer` and so on); a getter returns `None` for a key
that is absent or malformed, which is what makes `require_trigger` skip. A
new trigger is one entry there, one getter, and a row in this table.

`order_update_request` is how the suite gets an order updated. A business
updates an order by its own means, a shipment or a refund, and the
specification defines no operation for it, so the server declares the request
that makes it happen. The sample server's is a hook that ships the order:

```json
{
  "test_fixtures": {
    "order_update_request": {
      "method": "POST",
      "url": "/testing/simulate-shipping/{order_id}",
      "headers": { "Simulation-Secret": "{simulation_secret}" }
    }
  }
}
```

`url` is a full URL, or a path on `--server_url`. `method` is `POST` unless
given. `headers` go out with the suite's usual request headers and replace
any of the same name, and a `body`, when declared, is sent as JSON.
`{order_id}` becomes the order's ID and `{simulation_secret}` the value of
`--simulation_secret`, wherever they appear in the URL, the header values or
the strings of the body, so the secret itself stays out of the file. It stays
out of the run's output as well: the `--verbose_http` log and the last
exchange a failure reports show it as `<redacted>`.

The request need not ship the order. `webhook_test.test_webhook_event_stream`,
`webhook_structure_test.test_update_event_is_full_order_entity` and
`webhook_structure_test.test_update_keeps_every_line_item` ask only that the
order changes: they read it with Get Order, send the request, and
wait for a delivery that carries a changed order. They skip with `no trigger
declared: order_update_request` without the key, with `no trigger declared:
an order_update_request the server has an endpoint for ...` when the server
answers the request 404 or 405 (as any server but the sample answers the
request above), and with `no trigger declared: an order_update_request that
changes the order ...` when neither Get Order nor a delivery shows a change.
A 401 or 403 is the run's own credential refused and skips them as an
environment problem (`pass --simulation_secret matching the server under
test`). The three `simulation_url_security_test` tests check that a request
which carries `{simulation_secret}` is refused, with 401 or 403, without the
right secret; a request that carries none gives them nothing to check.

## Keys every server declares

These have a getter too, but a default instead of a skip, so the tests run
against any server. Declare them so the tests use your data. In
`test_fixtures.json`, `valid_item.*` and `valid_discount_code` live under
`test_fixtures`, whereas `shipping_locations.domestic_destination` is
top-level:

| Key                                       | Shape                                                                                   | Read by                                                                                                                                                                                                                                                        |
| ----------------------------------------- | --------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `valid_item.sku`                          | An item the server sells                                                                | Every test that creates a checkout (`get_test_sku`)                                                                                                                                                                                                            |
| `valid_item.expected_price`               | Its unit price in major units (`35.0` for 35.00)                                        | The totals, discount and fulfillment tests (`get_test_price`)                                                                                                                                                                                                  |
| `valid_discount_code`                     | A valid percentage code, with `expected_discount_percentage`                            | The discount and totals tests (`get_test_discount_code`)                                                                                                                                                                                                       |
| `shipping_locations.domestic_destination` | `{"street", "city", "state", "postal_code", "country"}`: an address the server ships to | Every checkout that selects fulfillment (`get_test_destination`); the fulfillment structure tests skip with `no trigger declared: a shipping_locations.domestic_destination the server generates fulfillment options for` when the server offers it no options |

`conformance_input.json` is the merchant's own declaration, read directly:

| Key                      | Read by                                                                        |
| ------------------------ | ------------------------------------------------------------------------------ |
| `ucp_version`            | The release the test agent advertises, and checkout requests carry             |
| `required_capabilities`  | `core/protocol_test.py`, which checks the server advertises each               |
| `allow_unreachable_urls` | `core/protocol_test.py`: discovery URLs allowed to be unreachable during tests |
| `currency`               | `shopping/fulfillment/structure_test.py` (when building checkout payloads)     |
| `items`                  | A fallback for `valid_item` when `test_fixtures.json` lacks it                 |
| `out_of_stock_item`      | `validation_test`: an item the server has none of, by `id`                     |
| `non_existent_item`      | `validation_test`: an `id` the server doesn't sell                             |
| `catalog`                | `catalog_test`: `search_query` and `max_lookup_ids`, the lookup batch limit    |

## Checking a target folder

`uv run ucp-conformance --target_dir=<folder> --suite=shopping --dry-run`
lists the tests without contacting the server. A run's summary then says
how many tests skipped for `no trigger declared`, and the coverage report
(`--requirements_report=<dir>`) names the rules they would check.
