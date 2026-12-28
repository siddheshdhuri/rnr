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
    WorkoutRoutine,
    WorkoutRoutineSetup,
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

        self._send_message("/session", "112")
        with self.session_factory() as session:
            current = next(
                item.payload["text"] for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "112"
            )
        self.assertIn("Current workout (not yet confirmed)", current)
        self.assertNotIn("draft expires in 30 minutes", current)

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

    def test_routine_execution_tracks_only_completed_sets_and_preserves_template(self) -> None:
        self._send_message(
            "/newroutine Strength | Deadlift: 3 x 8 @ 100 kg; Row: 2 x 10 @ 40kg",
            "201",
        )
        self._send_message("/routines", "202")
        with self.session_factory() as session:
            routine = session.scalar(select(WorkoutRoutine))
            assert routine is not None
            routine_id = routine.id
            original = routine.exercises
            listing = next(
                item for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "202"
            )
            start_data = listing.payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self._callback(start_data, "203")
        with self.session_factory() as session:
            active = session.scalar(select(ActiveWorkoutSession))
            assert active is not None
            active_id = active.id
            self.assertEqual(active.exercises, [])
            message = next(
                item for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "203"
            )
            select_data = message.payload["reply_markup"]["inline_keyboard"][1][0]["callback_data"]
        self._callback(select_data, "204")
        with self.session_factory() as session:
            message = next(
                item for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "204"
            )
            self.assertIn("Selected: Row", message.payload["text"])
            select_data = message.payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self._callback(select_data, "238")
        with self.session_factory() as session:
            message = next(
                item for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "238"
            )
            buttons = message.payload["reply_markup"]["inline_keyboard"][-1]
            done_data = buttons[0]["callback_data"]
            self.assertIn("8 reps @ 100 kg", message.payload["text"])
            self.assertLessEqual(len(done_data.encode()), 64)
        self._callback(done_data, "205")
        self._callback(done_data, "206")
        with (
            patch("app.worker.extract_workout_sets") as extract,
            patch("app.worker.correct_workout") as correct,
        ):
            self._send_message("/set 6 110kg", "207")
            self._send_message("/editset 2 5 115kg", "208")
        extract.assert_not_called()
        correct.assert_not_called()
        with self.session_factory() as session:
            active = session.get(ActiveWorkoutSession, active_id)
            assert active is not None
            self.assertEqual([item["reps"] for item in active.exercises[0]["sets"]], [8, 5])
            self.assertEqual(active.exercises[0]["sets"][1]["weight"], 115)
            self.assertEqual(
                [item["status"] for item in active.routine_plan["exercises"][0]["sets"]],
                ["done", "done", "pending"],
            )
            message = next(
                item for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "208"
            )
            skip_data = message.payload["reply_markup"]["inline_keyboard"][-1][1]["callback_data"]
        self._callback(skip_data, "209")
        self._send_message("/set 8 90kg", "210")
        self._send_message("/endworkout", "211")
        with self.session_factory() as session:
            draft = session.scalar(select(WorkoutDraft))
            assert draft is not None
            draft_id = draft.id
            self.assertEqual(len(draft.exercises), 1)
            self.assertEqual(len(draft.exercises[0]["sets"]), 3)
            self.assertEqual(session.scalar(select(func.count(WorkoutSession.id))), 0)
            routine = session.get(WorkoutRoutine, routine_id)
            assert routine is not None
            self.assertEqual(routine.exercises, original)
        self._callback(f"workout:confirm:{draft_id}", "212")
        with self.session_factory() as session:
            sets = list(session.scalars(select(WorkoutSet).order_by(WorkoutSet.set_number)))
            self.assertEqual([(item.reps, item.weight) for item in sets], [(8, 100), (5, 115), (8, 90)])
            self.assertTrue(all(item.exercise == "Deadlift" for item in sets))

    def test_routine_from_confirmed_workout_and_duplicate_name(self) -> None:
        user_id = self._user_id()
        with self.session_factory() as session, session.begin():
            workout = WorkoutSession(user_id=user_id)
            session.add(workout)
            session.flush()
            workout_id = workout.id
            session.add_all([
                WorkoutSet(session_id=workout_id, exercise="Deadlift", set_number=1, reps=8, weight=80, weight_unit="kg"),
                WorkoutSet(session_id=workout_id, exercise="Deadlift", set_number=2, reps=5, weight=100, weight_unit="kg"),
            ])
        self._send_message("/workouts", "213")
        with self.session_factory() as session:
            listing = next(
                item for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "213"
            )
            save_data = listing.payload["reply_markup"]["inline_keyboard"][0][2]["callback_data"]
        self._callback(save_data, "214")
        self._send_message("/saveroutine Heavy day", "215")
        self._send_message("/newroutine HEAVY DAY | Squat: 2 x 5 @ 50kg", "216")
        with self.session_factory() as session:
            routine = session.scalar(select(WorkoutRoutine))
            assert routine is not None
            self.assertEqual(routine.name, "Heavy day")
            self.assertEqual(
                [item["weight"] for item in routine.exercises[0]["sets"]], [80, 100]
            )
            self.assertIsNone(session.scalar(select(WorkoutRoutineSetup)))
            self.assertEqual(session.scalar(select(func.count(WorkoutRoutine.id))), 1)
            duplicate_reply = next(
                item.payload["text"] for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "216"
            )
        self.assertIn("already in use", duplicate_reply)
        self._callback(f"workout:delete_confirm:{workout_id}", "217")
        with self.session_factory() as session:
            self.assertIsNone(session.get(WorkoutSession, workout_id))
            self.assertEqual(session.scalar(select(func.count(WorkoutRoutine.id))), 1)

    def test_routine_rejects_bad_input_and_expired_or_foreign_actions(self) -> None:
        for event_id, definition in (
            ("218", "Bad | Deadlift: 0 x 8 @ 100kg"),
            ("219", "Bad | Deadlift: 31 x 8 @ 100kg"),
            ("220", "Bad | Deadlift: 2 x 8 @ 100kg; deadlift: 1 x 5 @ 90kg"),
            ("221", "Bad | Deadlift: 2 x 8 @ 0kg"),
        ):
            self._send_message(f"/newroutine {definition}", event_id)
        with self.session_factory() as session:
            self.assertEqual(session.scalar(select(func.count(WorkoutRoutine.id))), 0)
            for event_id in ("218", "219", "220", "221"):
                message = next(
                    item.payload["text"] for item in session.scalars(select(OutboxMessage))
                    if item.provider_message_id == event_id
                )
                self.assertIn("Use /newroutine", message)

        self._send_message("/newroutine Test | Pull up: 1 x 6 @ bodyweight", "222")
        with self.session_factory() as session:
            routine = session.scalar(select(WorkoutRoutine))
            assert routine is not None
            routine_id = routine.id
        group_job = self._create_job({
            "callback_query": {
                "id": "group-routine", "from": {"id": 456},
                "message": {"message_id": 88, "chat": {"id": -100, "type": "group"}},
                "data": f"rt:start:{routine_id.hex}",
            }
        }, "223")
        with (
            patch("app.worker.answer_callback_query") as answer,
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(group_job)
        self.assertIn("private chat", answer.call_args.args[1])
        foreign_job = self._create_job({
            "callback_query": {
                "id": "foreign-routine", "from": {"id": 999},
                "message": {"message_id": 88, "chat": {"id": 999, "type": "private"}},
                "data": f"rt:start:{routine_id.hex}",
            }
        }, "224")
        with (
            patch("app.worker.answer_callback_query") as answer,
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(foreign_job)
        self.assertIn("no longer available", answer.call_args.args[1])
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(ActiveWorkoutSession)))

    def test_routine_natural_language_set_observes_plan_revision(self) -> None:
        self._send_message("/newroutine Test | Deadlift: 2 x 8 @ 100kg", "225")
        with self.session_factory() as session:
            routine = session.scalar(select(WorkoutRoutine))
            assert routine is not None
            routine_id = routine.id
        self._callback(f"rt:start:{routine_id.hex}", "226")
        with self.session_factory() as session:
            active = session.scalar(select(ActiveWorkoutSession))
            assert active is not None
            active_id = active.id
            revision = active.revision
        self._callback(f"rt:select:{active_id.hex}:{revision}:0", "227")
        with self.session_factory() as session:
            active = session.get(ActiveWorkoutSession, active_id)
            assert active is not None
            revision = active.revision
        job = self._create_job(self._payload("8 reps 90 kg"), "228")

        def mutate_plan(text, exercises, current):
            self.assertEqual((text, exercises, current), ("8 reps 90 kg", ["Deadlift"], "Deadlift"))
            self._callback(f"rt:skip:{active_id.hex}:{revision}:0:0", "229")
            return self._entry("Deadlift", 8, 90)

        with (
            patch("app.worker.extract_workout_sets", side_effect=mutate_plan),
            patch("app.worker.send_message", return_value="228"),
        ):
            process_inbound_event(job)
        with self.session_factory() as session:
            active = session.get(ActiveWorkoutSession, active_id)
            assert active is not None
            self.assertEqual(active.exercises, [])
            self.assertEqual(active.routine_plan["exercises"][0]["sets"][0]["status"], "skipped")
            reply = next(
                item.payload["text"] for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "228"
            )
        self.assertIn("changed while this set was being processed", reply)
        next_job = self._create_job(self._payload("8 reps 90 kg"), "230")
        with (
            patch("app.worker.extract_workout_sets", return_value=self._entry("Deadlift", 8, 90)) as extract,
            patch("app.worker.send_message", return_value="230"),
        ):
            process_inbound_event(next_job)
        extract.assert_called_once_with("8 reps 90 kg", ["Deadlift"], "Deadlift")
        with self.session_factory() as session:
            active = session.get(ActiveWorkoutSession, active_id)
            assert active is not None
            self.assertEqual(active.exercises[0]["sets"][0]["weight"], 90)
            self.assertEqual(
                [item["status"] for item in active.routine_plan["exercises"][0]["sets"]],
                ["skipped", "done"],
            )

    def test_routine_deletion_does_not_change_active_copy(self) -> None:
        self._send_message("/newroutine Pull | Pull up: 1 x 6 @ bodyweight", "231")
        with self.session_factory() as session:
            routine = session.scalar(select(WorkoutRoutine))
            assert routine is not None
            routine_id = routine.id
        self._callback(f"rt:start:{routine_id.hex}", "232")
        self._callback(f"rt:delete:{routine_id.hex}", "233")
        with self.session_factory() as session:
            self.assertIsNotNone(session.get(WorkoutRoutine, routine_id))
        self._callback(f"rt:destroy:{routine_id.hex}", "234")
        with self.session_factory() as session:
            self.assertIsNone(session.get(WorkoutRoutine, routine_id))
            active = session.scalar(select(ActiveWorkoutSession))
            assert active is not None
            active_id = active.id
            self.assertEqual(active.routine_plan["name"], "Pull")
            revision = active.revision
        self._callback(f"rt:select:{active_id.hex}:{revision}:0", "235")
        self._send_message("/set 6 bodyweight", "236")
        self._send_message("/editset 1 7 bodyweight", "237")
        with self.session_factory() as session:
            active = session.get(ActiveWorkoutSession, active_id)
            assert active is not None
            self.assertEqual(active.exercises[0]["sets"][0]["reps"], 7)
            self.assertIsNone(active.exercises[0]["sets"][0]["weight"])


if __name__ == "__main__":
    unittest.main()
