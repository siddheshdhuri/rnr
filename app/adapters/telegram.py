import logging
import re

import httpx

from app.core.config import get_settings


class TelegramDeliveryError(RuntimeError):
    pass


MAX_PHOTO_BYTES = 5 * 1024 * 1024


class _TelegramURLFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = re.sub(
            r"(https://api\.telegram\.org/(?:file/)?bot)[^/\s]+",
            r"\1[redacted]",
            message,
        )
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


logging.getLogger("httpx").addFilter(_TelegramURLFilter())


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


def download_photo(file_id: str) -> tuple[bytes, str]:
    token = get_settings().telegram_bot_token
    if token is None:
        raise TelegramDeliveryError("Telegram bot token is not configured")
    body = _call_telegram("getFile", {"file_id": file_id})
    result = body.get("result")
    if not isinstance(result, dict):
        raise TelegramDeliveryError("Telegram returned invalid photo information")
    file_path = result.get("file_path")
    file_size = result.get("file_size")
    if (
        not isinstance(file_path, str)
        or not re.fullmatch(r"[A-Za-z0-9_./-]+", file_path)
        or file_path.startswith("/")
        or any(part in ("", ".", "..") for part in file_path.split("/"))
        or (
            file_size is not None
            and (
                isinstance(file_size, bool)
                or not isinstance(file_size, int)
                or not 0 <= file_size <= MAX_PHOTO_BYTES
            )
        )
    ):
        raise TelegramDeliveryError("Telegram photo is invalid or too large")

    data = bytearray()
    try:
        with httpx.stream(
            "GET",
            f"https://api.telegram.org/file/bot{token.get_secret_value()}/{file_path}",
            timeout=30,
            follow_redirects=False,
        ) as response:
            response.raise_for_status()
            for chunk in response.iter_bytes():
                if len(data) + len(chunk) > MAX_PHOTO_BYTES:
                    raise TelegramDeliveryError("Telegram photo is too large")
                data.extend(chunk)
    except httpx.HTTPError:
        raise TelegramDeliveryError("Telegram photo download failed") from None

    content = bytes(data)
    if content.startswith(b"\xff\xd8\xff"):
        mime_type = "image/jpeg"
    elif content.startswith(b"\x89PNG\r\n\x1a\n"):
        mime_type = "image/png"
    elif content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        mime_type = "image/webp"
    else:
        raise TelegramDeliveryError("Telegram photo format is not supported")
    return content, mime_type