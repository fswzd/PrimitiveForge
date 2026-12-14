"""Pure business input contracts shared by the compiler and seed catalog."""

from typing import Mapping


class ConflictError(Exception):
    pass


class InsufficientFundsError(Exception):
    pass


class InsufficientInventoryError(Exception):
    pass


class CouponInvalidError(Exception):
    pass


class SubscriptionStateError(Exception):
    pass


class InvalidInputError(Exception):
    pass


class AccountNotFoundError(Exception):
    pass


VERSIONS = ("eco-v1", "eco-v2", "eco-v3")
TRANSFER = "transfer_with_refund_reconcile"
COMMERCE = "cross_currency_order_reconcile"
INVENTORY = "inventory_reservation_fulfill"
COUPON = "coupon_tiered_checkout"
SHIPMENT = "shipment_delay_compensation"
SUBSCRIPTION = "subscription_prorated_cancel"

# ID field first. Expected totals are outputs of inspection, never task hints.
FIELDS = {
    TRANSFER: ("transfer_id", "from_account", "to_account", "amount_cents"),
    COMMERCE: ("settlement_id", "merchant_id"),
    INVENTORY: ("fulfillment_id", "sku", "customer_id", "qty"),
    COUPON: ("checkout_id", "customer_id", "merchant_id", "coupon_code", "gross_cents"),
    SHIPMENT: ("claim_id", "customer_id", "carrier_id"),
    SUBSCRIPTION: ("cancel_id", "subscription_id", "reason_code"),
}
GOALS = {
    TRANSFER: "Reconcile pending refunds and settle the requested account transfer safely",
    COMMERCE: "Compute cross-currency net USD settlement for open merchant orders",
    INVENTORY: "Release expired inventory holds and fulfill the requested stock reservation",
    COUPON: "Redeem the coupon and post the discounted checkout payment",
    SHIPMENT: "Inspect delayed shipments and settle eligible carrier compensation",
    SUBSCRIPTION: "Inspect proration and cancel the subscription with an exact refund",
}
TABLES = {
    TRANSFER: ("accounts", "ledger_entries", "refund_queue"),
    COMMERCE: ("accounts", "orders", "settlement_summaries"),
    INVENTORY: ("inventory_items", "inventory_holds", "fulfillments"),
    COUPON: ("accounts", "ledger_entries", "coupons", "coupon_redemptions", "checkout_payments"),
    SHIPMENT: ("accounts", "ledger_entries", "shipments", "compensation_claims"),
    SUBSCRIPTION: ("accounts", "ledger_entries", "subscriptions", "subscription_cancellations"),
}


def fields(family, version):
    if version not in VERSIONS:
        raise ValueError("Unknown ecosystem")
    base = FIELDS[family]
    if family == TRANSFER and version != "eco-v1":
        return (*base[:-1], "money")
    if version == "eco-v3":
        if family == INVENTORY:
            return (*base[:-1], "quantity_spec")
        if family == SUBSCRIPTION:
            return (*base[:-1], "cancellation_meta")
    return base


NESTED = {
    "money": ("minor", "currency"),
    "quantity_spec": ("units", "unit_code"),
    "cancellation_meta": ("code", "initiated_by"),
}
NUMBERS = ("minor", "amount_cents", "gross_cents", "qty", "units")


def validate_fields(params, required, optional=()):
    if not isinstance(params, Mapping) or not set(required) <= params.keys() <= set(
        required + optional
    ):
        raise ValueError(f"Expected fields {required}")
    for key, value in params.items():
        if key in NESTED:
            validate_fields(value, NESTED[key])
        elif key in NUMBERS:
            if type(value) is not int or not 0 < value < 2**63:
                raise ValueError(f"Invalid positive integer {key}")
        elif not isinstance(value, str) or not value.strip() or value.startswith("$"):
            raise ValueError(f"Invalid string {key}")


def validate_task(family, params, version):
    optional = ("currency",) if family == TRANSFER and version == "eco-v1" else ()
    validate_fields(params, fields(family, version), optional)
    if family == TRANSFER and params["from_account"] == params["to_account"]:
        raise ValueError("Transfer accounts must differ")
    if family in (COUPON, SHIPMENT) and params["customer_id"] == params.get(
        "merchant_id", params.get("carrier_id")
    ):
        raise ValueError("Payment accounts must differ")
