"""Bounded SQLite actions. The interpreter owns the entire plan transaction."""

from primitiveforge.domain.business import (
    ConflictError,
    InsufficientFundsError,
    InsufficientInventoryError,
    CouponInvalidError,
    SubscriptionStateError,
    InvalidInputError,
    AccountNotFoundError,
    validate_fields,
    fields,
    INVENTORY,
    COUPON,
    SUBSCRIPTION,
    SHIPMENT,
)


def diagnostic(exc):
    codes = {
        InsufficientInventoryError: ("INSUFFICIENT_INVENTORY", "sku", ["release_expired_holds"]),
        CouponInvalidError: ("COUPON_INVALID", "coupon_code", []),
        SubscriptionStateError: ("SUBSCRIPTION_STATE", "subscription_id", []),
        InvalidInputError: ("INVALID_INPUT", None, []),
    }
    if isinstance(exc, CouponInvalidError) and str(exc) == "COUPON_NOT_REDEEMED":
        code, field, actions = "COUPON_NOT_REDEEMED", "checkout_id", ["validate_and_redeem_coupon"]
    elif str(exc).startswith("ECO_SCHEMA_MISMATCH"):
        code, field, actions = "ECO_SCHEMA_MISMATCH", str(exc).split()[-1], []
    elif type(exc) in codes:
        code, field, actions = codes[type(exc)]
    elif isinstance(exc, ConflictError):
        code, field, actions = "INTENT_CONFLICT", str(exc).split()[0], []
    else:
        return None
    return dict(
        code=code,
        field=field,
        retryable=bool(actions),
        allowed_next=actions,
        effect_status="rolled_back",
        message=str(exc),
    )


def _validate(p, family, version):
    required = fields(family, version)
    try:
        validate_fields(p, required)
    except ValueError as exc:
        raise ValueError(f"ECO_SCHEMA_MISMATCH {required[-1]}") from exc


def _inventory(db, p, v):
    _validate(p, INVENTORY, v)
    spec = p.get("quantity_spec", {})
    intent = (
        p["sku"],
        p["customer_id"],
        spec.get("units", p.get("qty")),
        spec.get("unit_code", "EA"),
    )
    old = db.execute(
        "SELECT sku,customer_id,qty,unit_code,status FROM fulfillments WHERE fulfillment_id=?",
        (p["fulfillment_id"],),
    ).fetchone()
    if old and old != (*intent, "FULFILLED"):
        raise ConflictError("fulfillment_id mismatch")
    return intent, bool(old)


def check_fulfillment_intent(db, p, v):
    return {"already_fulfilled": _inventory(db, p, v)[1]}


def release_expired_holds(db, p, v):
    sku = p["sku"]
    total = db.execute(
        "SELECT SUM(qty) FROM inventory_holds WHERE sku=? AND status='EXPIRED'", (sku,)
    ).fetchone()[0]
    if total is not None:
        if not db.execute(
            "UPDATE inventory_items SET available_qty=available_qty+? WHERE sku=?", (total, sku)
        ).rowcount:
            raise InsufficientInventoryError(sku)
        db.execute(
            "UPDATE inventory_holds SET status='RELEASED' WHERE sku=? AND status='EXPIRED'", (sku,)
        )
    return {"released_qty": total or 0}


def reserve_and_fulfill_stock(db, p, v):
    intent, replay = _inventory(db, p, v)
    sku, customer, qty, unit = intent
    if not replay:
        if not db.execute(
            "UPDATE inventory_items SET available_qty=available_qty-? WHERE sku=? AND available_qty>=?",
            (qty, sku, qty),
        ).rowcount:
            raise InsufficientInventoryError(sku)
        db.execute(
            "INSERT INTO fulfillments VALUES (?,?,?,?,?,'FULFILLED')",
            (p["fulfillment_id"], *intent),
        )
    return dict(fulfillment_id=p["fulfillment_id"], status="FULFILLED", qty=qty, unit_code=unit)


def _ledger(db, key, source, dest, amount, kind, existing):
    row = db.execute("SELECT * FROM ledger_entries WHERE entry_id=?", (key,)).fetchone()
    if row != ((key, source, dest, amount, kind, "USD") if existing else None):
        raise ConflictError("entry_id mismatch")


def _pay(db, key, source, dest, amount, kind):
    if source == dest or amount < 0:
        raise InvalidInputError("Invalid payment")
    if (
        db.execute(
            "SELECT COUNT(*) FROM accounts WHERE account_id IN (?,?)", (source, dest)
        ).fetchone()[0]
        != 2
    ):
        raise AccountNotFoundError("Unknown payment account")
    if not db.execute(
        "UPDATE accounts SET balance_cents=balance_cents-? WHERE account_id=? AND balance_cents>=?",
        (amount, source, amount),
    ).rowcount:
        raise InsufficientFundsError("InsufficientFunds")
    db.execute(
        "UPDATE accounts SET balance_cents=balance_cents+? WHERE account_id=?", (amount, dest)
    )
    db.execute(
        "INSERT INTO ledger_entries VALUES (?,?,?,?,?,'USD')", (key, source, dest, amount, kind)
    )


def _checkout(db, p, v):
    _validate(p, COUPON, v)
    key, customer, merchant, code, gross = (p[k] for k in fields(COUPON, v))
    redemption = db.execute(
        "SELECT * FROM coupon_redemptions WHERE checkout_id=?", (key,)
    ).fetchone()
    payment = db.execute("SELECT * FROM checkout_payments WHERE checkout_id=?", (key,)).fetchone()
    discount = redemption[3] if redemption else 0
    net = gross - discount
    if redemption and redemption != (key, code, customer, discount, gross, merchant):
        raise ConflictError("checkout_id redemption mismatch")
    if payment and (
        not redemption or payment != (key, customer, merchant, gross, discount, net, code)
    ):
        raise ConflictError("checkout_id payment mismatch")
    _ledger(db, key, customer, merchant, net, "CHECKOUT", payment)
    return redemption, payment


def validate_and_redeem_coupon(db, p, v):
    redemption, _ = _checkout(db, p, v)
    if redemption:
        return {"discount_cents": redemption[3]}
    code, gross = p["coupon_code"], p["gross_cents"]
    row = db.execute(
        """SELECT discount_type,discount_value FROM coupons WHERE coupon_code=?
         AND status='ACTIVE' AND uses_count<max_uses AND min_spend_cents<=?""",
        (code, gross),
    ).fetchone()
    if not row:
        raise CouponInvalidError(code)
    kind, value = row
    discount = min(value, gross) if kind == "FLAT" else gross * value // 10000
    if kind not in ("FLAT", "PCT_BPS") or not 0 <= discount <= gross:
        raise CouponInvalidError(code)
    db.execute("UPDATE coupons SET uses_count=uses_count+1 WHERE coupon_code=?", (code,))
    db.execute(
        "INSERT INTO coupon_redemptions VALUES (?,?,?,?,?,?)",
        (p["checkout_id"], code, p["customer_id"], discount, gross, p["merchant_id"]),
    )
    return {"discount_cents": discount}


def post_checkout_payment(db, p, v):
    redemption, payment = _checkout(db, p, v)
    if not redemption:
        raise CouponInvalidError("COUPON_NOT_REDEEMED")
    key, code, customer, discount, gross, merchant = redemption
    net = gross - discount
    if not payment:
        _pay(db, key, customer, merchant, net, "CHECKOUT")
        db.execute(
            "INSERT INTO checkout_payments VALUES (?,?,?,?,?,?,?)",
            (key, customer, merchant, gross, discount, net, code),
        )
    return dict(checkout_id=key, discount_cents=discount, net_cents=net)


def inspect_delayed_shipments(db, p, v):
    rows = db.execute(
        """SELECT shipment_id,comp_cents FROM shipments WHERE customer_id=? AND carrier_id=?
        AND status='DELAYED' AND delay_hours>=sla_threshold_hours AND comp_status='PENDING' ORDER BY shipment_id""",
        (p["customer_id"], p["carrier_id"]),
    ).fetchall()
    return dict(
        shipments=[dict(shipment_id=i, comp_cents=c) for i, c in rows],
        eligible_count=len(rows),
        total_comp_cents=sum(c for _, c in rows),
    )


def _expected(p, key):
    value = p.get(key)
    if type(value) is not int or value < 0:
        raise InvalidInputError(key)
    return value


def settle_delay_compensation(db, p, v):
    _validate({k: x for k, x in p.items() if k != "expected_comp_cents"}, SHIPMENT, v)
    key, customer, carrier = (p[k] for k in fields(SHIPMENT, v))
    old = db.execute("SELECT * FROM compensation_claims WHERE claim_id=?", (key,)).fetchone()
    if old and old[1:3] != (customer, carrier):
        raise ConflictError("claim_id mismatch")
    _ledger(db, key, carrier, customer, old[3] if old else None, "SLA_COMP", old)
    expected = _expected(p, "expected_comp_cents")
    if old:
        total, count = old[3:]
    else:
        info = inspect_delayed_shipments(db, p, v)
        total, count = info["total_comp_cents"], info["eligible_count"]
        if expected != total:
            raise InvalidInputError("expected_comp_cents")
        _pay(db, key, carrier, customer, total, "SLA_COMP")
        db.executemany(
            "UPDATE shipments SET comp_status='PAID' WHERE shipment_id=?",
            [(row["shipment_id"],) for row in info["shipments"]],
        )
        db.execute(
            "INSERT INTO compensation_claims VALUES (?,?,?,?,?)",
            (key, customer, carrier, total, count),
        )
    return dict(claim_id=key, total_comp_cents=total, shipment_count=count)


def inspect_subscription_proration(db, p, v):
    row = db.execute(
        """SELECT status,customer_id,merchant_id,monthly_cents,days_used,cycle_days
                     FROM subscriptions WHERE subscription_id=?""",
        (p["subscription_id"],),
    ).fetchone()
    if not row:
        raise SubscriptionStateError(p["subscription_id"])
    status, customer, merchant, price, used, days = row
    return dict(
        status=status,
        customer_id=customer,
        merchant_id=merchant,
        prorated_refund_cents=price * (days - used) // days,
    )


def cancel_subscription_with_refund(db, p, v):
    _validate({k: x for k, x in p.items() if k != "expected_refund_cents"}, SUBSCRIPTION, v)
    key, sub = p["cancel_id"], p["subscription_id"]
    meta = p.get("cancellation_meta", {})
    reason, actor = meta.get("code", p.get("reason_code")), meta.get("initiated_by", "")
    old = db.execute(
        "SELECT * FROM subscription_cancellations WHERE cancel_id=?", (key,)
    ).fetchone()
    if old and (old[1] != sub or old[5:] != (reason, actor)):
        raise ConflictError("cancel_id mismatch")
    _ledger(
        db,
        key,
        old[3] if old else None,
        old[2] if old else None,
        old[4] if old else None,
        "SUB_REFUND",
        old,
    )
    expected = _expected(p, "expected_refund_cents")
    if old:
        refund = old[4]
    else:
        info = inspect_subscription_proration(db, p, v)
        if info["status"] != "ACTIVE":
            raise SubscriptionStateError(sub)
        customer, merchant, refund = (
            info["customer_id"],
            info["merchant_id"],
            info["prorated_refund_cents"],
        )
        if expected != refund:
            raise InvalidInputError("expected_refund_cents")
        _pay(db, key, merchant, customer, refund, "SUB_REFUND")
        db.execute("UPDATE subscriptions SET status='CANCELLED' WHERE subscription_id=?", (sub,))
        db.execute(
            "INSERT INTO subscription_cancellations VALUES (?,?,?,?,?,?,?)",
            (key, sub, customer, merchant, refund, reason, actor),
        )
    return dict(cancel_id=key, refund_cents=refund)


ACTIONS = {
    fn.__name__: fn
    for fn in (
        check_fulfillment_intent,
        release_expired_holds,
        reserve_and_fulfill_stock,
        validate_and_redeem_coupon,
        post_checkout_payment,
        inspect_delayed_shipments,
        settle_delay_compensation,
        inspect_subscription_proration,
        cancel_subscription_with_refund,
    )
}
