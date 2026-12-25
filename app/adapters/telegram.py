import httpx

from app.core.config import get_settings


class TelegramDeliveryError(RuntimeError):
    pass


def send_message(chat_id: str, text: str) -> str:
    token = get_settings().telegram_bot_token
    if token is None:
        raise TelegramDeliveryError("Telegram bot token is not configured")

    try:
        response = httpx.post(
            f"https://api.telegram.org/bot{token.get_secret_value()}/sendMessage",
            json={"chat_id": chat_id, "text": text},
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

    result = body.get("result")
    message_id = result.get("message_id") if isinstance(result, dict) else None
    if isinstance(message_id, bool) or not isinstance(message_id, int):
        raise TelegramDeliveryError("Telegram returned no message ID")
    return str(message_id)