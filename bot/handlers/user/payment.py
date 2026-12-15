import logging
import json
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from aiohttp import web
from aiogram import Bot
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker

from yookassa.domain.notification import WebhookNotification

from db.dal import payment_dal, user_dal, user_billing_dal

from bot.utils.device_display import parse_panel_time
from bot.utils.subscription_view import days_text, format_date, utc_now_local
from bot.services.subscription_service import SubscriptionService, UncertainActivation
from bot.services.referral_service import ReferralService
from bot.services.yookassa_service import YooKassaService
from bot.services.lknpd_service import LknpdService
from bot.services.receipt_service import ReceiptService
from bot.middlewares.i18n import JsonI18n
from config.settings import Settings
from bot.services.notification_service import NotificationService
from bot.keyboards.inline.user_keyboards import get_connect_and_main_keyboard
from bot.utils.text_sanitizer import sanitize_display_name, username_for_display
from bot.utils.config_link import prepare_config_links

YOOKASSA_EVENT_PAYMENT_SUCCEEDED = 'payment.succeeded'
YOOKASSA_EVENT_PAYMENT_CANCELED = 'payment.canceled'
YOOKASSA_EVENT_PAYMENT_WAITING_FOR_CAPTURE = 'payment.waiting_for_capture'
YOOKASSA_EVENT_REFUND_SUCCEEDED = 'refund.succeeded'


def _paid_at(payment_info: dict) -> datetime:
    """When YooKassa captured the money (the receipt's operation time), else now."""
    captured = parse_panel_time(payment_info.get("captured_at"))
    return captured or datetime.now(timezone.utc)


def _user_date(moment, lang: str) -> str:
    """End date as users read it ("18.03.2027", en "Mar 18, 2027") in the server's zone."""
    return format_date(moment, lang, utc_now_local().tzinfo)


async def flag_yookassa_review(session, order, bot, settings, i18n):
    """Requires a locked order. Do not retry an ambiguous external operation."""
    order.yk_review_at = datetime.now(timezone.utc)
    await session.commit()
    logging.warning("YooKassa order %s requires manual review (%s)", order.payment_id, order.status)
    text = i18n.gettext(settings.DEFAULT_LANGUAGE, "log_yookassa_review",
                        payment_id=order.payment_id, user_id=order.user_id, status=order.status)
    await NotificationService(bot, settings, i18n).send_custom_notification(
        text, to_admins=not settings.LOG_CHAT_ID)


async def process_yookassa_payment(session: AsyncSession, bot: Bot, provider_payment_id: str,
                                   i18n: JsonI18n, settings: Settings,
                                   subscription_service: SubscriptionService,
                                   referral_service: ReferralService,
                                   yookassa_service: YooKassaService,
                                   lknpd_service: Optional[LknpdService],
                                   receipt_service: Optional[ReceiptService],
                                   *, poll_order_id: Optional[int] = None, resume: bool = False) -> bool:
    """Both sources supply only an ID. The provider determines the entitlement.

    Owns its session. False requests a retry; closing the session rolls back any
    unfinished work, but never a committed panel-operation checkpoint.
    """
    if not provider_payment_id or not yookassa_service or not yookassa_service.configured:
        return False
    info = await yookassa_service.get_payment_info(provider_payment_id)
    if not info or info.get("id") != provider_payment_id:
        return False
    metadata = info.get("metadata") or {}
    if metadata.get("bind_only") == "1":
        return True
    if info.get("test_mode") is not settings.SANDBOX_MODE:
        logging.error("YooKassa test/live mode mismatch for %s", provider_payment_id)
        return False
    if info.get("status") not in ("succeeded", "canceled"):
        return False
    if info["status"] == "succeeded" and info.get("paid") is not True:
        return False
    if not all(str(metadata.get(k)).isdigit() for k in ("user_id", "payment_db_id")):
        logging.error("Missing YooKassa order metadata for %s", provider_payment_id)
        return False
    user_id, payment_db_id = int(metadata["user_id"]), int(metadata["payment_db_id"])
    if poll_order_id is not None and poll_order_id != payment_db_id:
        return False
    order = await payment_dal.lock_yookassa_order(session, user_id, payment_db_id)
    if not order or any(link and link != provider_payment_id for link in
                        (order.provider_payment_id, order.yookassa_payment_id)):
        logging.error("YooKassa order mismatch for %s", provider_payment_id)
        return False
    if order.status in ("succeeded", "canceled") or order.yk_review_at:
        return True
    db_user = await user_dal.get_user_by_id(session, user_id)
    if info["status"] == "canceled":
        if order.status not in payment_dal.YK_PENDING:
            return False
        order.yookassa_payment_id = provider_payment_id
        order.status = "canceled"
        await session.commit()
        await bot.send_message(user_id, i18n.gettext(db_user.language_code or settings.DEFAULT_LANGUAGE,
                                                     "payment_failed"))
        return True
    subscription_months = float(metadata.get("subscription_months") or 0)
    traffic_amount_gb = float(metadata.get("traffic_gb") or subscription_months)
    sale_mode = metadata.get("sale_mode") or "subscription"
    payment_value = order.amount
    if (Decimal(str(info["amount_value"])) != Decimal(str(payment_value)).quantize(Decimal("0.01"), ROUND_HALF_UP)
            or info["amount_currency"] != order.currency
            or sale_mode != ("traffic" if settings.traffic_sale_mode else "subscription")
            or (sale_mode == "subscription" and
                (subscription_months <= 0 or subscription_months != order.subscription_duration_months))
            or (sale_mode == "traffic" and
                (traffic_amount_gb <= 0 or int(traffic_amount_gb) != order.subscription_duration_months))):
        logging.error("YooKassa amount or product mismatch for order %s", payment_db_id)
        await flag_yookassa_review(session, order, bot, settings, i18n)
        return True
    if Decimal(str(info.get("refunded_amount") or 0)) != 0:
        await flag_yookassa_review(session, order, bot, settings, i18n)
        return True
    if await payment_dal.other_yookassa_activation(session, order):
        return False
    is_auto_renew = bool(metadata.get("auto_renew_for_subscription_id") and sale_mode != "traffic")
    promo_code_id = int(metadata["promo_code_id"]) if metadata.get("promo_code_id") else None
    if order.status == "processing":
        # Only a delayed check of an interrupted PATCH can resume, not a racing webhook.
        if not resume:
            return False
        if (not order.yk_target_at or not order.yk_base_at or db_user.referred_by_id
                or promo_code_id or order.promo_code_id or order.yk_target_bytes is not None):
            await flag_yookassa_review(session, order, bot, settings, i18n)
            return True
    elif not await payment_dal.mark_provider_payment_processing_once(
            session, payment_db_id, provider_payment_id, expected_status_prefix="pending"):
        return False
    order.yookassa_payment_id = provider_payment_id
    try:
        should_send_lknpd_receipt = bool(lknpd_service and lknpd_service.configured)
        # Try to capture and save payment method for future charges if available
        try:
            payment_method = info.get("payment_method")
            if settings.yookassa_autopayments_active and isinstance(payment_method, dict) and payment_method.get("saved", False):
                pm_id = payment_method.get("id")
                pm_type = payment_method.get("type")
                title = payment_method.get("title")
                card = payment_method.get("card") or {}
                account_number = payment_method.get("account_number") or payment_method.get("account")
                display_network = None
                display_last4 = None
                # Build generic display for various instrument types
                if (pm_type or "").lower() in {"bank_card", "bank-card", "card"}:
                    display_network = card.get("card_type") or title or "Card"
                    display_last4 = card.get("last4")
                elif (pm_type or "").lower() in {"yoo_money", "yoomoney", "yoo-money", "wallet"}:
                    # Normalize wallet display name to avoid leaking full account from title
                    display_network = "YooMoney"
                    if isinstance(account_number, str) and len(account_number) >= 4:
                        display_last4 = account_number[-4:]
                    else:
                        display_last4 = None
                else:
                    # Wallets, SBP, etc. - use provided title/type; no last4
                    display_network = title or (pm_type.upper() if pm_type else "Payment method")
                    display_last4 = None

                await user_billing_dal.upsert_yk_payment_method(
                    session,
                    user_id=user_id,
                    payment_method_id=pm_id,
                    card_last4=display_last4,
                    card_network=display_network,
                )
                try:
                    await user_billing_dal.upsert_user_payment_method(
                        session,
                        user_id=user_id,
                        provider_payment_method_id=pm_id,
                        provider="yookassa",
                        card_last4=display_last4,
                        card_network=display_network,
                        set_default=True,
                    )
                except Exception:
                    logging.exception("Failed to persist multi-card YooKassa method from webhook")
        except Exception:
            logging.exception("Failed to persist YooKassa payment method from webhook")

        months_for_activation = int(subscription_months) if sale_mode != "traffic" else 0
        try:
            activation_details = await subscription_service.activate_subscription(
                session,
                user_id,
                months_for_activation,
                payment_value,
                payment_db_id,
                promo_code_id_from_payment=promo_code_id,
                provider="yookassa",
                sale_mode=sale_mode,
                traffic_gb=traffic_amount_gb if sale_mode == "traffic" else None,
                yookassa_order=order,
            )
        except UncertainActivation:
            await flag_yookassa_review(session, order, bot, settings, i18n)
            return True
        if not activation_details or not activation_details.get("end_date"):
            return False
        marked = await payment_dal.mark_provider_payment_succeeded_once(
            session,
            payment_db_id,
            provider_payment_id,
        )
        if not marked:
            logging.warning(
                "YooKassa webhook: payment %s could not be atomically marked succeeded after activation",
                payment_db_id,
            )
            return False

        base_subscription_end_date = activation_details['end_date']
        final_end_date_for_user = base_subscription_end_date
        applied_promo_bonus_days = activation_details.get(
            "applied_promo_bonus_days", 0)

        referral_bonus_info = None
        if sale_mode != "traffic":
            referral_bonus_info = await referral_service.apply_referral_bonuses_for_payment(
                session,
                user_id,
                months_for_activation or int(subscription_months) or 1,
                current_payment_db_id=payment_db_id,
                skip_if_active_before_payment=False,
            )
        applied_referee_bonus_days_from_referral: Optional[int] = None
        if referral_bonus_info and referral_bonus_info.get(
                "referee_new_end_date"):
            final_end_date_for_user = referral_bonus_info[
                "referee_new_end_date"]
            applied_referee_bonus_days_from_referral = referral_bonus_info.get(
                "referee_bonus_applied_days")

        # Use user's DB language for all user-facing messages
        user_lang = db_user.language_code if db_user and db_user.language_code else settings.DEFAULT_LANGUAGE
        _ = lambda key, **kwargs: i18n.gettext(user_lang, key, **kwargs)

        traffic_label = (
            str(int(traffic_amount_gb)) if float(traffic_amount_gb).is_integer() else f"{traffic_amount_gb:g}"
        )
        if should_send_lknpd_receipt:
            receipt_item_name = info.get("description")
            if not receipt_item_name:
                if sale_mode == "traffic":
                    receipt_item_name = settings.LKNPD_RECEIPT_NAME_TRAFFIC.format(gb=traffic_label)
                else:
                    receipt_item_name = settings.LKNPD_RECEIPT_NAME_SUBSCRIPTION.format(months=int(subscription_months))
            # Sent by the receipt worker right after commit and retried while LKNPD is down.
            await payment_dal.mark_receipt_pending(
                session, payment_db_id, item_name=receipt_item_name,
                paid_at=_paid_at(info),
            )

        await session.commit()
        if receipt_service and should_send_lknpd_receipt:
            receipt_service.kick()

        config_link_display, connect_button_url = await prepare_config_links(
            settings, activation_details.get("subscription_url") if activation_details else None
        )
        config_link_text = config_link_display or _("config_link_not_available")
        # For auto-renew charges, avoid re-sending config link; send concise message
        if sale_mode != "traffic" and is_auto_renew and final_end_date_for_user:
            details_message = _(
                "yookassa_auto_renewal",
                months=int(subscription_months),
                end_date=final_end_date_for_user.strftime('%Y-%m-%d'),
            )
            details_markup = None
        elif sale_mode == "traffic":
            details_message = _(
                "payment_successful_traffic_full",
                traffic_gb=traffic_label,
                end_date=final_end_date_for_user.strftime('%Y-%m-%d') if final_end_date_for_user else "-",
                config_link=config_link_text,
            )
            details_markup = get_connect_and_main_keyboard(
                user_lang,
                i18n,
                settings,
                config_link_display,
                connect_button_url=connect_button_url,
                preserve_message=True,
            )
        else:
            if applied_referee_bonus_days_from_referral and final_end_date_for_user:
                inviter_name_display = _("friend_placeholder")
                if db_user and db_user.referred_by_id:
                    inviter = await user_dal.get_user_by_id(
                        session, db_user.referred_by_id)
                    if inviter:
                        safe_name = sanitize_display_name(inviter.first_name) if inviter.first_name else None
                        if safe_name:
                            inviter_name_display = safe_name
                        elif inviter.username:
                            inviter_name_display = username_for_display(inviter.username, with_at=False)

                details_message = _(
                    "payment_successful_with_referral_bonus_full",
                    months=int(subscription_months),
                    base_end_date=_user_date(base_subscription_end_date, user_lang),
                    bonus_days=days_text(applied_referee_bonus_days_from_referral, _),
                    final_end_date=_user_date(final_end_date_for_user, user_lang),
                    inviter_name=inviter_name_display,
                    config_link=config_link_text,
                )
            elif applied_promo_bonus_days > 0 and final_end_date_for_user:
                details_message = _(
                    "payment_successful_with_promo_full",
                    months=int(subscription_months),
                    bonus_days=days_text(applied_promo_bonus_days, _),
                    end_date=_user_date(final_end_date_for_user, user_lang),
                    config_link=config_link_text,
                )
            elif final_end_date_for_user:
                details_message = _(
                    "payment_successful_full",
                    months=int(subscription_months),
                    end_date=_user_date(final_end_date_for_user, user_lang),
                    config_link=config_link_text,
                )
            else:
                logging.error(
                    f"Critical error: final_end_date_for_user is None for user {user_id} after successful payment logic."
                )
                details_message = _("payment_successful_error_details")

            details_markup = get_connect_and_main_keyboard(
                user_lang,
                i18n,
                settings,
                config_link_display,
                connect_button_url=connect_button_url,
                preserve_message=True,
            )
        try:
            await bot.send_message(
                user_id,
                details_message,
                reply_markup=details_markup,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception as e_notify:
            logging.error(
                f"Failed to send payment details message to user {user_id}: {e_notify}"
            )

        # Send notification about payment
        try:
            notification_service = NotificationService(bot, settings, i18n)
            await notification_service.notify_payment_received(
                user_id=user_id,
                amount=payment_value,
                currency=order.currency,
                months=int(subscription_months) if sale_mode != "traffic" else 0,
                payment_provider="yookassa",
                username=db_user.username,
                recovered_payment_id=poll_order_id,
                traffic_gb=traffic_amount_gb if sale_mode == "traffic" else None,
            )
        except Exception as e:
            logging.error(f"Failed to send payment notification: {e}")

        return True

    except Exception as e_process:
        logging.error(
            f"Error processing YooKassa order {payment_db_id} for user {user_id}: {e_process}",
            exc_info=True)

        raise


async def _handle_refund_notification(refund_obj, yookassa_service, receipt_service, async_session_factory):
    """A refund drops an unsent receipt or asks the admin to cancel a sent one.

    The notification is not trusted as is: the refund is looked up in the YooKassa API.
    """
    refund_id = str(getattr(refund_obj, "id", "") or "")
    refund = await yookassa_service.get_refund_info(refund_id) if yookassa_service else None
    if not refund or refund.get("status") != "succeeded" or not refund.get("payment_id"):
        logging.warning("YooKassa refund %s not confirmed by the API; ignored", refund_id)
        return web.Response(status=200, text="refund_unconfirmed")
    if receipt_service:
        async with async_session_factory() as session:
            await receipt_service.handle_refund(session, refund["payment_id"])
    return web.Response(status=200, text="ok")


async def yookassa_webhook_route(request: web.Request):

    try:
        bot: Bot = request.app['bot']
        i18n_instance: JsonI18n = request.app['i18n']
        settings: Settings = request.app['settings']
        yookassa_service: Optional[YooKassaService] = request.app.get('yookassa_service')
        subscription_service: SubscriptionService = request.app[
            'subscription_service']
        referral_service: ReferralService = request.app['referral_service']
        lknpd_service: Optional[LknpdService] = request.app.get('lknpd_service')
        receipt_service: Optional[ReceiptService] = request.app.get('receipt_service')
        async_session_factory: sessionmaker = request.app[
            'async_session_factory']
    except KeyError as e_app_ctx:
        logging.error(
            f"KeyError accessing app context in yookassa_webhook_route: {e_app_ctx}.",
            exc_info=True)
        return web.Response(
            status=500,
            text="Internal Server Error: Missing app context component")

    try:
        event_json = await request.json()

        notification_object = WebhookNotification(event_json)
        payment_data_from_notification = notification_object.object
        if settings.SANDBOX_MODE:
            metadata = getattr(payment_data_from_notification, "metadata", None) or {}
            if (getattr(payment_data_from_notification, "test", None) is not True
                    or str(metadata.get("user_id")) != str(settings.SANDBOX_TELEGRAM_ID)):
                return web.Response(status=200, text="outside_sandbox")

        logging.info(
            f"YooKassa Webhook Parsed: Event='{notification_object.event}', "
            f"PaymentId='{payment_data_from_notification.id}', Status='{payment_data_from_notification.status}'"
        )

        if notification_object.event == YOOKASSA_EVENT_REFUND_SUCCEEDED:
            return await _handle_refund_notification(
                payment_data_from_notification, yookassa_service, receipt_service, async_session_factory)

        provider_id = str(payment_data_from_notification.id or "")
        async with async_session_factory() as session:
            try:
                if notification_object.event in (YOOKASSA_EVENT_PAYMENT_SUCCEEDED,
                                                 YOOKASSA_EVENT_PAYMENT_CANCELED):
                    processed = await process_yookassa_payment(
                        session, bot, provider_id, i18n_instance, settings, subscription_service,
                        referral_service, yookassa_service, lknpd_service, receipt_service)
                    if not processed:
                        return web.Response(status=503, text="yookassa_processing_failed_retry")
                elif notification_object.event == YOOKASSA_EVENT_PAYMENT_WAITING_FOR_CAPTURE:
                    payment_dict_for_processing = (await yookassa_service.get_payment_info(provider_id)
                                                   if yookassa_service and provider_id else None)
                    if not payment_dict_for_processing:
                        return web.Response(status=503, text="yookassa_verification_failed")
                    # Bind-only flow: save method and cancel auth if metadata has bind_only
                    metadata = payment_dict_for_processing.get("metadata", {}) or {}
                    if settings.yookassa_autopayments_active and metadata.get("bind_only") == "1":
                        if payment_dict_for_processing.get("status") != "waiting_for_capture":
                            logging.error(
                                "YooKassa webhook rejected: waiting_for_capture event status mismatch for payment %s (status=%s)",
                                payment_dict_for_processing.get("id"),
                                payment_dict_for_processing.get("status"),
                            )
                            return web.Response(status=503, text="yookassa_invalid_waiting_payload")
                        try:
                            user_id_str = metadata.get("user_id")
                            if user_id_str and user_id_str.isdigit():
                                user_id = int(user_id_str)
                                payment_method = payment_dict_for_processing.get("payment_method")
                                if isinstance(payment_method, dict) and payment_method.get("id"):
                                    pm_type = payment_method.get("type")
                                    title = payment_method.get("title")

                                    # Support both webhook shape (nested card) and provider shape (card_last4)
                                    last4_val = None
                                    card = payment_method.get("card") or {}
                                    if isinstance(card, dict) and card.get("last4"):
                                        last4_val = card.get("last4")
                                    if not last4_val:
                                        last4_val = payment_method.get("card_last4")

                                    display_network = None
                                    display_last4 = None
                                    if (pm_type or "").lower() in {"bank_card", "bank-card", "card"}:
                                        display_network = title or "Card"
                                        display_last4 = last4_val
                                    elif (pm_type or "").lower() in {"yoo_money", "yoomoney", "yoo-money", "wallet"}:
                                        display_network = "YooMoney"
                                        display_last4 = last4_val
                                    else:
                                        display_network = title or (pm_type.upper() if pm_type else "Payment method")
                                        display_last4 = last4_val

                                    await user_billing_dal.upsert_yk_payment_method(
                                        session,
                                        user_id=user_id,
                                        payment_method_id=payment_method.get("id"),
                                        card_last4=display_last4,
                                        card_network=display_network,
                                    )
                                    await session.commit()
                                    # Save multi-card entry and mark default if first
                                    try:
                                        from db.dal import user_billing_dal as ub
                                        await ub.upsert_user_payment_method(
                                            session,
                                            user_id=user_id,
                                            provider_payment_method_id=payment_method.get("id"),
                                            provider="yookassa",
                                            card_last4=display_last4,
                                            card_network=display_network,
                                            set_default=True,
                                        )
                                        await session.commit()
                                    except Exception:
                                        await session.rollback()
                                    # Notify user about successful binding with Back button
                                    try:
                                        # Use user's DB language for bind success notification
                                        i18n_lang = settings.DEFAULT_LANGUAGE
                                        from db.dal import user_dal
                                        db_user = await user_dal.get_user_by_id(session, user_id)
                                        if db_user and db_user.language_code:
                                            i18n_lang = db_user.language_code
                                        _ = lambda key, **kwargs: i18n_instance.gettext(i18n_lang, key, **kwargs)
                                        from bot.keyboards.inline.user_keyboards import get_back_to_payment_methods_keyboard
                                        await bot.send_message(
                                            chat_id=user_id,
                                            text=_("payment_method_bound_success"),
                                            reply_markup=get_back_to_payment_methods_keyboard(i18n_lang, i18n_instance)
                                        )
                                    except Exception as exc:
                                        logging.debug(
                                            "Failed to notify user %s about payment method binding: %s",
                                            user_id,
                                            exc,
                                        )
                                    # Attempt to cancel the authorization to avoid charge hold
                                    try:
                                        yk: YooKassaService = request.app.get('yookassa_service')
                                        if yk:
                                            await yk.cancel_payment(payment_dict_for_processing.get("id"))
                                    except Exception:
                                        logging.exception("Failed to cancel bind-only payment auth")
                        except Exception:
                            logging.exception("Failed to handle bind-only waiting_for_capture webhook")
            except Exception as e_webhook_db_processing:
                await session.rollback()
                logging.error(
                    f"Error processing YooKassa webhook event '{notification_object.event}' "
                    f"for YK Payment ID {provider_id} in DB transaction: {e_webhook_db_processing}",
                    exc_info=True)
                return web.Response(
                    status=503, text="yookassa_processing_error_retry")

        return web.Response(status=200, text="ok")

    except json.JSONDecodeError:
        logging.error("YooKassa Webhook: Invalid JSON received.")
        return web.Response(status=400, text="bad_request_invalid_json")
    except Exception as e_general_webhook:
        logging.error(
            f"YooKassa Webhook general processing error: {e_general_webhook}",
            exc_info=True)
        return web.Response(status=503,
                            text="yookassa_general_error_retry")
