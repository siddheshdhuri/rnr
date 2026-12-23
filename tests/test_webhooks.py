import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import SecretStr
from redis import Redis

from app.db.session import _database_connect_args, _database_url
from app.main import app
from app.queue import _redis_connection_options
from app.worker import _telegram_identity


class TelegramWebhookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app)
        self.settings = SimpleNamespace(telegram_webhook_secret=SecretStr("test-secret"))

    def test_rejects_invalid_secret_without_accepting_event(self) -> None:
        with (
            patch("app.api.webhooks.get_settings", return_value=self.settings),
            patch("app.api.webhooks._accept_update") as accept_update,
        ):
            response = self.client.post(
                "/webhooks/telegram",
                json={"update_id": 1},
                headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
            )

        self.assertEqual(response.status_code, 401)
        accept_update.assert_not_called()

    def test_rejects_update_without_integer_id(self) -> None:
        with patch("app.api.webhooks.get_settings", return_value=self.settings):
            response = self.client.post(
                "/webhooks/telegram",
                json={"update_id": "1"},
                headers={"X-Telegram-Bot-Api-Secret-Token": "test-secret"},
            )

        self.assertEqual(response.status_code, 400)

    def test_rejects_negative_update_id(self) -> None:
        with patch("app.api.webhooks.get_settings", return_value=self.settings):
            response = self.client.post(
                "/webhooks/telegram",
                json={"update_id": -1},
                headers={"X-Telegram-Bot-Api-Secret-Token": "test-secret"},
            )

        self.assertEqual(response.status_code, 400)

    def test_acknowledges_valid_update_after_acceptance(self) -> None:
        payload = {"update_id": 42, "message": {"text": "not logged"}}
        with (
            patch("app.api.webhooks.get_settings", return_value=self.settings),
            patch("app.api.webhooks._accept_update") as accept_update,
        ):
            response = self.client.post(
                "/webhooks/telegram",
                json=payload,
                headers={"X-Telegram-Bot-Api-Secret-Token": "test-secret"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True})
        accept_update.assert_called_once_with("42", payload)

    def test_liveness_does_not_depend_on_external_services(self) -> None:
        response = self.client.get("/health/live")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    def test_readiness_fails_when_managed_services_are_not_configured(self) -> None:
        settings = SimpleNamespace(database_url=None, redis_url=None)
        with patch("app.main.get_settings", return_value=settings):
            response = self.client.get("/health/ready")

        self.assertEqual(response.status_code, 503)

    def test_extracts_telegram_identity_without_logging_message_content(self) -> None:
        identity = _telegram_identity(
            {"message": {"from": {"id": 123}, "chat": {"id": 456}, "text": "private"}}
        )

        self.assertEqual(identity, ("123", "456"))

    def test_database_url_uses_postgresql_and_rejects_sqlite(self) -> None:
        postgres_settings = SimpleNamespace(
            database_url="postgres://user:password@db.example:5432/rnr"
        )
        with patch("app.db.session.get_settings", return_value=postgres_settings):
            self.assertEqual(
                _database_url(),
                "postgresql+psycopg://user:password@db.example:5432/rnr",
            )

        sqlite_settings = SimpleNamespace(database_url="sqlite:///local.db")
        with patch("app.db.session.get_settings", return_value=sqlite_settings):
            with self.assertRaisesRegex(RuntimeError, "must use PostgreSQL"):
                _database_url()

    def test_database_uses_full_tls_verification_and_ca_file(self) -> None:
        settings = SimpleNamespace(
            database_sslmode="verify-full",
            database_sslrootcert="certs/do-ca.crt",
        )
        with patch("app.db.session.get_settings", return_value=settings):
            self.assertEqual(
                _database_connect_args(),
                {
                    "connect_timeout": 5,
                    "sslmode": "verify-full",
                    "sslrootcert": "certs/do-ca.crt",
                },
            )

    def test_valkey_url_requires_tls_certificate_verification(self) -> None:
        url = "rediss://default:placeholder@valkey.example:25061/0"
        options = _redis_connection_options(url)
        connection = Redis.from_url(url, **options).connection_pool.connection_kwargs

        self.assertEqual(connection["ssl_cert_reqs"], "required")
        self.assertTrue(connection["ssl_check_hostname"])

    def test_rejects_unknown_redis_url_scheme(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "must use redis:// or rediss://"):
            _redis_connection_options("http://cache.example")

    def test_rejects_valkey_tls_downgrade_parameters(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "must not disable TLS"):
            _redis_connection_options(
                "rediss://default:placeholder@valkey.example:25061/0?ssl_cert_reqs=none"
            )


if __name__ == "__main__":
    unittest.main()
