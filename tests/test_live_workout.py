import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.core.workout import WorkoutExtraction, WorkoutSetBatch
from app.db.models import (
    ActiveWorkoutSession,
    AgentJob,
    Base,
    ChannelUserLink,
    InboundEvent,
    OutboxMessage,
    WorkoutDraft,
    WorkoutSession,
    WorkoutSet,
)
from app.worker import process_inbound_event


class LiveWorkoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.session_factory = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.session_factory_patch = patch(
            "app.worker.get_session_factory", return_value=self.session_factory
        )
        self.redis_patch = patch(
            "app.worker.get_redis_connection",
            return_value=SimpleNamespace(incr=Mock()),
        )
        self.session_factory_patch.start()
        self.redis_patch.start()
        self._send_message("/start", "100")

    def tearDown(self) -> None:
        self.redis_patch.stop()
        self.session_factory_patch.stop()
        Base.metadata.drop_all(self.engine)
        self.engine.dispose()

    def _create_job(self, payload: dict[str, object], event_id: str) -> str:
        with self.session_factory() as session, session.begin():
            event = InboundEvent(
                provider="telegram",
                provider_event_id=event_id,
                payload=payload,
                delivery_attempts=1,
            )
            session.add(event)
            session.flush()
            job = AgentJob(inbound_event_id=event.id, status="queued", attempt_count=0)
            session.add(job)
            session.flush()
            return str(job.id)

    def _payload(self, text: str) -> dict[str, object]:
        return {
            "message": {
                "from": {"id": 456},
                "chat": {"id": 789, "type": "private"},
                "text": text,
            }
        }

    def _send_message(self, text: str, event_id: str) -> None:
        job_id = self._create_job(self._payload(text), event_id)
        with patch("app.worker.send_message", return_value=event_id):
            process_inbound_event(job_id)

    def _callback(self, data: str, event_id: str) -> None:
        job_id = self._create_job(
            {
                "callback_query": {
                    "id": f"callback-{event_id}",
                    "from": {"id": 456},
                    "message": {
                        "message_id": 88,
                        "chat": {"id": 789, "type": "private"},
                    },
                    "data": data,
                }
            },
            event_id,
        )
        with (
            patch("app.worker.answer_callback_query"),
            patch("app.worker.remove_inline_keyboard"),
            patch("app.worker.send_message", return_value=event_id),
        ):
            process_inbound_event(job_id)

    def _user_id(self) -> UUID:
        with self.session_factory() as session:
            link = session.scalar(
                select(ChannelUserLink).where(
                    ChannelUserLink.provider_user_id == "456",
                    ChannelUserLink.provider_chat_id == "789",
                )
            )
            assert link is not None
            return link.user_id

    def _entry(
        self, exercise: str, reps: int, weight: float, weight_unit: str = "kg"
    ) -> WorkoutSetBatch:
        return WorkoutSetBatch.model_validate(
            {
                "status": "sets",
                "entries": [
                    {
                        "exercise": exercise,
                        "set": {
                            "reps": reps,
                            "weight": weight,
                            "weight_unit": weight_unit,
                        },
                    }
                ],
            }
        )

    def test_logs_contextual_sets_then_confirms_entire_session(self) -> None:
        self._send_message("/startworkout", "101")
        with self.session_factory() as session:
            active = session.scalar(select(ActiveWorkoutSession))
            self.assertIsNotNone(active)
            assert active is not None
            started_at = active.started_at
            self.assertEqual(session.scalar(select(func.count(WorkoutSession.id))), 0)

        first_job = self._create_job(self._payload("Deadlift 8 reps 80 kg"), "102")
        with (
            patch(
                "app.worker.extract_workout_sets",
                return_value=self._entry("Deadlift", 8, 80),
            ) as extract,
            patch("app.worker.send_message", return_value="102"),
        ):
            process_inbound_event(first_job)
        extract.assert_called_once_with("Deadlift 8 reps 80 kg", [], None)

        continuation_job = self._create_job(self._payload("6 reps 100 kg"), "103")
        with (
            patch(
                "app.worker.extract_workout_sets",
                return_value=self._entry("Deadlift", 6, 100),
            ) as extract,
            patch("app.worker.send_message", return_value="103"),
        ):
            process_inbound_event(continuation_job)
        extract.assert_called_once_with(
            "6 reps 100 kg", ["Deadlift"], "Deadlift"
        )

        self._send_message("/endworkout", "104")
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(ActiveWorkoutSession)))
            draft = session.scalar(select(WorkoutDraft))
            self.assertIsNotNone(draft)
            self.assertEqual(session.scalar(select(func.count(WorkoutSession.id))), 0)
            assert draft is not None
            self.assertEqual(draft.started_at, started_at)
            self.assertIsNotNone(draft.ended_at)
            self.assertEqual(len(draft.exercises), 1)
            self.assertEqual(len(draft.exercises[0]["sets"]), 2)
            preview = list(session.scalars(select(OutboxMessage)).all())[-1]
            self.assertIn("Deadlift: 8 reps @ 80 kg; 6 reps @ 100 kg", preview.payload["text"])
            self.assertEqual(
                preview.payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"],
                f"workout:confirm:{draft.id}",
            )
            draft_id = draft.id

        correction_job = self._create_job(self._payload("first set was 9 reps"), "113")
        corrected = WorkoutExtraction.model_validate(
            {"status": "workout", "exercises": draft.exercises}
        )
        with (
            patch("app.worker.correct_workout", return_value=corrected),
            patch("app.worker.send_message", return_value="113"),
        ):
            process_inbound_event(correction_job)
        with self.session_factory() as session:
            updated_draft = session.scalar(select(WorkoutDraft))
            assert updated_draft is not None
            self.assertNotEqual(updated_draft.id, draft_id)
            self.assertEqual(updated_draft.started_at, started_at)
            self.assertIsNotNone(updated_draft.ended_at)
            draft_id = updated_draft.id

        self._callback(f"workout:confirm:{draft_id}", "105")
        with self.session_factory() as session:
            workout = session.scalar(select(WorkoutSession))
            self.assertIsNotNone(workout)
            assert workout is not None
            self.assertEqual(workout.started_at, started_at)
            self.assertIsNotNone(workout.ended_at)
            self.assertEqual(
                session.scalar(select(func.count(WorkoutSet.id))),
                2,
            )

    def test_unclear_set_is_not_added_and_cancel_discards_session(self) -> None:
        self._send_message("/startworkout", "106")
        with self.session_factory() as session:
            active = session.scalar(select(ActiveWorkoutSession))
            assert active is not None
            active_id = active.id

        unclear_job = self._create_job(self._payload("I did something"), "107")
        with (
            patch(
                "app.worker.extract_workout_sets",
                return_value=WorkoutSetBatch(status="needs_clarification"),
            ),
            patch("app.worker.send_message", return_value="107"),
        ):
            process_inbound_event(unclear_job)
        with self.session_factory() as session:
            active = session.get(ActiveWorkoutSession, active_id)
            assert active is not None
            self.assertEqual(active.exercises, [])
            replies = list(session.scalars(select(OutboxMessage)).all())
            self.assertIn("Nothing was added", replies[-1].payload["text"])

        self._send_message("/cancelworkout", "108")
        with self.session_factory() as session:
            self.assertIsNone(session.get(ActiveWorkoutSession, active_id))
            self.assertEqual(session.scalar(select(func.count(WorkoutSession.id))), 0)
            self.assertEqual(session.scalar(select(func.count(WorkoutSet.id))), 0)

    def test_repeated_start_and_empty_end_do_not_create_workouts(self) -> None:
        self._send_message("/startworkout", "109")
        with self.session_factory() as session:
            first = session.scalar(select(ActiveWorkoutSession))
            assert first is not None
            active_id = first.id

        self._send_message("/startworkout", "110")
        with self.session_factory() as session:
            active_rows = list(session.scalars(select(ActiveWorkoutSession)).all())
            self.assertEqual([active.id for active in active_rows], [active_id])

        self._send_message("/endworkout", "111")
        with self.session_factory() as session:
            self.assertIsNone(session.get(ActiveWorkoutSession, active_id))
            self.assertIsNone(session.scalar(select(WorkoutDraft)))
            self.assertEqual(session.scalar(select(func.count(WorkoutSession.id))), 0)


if __name__ == "__main__":
    unittest.main()
