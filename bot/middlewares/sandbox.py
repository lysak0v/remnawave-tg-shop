"""Single private chat for the test bot, including messages sent outside update handlers."""
from aiogram import BaseMiddleware
from aiogram.types import Update


class SandboxAccess(BaseMiddleware):
    def __init__(self, telegram_id: int):
        self.telegram_id = telegram_id

    async def __call__(self, handler, event: Update, data):
        # Reject inline callbacks, groups and updates without a private sender.
        query = event.callback_query
        message = query.message if query else event.message
        sender = query.from_user if query else getattr(message, "from_user", None)
        if (not sender or sender.id != self.telegram_id or not message
                or message.chat.type != "private" or message.chat.id != self.telegram_id):
            return None
        return await handler(event, data)

    async def restrict_recipient(self, make_request, bot, method):
        chat_id = getattr(method, "chat_id", None)
        if chat_id is not None and str(chat_id) != str(self.telegram_id):
            raise PermissionError("Sandbox Telegram recipient denied")
        return await make_request(bot, method)
