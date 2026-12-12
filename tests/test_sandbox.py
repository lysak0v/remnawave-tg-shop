from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.types import Update
from pydantic import ValidationError

from bot.app.controllers.dispatcher_controller import build_dispatcher
from bot.handlers.admin.sync_admin import perform_sync
from bot.handlers.user.payment import yookassa_webhook_route
from bot.services.panel_api_service import PanelApiService
from bot.services.yookassa_service import YooKassaService
from config.settings import Settings


def sandbox(**overrides):
    values = dict(
        SANDBOX_MODE=True, SANDBOX_TELEGRAM_ID=42, SANDBOX_PANEL_USER_ID=7,
        TELEGRAM_WEBHOOK_SECRET="secret", YOOKASSA_ENABLED=True, YOOKASSA_SECRET_KEY="test_key",
        ADMIN_IDS="123", LOG_CHAT_ID=-123, NALOGO_INN="123", NALOGO_PASSWORD="password",
    )
    return Settings(_env_file=None, **{**values, **overrides})


@pytest.mark.parametrize("bad_config", [
    {"SANDBOX_TELEGRAM_ID": None}, {"SANDBOX_PANEL_USER_ID": None},
    {"TELEGRAM_WEBHOOK_SECRET": " "}, {"YOOKASSA_SECRET_KEY": "live_key"},
    {"SANDBOX_MODE": False},
])
def test_incomplete_sandbox_cannot_start(bad_config):
    with pytest.raises(ValidationError):
        sandbox(**bad_config)


async def test_no_admin_destinations_or_sync():
    settings = sandbox()
    assert not settings.ADMIN_IDS and settings.LOG_CHAT_ID is None
    assert not settings.LKNPD_INN and not settings.LKNPD_PASSWORD
    result = await perform_sync(None, None, settings, None)
    assert result["status"] == "disabled"


def update(sender, chat, callback=False):
    user = {"id": sender, "first_name": "Tester", "is_bot": False}
    message = {"message_id": 5, "date": 1, "from": user, "text": "/start",
               "chat": {"id": chat, "type": "private" if chat > 0 else "group"}}
    if callback:
        return Update(update_id=1, callback_query={
            "id": "cb", "from": user, "chat_instance": "test", "data": "pm:manage",
            "message": {**message, "from": {"id": 11, "first_name": "Bot", "is_bot": True}},
        })
    return Update(update_id=1, message=message)


@pytest.mark.parametrize("callback", [True, False])
async def test_private_sender_checked_before_db_and_outgoing_chat_restricted(callback):
    factory = Mock(side_effect=RuntimeError("DB reached"))
    dp, bot, _ = build_dispatcher(sandbox(), factory)
    try:
        for sender, chat in [(99, 99), (99, 42), (42, -100), (42, 99)]:
            await dp.feed_update(bot, update(sender, chat, callback))
        factory.assert_not_called()
        with pytest.raises(RuntimeError, match="DB reached"):
            await dp.feed_update(bot, update(42, 42, callback))

        bot.session.make_request = AsyncMock(return_value=True)
        with pytest.raises(PermissionError):
            await bot.send_message(-100, "channel")
        bot.session.make_request.assert_not_awaited()
        await bot.send_message(42, "private")
        bot.session.make_request.assert_awaited_once()
    finally:
        await bot.session.close()


async def test_panel_denies_bulk_foreign_and_identity_mutations_before_http():
    panel = PanelApiService(sandbox())
    panel._send_request = AsyncMock()
    assert await panel.get_all_panel_users() is None
    assert await panel.get_users_by_filter(telegram_id=99) is None
    assert await panel.get_users_by_filter(username="other") is None
    assert await panel.get_user_by_panel_id(8) is None
    assert await panel.get_user_devices(8) is None
    assert await panel.update_user_details_on_panel(8, {"status": "ACTIVE"}) is None
    assert await panel.update_user_details_on_panel(7, {"telegramId": 99}) is None
    assert await panel.update_user_details_on_panel(7, {"username": "other"}) is None
    assert (await panel.create_panel_user("another", telegram_id=42))["error"]
    assert not await panel.delete_user_from_panel(7)
    panel._send_request.assert_not_awaited()


async def test_panel_rechecks_ownership_before_each_write():
    panel = PanelApiService(sandbox())
    tester = {"id": 7, "telegramId": 42}
    panel._send_request = AsyncMock(side_effect=[
        {"response": tester}, {"response": tester}, {"response": tester},
        {"response": {"id": 7, "telegramId": 99}},
    ])
    assert await panel.get_users_by_filter(telegram_id=42) == [tester]
    extension = {"expireAt": "2030-01-01T00:00:00Z", "status": "ACTIVE"}
    assert await panel.update_user_details_on_panel(7, {**extension, "trafficLimitBytes": 0}) == tester
    assert panel._send_request.call_args.kwargs["json"] == {**extension, "id": 7}
    assert await panel.update_user_details_on_panel(7, extension) is None
    assert [c.args for c in panel._send_request.await_args_list] == [
        ("GET", "/users/7"), ("GET", "/users/7"), ("PATCH", "/users"), ("GET", "/users/7"),
    ]


@pytest.mark.parametrize("test,user_id", [(True, "99"), (False, "42")])
async def test_foreign_and_live_payments_rejected_on_webhook_and_provider(monkeypatch, test, user_id):
    settings = sandbox()
    factory = Mock()
    app = dict.fromkeys(["bot", "i18n", "panel_service", "subscription_service", "referral_service"])
    app.update(settings=settings, async_session_factory=factory)
    data = dict(id="payment", test=test, metadata={"user_id": user_id}, status="succeeded")
    request = SimpleNamespace(app=app, json=AsyncMock(return_value={
        "type": "notification", "event": "payment.succeeded", "object": data,
    }))
    response = await yookassa_webhook_route(request)
    assert response.text == "outside_sandbox"
    factory.assert_not_called()

    service = YooKassaService(None, None, "https://example.org", settings_obj=settings)
    service.configured = True
    monkeypatch.setattr("bot.services.yookassa_service.YooKassaPayment.find_one",
                        lambda _: SimpleNamespace(**data, paid=True, amount=SimpleNamespace(value=1, currency="RUB"),
                                                  description="test", refundable=False, created_at="now"))
    assert await service.get_payment_info("payment") is None
