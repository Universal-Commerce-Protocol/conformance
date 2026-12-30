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

"""The ucp-sdk models the suite uses, under one name whatever the SDK layout.

ucp-sdk has shipped three layouts:

- 0.4.x (spec 2026-04-08): one module per schema, under `shopping/`.
- 0.5.x (spec 2026-08-25): the same, with the payment and shared types moved
  to `common/types/` (ucp#741). The suite imported these paths before this
  module (#89, #120-#122), so dropping them would break 0.5.x again.
- 20260825.0.0 (spec 2026-08-25): every model in one flat namespace,
  `ucp_sdk.models.schemas`.

The layout is read once, and each name is then imported from exactly one
place, so a name a future SDK drops fails with its own ImportError. The flat
layout is recognized by `ucp_sdk.models.schemas` exporting `Checkout`, the
per-module one by its `shopping` subpackage; an SDK with neither fails with
an ImportError that says so.

The suite imports models from here only, by their 20260825.0.0 names. Four
of them have another name in the per-module layout:

- `UcpBusinessSchema`, `UcpPlatformSchema`: `ucp.BusinessSchema`,
  `ucp.PlatformSchema`.
- `PaymentHandlerBase`: `payment_handler.Base`.
- `FulfillmentEventLineItem`: `fulfillment_event.LineItem`.

A shipping fulfillment method request is built with
`shipping_method_create_request()` or `shipping_method_update_request()`,
which set `type="shipping"`. In 20260825.0.0 they build the SDK's
`ShippingMethod{Create,Update}Request`; the SDK's
`FulfillmentMethod{Create,Update}Request` there is a union of the shipping,
pickup and base variants and cannot be instantiated. The per-module layout
has no shipping-only model, so there they build
`FulfillmentMethod{Create,Update}Request`, which takes every method type.
"""

import importlib.metadata
import importlib.util
from typing import Any

from pydantic import BaseModel
import ucp_sdk.models.schemas

__all__ = [
  "Adjustment",
  "BuyerUpdateRequest",
  "Cart",
  "Checkout",
  "CheckoutCreateRequest",
  "CheckoutUpdateRequest",
  "DiscountsObject",
  "FulfillmentEvent",
  "FulfillmentEventLineItem",
  "FulfillmentGroupUpdateRequest",
  "ItemCreateRequest",
  "ItemUpdateRequest",
  "LineItemCreateRequest",
  "LineItemUpdateRequest",
  "Order",
  "Payment",
  "PaymentCreateRequest",
  "PaymentHandlerBase",
  "PaymentUpdateRequest",
  "PostalAddress",
  "ReverseDomainName",
  "ShippingDestinationCreateRequest",
  "ShippingDestinationUpdateRequest",
  "Total",
  "UcpBusinessSchema",
  "UcpPlatformSchema",
  "discounts_model",
  "fulfillment_json",
  "model_json",
  "shipping_method_create_request",
  "shipping_method_update_request",
]

if hasattr(ucp_sdk.models.schemas, "Checkout"):
  # ucp-sdk 20260825.0.0: one flat namespace.
  from ucp_sdk.models.schemas import (
    Adjustment,
    BuyerUpdateRequest,
    Cart,
    Checkout,
    CheckoutCreateRequest,
    CheckoutUpdateRequest,
    DiscountsObject,
    FulfillmentEvent,
    FulfillmentEventLineItem,
    FulfillmentGroupUpdateRequest,
    ItemCreateRequest,
    ItemUpdateRequest,
    LineItemCreateRequest,
    LineItemUpdateRequest,
    Order,
    Payment,
    PaymentCreateRequest,
    PaymentHandlerBase,
    PaymentUpdateRequest,
    PostalAddress,
    ReverseDomainName,
    ShippingDestinationCreateRequest,
    ShippingDestinationUpdateRequest,
    ShippingMethodCreateRequest as _ShippingMethodCreate,
    ShippingMethodUpdateRequest as _ShippingMethodUpdate,
    Total,
    UcpBusinessSchema,
    UcpPlatformSchema,
  )
elif importlib.util.find_spec("ucp_sdk.models.schemas.shopping") is not None:
  # ucp-sdk 0.4.x and 0.5.x: one module per schema.
  from ucp_sdk.models.schemas.payment_handler import (
    Base as PaymentHandlerBase,
  )
  from ucp_sdk.models.schemas.shopping.cart import Cart
  from ucp_sdk.models.schemas.shopping.checkout import Checkout
  from ucp_sdk.models.schemas.shopping.checkout_create_request import (
    CheckoutCreateRequest,
  )
  from ucp_sdk.models.schemas.shopping.checkout_update_request import (
    CheckoutUpdateRequest,
  )
  from ucp_sdk.models.schemas.shopping.discount import DiscountsObject
  from ucp_sdk.models.schemas.shopping.order import Order
  from ucp_sdk.models.schemas.shopping.types.adjustment import Adjustment
  from ucp_sdk.models.schemas.shopping.types.buyer_update_request import (
    BuyerUpdateRequest,
  )
  from ucp_sdk.models.schemas.shopping.types.fulfillment_event import (
    FulfillmentEvent,
    LineItem as FulfillmentEventLineItem,
  )
  from ucp_sdk.models.schemas.shopping.types.fulfillment_group_update_request import (  # noqa: E501
    FulfillmentGroupUpdateRequest,
  )
  from ucp_sdk.models.schemas.shopping.types.fulfillment_method_create_request import (  # noqa: E501
    FulfillmentMethodCreateRequest as _ShippingMethodCreate,
  )
  from ucp_sdk.models.schemas.shopping.types.fulfillment_method_update_request import (  # noqa: E501
    FulfillmentMethodUpdateRequest as _ShippingMethodUpdate,
  )
  from ucp_sdk.models.schemas.shopping.types.item_create_request import (
    ItemCreateRequest,
  )
  from ucp_sdk.models.schemas.shopping.types.item_update_request import (
    ItemUpdateRequest,
  )
  from ucp_sdk.models.schemas.shopping.types.line_item_create_request import (
    LineItemCreateRequest,
  )
  from ucp_sdk.models.schemas.shopping.types.line_item_update_request import (
    LineItemUpdateRequest,
  )
  from ucp_sdk.models.schemas.shopping.types.shipping_destination_create_request import (  # noqa: E501
    ShippingDestinationCreateRequest,
  )
  from ucp_sdk.models.schemas.shopping.types.shipping_destination_update_request import (  # noqa: E501
    ShippingDestinationUpdateRequest,
  )
  from ucp_sdk.models.schemas.ucp import (
    BusinessSchema as UcpBusinessSchema,
    PlatformSchema as UcpPlatformSchema,
  )

  if importlib.util.find_spec("ucp_sdk.models.schemas.common.types") is None:
    # ucp-sdk 0.4.x.
    from ucp_sdk.models.schemas.shopping.payment import Payment
    from ucp_sdk.models.schemas.shopping.payment_create_request import (
      PaymentCreateRequest,
    )
    from ucp_sdk.models.schemas.shopping.payment_update_request import (
      PaymentUpdateRequest,
    )
    from ucp_sdk.models.schemas.shopping.types.postal_address import (
      PostalAddress,
    )
    from ucp_sdk.models.schemas.shopping.types.reverse_domain_name import (
      ReverseDomainName,
    )
    from ucp_sdk.models.schemas.shopping.types.total import Total
  else:
    # ucp-sdk 0.5.x: ucp#741 moved payment and shared types to common/types.
    from ucp_sdk.models.schemas.common.types.payment import Payment
    from ucp_sdk.models.schemas.common.types.payment_create_request import (
      PaymentCreateRequest,
    )
    from ucp_sdk.models.schemas.common.types.payment_update_request import (
      PaymentUpdateRequest,
    )
    from ucp_sdk.models.schemas.common.types.postal_address import (
      PostalAddress,
    )
    from ucp_sdk.models.schemas.common.types.reverse_domain_name import (
      ReverseDomainName,
    )
    from ucp_sdk.models.schemas.common.types.total import Total

  # `Checkout.payment` is a forward reference in the per-module layout.
  Checkout.model_rebuild(_types_namespace={"Payment": Payment})
else:
  raise ImportError(
    f"ucp-sdk {importlib.metadata.version('ucp-sdk')}: neither the flat"
    " model layout (Checkout in ucp_sdk.models.schemas) nor the per-module"
    " one (ucp_sdk.models.schemas.shopping); add it to framework/sdk_models.py"
  )


def shipping_method_create_request(**fields: Any) -> _ShippingMethodCreate:
  """Return a create request for a shipping fulfillment method."""
  return _ShippingMethodCreate(type="shipping", **fields)


def shipping_method_update_request(**fields: Any) -> _ShippingMethodUpdate:
  """Return an update request for a shipping fulfillment method."""
  return _ShippingMethodUpdate(type="shipping", **fields)


def model_json(value: Any) -> Any:
  """Return a member of a business response as JSON data, to send it back.

  This is how the suite carries what a business returned over into the next
  request: the update carry-over in `checkout_update_payload` and fulfillment
  reads. A model gives the fields the business sent, under their wire names
  (`schema`, not `schema_`), without null values, so model defaults nobody
  sent stay out; any other value is returned as it is. Extra fields a model
  kept count as sent and are kept, but an extra field set to null is dropped
  too. Nulls inside a plain dict or list value are kept as they came.
  """
  if isinstance(value, BaseModel):
    return value.model_dump(
      mode="json", by_alias=True, exclude_unset=True, exclude_none=True
    )
  return value


def fulfillment_json(checkout: Any) -> Any:
  """Return a checkout's `fulfillment` member as JSON data, or None.

  The member is a model in 20260825.0.0 and the business's dict, kept as an
  extra field, before it; `model_json` gives the same dict for both.
  """
  return model_json(getattr(checkout, "fulfillment", None))


def discounts_model(checkout: Any) -> Any:
  """Return a checkout's `discounts` member as a `DiscountsObject`, or None.

  The member is a `DiscountsObject` in 20260825.0.0 and the business's dict,
  kept as an extra field, before it; `model_validate` takes both.
  """
  discounts = getattr(checkout, "discounts", None)
  if discounts is None:
    return None
  return DiscountsObject.model_validate(discounts)
