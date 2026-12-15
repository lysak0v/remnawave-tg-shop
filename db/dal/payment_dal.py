import logging
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict, Any
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.future import select
from sqlalchemy import update, func, and_
from sqlalchemy.orm import selectinload

from db.models import Payment, User


YK_PENDING = ("pending", "pending_yookassa", "waiting_for_capture")


async def link_yookassa_order(session: AsyncSession, payment_id: int, provider_id: Optional[str],
                              status: str) -> None:
    """Only the fulfillment handler may set succeeded, even for an instant charge."""
    if status not in ("waiting_for_capture", "canceled", "failed_creation"):
        status = "pending"
    await session.execute(
        update(Payment)
        .where(Payment.payment_id == payment_id, Payment.provider == "yookassa",
               Payment.status == "pending_yookassa", Payment.yookassa_payment_id.is_(None),
               Payment.provider_payment_id.is_(None))
        .values(yookassa_payment_id=provider_id, status=status)
    )


async def lock_yookassa_order(session: AsyncSession, user_id: int, payment_id: int) -> Optional[Payment]:
    # Serialize two different purchases by the same user as well as two deliveries.
    await session.scalar(select(User.user_id).where(User.user_id == user_id).with_for_update())
    return await session.scalar(
        select(Payment).where(Payment.payment_id == payment_id, Payment.user_id == user_id,
                              Payment.provider == "yookassa")
        .with_for_update().execution_options(populate_existing=True)
    )


async def other_yookassa_activation(session: AsyncSession, order: Payment) -> bool:
    return bool(await session.scalar(
        select(Payment.payment_id).where(
            Payment.provider == "yookassa", Payment.user_id == order.user_id,
            Payment.payment_id != order.payment_id, Payment.status == "processing",
        ).limit(1)
    ))


async def checkpoint_yookassa_activation(session: AsyncSession, order: Payment, start: datetime,
                                         target: datetime, target_bytes: Optional[int] = None):
    """Commit the claim before changing Remnawave; a rollback cannot undo its PATCH."""
    order.yk_base_at = start
    order.yk_target_at = target
    order.yk_target_bytes = target_bytes
    order.yk_next_check_at = datetime.now(timezone.utc) + timedelta(minutes=5)
    user_id, payment_id = order.user_id, order.payment_id
    await session.commit()
    locked = await lock_yookassa_order(session, user_id, payment_id)
    if not locked or locked.status != "processing" or locked.yk_review_at:
        raise RuntimeError(f"Lost YooKassa claim for payment {payment_id}")


async def reserve_renewal(session: AsyncSession, *, key: str, user_id: int, amount: float,
                          months: int, description: str) -> Optional[int]:
    """Only the transaction that inserts the billing period may contact YooKassa."""
    stmt = (
        insert(Payment)
        .values(user_id=user_id, amount=amount, currency="RUB", provider="yookassa",
                status="pending_yookassa", subscription_duration_months=months,
                description=description, idempotence_key=key)
        .on_conflict_do_nothing(index_elements=[Payment.idempotence_key])
        .returning(Payment.payment_id)
    )
    return await session.scalar(stmt)


async def link_renewal_payment(session: AsyncSession, payment_id: int, provider_id: str):
    # The payment webhook can arrive before Payment.create returns. Never reset its status.
    await session.execute(
        update(Payment)
        .where(Payment.payment_id == payment_id, Payment.provider_payment_id.is_(None))
        .values(provider_payment_id=provider_id)
    )


async def create_payment_record(session: AsyncSession,
                                payment_data: Dict[str, Any]) -> Payment:

    from .user_dal import get_user_by_id
    user = await get_user_by_id(session, payment_data["user_id"])
    if not user:

        raise ValueError(
            f"User with id {payment_data['user_id']} not found for creating payment."
        )

    if payment_data.get("promo_code_id"):
        from .promo_code_dal import get_promo_code_by_id
        promo = await get_promo_code_by_id(session,
                                           payment_data["promo_code_id"])
        if not promo:
            raise ValueError(
                f"Promo code with id {payment_data['promo_code_id']} not found."
            )

    new_payment = Payment(**payment_data)
    session.add(new_payment)
    await session.flush()
    await session.refresh(new_payment)
    logging.info(
        f"Payment record {new_payment.payment_id} created for user {new_payment.user_id}"
    )
    return new_payment


async def get_payment_by_provider_payment_id(
        session: AsyncSession, provider_payment_id: str) -> Optional[Payment]:
    """Fetch a payment by provider-specific identifier."""
    stmt = select(Payment).where(
        Payment.provider_payment_id == provider_payment_id)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def ensure_payment_with_provider_id(
        session: AsyncSession,
        *,
        user_id: int,
        amount: float,
        currency: str,
        months: int,
        description: str,
        provider: str,
        provider_payment_id: str) -> Payment:
    """Idempotently create a payment record for a provider event.

    If a payment with the same provider_payment_id already exists, returns it.
    Otherwise creates a new pending payment with provided data.
    """
    existing = await get_payment_by_provider_payment_id(session, provider_payment_id)
    if existing:
        return existing

    pending_status = f"pending_{provider}" if provider else "pending"
    payment_payload: Dict[str, Any] = {
        "user_id": user_id,
        "amount": float(amount),
        "currency": currency,
        "status": pending_status,
        "description": description,
        "subscription_duration_months": months,
        "provider_payment_id": provider_payment_id,
        "provider": provider,
    }
    return await create_payment_record(session, payment_payload)


async def get_payment_by_db_id(session: AsyncSession,
                               payment_db_id: int) -> Optional[Payment]:

    stmt = select(Payment).where(Payment.payment_id == payment_db_id).options(
        selectinload(Payment.user), selectinload(Payment.promo_code_used))
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def update_payment_status_by_db_id(
        session: AsyncSession,
        payment_db_id: int,
        new_status: str,
        yk_payment_id: Optional[str] = None) -> Optional[Payment]:
    payment = await get_payment_by_db_id(session, payment_db_id)
    if payment:
        payment.status = new_status
        payment.updated_at = func.now()
        if yk_payment_id and payment.yookassa_payment_id is None:
            payment.yookassa_payment_id = yk_payment_id
        await session.flush()
        await session.refresh(payment)
        logging.info(
            f"Payment record {payment.payment_id} status updated to {new_status}."
        )
    else:
        logging.warning(
            f"Payment record with DB ID {payment_db_id} not found for status update."
        )
    return payment


async def get_recent_payment_logs_with_user(session: AsyncSession,
                                            limit: int = 20,
                                            offset: int = 0) -> List[Payment]:
    stmt = (select(Payment).options(selectinload(Payment.user))
            .where(Payment.status == 'succeeded')
            .order_by(Payment.created_at.desc())
            .limit(limit).offset(offset))
    result = await session.execute(stmt)
    return result.scalars().all()


async def get_payments_count(session: AsyncSession) -> int:
    """Get total count of successful payments."""
    stmt = select(func.count(Payment.payment_id)).where(Payment.status == 'succeeded')
    result = await session.execute(stmt)
    return result.scalar() or 0


async def get_all_succeeded_payments_with_user(session: AsyncSession) -> List[Payment]:
    """Get all successful payments with user data for export."""
    stmt = (select(Payment).options(selectinload(Payment.user))
            .where(Payment.status == 'succeeded')
            .order_by(Payment.created_at.desc()))
    result = await session.execute(stmt)
    return result.scalars().all()


async def count_user_succeeded_payments(
    session: AsyncSession, user_id: int, exclude_payment_id: Optional[int] = None
) -> int:
    """Count succeeded payments for a specific user.

    If exclude_payment_id is provided, that specific payment will be excluded
    from the count. Useful to check "prior" payments while processing the
    current payment in the same transaction.
    """
    conditions = [Payment.user_id == user_id, Payment.status == 'succeeded']
    if exclude_payment_id is not None:
        conditions.append(Payment.payment_id != exclude_payment_id)
    stmt = select(func.count(Payment.payment_id)).where(and_(*conditions))
    result = await session.execute(stmt)
    return result.scalar() or 0


async def update_provider_payment_and_status(
        session: AsyncSession, payment_db_id: int,
        provider_payment_id: str, new_status: str) -> Optional[Payment]:
    payment = await get_payment_by_db_id(session, payment_db_id)
    if payment:
        payment.status = new_status
        payment.provider_payment_id = provider_payment_id
        payment.updated_at = func.now()
        await session.flush()
        await session.refresh(payment)
        logging.info(
            f"Payment record {payment.payment_id} updated with provider id {provider_payment_id} and status {new_status}."
        )
    else:
        logging.warning(
            f"Payment record with DB ID {payment_db_id} not found for provider update."
        )
    return payment


async def mark_provider_payment_succeeded_once(
        session: AsyncSession,
        payment_db_id: int,
        provider_payment_id: str) -> bool:
    """Atomically mark payment as succeeded only once.

    Returns True only for the first successful transition to "succeeded".
    Returns False when payment is missing or already succeeded.
    """
    stmt = (
        update(Payment)
        .where(
            Payment.payment_id == payment_db_id,
            Payment.status != "succeeded",
        )
        .values(
            status="succeeded",
            provider_payment_id=provider_payment_id,
            updated_at=func.now(),
        )
    )
    result = await session.execute(stmt)
    updated = (result.rowcount or 0) > 0
    if updated:
        logging.info(
            "Payment record %s atomically marked as succeeded (provider id %s).",
            payment_db_id,
            provider_payment_id,
        )
    return updated


async def mark_provider_payment_processing_once(
        session: AsyncSession,
        payment_db_id: int,
        provider_payment_id: str,
        expected_status_prefix: Optional[str] = None) -> bool:
    """Atomically claim payment for processing exactly once.

    Returns True only when status is changed from a non-terminal state to
    "processing". This prevents duplicate activation when concurrent
    webhooks arrive for the same payment.
    """
    conditions = [
        Payment.payment_id == payment_db_id,
        Payment.status != "succeeded",
        Payment.status != "processing",
    ]
    if expected_status_prefix:
        if expected_status_prefix == "pending":
            # YooKassa may keep authorized payments in waiting_for_capture
            # before reporting a final successful capture webhook.
            conditions.append(
                Payment.status.in_(YK_PENDING)
            )
        else:
            conditions.append(Payment.status.like(f"{expected_status_prefix}%"))

    stmt = (
        update(Payment)
        .where(*conditions)
        .values(
            status="processing",
            provider_payment_id=provider_payment_id,
            updated_at=func.now(),
        )
    )
    result = await session.execute(stmt)
    updated = (result.rowcount or 0) > 0
    if updated:
        logging.info(
            "Payment record %s atomically marked as processing (provider id %s).",
            payment_db_id,
            provider_payment_id,
        )
    return updated


async def rollback_provider_payment_processing(
        session: AsyncSession,
        payment_db_id: int,
        rollback_status: str,
        provider_payment_id: Optional[str] = None) -> bool:
    """Atomically rollback temporary processing status.

    Returns True only if payment is currently in "processing" state.
    """
    values = {
        "status": rollback_status,
        "updated_at": func.now(),
    }
    if provider_payment_id:
        values["provider_payment_id"] = provider_payment_id

    stmt = (
        update(Payment)
        .where(
            Payment.payment_id == payment_db_id,
            Payment.status == "processing",
        )
        .values(**values)
    )
    result = await session.execute(stmt)
    updated = (result.rowcount or 0) > 0
    if updated:
        logging.info(
            "Payment record %s rolled back from processing to %s.",
            payment_db_id,
            rollback_status,
        )
    return updated


async def update_payment_discount_info(
        session: AsyncSession,
        payment_db_id: int,
        original_amount: Optional[float],
        discount_applied: Optional[float],
        promo_code_id: Optional[int]) -> Optional[Payment]:
    """Update payment record with discount metadata."""
    payment = await get_payment_by_db_id(session, payment_db_id)
    if payment:
        payment.original_amount = original_amount
        payment.discount_applied = discount_applied
        payment.promo_code_id = promo_code_id
        payment.updated_at = func.now()
        await session.flush()
        await session.refresh(payment)
        logging.info(
            f"Payment record {payment.payment_id} updated with discount info: "
            f"original {original_amount}, discount {discount_applied}, promo {promo_code_id}"
        )
    else:
        logging.warning(
            f"Payment record with DB ID {payment_db_id} not found for discount info update."
        )
    return payment


async def get_financial_statistics(session: AsyncSession) -> Dict[str, Any]:
    """Get comprehensive financial statistics."""
    from datetime import datetime, timedelta
    from sqlalchemy import and_
    
    now = datetime.utcnow()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = today_start - timedelta(days=7)
    month_start = today_start - timedelta(days=30)
    
    # Today's revenue
    stmt_today = select(func.sum(Payment.amount)).where(
        and_(
            Payment.status == 'succeeded',
            Payment.created_at >= today_start
        )
    )
    today_revenue = await session.execute(stmt_today)
    today_amount = today_revenue.scalar() or 0
    
    # Week revenue
    stmt_week = select(func.sum(Payment.amount)).where(
        and_(
            Payment.status == 'succeeded',
            Payment.created_at >= week_start
        )
    )
    week_revenue = await session.execute(stmt_week)
    week_amount = week_revenue.scalar() or 0
    
    # Month revenue
    stmt_month = select(func.sum(Payment.amount)).where(
        and_(
            Payment.status == 'succeeded',
            Payment.created_at >= month_start
        )
    )
    month_revenue = await session.execute(stmt_month)
    month_amount = month_revenue.scalar() or 0
    
    # All time revenue
    stmt_all = select(func.sum(Payment.amount)).where(Payment.status == 'succeeded')
    all_revenue = await session.execute(stmt_all)
    all_amount = all_revenue.scalar() or 0
    
    # Count of successful payments today
    stmt_count_today = select(func.count(Payment.payment_id)).where(
        and_(
            Payment.status == 'succeeded',
            Payment.created_at >= today_start
        )
    )
    today_count = await session.execute(stmt_count_today)
    today_payments_count = today_count.scalar() or 0
    
    return {
        "today_revenue": float(today_amount),
        "week_revenue": float(week_amount),
        "month_revenue": float(month_amount),
        "all_time_revenue": float(all_amount),
        "today_payments_count": today_payments_count
    }


async def get_user_total_paid(session: AsyncSession, user_id: int) -> float:
    """Get total amount paid by a specific user (sum of all succeeded payments)."""
    stmt = select(func.sum(Payment.amount)).where(
        and_(
            Payment.user_id == user_id,
            Payment.status == 'succeeded'
        )
    )
    result = await session.execute(stmt)
    total = result.scalar()
    return float(total or 0)


async def get_referral_revenue(session: AsyncSession, referrer_id: int) -> float:
    """Get total revenue generated from referred users' payments.
    
    This calculates the sum of all succeeded payments made by users
    where referred_by_id equals the referrer_id.
    """
    from db.models import User
    
    stmt = select(func.sum(Payment.amount)).join(
        User, Payment.user_id == User.user_id
    ).where(
        and_(
            User.referred_by_id == referrer_id,
            Payment.status == 'succeeded'
        )
    )
    result = await session.execute(stmt)
    total = result.scalar()
    return float(total or 0)


# --- «Мой налог» receipts -----------------------------------------------------------

RECEIPT_PENDING = "pending"
RECEIPT_SENT = "sent"
RECEIPT_NOT_NEEDED = "not_needed"


async def mark_receipt_pending(session: AsyncSession, payment_db_id: int, *, item_name: str,
                               paid_at, next_attempt_at=None) -> Optional[Payment]:
    """Queue the receipt of a succeeded payment; the receipt worker sends it."""
    payment = await session.get(Payment, payment_db_id)
    if not payment:
        logging.warning("Receipt: payment %s not found, nothing to queue", payment_db_id)
        return None
    if payment.receipt_status in (RECEIPT_SENT, RECEIPT_PENDING):
        return payment
    payment.receipt_status = RECEIPT_PENDING
    payment.receipt_item_name = item_name
    payment.receipt_paid_at = paid_at
    payment.receipt_attempts = 0
    payment.receipt_last_error = None
    payment.receipt_next_attempt_at = next_attempt_at
    await session.flush()
    return payment


async def get_due_receipts(session: AsyncSession, now, limit: int = 20) -> List[Payment]:
    stmt = (
        select(Payment)
        .where(
            Payment.receipt_status == RECEIPT_PENDING,
            (Payment.receipt_next_attempt_at.is_(None)) | (Payment.receipt_next_attempt_at <= now),
        )
        .order_by(Payment.receipt_paid_at.asc().nulls_first(), Payment.payment_id.asc())
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    return list((await session.execute(stmt)).scalars().all())


async def get_pending_receipts(session: AsyncSession) -> List[Payment]:
    stmt = (
        select(Payment)
        .where(Payment.receipt_status == RECEIPT_PENDING)
        .order_by(Payment.receipt_paid_at.asc().nulls_first(), Payment.payment_id.asc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def retry_pending_receipts_now(session: AsyncSession) -> int:
    """Make every pending receipt due right away (admin «retry now»)."""
    result = await session.execute(
        update(Payment).where(Payment.receipt_status == RECEIPT_PENDING).values(receipt_next_attempt_at=None)
    )
    return result.rowcount or 0


async def get_payment_by_yookassa_id(session: AsyncSession, yookassa_payment_id: str) -> Optional[Payment]:
    stmt = select(Payment).where(Payment.yookassa_payment_id == yookassa_payment_id).with_for_update()
    return (await session.execute(stmt)).scalar_one_or_none()
