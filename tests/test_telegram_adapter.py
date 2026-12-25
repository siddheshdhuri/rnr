import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from pydantic import SecretStr

from app.adapters.telegram import (
    TelegramDeliveryError,
    answer_callback_query,
    remove_inline_keyboard,
    send_message,
)


class TelegramAdapterTests(unittest.TestCase):
    def test_sends_message_and_returns_provider_message_id(self) -> None:
        response = httpx.Response(
            200,
            json={"ok": True, "result": {"message_id": 321}},
        )
        settings = SimpleNamespace(telegram_bot_token=SecretStr("test-token"))
        keyboard = {"inline_keyboard": [[{"text": "Confirm", "callback_data": "workout:confirm:1"}]]}
        with (
            patch("app.adapters.telegram.get_settings", return_value=settings),
            patch("app.adapters.telegram.httpx.post", return_value=response) as post,
        ):
            message_id = send_message("123", "Hello", keyboard)

        self.assertEqual(message_id, "321")
        self.assertEqual(
            post.call_args.kwargs["json"],
            {"chat_id": "123", "text": "Hello", "reply_markup": keyboard},
        )

    def test_callback_helpers_call_the_expected_telegram_methods(self) -> None:
        response = httpx.Response(200, json={"ok": True, "result": True})
        settings = SimpleNamespace(telegram_bot_token=SecretStr("test-token"))
        with (
            patch("app.adapters.telegram.get_settings", return_value=settings),
            patch("app.adapters.telegram.httpx.post", return_value=response) as post,
        ):
            answer_callback_query("callback-id", "Saved")
            remove_inline_keyboard("123", 321)

        self.assertTrue(post.call_args_list[0].args[0].endswith("/answerCallbackQuery"))
        self.assertEqual(
            post.call_args_list[0].kwargs["json"],
            {"callback_query_id": "callback-id", "text": "Saved"},
        )
        self.assertTrue(post.call_args_list[1].args[0].endswith("/editMessageReplyMarkup"))
        self.assertEqual(
            post.call_args_list[1].kwargs["json"],
            {
                "chat_id": "123",
                "message_id": 321,
                "reply_markup": {"inline_keyboard": []},
            },
        )

    def test_transport_error_does_not_expose_bot_token(self) -> None:
        token = "private-test-token"
        settings = SimpleNamespace(telegram_bot_token=SecretStr(token))
        with (
            patch("app.adapters.telegram.get_settings", return_value=settings),
            patch(
                "app.adapters.telegram.httpx.post",
                side_effect=httpx.ConnectError(f"request to bot{token} failed"),
            ),
        ):
            with self.assertRaises(TelegramDeliveryError) as raised:
                send_message("123", "Hello")

        self.assertNotIn(token, str(raised.exception))


if __name__ == "__main__":
    unittest.main()
