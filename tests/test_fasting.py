import unittest
from datetime import UTC, datetime, timedelta
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.core.fasting import parse_fast_time
from app.db.models import AgentJob, Base, FastingLog, InboundEvent, OutboxMessage, UserProfile
from app.worker import process_inbound_event


class FastingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.counter = 0
        self.patches = [
            patch("app.worker.get_session_factory", return_value=self.sessions),
            patch("app.worker.get_redis_connection", return_value=SimpleNamespace(incr=Mock())),
            patch("app.worker.send_message", return_value="1"),
            patch("app.worker.answer_callback_query"),
            patch("app.worker.remove_inline_keyboard"),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        self.addCleanup(self.engine.dispose)
        self.send("/start")

    def dispatch(self, payload: dict[str, object]) -> None:
        self.counter += 1
        with self.sessions.begin() as session:
            event = InboundEvent(
                provider="telegram", provider_event_id=str(self.counter),
                payload=payload, delivery_attempts=1,
            )
            session.add(event)
            session.flush()
            job = AgentJob(inbound_event_id=event.id, status="queued", attempt_count=0)
            session.add(job)
            session.flush()
            job_id = str(job.id)
        process_inbound_event(job_id)

    def send(self, text: str, user: int = 42, chat_type: str = "private") -> None:
        self.dispatch({"message": {
            "from": {"id": user}, "chat": {"id": user, "type": chat_type}, "text": text,
        }})

    def callback(self, data: str, user: int = 42) -> None:
        self.dispatch({"callback_query": {
            "id": f"callback-{self.counter}", "from": {"id": user},
            "message": {"message_id": 5, "chat": {"id": user, "type": "private"}},
            "data": data,
        }})

    def last_text(self) -> str:
        with self.sessions() as session:
            messages = list(session.scalars(select(OutboxMessage).order_by(OutboxMessage.created_at)))
            return str([m.payload["text"] for m in messages if m.payload.get("action") == "send_message"][-1])

    def test_start_end_duplicate_and_privacy(self) -> None:
        self.send("/startfast", chat_type="group")
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count(FastingLog.id))), 0)
        self.send("/startfast")
        self.send("/startfast")
        self.assertIn("already have an active fast", self.last_text())
        self.send("/endfast")
        self.assertIn("Fast ended", self.last_text())
        self.send("/endfast")
        self.assertIn("no active fast", self.last_text())
        with self.sessions() as session:
            fast = session.scalar(select(FastingLog))
            self.assertIsNotNone(fast)
            self.assertIsNotNone(fast.ended_at)
            self.assertEqual(session.scalar(select(func.count(FastingLog.id))), 1)

    def test_optional_goal_is_private_validated_and_cleared_on_end(self) -> None:
        self.send("/startfast 16", chat_type="group")
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count(FastingLog.id))), 0)
        self.send("/fastgoal 16")
        self.assertIn("no active fast", self.last_text())
        self.send("/startfast 16")
        self.assertIn("Goal: 16h", self.last_text())
        self.send("/fastgoal 18", chat_type="group")
        with self.sessions() as session:
            fast = session.scalar(select(FastingLog))
            self.assertEqual(fast.goal_hours, 16)
        self.send("/fasts")
        self.assertIn("Goal: 16h", self.last_text())
        for invalid in ("0", "169", "-1", "16.5", "999999999999999999999999", "１６"):
            with self.subTest(invalid=invalid):
                self.send(f"/fastgoal {invalid}")
                self.assertIn("whole number", self.last_text())
                with self.sessions() as session:
                    self.assertEqual(session.scalar(select(FastingLog)).goal_hours, 16)
        self.send("/fastgoal clear")
        with self.sessions() as session:
            self.assertIsNone(session.scalar(select(FastingLog)).goal_hours)
        self.send("/fastgoal 18")
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(FastingLog)).goal_hours, 18)
        self.send("/start", user=43)
        self.send("/startfast 1", user=43)
        self.send("/fastgoal 168", user=43)
        with self.sessions() as session:
            goals = list(session.scalars(select(FastingLog.goal_hours).order_by(FastingLog.goal_hours)))
            self.assertEqual(goals, [18, 168])
        self.send("/endfast", user=43)
        self.send("/endfast")
        with self.sessions() as session:
            for fast in session.scalars(select(FastingLog)):
                self.assertIsNotNone(fast.ended_at)
                self.assertIsNone(fast.goal_hours)
        self.send("/startfast")
        with self.sessions() as session:
            active = session.scalar(select(FastingLog).where(FastingLog.ended_at.is_(None)))
            self.assertIsNone(active.goal_hours)

    def test_invalid_start_goal_does_not_start_a_fast(self) -> None:
        for command in ("/startfast 0", "/startfast 16.5", "/startfast clear"):
            with self.subTest(command=command):
                self.send(command)
                with self.sessions() as session:
                    self.assertEqual(session.scalar(select(func.count(FastingLog.id))), 0)

    def test_fasting_goal_migration_preserves_existing_fasts(self) -> None:
        self.send("/startfast")
        migration = import_module("migrations.versions.0014_fasting_goal")
        with self.engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                migration.downgrade()
                migration.upgrade()
            self.assertTrue(any(column["name"] == "goal_hours" for column in inspect(connection).get_columns("fasting_logs")))
            self.assertEqual(connection.exec_driver_sql("SELECT count(*) FROM fasting_logs WHERE goal_hours IS NULL").scalar_one(), 1)

    def test_edit_completed_and_active_times_and_reject_invalid(self) -> None:
        self.send("/startfast")
        with self.sessions() as session:
            fast = session.scalar(select(FastingLog))
            fast_id = fast.id
        self.send(f"/editfast {fast_id} 2026-03-08T01:30")
        with self.sessions() as session:
            fast = session.get(FastingLog, fast_id)
            self.assertEqual(fast.started_at, datetime(2026, 3, 8, 1, 30))
        self.send(f"/editfast {fast_id} 2099-01-01T00:00")
        self.assertIn("future", self.last_text())
        self.send("/endfast")
        self.send(f"/editfast {fast_id} 2026-03-08T02:00 2026-03-08T01:00")
        self.assertIn("end must not be before", self.last_text())
        self.send(f"/editfast {fast_id} 2026-03-08T01:00 2026-03-08T03:00")
        self.assertIn("updated", self.last_text())
        with self.sessions() as session:
            fast = session.get(FastingLog, fast_id)
            self.assertEqual(fast.started_at, datetime(2026, 3, 8, 1))
            self.assertEqual(fast.ended_at, datetime(2026, 3, 8, 3))

    def test_delete_requires_confirmation_and_is_user_scoped(self) -> None:
        self.send("/startfast")
        with self.sessions() as session:
            fast_id = session.scalar(select(FastingLog)).id
        self.send("/start", user=43)
        self.callback(f"fast:confirm:{fast_id}", user=43)
        with self.sessions() as session:
            self.assertIsNotNone(session.get(FastingLog, fast_id))
        self.send("/fasts")
        self.assertIn(str(fast_id), self.last_text())
        self.callback(f"fast:delete:{fast_id}")
        self.assertIn("cannot be undone", self.last_text())
        with self.sessions() as session:
            self.assertIsNotNone(session.get(FastingLog, fast_id))
        self.callback(f"fast:cancel:{fast_id}")
        with self.sessions() as session:
            self.assertIsNotNone(session.get(FastingLog, fast_id))
        self.callback(f"fast:confirm:{fast_id}")
        with self.sessions() as session:
            self.assertIsNone(session.get(FastingLog, fast_id))

    def test_database_enforces_one_active_fast(self) -> None:
        self.send("/startfast")
        with self.sessions() as session:
            user_id = session.scalar(select(UserProfile.id))
        with self.assertRaises(IntegrityError):
            with self.sessions.begin() as session:
                session.add(FastingLog(user_id=user_id, started_at=datetime.now(UTC)))

    def test_active_index_migration_preserves_existing_data(self) -> None:
        self.send("/startfast")
        migration = import_module("migrations.versions.0013_fasting_active")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DROP INDEX uq_fasting_logs_active_user")
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
            indexes = inspect(connection).get_indexes("fasting_logs")
            self.assertTrue(any(index["name"] == "uq_fasting_logs_active_user" and index["unique"] for index in indexes))
            self.assertEqual(connection.execute(select(func.count(FastingLog.id))).scalar_one(), 1)
            with Operations.context(MigrationContext.configure(connection)):
                migration.downgrade()
            self.assertFalse(any(index["name"] == "uq_fasting_logs_active_user" for index in inspect(connection).get_indexes("fasting_logs")))

    def test_fast_list_reaches_older_records(self) -> None:
        with self.sessions.begin() as session:
            user_id = session.scalar(select(UserProfile.id))
            for days in range(6):
                start = datetime.now(UTC) - timedelta(days=days + 1)
                session.add(FastingLog(user_id=user_id, started_at=start, ended_at=start + timedelta(hours=1)))
        self.send("/fasts")
        self.assertIn("/fasts 2", self.last_text())
        self.send("/fasts 2")
        self.assertIn("Newer fasts: /fasts 1", self.last_text())

    def test_daylight_saving_times_require_offset_when_ambiguous(self) -> None:
        zone = ZoneInfo("America/New_York")
        with self.assertRaises(ValueError):
            parse_fast_time("2026-03-08T02:30", zone)
        with self.assertRaises(ValueError):
            parse_fast_time("2026-03-08T02:30-05:00", zone)
        with self.assertRaises(ValueError):
            parse_fast_time("2026-11-01T01:30", zone)
        self.assertEqual(
            parse_fast_time("2026-11-01T01:30-04:00", zone),
            datetime(2026, 11, 1, 5, 30, tzinfo=UTC),
        )
        with self.assertRaises(ValueError):
            parse_fast_time("2026-03-08", zone)
