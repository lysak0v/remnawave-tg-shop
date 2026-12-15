"""Exercise real row locks and commits with a disposable migrated PostgreSQL."""
import asyncio
import os
import secrets
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from yookassa.domain.response.payment_response import PaymentResponse

from bot.handlers.user.payment import yookassa_webhook_route
from bot.services.receipt_service import ReceiptService
from bot.services.subscription_service import SubscriptionService
from bot.services.yookassa_reconciliation import YooKassaReconciliation
from bot.services.yookassa_service import YooKassaService
from bot.utils.date_utils import add_months
from db.dal import payment_dal
from db.models import Payment, Subscription, User


@pytest.fixture
async def shop(settings, monkeypatch):
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("set TEST_DATABASE_URL to a migrated test database")
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    uid = secrets.randbits(50) + 1
    now = datetime.now(timezone.utc)
    end = (now + timedelta(days=7)).replace(microsecond=123000)
    settings.TRAFFIC_PACKAGES = settings.STARS_TRAFFIC_PACKAGES = ""
    settings.YOOKASSA_ENABLED = True
    settings.YOOKASSA_AUTOPAYMENTS_ENABLED = False
    panel_user = dict(id=uid, telegramId=uid, expireAt=end.isoformat(), shortUuid=str(uid), status="ACTIVE")

    async def apply_patch(panel_id, payload):
        assert panel_id == uid
        panel_user.update(payload)
        return panel_user

    panel = AsyncMock()
    panel.get_users_by_filter.return_value = [panel_user]
    panel.get_user_by_panel_id.return_value = panel_user
    panel.update_user_details_on_panel.side_effect = apply_patch
    subscriptions = SubscriptionService(settings, panel)
    subscriptions.promo_code_service = AsyncMock()
    referral = AsyncMock()
    referral.apply_referral_bonuses_for_payment.return_value = {}
    receipts = Mock()
    bot = AsyncMock()
    i18n = Mock(gettext=Mock(return_value="test"))
    notifications = AsyncMock()
    monkeypatch.setattr("bot.handlers.user.payment.NotificationService", Mock(return_value=notifications))
    monkeypatch.setattr("bot.handlers.user.payment.get_connect_and_main_keyboard", Mock(return_value=None))
    responses = {}
    yk = SimpleNamespace(configured=True, get_payment_info=AsyncMock(side_effect=responses.get))
    services = dict(subscription_service=subscriptions, referral_service=referral, yookassa_service=yk,
                    receipt_service=receipts, lknpd_service=SimpleNamespace(configured=True))
    worker = YooKassaReconciliation(sessions, bot, settings, i18n, services)
    app = dict(bot=bot, settings=settings, i18n=i18n, async_session_factory=sessions, **services)

    async def add_order(age=timedelta(minutes=2), renewal=False):
        async with sessions.begin() as db:
            row = Payment(user_id=uid, provider="yookassa", status="pending_yookassa" if renewal else "pending",
                          amount=1799, currency="RUB", subscription_duration_months=12, created_at=now-age)
            db.add(row)
            await db.flush()
            key = f"yk-{uid}-{row.payment_id}"
            if renewal:
                row.provider_payment_id = key
            else:
                row.yookassa_payment_id = key
            responses[key] = dict(id=key, status="succeeded", paid=True, test_mode=False,
                                  amount_value=1799, amount_currency="RUB", refunded_amount=0,
                                  description="12 months", captured_at=(now-age).isoformat(),
                                  metadata=dict(user_id=str(uid), payment_db_id=str(row.payment_id),
                                                subscription_months="12.0"))
            return row.payment_id, key

    async def webhook(key):
        # Untrusted duration deliberately differs from the API.
        data = dict(id=key, status="succeeded", paid=True, test=False, metadata={"subscription_months": "24"})
        request = SimpleNamespace(app=app, json=AsyncMock(return_value={
            "type": "notification", "event": "payment.succeeded", "object": data,
        }))
        return await yookassa_webhook_route(request)

    async def read(pid):
        async with sessions() as db:
            return await db.get(Payment, pid)

    async with sessions.begin() as db:
        db.add(User(user_id=uid, panel_user_id=uid))
    try:
        yield SimpleNamespace(sessions=sessions, uid=uid, now=now, end=end, panel=panel,
                              panel_user=panel_user, apply_patch=apply_patch, worker=worker,
                              yk=yk, responses=responses, bot=bot, receipts=receipts,
                              referral=referral, notifications=notifications, webhook=webhook,
                              read=read, add_order=add_order)
    finally:
        async with sessions.begin() as db:
            for model in (Payment, Subscription, User):
                await db.execute(delete(model).where(model.user_id == uid))
        await engine.dispose()


@pytest.mark.parametrize("source", ["poll", "webhook", "concurrent"])
async def test_one_activation_receipt_bonus_and_notification(shop, source):
    s = shop
    pid, key = await s.add_order(renewal=source == "poll")
    if source == "poll":
        await s.worker.process(s.now)
    elif source == "webhook":
        assert (await s.webhook(key)).status == 200
    else:
        await asyncio.gather(s.worker.process(s.now), s.worker.process(s.now),
                             *(s.webhook(key) for _ in range(6)))
    assert (await s.webhook(key)).status == 200
    await s.worker.process(s.now + timedelta(hours=1))
    p = await s.read(pid)
    assert p.status == "succeeded" and p.receipt_status == "pending"
    assert p.receipt_paid_at == s.now - timedelta(minutes=2)
    assert p.yk_target_at == add_months(s.end, 12)
    assert p.provider_payment_id == p.yookassa_payment_id == key
    async with s.sessions() as db:
        sub = await db.scalar(select(Subscription).where(Subscription.user_id == s.uid))
        assert sub.end_date == p.yk_target_at
    s.panel.update_user_details_on_panel.assert_awaited_once()
    s.referral.apply_referral_bonuses_for_payment.assert_awaited_once()
    s.receipts.kick.assert_called_once()
    s.bot.send_message.assert_awaited_once()
    s.notifications.notify_payment_received.assert_awaited_once()
    if source == "poll":
        assert s.notifications.notify_payment_received.call_args.kwargs["recovered_payment_id"] == pid


@pytest.mark.parametrize("applied", [True, False])
async def test_lost_panel_response_does_not_extend_twice(shop, applied):
    s = shop
    pid, key = await s.add_order()

    async def lost_response(*args):
        if applied:
            await s.apply_patch(*args)
        raise TimeoutError

    s.panel.update_user_details_on_panel.side_effect = lost_response
    assert (await s.webhook(key)).status == 503
    p = await s.read(pid)
    assert p.status == "processing" and p.yk_target_at == add_months(s.end, 12)
    await s.webhook(key)
    await s.worker.process(s.now + timedelta(minutes=6))
    await s.worker.process(s.now + timedelta(hours=2))
    s.panel.update_user_details_on_panel.assert_awaited_once()
    p = await s.read(pid)
    if applied:
        assert p.status == "succeeded" and p.receipt_status == "pending"
        s.receipts.kick.assert_called_once()
    else:
        assert p.yk_review_at and p.status == "processing"
        s.notifications.send_custom_notification.assert_awaited_once()
        s.receipts.kick.assert_not_called()


async def test_distinct_orders_preserve_both_periods(shop):
    s = shop
    first, key1 = await s.add_order()
    second, key2 = await s.add_order()
    await asyncio.gather(s.webhook(key1), s.webhook(key2))
    await s.worker.process(s.now + timedelta(minutes=6))
    assert (await s.read(first)).status == (await s.read(second)).status == "succeeded"
    assert s.panel.update_user_details_on_panel.await_count == 2
    assert datetime.fromisoformat(s.panel_user["expireAt"]) == add_months(add_months(s.end, 12), 12)


async def test_check_schedule_after_restart_and_overdue_alert(shop):
    s = shop
    fresh, key = await s.add_order(age=timedelta(seconds=10))
    old, _ = await s.add_order(age=timedelta(hours=73))
    s.responses[key].update(status="pending", paid=False)
    await s.worker.process(s.now)
    assert (await s.read(old)).yk_review_at
    s.yk.get_payment_info.assert_not_awaited()
    for minutes in (1, 16, 17, 20):
        await s.worker.process(s.now + timedelta(minutes=minutes))
    assert s.yk.get_payment_info.await_count == 2
    s.notifications.send_custom_notification.assert_awaited_once()
    assert (await s.read(fresh)).status == "pending"


@pytest.mark.parametrize("override", [
    {"refunded_amount": "0.01"}, {"paid": False}, {"amount_value": 199},
    {"amount_currency": "USD"}, {"test_mode": True}, {"id": "other"},
    {"status": "waiting_for_capture"}, {"metadata": {"bind_only": "1"}},
])
async def test_reject_wrong_or_uncaptured_payments(shop, override):
    s = shop
    pid, key = await s.add_order()
    s.responses[key].update(override)
    await s.worker.process(s.now)
    assert (await s.read(pid)).status == "pending"
    s.panel.update_user_details_on_panel.assert_not_awaited()
    s.receipts.kick.assert_not_called()


async def test_instant_charge_and_late_creation_response(shop):
    s = shop
    pid, key = await s.add_order()
    async with s.sessions.begin() as db:
        await db.execute(update(Payment).where(Payment.payment_id == pid)
                         .values(yookassa_payment_id=None, status="pending_yookassa"))
        await payment_dal.link_yookassa_order(db, pid, key, "succeeded")
    assert (await s.read(pid)).status == "pending"
    await s.worker.process(s.now)
    async with s.sessions.begin() as db:
        await payment_dal.link_yookassa_order(db, pid, key, "pending")
    assert (await s.read(pid)).status == "succeeded"


async def test_api_unavailable_then_canceled_and_late_notification(shop):
    s = shop
    pid, key = await s.add_order()
    response = s.responses.pop(key)
    await s.worker.process(s.now)
    assert (await s.read(pid)).status == "pending"
    s.responses[key] = dict(response, status="canceled", paid=False)
    await s.worker.process(s.now + timedelta(minutes=2))
    await s.webhook(key)
    assert (await s.read(pid)).status == "canceled"
    s.bot.send_message.assert_awaited_once()
    s.panel.update_user_details_on_panel.assert_not_awaited()


async def test_two_receipt_workers_and_late_webhook(shop, settings):
    s = shop
    pid, key = await s.add_order()
    await s.worker.process(s.now)
    service = AsyncMock()
    started = asyncio.Event()
    finish = asyncio.Event()

    async def issue(**kwargs):
        started.set()
        await finish.wait()
        return "receipt-id"

    service.create_income_receipt.side_effect = issue
    worker = ReceiptService(settings, service, s.sessions, AsyncMock(), Mock())
    task = asyncio.create_task(worker.process())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        result = await asyncio.wait_for(worker.process(), timeout=5)
        assert result["sent"] == 0
    finally:
        finish.set()
        await task
    await s.webhook(key)
    await worker.process()
    service.create_income_receipt.assert_awaited_once()
    assert (await s.read(pid)).receipt_uuid == "receipt-id"


@pytest.mark.parametrize("refunded", ["0.00", "1799.00"])
async def test_sdk_capture_time_and_refund(shop, settings, monkeypatch, refunded):
    s = shop
    pid, key = await s.add_order()
    response = PaymentResponse({
        "id": key, "status": "succeeded", "paid": True, "test": False,
        "amount": {"value": "1799.00", "currency": "RUB"},
        "refunded_amount": {"value": refunded, "currency": "RUB"},
        "captured_at": "2026-12-15T08:45:19.254Z",
        "metadata": s.responses[key]["metadata"], "created_at": s.now.isoformat(),
    })
    monkeypatch.setattr("bot.services.yookassa_service.YooKassaPayment.find_one", lambda _: response)
    api = YooKassaService(None, None, "https://example.org", settings_obj=settings)
    api.configured = True
    s.worker.services["yookassa_service"] = api
    await s.worker.process(s.now)
    payment = await s.read(pid)
    if refunded == "0.00":
        assert payment.status == "succeeded"
        assert payment.receipt_paid_at == datetime(2026, 12, 15, 8, 45, 19, 254000, tzinfo=timezone.utc)
    else:
        assert payment.yk_review_at
        s.panel.update_user_details_on_panel.assert_not_awaited()
        s.notifications.send_custom_notification.assert_awaited_once()
