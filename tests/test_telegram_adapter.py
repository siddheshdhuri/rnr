import logging
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
from pydantic import SecretStr

from app.adapters.telegram import (
    TelegramDeliveryError,
    answer_callback_query,
    download_photo,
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

    def test_downloads_photo_with_bounded_stream_and_detects_format(self) -> None:
        settings = SimpleNamespace(telegram_bot_token=SecretStr("test-token"))
        response = MagicMock()
        response.iter_bytes.return_value = iter([b"\xff\xd8\xfftest"])
        stream = MagicMock()
        stream.__enter__.return_value = response
        with (
            patch("app.adapters.telegram.get_settings", return_value=settings),
            patch(
                "app.adapters.telegram._call_telegram",
                return_value={"result": {"file_path": "photos/file_1.jpg", "file_size": 7}},
            ) as get_file,
            patch("app.adapters.telegram.httpx.stream", return_value=stream) as get,
        ):
            image, mime_type = download_photo("telegram-file-id")
        self.assertEqual(image, b"\xff\xd8\xfftest")
        self.assertEqual(mime_type, "image/jpeg")
        get_file.assert_called_once_with("getFile", {"file_id": "telegram-file-id"})
        self.assertFalse(get.call_args.kwargs["follow_redirects"])

    def test_rejects_invalid_paths_oversized_and_unsupported_photos(self) -> None:
        settings = SimpleNamespace(telegram_bot_token=SecretStr("test-token"))
        for result in (
            {"file_path": "../secret"},
            {"file_path": "photos/file.jpg", "file_size": 6 * 1024 * 1024},
        ):
            with (
                self.subTest(result=result),
                patch("app.adapters.telegram.get_settings", return_value=settings),
                patch("app.adapters.telegram._call_telegram", return_value={"result": result}),
                patch("app.adapters.telegram.httpx.stream") as get,
                self.assertRaises(TelegramDeliveryError),
            ):
                download_photo("id")
            get.assert_not_called()

        response = MagicMock()
        response.iter_bytes.return_value = iter([b"not an image"])
        stream = MagicMock()
        stream.__enter__.return_value = response
        with (
            patch("app.adapters.telegram.get_settings", return_value=settings),
            patch(
                "app.adapters.telegram._call_telegram",
                return_value={"result": {"file_path": "photos/file.jpg"}},
            ),
            patch("app.adapters.telegram.httpx.stream", return_value=stream),
            self.assertRaises(TelegramDeliveryError),
        ):
            download_photo("id")

    def test_photo_stream_size_is_bounded_even_without_file_size(self) -> None:
        settings = SimpleNamespace(telegram_bot_token=SecretStr("test-token"))
        response = MagicMock()
        response.iter_bytes.return_value = iter([b"x" * (5 * 1024 * 1024 + 1)])
        stream = MagicMock()
        stream.__enter__.return_value = response
        with (
            patch("app.adapters.telegram.get_settings", return_value=settings),
            patch(
                "app.adapters.telegram._call_telegram",
                return_value={"result": {"file_path": "photos/file.jpg"}},
            ),
            patch("app.adapters.telegram.httpx.stream", return_value=stream),
            self.assertRaisesRegex(TelegramDeliveryError, "too large"),
        ):
            download_photo("id")

    def test_httpx_request_logs_redact_telegram_bot_tokens(self) -> None:
        logger = logging.getLogger("httpx")
        with self.assertLogs("httpx", level="INFO") as captured:
            logger.info(
                'HTTP Request: %s %s "%s"',
                "GET",
                "https://api.telegram.org/file/botprivate-token/photos/file.jpg",
                "200 OK",
            )
        self.assertNotIn("private-token", captured.output[0])
        self.assertIn("bot[redacted]/photos/file.jpg", captured.output[0])


if __name__ == "__main__":
    unittest.main()
