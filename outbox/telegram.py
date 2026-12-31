"""The Telegram Bot API, with the standard library only (Stage 4: send; Stage 5: buttons and replies).

The bot token is part of every request URL, so it must never appear in a log or an error message.
Every error raised here is built without the URL.
"""

import json
import os
import urllib.error
import urllib.request

API = "https://api.telegram.org"
MAX_CHARS = 4000  # Telegram allows 4096; keep a margin


class TelegramError(Exception):
    """A call that failed. `retry` is False for errors a retry cannot fix (bad token, wrong chat)."""

    def __init__(self, message: str, retry: bool = True):
        super().__init__(message)
        self.retry = retry


def configured() -> bool:
    return bool(os.getenv("TELEGRAM_BOT_TOKEN")) and bool(os.getenv("TELEGRAM_CHAT_ID"))


def chat_id() -> str:
    return os.getenv("TELEGRAM_CHAT_ID", "").strip()


def _call(method: str, payload: dict, timeout: float = 15):
    """POST one Bot API method. Returns its 'result'. Raises TelegramError without the token in it."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    if not token or not chat_id():
        raise TelegramError("TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set", retry=False)
    request = urllib.request.Request(f"{API}/bot{token}/{method}", data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            reply = json.load(response)
    except urllib.error.HTTPError as exc:
        description = ""
        try:
            description = json.load(exc).get("description", "")
        except Exception:
            pass
        # 400 (bad chat or request), 401 (bad token), 403 (bot blocked), 404: retrying will not help.
        raise TelegramError(f"Telegram HTTP {exc.code}: {description}".strip(),
                            retry=exc.code == 429 or exc.code >= 500) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        # The reason (e.g. 'timed out', 'Connection reset by peer') never contains the URL or token.
        reason = getattr(exc, "reason", None) or exc
        raise TelegramError(f"network error: {type(exc).__name__} ({str(reason)[:120]})") from None
    if not reply.get("ok"):
        raise TelegramError(f"Telegram refused: {reply.get('description', 'no reason given')}", retry=False)
    return reply["result"]


def keyboard(buttons: list[list[tuple[str, str]]] | None) -> dict | None:
    """[[("Approve retry", "d:5:approve"), ...]] -> Telegram's inline keyboard."""
    if not buttons:
        return None
    return {"inline_keyboard": [[{"text": label, "callback_data": data} for label, data in row] for row in buttons]}


def send(text: str, buttons: list[list[tuple[str, str]]] | None = None, timeout: float = 15) -> int:
    """Send `text` (with optional buttons) to TELEGRAM_CHAT_ID. Returns Telegram's message_id."""
    payload = {"chat_id": chat_id(), "text": text[:MAX_CHARS], "disable_web_page_preview": True}
    if buttons:
        payload["reply_markup"] = keyboard(buttons)
    return _call("sendMessage", payload, timeout)["message_id"]


def get_updates(offset: int | None, timeout: float = 15) -> list[dict]:
    """New taps and messages since `offset` (a short poll: Telegram answers at once)."""
    payload = {"timeout": 0, "allowed_updates": ["message", "callback_query"]}
    if offset is not None:
        payload["offset"] = offset
    return _call("getUpdates", payload, timeout)


def answer_callback(callback_id: str, text: str) -> None:
    """The small notice Telegram shows after a button tap."""
    _call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:200]})


def edit_message(message_id: int, text: str) -> None:
    """Replace an alert's text and remove its buttons, so it cannot be answered twice."""
    _call("editMessageText", {"chat_id": chat_id(), "message_id": message_id, "text": text[:MAX_CHARS],
                              "disable_web_page_preview": True})
