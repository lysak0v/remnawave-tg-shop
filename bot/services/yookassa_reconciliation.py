"""Read-only provider checks for missing payment notifications, never new charges."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select, update

from bot.handlers.user.payment import flag_yookassa_review, process_yookassa_payment
from db.dal.payment_dal import YK_PENDING
from db.models import Payment


GRACE = timedelta(minutes=1)
REVIEW_AFTER = timedelta(hours=72)


def check_delay(age: timedelta) -> timedelta:
    if age < timedelta(minutes=15):
        return GRACE
    if age < timedelta(hours=1):
        return timedelta(minutes=5)
    if age < timedelta(days=1):
        return timedelta(minutes=15)
    return timedelta(hours=1)


class YooKassaReconciliation:
    def __init__(self, sessions, bot, settings, i18n, services):
        self.sessions = sessions
        self.bot = bot
        self.settings = settings
        self.i18n = i18n
        self.services = services

    async def run(self):
        while True:
            try:
                await self.process()
            except Exception:
                logging.exception("YooKassa reconciliation pass failed")
            await asyncio.sleep(60)

    async def _reserve(self, now):
        # Multiple instances can share this queue. Do not hold locks across API requests.
        query = (
            select(Payment)
            .where(Payment.provider == "yookassa",
                   Payment.status.in_((*YK_PENDING, "processing")),
                   Payment.yk_review_at.is_(None),
                   Payment.created_at <= now - GRACE,
                   or_(Payment.yookassa_payment_id.is_not(None), Payment.provider_payment_id.is_not(None),
                       Payment.created_at <= now - REVIEW_AFTER),
                   or_(Payment.yk_next_check_at.is_(None), Payment.yk_next_check_at <= now))
            .order_by(Payment.yk_next_check_at.asc().nulls_first(), Payment.payment_id)
            .limit(20).with_for_update(skip_locked=True)
        )
        if self.settings.SANDBOX_MODE:
            query = query.where(Payment.user_id == self.settings.SANDBOX_TELEGRAM_ID)
        batch = []
        async with self.sessions() as session:
            for order in (await session.scalars(query)).all():
                age = now - order.created_at
                delay = check_delay(age)
                batch.append((order.payment_id, order.yookassa_payment_id or order.provider_payment_id,
                              order.status == "processing", age >= REVIEW_AFTER))
                await session.execute(
                    update(Payment).where(Payment.payment_id == order.payment_id)
                    .values(yk_next_check_at=now + delay, updated_at=Payment.updated_at)
                )
            await session.commit()
        return batch

    async def process(self, now=None):
        now = now or datetime.now(timezone.utc)
        for order_id, provider_id, resume, overdue in await self._reserve(now):
            try:
                async with self.sessions() as session:
                    if overdue:
                        order = await session.get(Payment, order_id, with_for_update=True)
                        if order and order.status in (*YK_PENDING, "processing") and not order.yk_review_at:
                            await flag_yookassa_review(session, order, self.bot, self.settings, self.i18n)
                        continue
                    await process_yookassa_payment(
                        session, self.bot, provider_id, self.i18n, self.settings,
                        self.services["subscription_service"], self.services["referral_service"],
                        self.services["yookassa_service"], self.services["lknpd_service"],
                        self.services["receipt_service"], poll_order_id=order_id, resume=resume,
                    )
            except Exception:
                logging.exception("YooKassa check failed for order %s", order_id)
