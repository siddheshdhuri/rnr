import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.core.cardio import parse_cardio
from app.db.models import (
    AgentJob, Base, CardioActivity, CardioDraft, InboundEvent, OutboxMessage, UserProfile,
)
from app.worker import process_inbound_event


class CardioTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.counter = 0
        for item in (
            patch("app.worker.get_session_factory", return_value=self.sessions),
            patch("app.worker.get_redis_connection", return_value=SimpleNamespace(incr=Mock())),
            patch("app.worker.send_message", return_value="1"),
            patch("app.worker.answer_callback_query"),
            patch("app.worker.remove_inline_keyboard"),
        ):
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

    def callback(self, action: str, target: object, user: int = 42, chat_type: str = "private") -> None:
        self.dispatch({"callback_query": {
            "id": f"callback-{self.counter}", "from": {"id": user},
            "message": {"message_id": 5, "chat": {"id": user, "type": chat_type}},
            "data": f"cardio:{action}:{target}",
        }})

    def last_text(self) -> str:
        with self.sessions() as session:
            messages = list(session.scalars(select(OutboxMessage).order_by(OutboxMessage.created_at)))
            return str([m.payload["text"] for m in messages if m.payload.get("action") == "send_message"][-1])

    def draft_id(self):
        with self.sessions() as session:
            return session.scalar(select(CardioDraft.id))

    def test_preview_confirmation_is_private_and_idempotent(self) -> None:
        self.send("/cardio treadmill 20 min 2 km", chat_type="group")
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count(CardioDraft.id))), 0)
        self.send("/cardio treadmill 20 min 2 km")
        self.assertIn("Review cardio", self.last_text())
        draft_id = self.draft_id()
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count(CardioActivity.id))), 0)
        self.callback("save", draft_id, chat_type="group")
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count(CardioActivity.id))), 0)
        self.callback("save", draft_id)
        self.callback("save", draft_id)
        with self.sessions() as session:
            item = session.scalar(select(CardioActivity))
            self.assertEqual((item.activity, item.duration_minutes, item.distance, item.distance_unit),
                             ("treadmill", 20, 2.0, "km"))
            self.assertIsNone(item.occurred_at)
            self.assertEqual(session.scalar(select(func.count(CardioActivity.id))), 1)

    def test_edit_cancel_confirm_preserves_or_clears_recorded_time(self) -> None:
        self.send("/cardio cross trainer 30 min @2020-01-02T03:04")
        self.callback("save", self.draft_id())
        with self.sessions() as session:
            item = session.scalar(select(CardioActivity))
            item_id = item.id
            self.assertEqual(item.occurred_at, datetime(2020, 1, 2, 3, 4))
        self.send(f"/editcardio {item_id} walking 40 min 0 mi")
        self.callback("cancel", self.draft_id())
        with self.sessions() as session:
            self.assertEqual(session.get(CardioActivity, item_id).activity, "cross trainer")
        self.send(f"/editcardio {item_id} walking 40 min 0 mi")
        self.callback("save", self.draft_id())
        with self.sessions() as session:
            item = session.get(CardioActivity, item_id)
            self.assertEqual((item.activity, item.duration_minutes, item.distance, item.distance_unit),
                             ("walking", 40, 0.0, "mi"))
            self.assertEqual(item.occurred_at, datetime(2020, 1, 2, 3, 4))
        self.send(f"/editcardio {item_id} walking 40 min @saved")
        self.callback("save", self.draft_id())
        with self.sessions() as session:
            item = session.get(CardioActivity, item_id)
            self.assertIsNone(item.occurred_at)
            self.assertIsNone(item.distance)
            self.assertIsNone(item.distance_unit)

    def test_invalid_input_never_replaces_preview(self) -> None:
        self.send("/cardio run 20 min")
        draft_id = self.draft_id()
        for entry in ("run 0 min", "run 1441 min", "run 5 min -2 km",
                      "run 5 min 2 miles", "run 5 min 10001 km",
                      "run 5 min @2099-01-01T10:00", "run 5 min @bad",
                      "run 20 min 3 km 5 min"):
            with self.subTest(entry=entry):
                self.send(f"/cardio {entry}")
                self.assertEqual(self.draft_id(), draft_id)
                self.assertIn("Use /cardio", self.last_text())
        self.assertEqual(parse_cardio("stair master 25m").activity, "stair master")

    def test_distance_units_reject_unicode_case_equivalents(self) -> None:
        self.send("/cardio caf\u00e9 walk 20 min 2 KM")
        draft_id = self.draft_id()
        with self.sessions() as session:
            draft = session.get(CardioDraft, draft_id)
            self.assertEqual((draft.activity, draft.distance_unit), ("caf\u00e9 walk", "km"))
        for unit in ("M\u0130", "m\u0131", "\u212aM"):
            with self.subTest(unit=unit):
                self.send(f"/cardio walk 20 min 2 {unit}")
                self.assertIn("Use /cardio", self.last_text())
                self.assertEqual(self.draft_id(), draft_id)
        self.assertEqual(parse_cardio("walk 20 min 2 MI").distance_unit, "mi")

    def test_timezone_requires_offset_for_ambiguous_time(self) -> None:
        with self.sessions.begin() as session:
            session.scalar(select(UserProfile)).timezone = "America/New_York"
        self.send("/cardio run 20 min @2020-11-01T01:30")
        self.assertIn("ambiguous", self.last_text())
        self.assertIsNone(self.draft_id())
        self.send("/cardio run 20 min @2020-11-01T01:30-04:00")
        self.callback("save", self.draft_id())
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(CardioActivity)).occurred_at, datetime(2020, 11, 1, 5, 30))

    def test_database_rejects_inconsistent_measurements(self) -> None:
        with self.sessions() as session:
            user_id = session.scalar(select(UserProfile.id))
        for duration, distance, unit in ((0, None, None), (20, 1, None), (20, None, "km"), (20, -1, "km")):
            with self.subTest(duration=duration, distance=distance, unit=unit):
                with self.assertRaises(IntegrityError):
                    with self.sessions.begin() as session:
                        session.add(CardioActivity(
                            user_id=user_id, activity="walk", duration_minutes=duration,
                            distance=distance, distance_unit=unit,
                        ))

    def test_expired_preview_and_foreign_user_actions(self) -> None:
        self.send("/cardio run 20 min")
        draft_id = self.draft_id()
        self.send("/start", user=43)
        self.callback("save", draft_id, user=43)
        with self.sessions.begin() as session:
            self.assertEqual(session.scalar(select(func.count(CardioActivity.id))), 0)
            session.get(CardioDraft, draft_id).expires_at = datetime.now(UTC) - timedelta(seconds=1)
        self.callback("save", draft_id)
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count(CardioActivity.id))), 0)
            self.assertIsNone(session.get(CardioDraft, draft_id))

    def test_replaced_preview_cannot_save_stale_values(self) -> None:
        self.send("/cardio treadmill 20 min 2 km")
        previous_id = self.draft_id()
        self.send("/cardio walking 30 min")
        current_id = self.draft_id()
        self.assertNotEqual(previous_id, current_id)
        self.callback("save", previous_id)
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count(CardioActivity.id))), 0)
        self.callback("save", current_id)
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(CardioActivity)).activity, "walking")

    def test_delete_requires_confirmation_and_is_user_scoped(self) -> None:
        self.send("/cardio stair master 12 min")
        self.callback("save", self.draft_id())
        with self.sessions() as session:
            item_id = session.scalar(select(CardioActivity.id))
        self.send("/start", user=43)
        self.send(f"/editcardio {item_id} run 30 min", user=43)
        self.assertIn("not available", self.last_text())
        self.callback("remove", item_id, user=43)
        self.callback("delete", item_id)
        self.assertIn("cannot be undone", self.last_text())
        self.callback("keep", item_id)
        with self.sessions() as session:
            self.assertIsNotNone(session.get(CardioActivity, item_id))
        self.callback("delete", item_id)
        self.callback("remove", item_id)
        with self.sessions() as session:
            self.assertIsNone(session.get(CardioActivity, item_id))

    def test_history_pagination_and_missing_distance(self) -> None:
        with self.sessions.begin() as session:
            user_id = session.scalar(select(UserProfile.id))
            for days in range(6):
                session.add(CardioActivity(
                    user_id=user_id, activity="walk", duration_minutes=20,
                    occurred_at=datetime.now(UTC) - timedelta(days=days + 1),
                ))
        self.send("/cardios")
        self.assertIn("distance: not recorded", self.last_text())
        self.assertIn("/cardios 2", self.last_text())
        self.send("/cardios 2")
        self.assertIn("/cardios 1", self.last_text())


if __name__ == "__main__":
    unittest.main()
