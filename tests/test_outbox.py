import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.adapters.telegram import TelegramDeliveryError
from app.db.models import AgentJob, Base, InboundEvent, OutboxMessage
from app.worker import (
    _deliver_pending_outbox_messages,
    _telegram_message_reply,
    process_inbound_event,
)


class TelegramReplyTests(unittest.TestCase):
    def test_builds_start_help_and_fallback_replies(self) -> None:
        cases = (
            ("/start@rnr_test_bot", "Welcome to RNR!"),
            ("/help", "RNR is online"),
            ("hello", "I received your message"),
            (None, "I received your message"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                reply = _telegram_message_reply(
                    {"message": {"chat": {"id": 123}, "text": text}}
                )
                self.assertIsNotNone(reply)
                self.assertEqual(reply[0], "123")
                self.assertIn(expected, reply[1])


class OutboxDeliveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.session_factory = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.redis = SimpleNamespace(incr=Mock())
        self.session_factory_patch = patch(
            "app.worker.get_session_factory", return_value=self.session_factory
        )
        self.redis_patch = patch("app.worker.get_redis_connection", return_value=self.redis)
        self.session_factory_patch.start()
        self.redis_patch.start()

    def tearDown(self) -> None:
        self.redis_patch.stop()
        self.session_factory_patch.stop()
        Base.metadata.drop_all(self.engine)
        self.engine.dispose()

    def _create_inbound_job(self, payload: dict[str, object]) -> str:
        with self.session_factory() as session:
            with session.begin():
                event = InboundEvent(
                    provider="telegram",
                    provider_event_id="123",
                    payload=payload,
                    delivery_attempts=1,
                )
                session.add(event)
                session.flush()
                job = AgentJob(inbound_event_id=event.id, status="queued", attempt_count=0)
                session.add(job)
                session.flush()
                return str(job.id)

    def _outbox_messages(self) -> list[OutboxMessage]:
        with self.session_factory() as session:
            return list(session.scalars(select(OutboxMessage)).all())

    def test_processing_inbound_message_persists_and_delivers_outbox_reply(self) -> None:
        job_id = self._create_inbound_job(
            {
                "update_id": 123,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789},
                    "text": "/start",
                },
            }
        )
        with patch("app.worker.send_message", return_value="42") as send_message:
            process_inbound_event(job_id)

        messages = self._outbox_messages()
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].status, "sent")
        self.assertEqual(messages[0].provider_message_id, "42")
        self.assertEqual(messages[0].payload["chat_id"], "789")
        self.assertIn("Welcome to RNR!", messages[0].payload["text"])
        send_message.assert_called_once()

    def test_failed_send_is_persisted_and_retried_when_due(self) -> None:
        job_id = self._create_inbound_job(
            {
                "update_id": 123,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789},
                    "text": "hello",
                },
            }
        )
        with patch(
            "app.worker.send_message",
            side_effect=[TelegramDeliveryError("Telegram request failed"), "43"],
        ) as send_message:
            process_inbound_event(job_id)
            pending = self._outbox_messages()[0]
            self.assertEqual(pending.status, "pending")
            self.assertEqual(pending.attempt_count, 1)
            self.assertIsNotNone(pending.next_attempt_at)

            with self.session_factory() as session:
                with session.begin():
                    message = session.get(OutboxMessage, pending.id)
                    message.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)

            _deliver_pending_outbox_messages()

        retried = self._outbox_messages()[0]
        self.assertEqual(retried.status, "sent")
        self.assertEqual(retried.attempt_count, 2)
        self.assertEqual(retried.provider_message_id, "43")
        self.assertEqual(send_message.call_count, 2)

    def test_reprocessing_completed_inbound_job_does_not_duplicate_reply(self) -> None:
        job_id = self._create_inbound_job(
            {
                "update_id": 123,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789},
                    "text": "/help",
                },
            }
        )
        with patch("app.worker.send_message", return_value="44"):
            process_inbound_event(job_id)
            process_inbound_event(job_id)

        self.assertEqual(len(self._outbox_messages()), 1)


if __name__ == "__main__":
    unittest.main()
