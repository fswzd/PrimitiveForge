"""Independent row-level postconditions derived from the frozen pre-state only."""

from primitiveforge.domain import business as b
from primitiveforge.domain.contracts import canonical_json, deep_thaw


def _find(state, table, column, key):
    return next((r for r in state[table] if r[column] == key), None)


def _stock(state, p):
    sku, key = p["sku"], p["fulfillment_id"]
    spec = p.get("quantity_spec", {})
    qty = spec.get("units", p.get("qty"))
    expected = dict(
        fulfillment_id=key,
        sku=sku,
        customer_id=p["customer_id"],
        qty=qty,
        unit_code=spec.get("unit_code", "EA"),
        status="FULFILLED",
    )
    prior = _find(state, "fulfillments", "fulfillment_id", key)
    if prior:
        return None if prior == expected else "ConflictError"
    item = _find(state, "inventory_items", "sku", sku)
    expired = [h for h in state["inventory_holds"] if h["sku"] == sku and h["status"] == "EXPIRED"]
    reclaimed = sum(h["qty"] for h in expired)
    if not item or item["available_qty"] + reclaimed < qty:
        return "InsufficientInventoryError"
    item["available_qty"] += reclaimed - qty
    for hold in expired:
        hold["status"] = "RELEASED"
    state["fulfillments"].append(expected)


def _money(state, key, source, dest, amount, kind, replay):
    ledger = dict(
        entry_id=key,
        from_account=source,
        to_account=dest,
        amount_cents=amount,
        kind=kind,
        currency="USD",
    )
    old = _find(state, "ledger_entries", "entry_id", key)
    if replay:
        return None if ledger == old else "ConflictError"
    if old:
        return "ConflictError"
    payer = _find(state, "accounts", "account_id", source)
    recipient = _find(state, "accounts", "account_id", dest)
    if not payer or not recipient:
        return "AccountNotFoundError"
    if payer["balance_cents"] < amount:
        return "InsufficientFundsError"
    payer["balance_cents"] -= amount
    recipient["balance_cents"] += amount
    state["ledger_entries"].append(ledger)


def _coupon(state, p):
    key, code, gross = p["checkout_id"], p["coupon_code"], p["gross_cents"]
    redeemed = _find(state, "coupon_redemptions", "checkout_id", key)
    paid = _find(state, "checkout_payments", "checkout_id", key)
    coupon = _find(state, "coupons", "coupon_code", code)
    if not paid and _find(state, "ledger_entries", "entry_id", key):
        return "ConflictError"
    if redeemed:
        discount = redeemed["discount_cents"]
        if redeemed != {**p, "discount_cents": discount}:
            return "ConflictError"
    elif paid:
        return "ConflictError"
    else:
        if (
            not coupon
            or coupon["status"] != "ACTIVE"
            or coupon["uses_count"] >= coupon["max_uses"]
            or gross < coupon["min_spend_cents"]
            or coupon["discount_type"] not in ("FLAT", "PCT_BPS")
        ):
            return "CouponInvalidError"
        value = coupon["discount_value"]
        discount = (
            min(gross, value) if coupon["discount_type"] == "FLAT" else gross * value // 10000
        )
        if not 0 <= discount <= gross:
            return "CouponInvalidError"
        coupon["uses_count"] += 1
        state["coupon_redemptions"].append(dict(p, discount_cents=discount))
    net = gross - discount
    payment = dict(p, discount_cents=discount, net_cents=net)
    if paid and paid != payment:
        return "ConflictError"
    if not paid:
        state["checkout_payments"].append(payment)
    return _money(state, key, p["customer_id"], p["merchant_id"], net, "CHECKOUT", paid)


def _shipment(state, p):
    key = p["claim_id"]
    claim = _find(state, "compensation_claims", "claim_id", key)
    if claim:
        if any(claim[k] != value for k, value in p.items()):
            return "ConflictError"
        total = claim["total_comp_cents"]
    else:
        eligible = [
            r
            for r in state["shipments"]
            if r["customer_id"] == p["customer_id"]
            and r["carrier_id"] == p["carrier_id"]
            and r["comp_status"] == "PENDING"
            and r["status"] == "DELAYED"
            and r["delay_hours"] >= r["sla_threshold_hours"]
        ]
        total = sum(r["comp_cents"] for r in eligible)
        for row in eligible:
            row["comp_status"] = "PAID"
        state["compensation_claims"].append(
            dict(p, total_comp_cents=total, shipment_count=len(eligible))
        )
    return _money(state, key, p["carrier_id"], p["customer_id"], total, "SLA_COMP", claim)


def _subscription(state, p):
    key, sub = p["cancel_id"], p["subscription_id"]
    row = _find(state, "subscriptions", "subscription_id", sub)
    prior = _find(state, "subscription_cancellations", "cancel_id", key)
    if (
        prior
        and prior["subscription_id"] != sub
        or not prior
        and _find(state, "ledger_entries", "entry_id", key)
    ):
        return "ConflictError"
    if not row or (not prior and row["status"] != "ACTIVE"):
        return "SubscriptionStateError"
    amount = row["monthly_cents"] * (row["cycle_days"] - row["days_used"]) // row["cycle_days"]
    meta = p.get("cancellation_meta", {})
    expected = dict(
        cancel_id=key,
        subscription_id=sub,
        customer_id=row["customer_id"],
        merchant_id=row["merchant_id"],
        refund_cents=amount,
        reason_code=meta.get("code", p.get("reason_code")),
        initiated_by=meta.get("initiated_by", ""),
    )
    if prior and prior != expected:
        return "ConflictError"
    if not prior:
        row["status"] = "CANCELLED"
        state["subscription_cancellations"].append(expected)
    return _money(state, key, row["merchant_id"], row["customer_id"], amount, "SUB_REFUND", prior)


CHECKS = {
    b.INVENTORY: _stock,
    b.COUPON: _coupon,
    b.SHIPMENT: _shipment,
    b.SUBSCRIPTION: _subscription,
}


def check_transition(task, obs):
    # Exact equality also enforces global conservation and preserves every unrelated row.
    expected = deep_thaw(obs.before_state)
    try:
        error = CHECKS[task.family](expected, task.params)
        if obs.error_type != error or obs.ok != (error is None):
            return ["property_unexpected_outcome"]
        if error:
            if (
                obs.before_state != obs.normalized_state
                or obs.before_state_digest != obs.state_digest
            ):
                return ["property_failure_mutated_state"]
            if error == "ConflictError" and obs.write_count:
                return ["property_conflict_attempted_write"]
            return []
        if set(expected) != set(obs.normalized_state):
            return ["property_table_set_changed"]
        failures = []
        for table, rows in expected.items():
            # The observer sorts by PK. Compare multisets independently of dict key order.
            actual = obs.normalized_state[table]
            if rows != list(actual) and sorted(map(canonical_json, rows)) != sorted(
                canonical_json(dict(r)) for r in actual
            ):
                failures.append("property_unexpected_rows:" + table)
        return failures
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return ["property_invalid_state"]
