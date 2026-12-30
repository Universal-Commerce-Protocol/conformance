<!--
   Copyright 2026 UCP Authors

   Licensed under the Apache License, Version 2.0 (the "License");
   you may not use this file except in compliance with the License.
   You may obtain a copy of the License at

       http://www.apache.org/licenses/LICENSE-2.0

   Unless required by applicable law or agreed to in writing, software
   distributed under the License is distributed on an "AS IS" BASIS,
   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
   See the License for the specific language governing permissions and
   limitations under the License.
-->

# UCP Conformance Test Suite

This suite contains language-agnostic integration tests that run against a running UCP Merchant Server instance. It verifies the server's adherence to the [Universal Commerce Protocol (UCP) specification](https://github.com/Universal-Commerce-Protocol/ucp).

## Architecture

The test suite follows a 4-tier modular architecture per UCP RFC #520:

- **`framework/`**: Shared testing harness decoupled from any business vertical.
  Provides capability discovery, platform profile evaluation, mock webhook and
  agent servers, base test cases, and capability decorators.
- **`core/`**: Agnostic protocol tests (`protocol_test`, `binding_test`) that
  only need the discovery document. Can be run against any UCP server
  regardless of business vertical.
- **`common/`**: Cross-cutting protocol capabilities including Location Search
  and Lookup, identity linking and payment extensions. Payment tests use
  shopping checkout.
- **`shopping/`**: Retail shopping domain tests organized by functional domain:
  `checkout/` (including idempotency and the MCP binding), `cart/` (including
  the MCP binding), `catalog/` (MCP binding), `discount/`, `fulfillment/`,
  `order/` (including order-event webhooks), and `validation/`.
- **`platforms/`**: Platform certification profiles (e.g. `google.yaml`) that
  mandate required capabilities and payment handlers.

Tests declare the capabilities they exercise with `@requires_capability`, and
are skipped automatically when the server under test does not advertise them in
its discovery profile. This is what allows the same suite to run against a
server implementing any subset of UCP.

## Testing a Custom Server (Agnostic)

The conformance tests are designed to be run against _any_ UCP server implementation. To run tests against your own server, follow these steps:

### 1. Seed Your Server with Test Data

Your server must be populated with test data (products, inventory, shipping rates, discounts) that match the expectations defined in your test configuration.

You can use the default [flower_shop test data](shopping/fixtures/flower_shop) as a reference for what data is needed. [shopping/fixtures/README.md](shopping/fixtures/README.md) lists every key the tests read, and which tests skip when an optional key (a _trigger_) is left out.

### 2. Configure Conformance Input (`conformance_input.json`)

Create a `conformance_input.json` file to define your merchant-specific values and expectations. The tests use this file to know what to assert against.

Example `conformance_input.json`:

```json
{
  "ucp_version": "2026-04-08",
  "required_capabilities": [
    "dev.ucp.shopping.checkout",
    "dev.ucp.shopping.order"
  ],
  "currency": "USD",
  "items": [
    {
      "id": "item_1",
      "title": "Valid Item",
      "price": 1000
    }
  ],
  "out_of_stock_item": {
    "id": "item_out_of_stock",
    "title": "Out of Stock Item"
  },
  "non_existent_item": {
    "id": "non_existent",
    "title": "Non-existent Item"
  }
}
```

- `ucp_version`: The spec version your server targets.
- `required_capabilities`: The capability names your server is expected to declare in discovery.
- `items`: List of items available on your server. The first item in this list will be used for standard checkout tests.
- `out_of_stock_item`: An item ID that should trigger an out-of-stock error (status `409`) when trying to complete checkout.
- `non_existent_item`: An item ID that does not exist in your catalog, used to test invalid input handling.
- `catalog`: **Optional**. Used by `shopping/catalog/catalog_test.py`, whose tests run when your profile advertises `dev.ucp.shopping.catalog.search` or `dev.ucp.shopping.catalog.lookup`. The lookup tests that need a known product find it by search, so they also need the search capability. These tests send no user token, so a capability you gate with a scope in identity linking `config.scopes` is skipped. Tests that need a particular product, such as one with configurable options, take it from the catalog triggers of `test_fixtures.json`, which [shopping/fixtures/README.md](shopping/fixtures/README.md) lists. The MCP catalog tests in `shopping/catalog/mcp_test.py` use the same keys.
  - `search_query`: A query that returns at least one product. Tests that need a product skip without it.
  - `max_lookup_ids`: Your lookup batch limit. When set, a lookup with one more identifier must answer `400` with `request_too_large`. Over MCP, it must answer with the JSON-RPC invalid params error instead.
- `location`: **Optional**. Set `ucp_version` to `2026-08-25` or later for REST Location Search and Lookup. Each runs independently when your profile advertises its capability and a `dev.ucp.common` REST endpoint. Search checks that every location returned for Wi-Fi and parking has both amenities. An empty page skips that check. The suite also sends a distance without a center.
  - `unsupported_filter`: A custom filter key your server does not support. For example, `{"location": {"unsupported_filter": "com.example.drive_through"}}` tests that the server rejects that filter with value `true`.
  - `lookup_ids`: For `dev.ucp.common.location.lookup`, supply a list of distinct, nonblank strings. Use known, stable canonical IDs that each resolve only to themselves. One ID suffices to test that sending it twice returns one location with one matching `inputs` entry, even without a configured limit. Lookup sends no user token and skips if the identity linking profile lists a Lookup scope in `config.scopes`.
  - `max_lookup_ids`: If your server caps Lookup batches, set this to its positive integer limit N. Supply at least N IDs to test the limit and N + 1 to exceed it. Both requests repeat the first ID. Only the larger request should return a `batch_limit_applied` info message, along with the first N distinct IDs in any response order. Missing or invalid settings skip the checks that need them. Manually verify that the message states the applied limit and the omitted count, and that the server never evaluates the omitted ID.
- `identity_linking`: **Optional**. Used by `common/identity_linking/identity_linking_test.py`, whose tests run when your profile advertises `dev.ucp.common.identity_linking`. They read your protected-resource and authorization server metadata, and send one request with a made-up token to an operation you gate.
  - `request`: An operation gated by a scope in your `config.scopes`, as `{"path": "/catalog/search", "body": {...}}` on your shopping REST endpoint. It must answer the made-up token with `401` and the full `identity_required` challenge. Without it, the test uses a catalog search for `catalog.search_query` when you gate catalog search, and skips otherwise.

### 3. Configure Test Fixtures (`test_fixtures.json`)

If your server's test data differs from the default, create a `test_fixtures.json` to map the exact values for calculations and assertions.

Example `test_fixtures.json`:

```json
{
  "test_fixtures": {
    "valid_item": {
      "sku": "item_1",
      "expected_price": 10.0,
      "quantity": 1
    },
    "valid_discount_code": "PROMO10",
    "expected_discount_percentage": 10.0,
    "valid_discount_code_2": "PROMO20",
    "expected_discount_percentage_2": 20.0,
    "valid_fixed_discount_code": "FIXED5",
    "expected_fixed_discount_reduction": 5.0,
    "known_customer": {
      "full_name": "John Doe",
      "email": "john.doe@example.com",
      "addresses": [
        {
          "street_address": "123 Main St",
          "address_locality": "Springfield",
          "address_region": "IL",
          "postal_code": "62704",
          "address_country": "US"
        }
      ]
    },
    "known_customer_without_address": {
      "full_name": "Jane Doe",
      "email": "jane.doe@example.com"
    },
    "free_shipping_min_subtotal": 100.0,
    "free_shipping_item_sku": "item_1",
    "dynamic_fulfillment": {
      "domestic": {
        "destination": {
          "street_address": "123 Main St",
          "address_locality": "Springfield",
          "address_region": "IL",
          "postal_code": "62704",
          "address_country": "US"
        },
        "expected_option_id": "exp-ship-us"
      },
      "international": {
        "destination": {
          "street_address": "25 King St W",
          "address_locality": "Toronto",
          "address_region": "ON",
          "postal_code": "M5V 2H1",
          "address_country": "CA"
        },
        "expected_option_id": "exp-ship-intl"
      }
    }
  },
  "shipping_locations": {
    "domestic_destination": {
      "street": "123 Main St",
      "city": "Anytown",
      "state": "CA",
      "postal_code": "12345",
      "country": "US"
    }
  }
}
```

- `valid_item`: The SKU and expected price (in major units, e.g., `10.00`) of the item used in tests.
- **Discounts Configuration**:
  - `valid_discount_code` & `expected_discount_percentage`: **Required** for basic discount flow tests. The code must be valid on your server, and the percentage is expressed as a number from 0 to 100.
  - `valid_discount_code_2` & `expected_discount_percentage_2`: **Optional**. Used for testing multiple discount codes applied sequentially. If your server does not support multiple discounts or you don't configure this, the corresponding test will be skipped.
  - `valid_fixed_discount_code` & `expected_fixed_discount_reduction`: **Optional**. Used for testing fixed-amount discounts. If your server only supports percentage discounts or you don't configure this, the test will be skipped.
- **Fulfillment Configuration**:
  - `known_customer`: **Optional**. A buyer your server recognizes and stores addresses for, with the stored address contents (response-schema field names). Used by the stored-address injection, selection, and reuse tests; each skips if this is not configured. Address ids are read from your server's responses, so only the contents must match. Add `headers`, such as `{"Authorization": "Bearer <token>"}`, with the credentials that authenticate this buyer: the tests send them on every request they make for the buyer. A server that implements 2026-08-25 or later must not return a buyer's saved addresses to a request that is not user-authenticated, so against it these tests skip unless `headers` is declared; without `headers` they ask with the buyer's email alone.
  - `known_customer_without_address`: **Optional**. A buyer your server recognizes but has no stored addresses for. The corresponding test skips if not configured. It takes `headers` the same way.
  - `free_shipping_min_subtotal`: **Optional**. Order subtotal (major units) at which your server offers a zero-cost fulfillment option. The threshold test skips if not configured.
  - `free_shipping_item_sku`: **Optional**. An item SKU eligible for free shipping regardless of order value. The item test skips if not configured.
  - `dynamic_fulfillment`: **Optional**. Destination/option pairs for the dynamic fulfillment test: each case declares a destination address (response-schema field names) and the option id your server returns for that destination. The test verifies that updating the fulfillment address to the domestic destination makes that destination's option available, and likewise for the international destination; it skips if not configured.
- `shipping_locations`: Addresses used for fulfillment tests.

### 4. Run the Tests

Install dependencies:

```bash
uv sync
```

Run the tests pointing to your server with the `ucp-conformance` runner, which
understands the tiered layout and can select suites or apply a platform
certification profile:

```bash
uv run ucp-conformance \
  --server_url=https://your-merchant-server.com \
  --simulation_secret=your-sim-secret \
  --conformance_input=path/to/your/conformance_input.json \
  --fixture_config=path/to/your/test_fixtures.json \
  --suite=all
```

`--suite` accepts `core`, `common`, `shopping`, `all`, or a comma-separated
combination. Running only `--suite=core` is useful for a server that does not
implement the shopping vertical. A single module, class or file path also
works, to run one test module on its own:

```bash
uv run ucp-conformance --suite=shopping/discount/discount_test.py
uv run ucp-conformance --suite=shopping.checkout.lifecycle_test.CheckoutLifecycleTest
```

To validate against a platform's certification requirements, pass a profile
from `platforms/`. The run then fails if the server does not advertise every
mandated capability and payment handler:

```bash
uv run ucp-conformance \
  --server_url=https://your-merchant-server.com \
  --simulation_secret=your-sim-secret \
  --platform=google \
  --suite=all
```

Use `-k/--filter` to run a subset of tests by name, `--dry-run` to list what
would execute without contacting the server, and `--verbose_http` to log every
HTTP request and response with its identifying headers and body (JSON
pretty-printed, truncated at 4 KB, credentials redacted). With or without
`--verbose_http`, a failing or erroring test ends its report with its last HTTP
request and response.

### 5. Testing a Server on Another Machine

A few more options help when the server is not on your machine.

| Option                                                       | Use it when                                                                                                                                                                                                            |
| ------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--discovery_url`                                            | The profile under test is not at `/.well-known/ucp`, for example because that path serves an older release. Give a full URL or a path on `--server_url`. The core tests still check `/.well-known/ucp`.                |
| `--conformance_input`, `--fixture_config`, `--test_data_dir` | The server has its own test data (see steps 1–3). `--test_data_dir` holds `payment_instruments.csv` and `addresses.csv`.                                                                                               |
| `--agent_profile_url`                                        | The server fetches the agent profile named in the `UCP-Agent` header. The suite serves it on `--mock_agent_port` (default 8285) at `/profiles/agent.json`; give a public URL that reaches it.                          |
| `--webhook_base_url`                                         | The server sends order webhooks. The suite receives them on `--mock_webhook_port` (default 8284); give a public URL that reaches that port. Without it, the webhook tests skip when the server is not on your machine. |

A tunnel to each local port is one way to get the two public URLs. The
runner notes, before the run, any of the two that a server elsewhere lacks.

To keep these options together, put them in a `target.json` in a folder of
their own and pass `--target_dir`. Paths in the file are relative to the
folder, other keys are ignored, and options on the command line win:

```json
{
  "server_url": "https://your-merchant-server.com",
  "discovery_url": "/.well-known/ucp",
  "conformance_input": "conformance_input.json",
  "fixture_config": "test_fixtures.json",
  "test_data_dir": ".",
  "agent_profile_url": "https://your-agent-tunnel.example/profiles/agent.json",
  "webhook_base_url": "https://your-webhook-tunnel.example"
}
```

```bash
uv run ucp-conformance \
  --target_dir=path/to/your/target \
  --simulation_secret=your-sim-secret \
  --suite=shopping
```

The placeholder `request-signature` header has been removed. Requests with a
body include a `Content-Digest` header (RFC 9530, SHA-256). RFC 9421 request
signing is not yet covered.

---

## Example Walkthrough: Running against the Python Sample Server

For a quick demonstration or local development, you can run the suite against the reference Python sample server from the separate [`samples`](https://github.com/Universal-Commerce-Protocol/samples) repository.

NOTE: These instructions assume the `samples` and `conformance` repositories are sibling directories and commands are executed from the directory containing this README.

### Prerequisites

Clone the sample server next to this repository, then sync both environments:

```bash
git clone https://github.com/Universal-Commerce-Protocol/samples.git ../samples
uv sync
uv sync --directory ../samples/rest/python/server/
```

### 1. Initialize the Sample Database

Populate the SQLite databases with the default "flower shop" test data:

```bash
DATABASE_PATH=/tmp/ucp_test
rm -rf ${DATABASE_PATH} && mkdir -p ${DATABASE_PATH}

uv run --directory ../samples/rest/python/server import_csv.py \
    --products_db_path=${DATABASE_PATH}/products.db \
    --transactions_db_path=${DATABASE_PATH}/transactions.db \
    --data_dir=../../../../conformance/shopping/fixtures/flower_shop
```

### 2. Start the Sample Server

Start the server in the background:

```bash
SIMULATION_SECRET=super-secret-sim-key
MERCHANT_SERVER_PORT=8182

uv run --directory ../samples/rest/python/server server.py \
    --products_db_path=${DATABASE_PATH}/products.db \
    --transactions_db_path=${DATABASE_PATH}/transactions.db \
    --port=${MERCHANT_SERVER_PORT} \
    --simulation_secret=${SIMULATION_SECRET} &
MERCHANT_SERVER_PID=$!
```

### 3. Run the Tests

Run the tests using the default flower shop configurations:

```bash
SERVER_URL=http://localhost:${MERCHANT_SERVER_PORT} \
SIMULATION_SECRET=${SIMULATION_SECRET} \
uv run pytest
```

### 4. Clean Up

Stop the background server:

```bash
kill ${MERCHANT_SERVER_PID}
```

### Examining Database State (Optional)

After running tests, you can inspect the sample server's database state:

```bash
# Dump transactions table
uv run --directory ../samples/rest/python/server dump_transactions.py \
    --transactions_db_path=${DATABASE_PATH}/transactions.db

# Dump request logs
uv run --directory ../samples/rest/python/server dump_log.py \
    --transactions_db_path=${DATABASE_PATH}/transactions.db
```
