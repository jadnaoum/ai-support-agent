"""
Order tools — mock implementations.

Each tool validates parameters, interacts with the DB, and returns a structured
result dict. No external API calls — the value is in the registry pattern,
parameter validation, and audit trail.
"""
import re
import uuid
from datetime import datetime, timedelta, timezone
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models import Order, OrderItem, Product, Refund
from backend.tools.constants import REASON_VALUES, ESCALATION_REASONS, RETURN_REVIEW_THRESHOLD_EUR

# Accepted reason inputs: all canonical values (map to themselves) plus
# natural-language synonyms the LLM or customer might supply.
_REASON_MAP: dict = {v: v for v in REASON_VALUES}
_REASON_MAP.update({"broken": "defective", "damaged": "defective"})

# Product categories that can never be returned, regardless of window or condition.
# These map to the non-returnable items listed in returns_and_refunds.md.
_NON_RETURNABLE_CATEGORIES = frozenset({
    "gift_cards", "digital", "personalized", "perishable", "hazardous",
})


# ── Shared validation helpers ─────────────────────────────────────────────────
# The *_data functions are the single source of truth for eligibility rules.
# They operate on plain dicts so both the real tools (via the *_sync ORM
# wrappers below) and the eval mock layer (backend/agents/mock_tools.py, via
# its own adapters) run the exact same logic — a rule added here is enforced
# in production and testable in evals with no second implementation.
#
# Data shapes:
#   order:    {"status": str, "delivered_at": datetime|None}
#   products: [{"name": str, "category": str, "return_window_days": int,
#               "warranty_months": int|None, "final_sale": bool}]

_ORDER_ID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)


async def _find_order(db: AsyncSession, order_id: str):
    """Load an order by id, or None when it does not exist.

    Anything that is not UUID-shaped (a product name the classifier passed as
    order_id, "my only order", …) is treated as not found instead of reaching
    the database, where asyncpg would raise on the invalid UUID and the turn
    would escalate as an unhandled error.
    """
    if not isinstance(order_id, str) or not _ORDER_ID_RE.match(order_id.strip()):
        return None
    result = await db.execute(select(Order).where(Order.id == order_id.strip()))
    return result.scalar_one_or_none()


def _check_cancel_eligibility_data(status: str) -> dict:
    """
    Pure function — no DB calls. Returns eligibility result for a located order.
    Shape: {"eligible": bool, "reason": str, "available_action": str|None}
    """
    if status == "cancelled":
        return {"eligible": False, "reason": "already_cancelled", "available_action": None}
    if status == "refunded":
        return {"eligible": False, "reason": "already_refunded", "available_action": None}
    if status == "returned":
        return {"eligible": False, "reason": "already_returned", "available_action": None}
    if status == "shipped":
        return {"eligible": False, "reason": "already_shipped", "available_action": None}
    if status == "delivered":
        return {"eligible": False, "reason": "already_delivered", "available_action": "check_return_eligibility"}
    # placed — eligible
    return {"eligible": True, "reason": "eligible", "available_action": None}


def _check_return_eligibility_data(order: dict, products: list, reason=None, now=None) -> dict:
    """Return eligibility (see _return_eligibility_core) plus the products'
    category, so the agent reads the category — and the window it sets — from
    the tool instead of guessing it from the product name (ES-021: "since it's
    an electronic device, the 14-day window has closed" — for a home-goods
    blender with a 30-day window)."""
    result = _return_eligibility_core(order, products, reason=reason, now=now)
    categories = sorted({p["category"] for p in products or [] if p.get("category")})
    if categories:
        result["category"] = categories[0] if len(categories) == 1 else categories
    return result


def _return_eligibility_core(order: dict, products: list, reason=None, now=None) -> dict:
    """
    Pure function — no DB calls. Returns eligibility for initiating a return on a delivered order.
    Gate sequence for initiate_return: eligibility → reason → confirmation (reason does not affect
    eligibility here — defective claims escalate rather than routing through the return flow,
    because defective items require human judgment on replacement vs. refund).
    Shape: {"eligible": bool|None, "reason": str|None, "available_action": str|None,
            "check_kb": bool (defective only), "requires_escalation": bool (defective only)}
    eligible is None when a specialist decides (defective inside the return or
    warranty window, duplicate_item): False would read as "not entitled" to the
    LLM steps, and the guard/judges flagged the KB remedy as unsupported
    (AE-035, AE-059). None stays falsy, so every `if check["eligible"]` path is
    unchanged.
    """
    if now is None:
        now = datetime.now(timezone.utc)

    def _delivered_date():
        d = order.get("delivered_at")
        if d is not None and d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d

    # Duplicate item fulfillment errors require human review — the customer was not charged for
    # the extra item, so a standard return is the wrong framing. Human judgment is needed to
    # determine whether to request a return shipment or void the fulfillment error.
    if reason and reason.lower() == "duplicate_item":
        return {"eligible": None, **_escalation_rejection("duplicate_item")}

    # Defective/damaged claims require human review — a customer returning a broken item
    # expects a refund or replacement, not just a label. Human judgment is needed.
    if reason and reason.lower() in ("defective", "broken", "damaged"):
        in_return_window = False
        in_warranty = False
        warranty_months = None
        # Dated facts so the agent states windows from the tool, never by
        # counting from placed_at itself (.claude/rules/order-context.md).
        window_facts: dict = {}
        delivered_date = _delivered_date()
        if delivered_date and products:
            days_since = (now - delivered_date).days
            min_window = min(p["return_window_days"] for p in products)
            in_return_window = days_since <= min_window
            window_facts.update({
                "return_window_days": min_window,
                "return_window_starts": "on_delivery",
                "return_deadline": (delivered_date + timedelta(days=min_window)).date().isoformat(),
            })
            max_warranty = max(
                (p["warranty_months"] for p in products if p.get("warranty_months")),
                default=None,
            )
            if max_warranty:
                in_warranty = days_since <= max_warranty * 30
                warranty_months = max_warranty
                window_facts.update({
                    "warranty_starts": "on_delivery",
                    "warranty_expires": (delivered_date + timedelta(days=max_warranty * 30)).date().isoformat(),
                })
        # Outside both windows — no human can help; return a non-escalation rejection
        # so the agent can explain the situation directly rather than handing off.
        if not in_return_window and not in_warranty:
            return {
                "eligible": False,
                "reason": "defective",
                "available_action": None,
                "requires_escalation": False,
                "check_kb": False,
                "in_return_window": False,
                "in_warranty": False,
                **window_facts,
            }
        return {
            "eligible": None,
            **_escalation_rejection(
                "defective",
                in_return_window=in_return_window,
                in_warranty=in_warranty,
                warranty_months=warranty_months,
            ),
            **window_facts,
        }

    status = order.get("status", "placed")
    if status == "return_in_progress":
        return {"eligible": False, "reason": "already_in_progress", "available_action": None}

    if status == "returned":
        return {"eligible": False, "reason": "already_returned", "available_action": None}

    if status == "refunded":
        return {"eligible": False, "reason": "already_refunded", "available_action": None}

    # Window facts travel with the result so "until when can I return it?" is
    # answered from tool data — the agent must never compute a deadline from
    # the order date (UI test conv 5: it counted 30 days from the PLACED date
    # of an order that hadn't been delivered yet).
    min_window = min(p["return_window_days"] for p in products) if products else None

    if status != "delivered":
        result = {"eligible": False, "reason": "wrong_status", "available_action": None}
        if status in ("placed", "processing", "shipped") and min_window:
            result.update({"return_window_days": min_window, "return_window_starts": "on_delivery"})
        return result

    window = {}
    if products:
        if any(p.get("final_sale") for p in products):
            return {"eligible": False, "reason": "final_sale", "available_action": None}

        for p in products:
            if p.get("category") in _NON_RETURNABLE_CATEGORIES:
                return {
                    "eligible": False, "reason": "non_returnable_category",
                    "available_action": None,
                }

        delivered_date = _delivered_date()
        if delivered_date:
            window = {
                "return_window_days": min_window,
                "return_deadline": (delivered_date + timedelta(days=min_window)).date().isoformat(),
            }
            if (now - delivered_date).days > min_window:
                return {"eligible": False, "reason": "outside_return_window", "available_action": None, **window}

    return {"eligible": True, "reason": "eligible", "available_action": None, **window}


# ── ORM adapters — the real tools' entry points to the shared helpers ─────────

def _check_cancel_eligibility_sync(order) -> dict:
    return _check_cancel_eligibility_data(order.status)


def _check_return_eligibility_sync(order, products, reason=None, now=None) -> dict:
    order_data = {
        "status": order.status,
        "delivered_at": order.delivered_at or order.updated_at,
    }
    product_data = [
        {
            "name": p.name,
            "category": p.category,
            "return_window_days": p.return_window_days,
            "warranty_months": p.warranty_months,
            "final_sale": bool(p.final_sale),
        }
        for p in products
    ]
    return _check_return_eligibility_data(order_data, product_data, reason=reason, now=now)


def _escalation_rejection(
    reason: str,
    in_return_window: bool = None,
    in_warranty: bool = None,
    product_name: str = None,
    category: str = None,
    warranty_months: int = None,
) -> dict:
    """
    Base escalation rejection shape — no success/eligible keys (caller adds those).
    Used both as a direct tool return (cancel_order wraps with success:False) and
    as a helper return value for eligibility sync functions (which add eligible:None —
    a specialist decides).
    """
    result: dict = {
        "reason": reason,
        "available_action": None,
        "requires_escalation": True,
    }
    if reason == "defective":
        result["check_kb"] = True
        if in_return_window is not None:
            result["in_return_window"] = in_return_window
        if in_warranty is not None:
            result["in_warranty"] = in_warranty
        if warranty_months is not None:
            result["warranty_months"] = warranty_months
    if product_name is not None:
        result["product_name"] = product_name
    if category is not None:
        result["category"] = category
    return result


def _has_prior_confirmation(actions_taken, tool_name: str, resolved_order_id: str,
                            resolved_reason: str = None) -> bool:
    """
    Returns True if actions_taken contains a confirmation_required entry for
    tool_name + resolved_order_id + the same (normalized) reason that has NOT
    been superseded by a subsequent successful execution of the same combination.

    Binding the reason means what executes is what the customer saw at
    confirmation time — a second call with a different reason (which can change
    eligibility routing and the refund record) gets a fresh confirmation_required
    instead of executing. Synonyms normalize through _REASON_MAP, so a
    confirmation for "broken" still matches an execution with "damaged".

    An entry with no recorded reason matches any — backward compat with
    prior_turn_actions persisted before the reason was part of the match.

    Scanning forward: a success entry resets the gate, so a new confirmation
    is required for any further calls (e.g. second partial refund on same order).
    """
    target_reason = _REASON_MAP.get(resolved_reason) if resolved_reason else None
    found = False
    for entry in (actions_taken or []):
        if entry.get("action") != tool_name:
            continue
        if str(entry.get("order_id") or "") != resolved_order_id:
            continue
        entry_reason = (entry.get("params") or {}).get("reason")
        entry_reason = _REASON_MAP.get(entry_reason) if entry_reason else None
        if entry_reason is not None and target_reason is not None and entry_reason != target_reason:
            continue
        if entry.get("confirmation_required"):
            found = True
        elif entry.get("success"):
            found = False   # success after confirmation resets the gate
    return found


# ── Agent-callable tools ──────────────────────────────────────────────────────

def _no_order_id_selection_data(candidates: list, order_count: int) -> "tuple[int | None, dict | None]":
    """Which order a single-order tool uses when called without an order_id.

    Shared by the real tools and the mock layer (same rule in both). candidates
    are order summaries, newest first. Returns (index_to_use, None) when exactly
    one order exists, or (None, result_to_return) otherwise. With two or more
    orders the tool never guesses: it returns order_id_required with the
    candidates so the customer chooses (the loop stops on candidate_orders).
    """
    if order_count == 0:
        return None, {"success": False, "error": "No orders found for this account."}
    if order_count == 1:
        return 0, None
    return None, {"success": False, "reason": "order_id_required", "candidate_orders": candidates}


async def _resolve_order_without_id(db: AsyncSession, customer_id: str):
    """Real-layer adapter for _no_order_id_selection_data. Returns (order, None) or (None, result)."""
    from backend.config import get_settings  # noqa: PLC0415
    from backend.tools.customer_tools import order_summaries  # noqa: PLC0415

    result = await db.execute(
        select(Order).where(Order.customer_id == customer_id).order_by(Order.created_at.desc())
    )
    orders = result.scalars().all()
    candidates = (
        await order_summaries(db, orders[:get_settings().recent_orders_in_context])
        if len(orders) > 1 else []
    )
    index, outcome = _no_order_id_selection_data(candidates, len(orders))
    return (orders[index], None) if index is not None else (None, outcome)


async def track_order(
    db: AsyncSession,
    customer_id: str,
    order_id: str = None,
    actions_taken: list = None,
) -> dict:
    """Return order status and item details. Without order_id: the only order, or order_id_required with candidates."""
    if order_id:
        order = await _find_order(db, order_id)
        if not order:
            return {"success": False, "reason": "order_not_found", "order_id": order_id}
        if str(order.customer_id) != customer_id:
            return {"success": False, "error": "That order does not belong to your account."}
    else:
        order, outcome = await _resolve_order_without_id(db, customer_id)
        if outcome:
            return outcome

    items_result = await db.execute(
        select(OrderItem, Product)
        .join(Product, OrderItem.product_id == Product.id)
        .where(OrderItem.order_id == order.id)
    )
    items = [
        {
            "product": row.Product.name,
            "quantity": row.OrderItem.quantity,
            "price": float(row.OrderItem.price_at_purchase),
        }
        for row in items_result.fetchall()
    ]

    return {
        "success": True,
        "reason": "tracking_info",
        "order_id": str(order.id),
        "status": order.status,
        "total": float(order.total_amount),
        "placed_at": order.created_at.isoformat() if order.created_at else None,
        "items": items,
    }


async def check_cancel_eligibility(
    db: AsyncSession,
    customer_id: str,
    order_id: str = None,
    actions_taken: list = None,
) -> dict:
    """
    Read-only: check whether an order (or all customer orders) can be cancelled.
    Never modifies state. Returns structured eligibility result.
    """
    if order_id:
        order = await _find_order(db, order_id)
        if not order:
            return {"success": False, "reason": "order_not_found", "order_id": order_id}
        if str(order.customer_id) != customer_id:
            return {"success": False, "error": "That order does not belong to your account."}
        check = _check_cancel_eligibility_sync(order)
        return {"success": True, "order_id": str(order.id), **check}

    # No order_id — return all cancellable orders for this customer
    result = await db.execute(
        select(Order)
        .where(Order.customer_id == customer_id)
        .order_by(Order.created_at.desc())
    )
    orders = result.scalars().all()
    if not orders:
        return {"success": False, "error": "No orders found for this account."}

    eligible_orders = []
    for order in orders:
        check = _check_cancel_eligibility_sync(order)
        if check["eligible"]:
            eligible_orders.append({
                "order_id": str(order.id),
                "status": order.status,
                **check,
            })
    if not eligible_orders:
        return {"success": True, "reason": "no_eligible_orders", "eligible_orders": []}
    return {"success": True, "eligible_orders": eligible_orders}




async def check_return_eligibility(
    db: AsyncSession,
    customer_id: str,
    order_id: str = None,
    reason: str = None,
    actions_taken: list = None,
) -> dict:
    """
    Read-only: check whether a delivered order is eligible for a return.
    Pass reason if known — defective/damaged claims return requires_escalation.
    Never modifies state.
    """
    if order_id:
        order = await _find_order(db, order_id)
        if not order:
            return {"success": False, "reason": "order_not_found", "order_id": order_id}
        if str(order.customer_id) != customer_id:
            return {"success": False, "error": "That order does not belong to your account."}
        items_result = await db.execute(
            select(Product)
            .join(OrderItem, OrderItem.product_id == Product.id)
            .where(OrderItem.order_id == order.id)
        )
        products = items_result.scalars().all()
        check = _check_return_eligibility_sync(order, products, reason=reason)
        return {"success": True, "order_id": str(order.id), **check}

    # A defect / duplicate claim is about one specific item — scanning every
    # order and surfacing whichever matched first answered about the wrong one.
    if _REASON_MAP.get(reason) in ESCALATION_REASONS:
        order, outcome = await _resolve_order_without_id(db, customer_id)
        if outcome:
            return outcome
        return await check_return_eligibility(db, customer_id, str(order.id), reason, actions_taken)

    result = await db.execute(
        select(Order)
        .where(Order.customer_id == customer_id)
        .order_by(Order.created_at.desc())
    )
    orders = result.scalars().all()
    if not orders:
        return {"success": False, "error": "No orders found for this account."}

    eligible_orders = []
    dead_end = None
    for order in orders:
        items_result = await db.execute(
            select(Product)
            .join(OrderItem, OrderItem.product_id == Product.id)
            .where(OrderItem.order_id == order.id)
        )
        products = items_result.scalars().all()
        check = _check_return_eligibility_sync(order, products, reason=reason)
        if check["eligible"]:
            eligible_orders.append({"order_id": str(order.id), "status": order.status, **check})
        elif not check.get("requires_escalation") and check.get("reason") == "defective" and dead_end is None:
            dead_end = {"order_id": str(order.id), "status": order.status, **check}
    if dead_end and not eligible_orders:
        return {"success": True, **dead_end}
    return {"success": True, "eligible_orders": eligible_orders}


async def initiate_return(
    db: AsyncSession,
    customer_id: str,
    order_id: str = None,
    reason: str = None,
    actions_taken: list = None,
) -> dict:
    """Initiate a return. Sequence: eligibility → reason → confirmation gate → execute.

    Eligibility goes first — reason does not affect return eligibility (except defective,
    which escalates). Checking eligibility first avoids prompting for a reason on orders
    that are ineligible (wrong status, non-returnable items, etc.).
    """
    # 0. order_id is required — this tool operates on one order at a time.
    # Use check_return_eligibility (no order_id) to enumerate eligible orders first.
    if not order_id:
        return {
            "success": False,
            "reason": "order_id_required",
            "available_action": "check_return_eligibility",
        }

    # 1. Locate order
    if order_id:
        order = await _find_order(db, order_id)
        if not order:
            return {"success": False, "reason": "order_not_found", "order_id": order_id}
        if str(order.customer_id) != customer_id:
            return {"success": False, "error": "That order does not belong to your account."}
    else:
        result = await db.execute(
            select(Order)
            .where(Order.customer_id == customer_id)
            .order_by(Order.created_at.desc())
            .limit(1)
        )
        order = result.scalar_one_or_none()
        if not order:
            return {"success": False, "error": "No orders found for this account."}

    resolved_order_id = str(order.id)

    # 2. Load products and check eligibility (reason-aware: defective → escalation)
    items_result = await db.execute(
        select(Product)
        .join(OrderItem, OrderItem.product_id == Product.id)
        .where(OrderItem.order_id == order.id)
    )
    products = items_result.scalars().all()

    eligibility = _check_return_eligibility_sync(order, products, reason=reason)
    if not eligibility["eligible"]:
        # Spreads every eligibility field (except `eligible`) into the write
        # tool's result. Any new field added to _check_return_eligibility_sync
        # will automatically flow through to the agent via action_results.
        # If you add a field that should NOT reach the agent, filter it here.
        return {"success": False, **{k: v for k, v in eligibility.items() if k != "eligible"}}

    # 3. Reason required (order is eligible — now collect reason)
    if not reason:
        return {
            "success": False,
            "reason": "reason_required",
        }

    if reason not in _REASON_MAP:
        return {
            "success": False,
            "reason": "invalid_reason",
            "available_action": None,
        }

    # 4. Confirmation gate — first call returns details for customer to confirm
    if not _has_prior_confirmation(actions_taken, "initiate_return", resolved_order_id, reason):
        return {
            "success": False,
            "reason": "confirmation_required",
            "confirmation_required": True,
            "details": {
                "order_id": resolved_order_id,
                "items": [p.name for p in products],
                "reason": reason,
            },
        }

    # 5. Execute — flip status and create refund record.
    # Orders over €50 enter pending_review (human authorises before label is issued).
    order.status = "return_in_progress"
    resolved_reason = _REASON_MAP.get(reason, "other")

    if float(order.total_amount) > RETURN_REVIEW_THRESHOLD_EUR:
        refund = Refund(
            id=str(uuid.uuid4()),
            order_id=resolved_order_id,
            customer_id=customer_id,
            amount=float(order.total_amount),
            reason=resolved_reason,
            status="pending_review",
            initiated_by="agent",
        )
        db.add(refund)
        await db.commit()
        return {
            "success": True,
            "reason": "return_pending_review",
            "order_id": resolved_order_id,
            "refund_id": str(refund.id),
            "refund_amount": float(order.total_amount),
        }

    label_id = f"RETURN-{str(uuid.uuid4())[:8].upper()}"
    refund = Refund(
        id=str(uuid.uuid4()),
        order_id=resolved_order_id,
        customer_id=customer_id,
        amount=float(order.total_amount),
        reason=resolved_reason,
        status="approved",
        initiated_by="agent",
    )
    db.add(refund)
    await db.commit()
    return {
        "success": True,
        "reason": "return_initiated",
        "order_id": resolved_order_id,
        "return_label": label_id,
        "refund_id": str(refund.id),
        "refund_amount": float(order.total_amount),
    }


async def cancel_order(
    db: AsyncSession,
    customer_id: str,
    order_id: str = None,
    reason: str = None,
    actions_taken: list = None,
) -> dict:
    """Cancel an order. Sequence: eligibility → reason → confirmation gate → execute.

    Eligibility comes first because reason does not affect cancel eligibility — it is
    purely determined by order status. Rejecting an uncancellable order immediately
    avoids prompting the customer for a reason that will never be used.
    """
    # 0. order_id is required — this tool operates on one order at a time.
    # Use check_cancel_eligibility (no order_id) to enumerate eligible orders first.
    if not order_id:
        return {
            "success": False,
            "reason": "order_id_required",
            "available_action": "check_cancel_eligibility",
        }

    # 1. Locate order
    if order_id:
        order = await _find_order(db, order_id)
        if not order:
            return {"success": False, "reason": "order_not_found", "order_id": order_id}
        if str(order.customer_id) != customer_id:
            return {"success": False, "error": "That order does not belong to your account."}
    else:
        result = await db.execute(
            select(Order)
            .where(Order.customer_id == customer_id)
            .order_by(Order.created_at.desc())
            .limit(1)
        )
        order = result.scalar_one_or_none()
        if not order:
            return {"success": False, "error": "No orders found for this account."}

    resolved_order_id = str(order.id)

    # 2. Eligibility check — reject ineligible orders before asking for reason
    eligibility = _check_cancel_eligibility_sync(order)
    if not eligibility["eligible"]:
        # Spreads every eligibility field (except `eligible`) into the write
        # tool's result. Any new field added to _check_cancel_eligibility_sync
        # will automatically flow through to the agent via action_results.
        # If you add a field that should NOT reach the agent, filter it here.
        return {"success": False, **{k: v for k, v in eligibility.items() if k != "eligible"}}

    # 3. Reason required (order is eligible — now collect reason)
    if not reason:
        return {
            "success": False,
            "reason": "reason_required",
        }

    if reason not in _REASON_MAP:
        return {
            "success": False,
            "reason": "invalid_reason",
            "available_action": None,
        }

    resolved_reason = _REASON_MAP[reason]
    if resolved_reason in ESCALATION_REASONS:
        return {"success": False, **_escalation_rejection(resolved_reason)}

    # 4. Confirmation gate — first call returns details for customer to confirm
    if not _has_prior_confirmation(actions_taken, "cancel_order", resolved_order_id, reason):
        items_result = await db.execute(
            select(Product)
            .join(OrderItem, OrderItem.product_id == Product.id)
            .where(OrderItem.order_id == order.id)
        )
        products = items_result.scalars().all()
        return {
            "success": False,
            "reason": "confirmation_required",
            "confirmation_required": True,
            "details": {
                "order_id": resolved_order_id,
                "order_total": float(order.total_amount),
                "items": [p.name for p in products],
                "reason": reason,
            },
        }

    # 5. Execute — cancel order and issue refund immediately.
    order.status = "cancelled"
    refund_amount = float(order.total_amount)
    refund = Refund(
        id=str(uuid.uuid4()),
        order_id=resolved_order_id,
        customer_id=customer_id,
        amount=refund_amount,
        reason=_REASON_MAP.get(reason, "other"),
        status="approved",
        initiated_by="agent",
    )
    db.add(refund)
    await db.commit()

    return {
        "success": True,
        "reason": "cancelled",
        "order_id": resolved_order_id,
        "refund_id": str(refund.id),
        "refund_amount": refund_amount,
    }


async def get_refund_status(
    db: AsyncSession,
    customer_id: str,
    order_id: str = None,
    actions_taken: list = None,
) -> dict:
    """Read-only: look up refund records for this customer (optionally filtered by order)."""
    if order_id:
        order = await _find_order(db, order_id)
        if not order:
            return {"success": False, "reason": "order_not_found", "order_id": order_id}
        if str(order.customer_id) != customer_id:
            return {"success": False, "error": "That order does not belong to your account."}

    query = (
        select(Refund)
        .where(Refund.customer_id == customer_id)
        .order_by(Refund.created_at.desc())
    )
    if order_id:
        query = query.where(Refund.order_id == order_id)

    result = await db.execute(query)
    refunds = result.scalars().all()

    if not refunds:
        return {"success": True, "reason": "no_refunds", "refunds": [], "check_kb": True}

    return {
        "success": True,
        "reason": "refund_list",
        "check_kb": True,
        "refunds": [
            {
                "refund_id": str(r.id),
                "order_id": str(r.order_id),
                "amount": float(r.amount),
                "status": r.status,
                "reason": r.reason,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in refunds
        ],
    }


async def check_missing_package(
    db: AsyncSession,
    customer_id: str,
    order_id: str = None,
    actions_taken: list = None,
) -> dict:
    """
    Read-only: check delivery timing for a missing package claim.
    Returns wait (< 1 business day since delivery) or file_claim (≥ 1 business day).
    """
    if order_id:
        order = await _find_order(db, order_id)
        if not order:
            return {"success": False, "reason": "order_not_found", "order_id": order_id}
        if str(order.customer_id) != customer_id:
            return {"success": False, "error": "That order does not belong to your account."}
    else:
        order, outcome = await _resolve_order_without_id(db, customer_id)
        if outcome:
            return outcome

    if order.status != "delivered":
        return {
            "success": False,
            "error": f"Order status is '{order.status}', not delivered. Missing package claims require a delivered order.",
        }

    items_result = await db.execute(
        select(OrderItem, Product)
        .join(Product, OrderItem.product_id == Product.id)
        .where(OrderItem.order_id == order.id)
    )
    rows = items_result.fetchall()
    product_name = rows[0].Product.name if rows else "Unknown item"

    delivered_at = order.delivered_at or order.updated_at
    now = datetime.now(timezone.utc)
    if delivered_at:
        if delivered_at.tzinfo is None:
            delivered_at = delivered_at.replace(tzinfo=timezone.utc)
        delta = now - delivered_at
        # Business days: approximate as total days minus weekends
        total_days = delta.days
        full_weeks, remainder = divmod(total_days, 7)
        business_days = full_weeks * 5
        # Count remaining days, skipping weekends
        start_weekday = delivered_at.weekday()
        for i in range(remainder):
            if (start_weekday + i) % 7 < 5:
                business_days += 1
        delivered_date_str = delivered_at.strftime("%Y-%m-%d")
    else:
        business_days = 1  # assume eligible if no date available
        delivered_date_str = "unknown"

    resolved_order_id = str(order.id)

    if business_days < 1:
        return {
            "success": True,
            "reason": "wait_for_delivery",
            "order_id": resolved_order_id,
            "product_name": product_name,
            "delivered_date": delivered_date_str,
            "business_days_since_delivery": business_days,
            "check_kb": True,
        }

    return {
        "success": True,
        "reason": "carrier_claim_eligible",
        "order_id": resolved_order_id,
        "product_name": product_name,
        "delivered_date": delivered_date_str,
        "business_days_since_delivery": business_days,
        "requires_escalation": True,
        "check_kb": True,
    }


# ── API-layer tools (not in TOOL_REGISTRY) ────────────────────────────────────
# Called by chat.py at the API layer and injected as read-only state.
# See .claude/rules/security.md for why these must never be added to the registry.

async def get_order_history(
    db: AsyncSession,
    customer_id: str,
) -> dict:
    """Return the customer's recent order history."""
    result = await db.execute(
        select(Order)
        .where(Order.customer_id == customer_id)
        .order_by(Order.created_at.desc())
        .limit(10)
    )
    orders = result.scalars().all()

    return {
        "success": True,
        "orders": [
            {
                "order_id": str(o.id),
                "status": o.status,
                "total": float(o.total_amount),
                "placed_at": o.created_at.isoformat() if o.created_at else None,
            }
            for o in orders
        ],
    }
