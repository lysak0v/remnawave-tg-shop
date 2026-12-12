import json
import logging
import hmac
import hashlib
from aiohttp import web
from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy.orm import sessionmaker
from typing import Optional
from config.settings import Settings
from .panel_api_service import PanelApiService
from bot.utils.device_display import parse_panel_time
from bot.utils.subscription_view import format_date, utc_now_local
from bot.middlewares.i18n import JsonI18n
from bot.keyboards.inline.user_keyboards import get_subscribe_only_markup, get_autorenew_cancel_keyboard
from db.dal import user_dal

# Remnawave >= 2.8 replaced user.expires_in_{72,48,24}_hours and user.expired_24_hours_ago with a
# single user.expiration event whose meta.expiration is a signed hour offset from expireAt
# (negative = before expiry). The panel only sends offsets listed in its EXPIRATION_NOTIFICATIONS.
# offset -> (days left, message key); -24 is also the auto-renew charge trigger.
EXPIRATION_REMINDERS = {
    -72: (3, "subscription_72h_notification"),
    -48: (2, "subscription_48h_notification"),
    -24: (1, "subscription_24h_notification"),
}
EXPIRED_YESTERDAY_OFFSET = 24


def _end_date(user_payload: dict, lang: str) -> str:
    """Subscription end as users read it ("19.11.2026", en "Nov 19, 2026") in the server's zone."""
    end = parse_panel_time(user_payload.get("expireAt"))
    return format_date(end, lang, utc_now_local().tzinfo) if end else ""

class PanelWebhookService:
    def __init__(self, bot: Bot, settings: Settings, i18n: JsonI18n, async_session_factory: sessionmaker, panel_service: PanelApiService):
        self.bot = bot
        self.settings = settings
        self.i18n = i18n
        self.async_session_factory = async_session_factory
        self.panel_service = panel_service

    async def _send_message(
        self,
        user_id: int,
        lang: str,
        message_key: str,
        reply_markup: InlineKeyboardMarkup | None = None,
        **kwargs,
    ):
        _ = lambda k, **kw: self.i18n.gettext(lang, k, **kw)
        try:
            await self.bot.send_message(
                user_id, _(message_key, **kwargs), reply_markup=reply_markup
            )
        except Exception as e:
            logging.error(f"Failed to send notification to {user_id}: {e}")

    async def handle_event(self, event_name: str, user_payload: dict, meta: Optional[dict] = None):
        telegram_id = user_payload.get("telegramId")
        if not telegram_id:
            logging.warning("Panel webhook without telegramId received")
            return
        user_id = int(telegram_id)

        if not self.settings.SUBSCRIPTION_NOTIFICATIONS_ENABLED:
            return

        async with self.async_session_factory() as session:
            db_user = await user_dal.get_user_by_id(session, user_id)
            lang = db_user.language_code if db_user and db_user.language_code else self.settings.DEFAULT_LANGUAGE
            first_name = db_user.first_name or f"User {user_id}" if db_user else f"User {user_id}"

        expiration_offset = (meta or {}).get("expiration") if event_name == "user.expiration" else None

        # Before the end a paid subscription is renewed; a trial or an ended one is bought.
        trial_tag = self.settings.TRIAL_USER_TAG
        renew = expiration_offset in EXPIRATION_REMINDERS and not (
            trial_tag and user_payload.get("tag") == trial_tag
        )
        markup = get_subscribe_only_markup(lang, self.i18n, renew=renew)

        if expiration_offset in EXPIRATION_REMINDERS:
            days_left, msg_key = EXPIRATION_REMINDERS[expiration_offset]
            if days_left == 1:
                # Trigger auto-renew via SubscriptionService (wired in at factory)
                try:
                    subscription_service = getattr(self, "subscription_service", None)
                    if subscription_service:
                        async with self.async_session_factory() as session:
                            from db.dal import subscription_dal
                            sub = await subscription_dal.get_active_subscription_by_user_id(session, user_id)
                            if sub and sub.auto_renew_enabled and sub.provider == 'yookassa':
                                try:
                                    ok = await subscription_service.charge_subscription_renewal(
                                        session, sub, panel_user_id=user_payload.get("id"),
                                        expires_at=parse_panel_time(user_payload.get("expireAt")),
                                    )
                                    # If initiation succeeded, suppress the 24h reminder by returning early
                                    if ok:
                                        await session.commit()
                                        return
                                    else:
                                        await session.rollback()
                                except Exception:
                                    await session.rollback()
                                    logging.exception("Auto-renew attempt (24h) failed")
                except Exception:
                    logging.exception("Auto-renew trigger (24h) failed pre-check")
            if days_left <= self.settings.SUBSCRIPTION_NOTIFY_DAYS_BEFORE:
                # For 48h event, if auto-renew is enabled, show special notice with cancel button
                if days_left == 2:
                    async with self.async_session_factory() as session:
                        from db.dal import subscription_dal
                        sub = await subscription_dal.get_active_subscription_by_user_id(session, user_id)
                        logging.info(
                            "48h webhook check: user_id=%s sub_found=%s auto_renew=%s provider=%s",
                            user_id,
                            bool(sub),
                            getattr(sub, 'auto_renew_enabled', None) if sub else None,
                            getattr(sub, 'provider', None) if sub else None,
                        )
                        if sub and sub.auto_renew_enabled and sub.provider == 'yookassa':
                            cancel_kb = get_autorenew_cancel_keyboard(lang, self.i18n)
                            await self._send_message(
                                user_id,
                                lang,
                                "autorenew_48h_charge_tomorrow_notice",
                                reply_markup=cancel_kb,
                                user_name=first_name,
                            )
                            return
                await self._send_message(
                    user_id,
                    lang,
                    msg_key,
                    reply_markup=markup,
                    user_name=first_name,
                    end_date=_end_date(user_payload, lang),
                )
        elif event_name == "user.expired":
            if self.settings.SUBSCRIPTION_NOTIFY_ON_EXPIRE:
                await self._send_message(
                    user_id,
                    lang,
                    "subscription_expired_notification",
                    reply_markup=markup,
                    user_name=first_name,
                    end_date=_end_date(user_payload, lang),
                )
        elif expiration_offset == EXPIRED_YESTERDAY_OFFSET and self.settings.SUBSCRIPTION_NOTIFY_AFTER_EXPIRE:
            await self._send_message(
                user_id,
                lang,
                "subscription_expired_yesterday_notification",
                reply_markup=markup,
                user_name=first_name,
                end_date=_end_date(user_payload, lang),
            )

    async def handle_webhook(self, raw_body: bytes, signature_header: Optional[str]) -> web.Response:
        if not self.settings.PANEL_WEBHOOK_SECRET:
            logging.critical("Panel webhook rejected: PANEL_WEBHOOK_SECRET is not configured")
            return web.Response(status=503, text="panel_webhook_secret_required")

        if not signature_header:
            return web.Response(status=403, text="no_signature")
        expected_sig = hmac.new(
            self.settings.PANEL_WEBHOOK_SECRET.encode(),
            raw_body,
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(expected_sig, signature_header):
            return web.Response(status=403, text="invalid_signature")

        try:
            payload = json.loads(raw_body.decode())
        except Exception:
            return web.Response(status=400, text="bad_request")

        event_name = payload.get("name") or payload.get("event")
        user_data = payload.get("payload") or payload.get("data", {})
        if isinstance(user_data, dict) and "user" in user_data:
            user_data = user_data.get("user") or user_data

        telegram_id = user_data.get("telegramId") if isinstance(user_data, dict) else None

        if not event_name:
            return web.Response(status=200, text="ok_no_event")

        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else None
        logging.info(
            "Panel webhook event received: %s; telegramId=%s; expiration=%s",
            event_name,
            telegram_id if telegram_id is not None else "N/A",
            (meta or {}).get("expiration"),
        )

        await self.handle_event(event_name, user_data, meta)
        return web.Response(status=200, text="ok")

async def panel_webhook_route(request: web.Request):
    service: PanelWebhookService = request.app["panel_webhook_service"]
    raw = await request.read()
    signature_header = request.headers.get("X-Remnawave-Signature")
    return await service.handle_webhook(raw, signature_header)
