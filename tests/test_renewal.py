"""Use a migrated, disposable PostgreSQL database; no external payment calls."""
import asyncio
import os
import secrets
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot.services.panel_webhook_service import PanelWebhookService
from bot.services.subscription_service import SubscriptionService
from bot.services.yookassa_service import YooKassaService
from db.models import Payment, Subscription, User, UserPaymentMethod


@pytest.fixture
async def renewal(settings):
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("set TEST_DATABASE_URL to a migrated test database")
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    uid = secrets.randbits(51) + 1
    end = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=123456)
    settings.YOOKASSA_ENABLED = settings.YOOKASSA_AUTOPAYMENTS_ENABLED = True
    settings.SUBSCRIPTION_NOTIFICATIONS_ENABLED = True
    settings.MONTH_1_ENABLED = True
    settings.RUB_PRICE_1_MONTH = 199
    settings.TRAFFIC_PACKAGES = settings.STARS_TRAFFIC_PACKAGES = ""
    yk = SimpleNamespace(configured=True, create_payment=AsyncMock(return_value={"status": "pending", "id": str(uid)}))
    service = SubscriptionService(settings, None)
    service.yookassa_service = yk
    webhook = PanelWebhookService(AsyncMock(), settings, Mock(gettext=Mock(return_value="renew")), sessions, None)
    webhook.subscription_service = service
    payload = {"id": uid + 1, "telegramId": uid, "expireAt": end.isoformat(timespec="milliseconds")}

    async def deliver(**overrides):
        await webhook.handle_event("user.expiration", {**payload, **overrides}, {"expiration": -24})

    async def payments():
        async with sessions() as db:
            return (await db.scalars(select(Payment).where(Payment.user_id == uid))).all()

    async with sessions.begin() as db:
        db.add(User(user_id=uid))
        await db.flush()
        db.add(Subscription(user_id=uid, panel_user_id=uid + 1, provider="yookassa",
                            duration_months=1, auto_renew_enabled=True, end_date=end))
        db.add(UserPaymentMethod(user_id=uid, provider_payment_method_id=str(uid), is_default=True))
    try:
        yield SimpleNamespace(uid=uid, end=end, deliver=deliver, payments=payments, sessions=sessions,
                              charge=yk.create_payment)
    finally:
        async with sessions.begin() as db:
            for model in (UserPaymentMethod, Payment, Subscription, User):
                await db.execute(delete(model).where(model.user_id == uid))
        await engine.dispose()


async def test_concurrent_webhooks_and_replay_after_extension(renewal):
    r = renewal
    await asyncio.gather(*(r.deliver() for _ in range(8)))
    r.charge.assert_awaited_once()
    payment, = await r.payments()
    assert payment.idempotence_key == r.charge.call_args.kwargs["idempotence_key"]
    assert payment.provider_payment_id == str(r.uid)

    next_end = r.end + timedelta(days=30)
    async with r.sessions.begin() as db:
        await db.execute(update(Subscription).where(Subscription.user_id == r.uid).values(end_date=next_end))
    await r.deliver()
    r.charge.assert_awaited_once()
    r.charge.return_value = {"status": "pending", "id": f"next-{r.uid}"}
    await r.deliver(expireAt=next_end.isoformat())
    assert r.charge.await_count == 2
    assert len({p.idempotence_key for p in await r.payments()}) == 2


async def test_lost_provider_response_does_not_release_reservation(renewal):
    renewal.charge.side_effect = TimeoutError()
    await renewal.deliver()
    await renewal.deliver()
    renewal.charge.assert_awaited_once()
    payment, = await renewal.payments()
    assert payment.status == "pending_yookassa"


async def test_early_provider_webhook_cannot_be_overwritten(renewal):
    async def charge(metadata, **kwargs):
        async with renewal.sessions.begin() as db:
            payment = await db.get(Payment, int(metadata["payment_db_id"]))
            payment.status = "succeeded"
            payment.provider_payment_id = str(renewal.uid)
        return {"id": str(renewal.uid), "status": "succeeded"}

    renewal.charge.side_effect = charge
    await renewal.deliver()
    payment, = await renewal.payments()
    assert payment.status == "succeeded"


async def test_missing_date_wrong_panel_user_and_opt_out(renewal):
    await renewal.deliver(expireAt=None)
    await renewal.deliver(id=renewal.uid + 2)
    async with renewal.sessions.begin() as db:
        await db.execute(update(Subscription).where(Subscription.user_id == renewal.uid)
                         .values(auto_renew_enabled=False))
    await renewal.deliver()
    renewal.charge.assert_not_awaited()
    assert not await renewal.payments()


async def test_yookassa_sdk_uses_supplied_key_and_random_keys_for_manual_payments(settings, monkeypatch):
    yk = YooKassaService(None, None, "https://example.org", settings_obj=settings)
    yk.configured = True
    create = Mock(return_value=Mock(confirmation=None, amount=SimpleNamespace(value="199", currency="RUB")))
    monkeypatch.setattr("bot.services.yookassa_service.YooKassaPayment.create", create)
    for key in ("renewal-key", None, None):
        result = await yk.create_payment(199, "RUB", "test", {}, receipt_email="a@example.org",
                                         payment_method_id="saved", idempotence_key=key)
        assert result and result["idempotence_key_used"] == create.call_args.args[1]
    first, second, third = [call.args[1] for call in create.call_args_list]
    assert first == "renewal-key" and second != third
