import httpx

from app.core.config import get_settings


class TelegramDeliveryError(RuntimeError):
    pass


def _call_telegram(method: str, payload: dict[str, object]) -> dict[str, object]:
    token = get_settings().telegram_bot_token
    if token is None:
        raise TelegramDeliveryError("Telegram bot token is not configured")

    try:
        response = httpx.post(
            f"https://api.telegram.org/bot{token.get_secret_value()}/{method}",
            json=payload,
            timeout=10,
        )
    except httpx.HTTPError:
        raise TelegramDeliveryError("Telegram request failed") from None

    try:
        body = response.json()
    except ValueError:
        raise TelegramDeliveryError("Telegram returned an invalid response") from None

    if response.is_error or not isinstance(body, dict) or body.get("ok") is not True:
        error_code = body.get("error_code") if isinstance(body, dict) else None
        if isinstance(error_code, int) and not isinstance(error_code, bool):
            raise TelegramDeliveryError(f"Telegram rejected the message (error {error_code})")
        raise TelegramDeliveryError("Telegram rejected the message")
    return body


def send_message(
    chat_id: str,
    text: str,
    reply_markup: dict[str, object] | None = None,
) -> str:
    payload: dict[str, object] = {"chat_id": chat_id, "text": text}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    body = _call_telegram("sendMessage", payload)
    result = body.get("result")
    message_id = result.get("message_id") if isinstance(result, dict) else None
    if isinstance(message_id, bool) or not isinstance(message_id, int):
        raise TelegramDeliveryError("Telegram returned no message ID")
    return str(message_id)


def answer_callback_query(callback_query_id: str, text: str) -> None:
    _call_telegram(
        "answerCallbackQuery",
        {"callback_query_id": callback_query_id, "text": text},
    )


def remove_inline_keyboard(chat_id: str, message_id: int) -> None:
    _call_telegram(
        "editMessageReplyMarkup",
        {
            "chat_id": chat_id,
            "message_id": message_id,
            "reply_markup": {"inline_keyboard": []},
        },
    )