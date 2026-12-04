"""Reject updates before Telegram dispatch; ownership never follows active_chat.json."""
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace
import telebot
from tabularium.core.agent_runtime import atomic_json

OWNER_USER_ID = int((os.environ.get("OWNER_TELEGRAM_USER_ID") or "123456789").strip())   # your Telegram user id
OWNER_CHAT_ID = int((os.environ.get("OWNER_TELEGRAM_CHAT_ID") or str(OWNER_USER_ID)).strip())


def has_real_token(token: str) -> bool:
    """True when `token` is a configured bot token rather than empty or an unedited `<placeholder>`."""
    t = (token or "").strip()
    return bool(t and ":" in t and not (t.startswith("<") and t.endswith(">")))


def is_owner(message):
    return (getattr(getattr(message, 'from_user', None), 'id', None) == OWNER_USER_ID
            and getattr(getattr(message, 'chat', None), 'id', None) == OWNER_CHAT_ID
            and getattr(message.chat, 'type', None) == 'private')


class LocalBot:
    """Loopback dashboard-only transport used when no Telegram bot token is configured."""
    is_local_only = True

    def __init__(self, directory):
        self.transport_file = Path(directory) / 'task_state' / 'transport.json'
        self._stop = threading.Event()
        self._seq = int(time.time() * 1000) % 1_000_000_000

    def _next_id(self) -> int:
        self._seq += 1
        return self._seq

    def message_handler(self, *args, **kwargs):
        return lambda fn: fn

    def callback_query_handler(self, *args, **kwargs):
        return lambda fn: fn

    def send_chat_action(self, *args, **kwargs):
        return True

    def send_message(self, chat_id, text, **kwargs):
        return SimpleNamespace(message_id=self._next_id(), chat=SimpleNamespace(id=chat_id), text=text)

    def send_photo(self, chat_id, photo, **kwargs):
        return SimpleNamespace(message_id=self._next_id(), chat=SimpleNamespace(id=chat_id))

    def send_document(self, chat_id, document, **kwargs):
        return SimpleNamespace(message_id=self._next_id(), chat=SimpleNamespace(id=chat_id))

    def send_voice(self, chat_id, voice, **kwargs):
        return SimpleNamespace(message_id=self._next_id(), chat=SimpleNamespace(id=chat_id))

    def infinity_polling(self, **kwargs):
        self._stop.clear()
        while not self._stop.is_set():
            atomic_json(self.transport_file, {
                'pid': os.getpid(), 'time': time.time(), 'poll_ok': True, 'mode': 'local_dashboard',
            })
            self._stop.wait(15.0)

    def stop_polling(self):
        self._stop.set()


class OwnerBot(telebot.TeleBot):
    def __init__(self, token, directory):
        super().__init__(token)
        self.transport_file = Path(directory) / 'task_state' / 'transport.json'

    def get_updates(self, *args, **kwargs):
        try:
            updates = super().get_updates(*args, **kwargs)
        except Exception as exc:
            # Do not write exception strings: Telegram URLs can contain the bot token.
            atomic_json(self.transport_file, {'pid': os.getpid(), 'time': time.time(),
                        'poll_ok': False, 'error': type(exc).__name__})
            raise
        atomic_json(self.transport_file, {'pid': os.getpid(), 'time': time.time(), 'poll_ok': True})
        return updates

    def process_new_updates(self, updates):
        # Advance the offset even for rejected updates, so they aren't fetched forever.
        if updates:
            self.last_update_id = max(self.last_update_id, max(u.update_id for u in updates))
        allowed = [u for u in updates if (u.message is not None and is_owner(u.message)) or owner_press(u.callback_query)]
        return super().process_new_updates(allowed)


def owner_press(press):
    """True for the owner's tap on a button under one of this bot's messages in his own chat."""
    return (press is not None and getattr(press.from_user, 'id', None) == OWNER_USER_ID
            and getattr(getattr(press.message, 'chat', None), 'id', None) == OWNER_CHAT_ID)
