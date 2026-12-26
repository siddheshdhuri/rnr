import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.adapters.telegram import TelegramDeliveryError
from app.core.workout import WorkoutExtraction
from app.db.models import (
    AgentJob,
    Base,
    ChannelUserLink,
    InboundEvent,
    OutboxMessage,
    WorkoutDraft,
    WorkoutSession,
    WorkoutSet,
)
from app.worker import (
    _deliver_pending_outbox_messages,
    _telegram_message_reply,
    process_inbound_event,
)


class TelegramReplyTests(unittest.TestCase):
    def test_builds_start_help_and_fallback_replies(self) -> None:
        cases = (
            ("/start@rnr_test_bot", "Welcome to RNR!"),
            ("/help", "Confirm and Cancel"),
            (None, "Confirm and Cancel"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertIn(expected, _telegram_message_reply(text))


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

    def _create_inbound_job(
        self, payload: dict[str, object], event_id: str = "123"
    ) -> str:
        with self.session_factory() as session:
            with session.begin():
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

    def _outbox_messages(self) -> list[OutboxMessage]:
        with self.session_factory() as session:
            return list(session.scalars(select(OutboxMessage)).all())

    def _create_saved_workout(self) -> tuple[UUID, WorkoutSession]:
        start_job = self._create_inbound_job(
            {
                "update_id": 700,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789, "type": "private"},
                    "text": "/start",
                },
            },
            "700",
        )
        with patch("app.worker.send_message", return_value="700"):
            process_inbound_event(start_job)

        with self.session_factory() as session:
            link = session.scalar(
                select(ChannelUserLink).where(
                    ChannelUserLink.provider == "telegram",
                    ChannelUserLink.provider_user_id == "456",
                    ChannelUserLink.provider_chat_id == "789",
                )
            )
            user_id = link.user_id
        with self.session_factory() as session:
            with session.begin():
                workout = WorkoutSession(
                    user_id=user_id,
                    started_at=datetime.now(UTC),
                )
                session.add(workout)
                session.flush()
                session.add_all(
                    [
                        WorkoutSet(
                            session_id=workout.id,
                            exercise="Bench press",
                            set_number=1,
                            reps=8,
                            weight=40,
                            weight_unit="kg",
                        ),
                        WorkoutSet(
                            session_id=workout.id,
                            exercise="Bench press",
                            set_number=2,
                            reps=8,
                            weight=40,
                            weight_unit="kg",
                        ),
                    ]
                )
                session.flush()
                workout_id = workout.id
        with self.session_factory() as session:
            workout = session.get(WorkoutSession, workout_id)
        return user_id, workout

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

    def test_workouts_command_explains_empty_history(self) -> None:
        start_job = self._create_inbound_job(
            {
                "update_id": 123,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789, "type": "private"},
                    "text": "/start",
                },
            }
        )
        with patch("app.worker.send_message", return_value="41"):
            process_inbound_event(start_job)

        workouts_job = self._create_inbound_job(
            {
                "update_id": 124,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789, "type": "private"},
                    "text": "/workouts",
                },
            },
            "124",
        )
        with patch("app.worker.send_message", return_value="42"), patch(
            "app.worker.extract_workout"
        ) as extract:
            process_inbound_event(workouts_job)

        reply = next(
            message.payload["text"]
            for message in reversed(self._outbox_messages())
            if message.provider_message_id == "42"
        )
        self.assertIn("No workouts saved yet", reply)
        extract.assert_not_called()

    def test_workouts_command_lists_recent_sessions_and_is_private(self) -> None:
        start_job = self._create_inbound_job(
            {
                "update_id": 123,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789, "type": "private"},
                    "text": "/start",
                },
            }
        )
        with patch("app.worker.send_message", return_value="41"):
            process_inbound_event(start_job)

        with self.session_factory() as session:
            link = session.scalar(
                select(ChannelUserLink).where(
                    ChannelUserLink.provider == "telegram",
                    ChannelUserLink.provider_user_id == "456",
                    ChannelUserLink.provider_chat_id == "789",
                )
            )
            user_id = link.user_id

        with self.session_factory() as session:
            with session.begin():
                now = datetime.now(UTC)
                for days_ago in range(6):
                    logged_at = now - timedelta(days=days_ago)
                    workout = WorkoutSession(
                        user_id=user_id,
                        started_at=logged_at,
                        created_at=logged_at,
                    )
                    session.add(workout)
                    session.flush()
                    session.add(
                        WorkoutSet(
                            session_id=workout.id,
                            exercise=f"Exercise {days_ago}",
                            set_number=1,
                            reps=8,
                            weight=40,
                            weight_unit="kg",
                        )
                    )
                    if days_ago == 0:
                        session.add(
                            WorkoutSet(
                                session_id=workout.id,
                                exercise="Exercise 0",
                                set_number=2,
                                reps=6,
                                weight=None,
                                weight_unit=None,
                            )
                        )

        workouts_job = self._create_inbound_job(
            {
                "update_id": 124,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789, "type": "private"},
                    "text": "/workouts@rnr_test_bot",
                },
            },
            "124",
        )
        with patch("app.worker.send_message", return_value="42"):
            process_inbound_event(workouts_job)
        reply = next(
            message.payload["text"]
            for message in reversed(self._outbox_messages())
            if message.provider_message_id == "42"
        )
        self.assertIn("Recent workouts:", reply)
        self.assertIn("Exercise 0: 2 sets", reply)
        self.assertIn("8 reps @ 40 kg", reply)
        self.assertIn("6 reps @ bodyweight / unspecified", reply)
        self.assertIn("Exercise 4", reply)
        self.assertNotIn("Exercise 5", reply)
        history_message = next(
            message
            for message in reversed(self._outbox_messages())
            if message.provider_message_id == "42"
        )
        self.assertIn("workout:edit:", str(history_message.payload["reply_markup"]))
        self.assertIn("workout:delete:", str(history_message.payload["reply_markup"]))

        group_job = self._create_inbound_job(
            {
                "update_id": 125,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": -100, "type": "group"},
                    "text": "/workouts",
                },
            },
            "125",
        )
        with patch("app.worker.send_message", return_value="43"):
            process_inbound_event(group_job)
        group_reply = next(
            message.payload["text"]
            for message in reversed(self._outbox_messages())
            if message.provider_message_id == "43"
        )
        self.assertIn("view recent workouts in a private chat", group_reply)
        self.assertNotIn("Exercise 0", group_reply)

    def test_saved_workout_edit_is_previewed_and_updates_only_after_confirmation(self) -> None:
        user_id, workout = self._create_saved_workout()
        session_id = workout.id
        history_job = self._create_inbound_job(
            {
                "update_id": 701,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789, "type": "private"},
                    "text": "/workouts",
                },
            },
            "701",
        )
        with patch("app.worker.send_message", return_value="51"):
            process_inbound_event(history_job)

        edit_job = self._create_inbound_job(
            {
                "update_id": 702,
                "callback_query": {
                    "id": "edit-request",
                    "from": {"id": 456},
                    "message": {
                        "message_id": 51,
                        "chat": {"id": 789, "type": "private"},
                    },
                    "data": f"workout:edit:{session_id}",
                },
            },
            "702",
        )
        with (
            patch("app.worker.answer_callback_query") as answer_callback,
            patch("app.worker.remove_inline_keyboard"),
            patch("app.worker.send_message", return_value="52"),
        ):
            process_inbound_event(edit_job)
        answer_callback.assert_called_once_with(
            "edit-request", "Edit started. Send a correction or cancel from the message."
        )

        with self.session_factory() as session:
            draft = session.scalar(select(WorkoutDraft))
            draft_id = draft.id
            self.assertEqual(draft.user_id, user_id)
            self.assertEqual(draft.target_session_id, session_id)
            self.assertEqual(
                session.scalar(select(func.count()).select_from(WorkoutSession)),
                1,
            )
            original_sets = list(
                session.scalars(
                    select(WorkoutSet).where(WorkoutSet.session_id == session_id)
                )
            )
            self.assertEqual({workout_set.weight for workout_set in original_sets}, {40})

        correction_job = self._create_inbound_job(
            {
                "update_id": 703,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789, "type": "private"},
                    "text": "Bench press should be 42.5 kg",
                },
            },
            "703",
        )
        corrected = WorkoutExtraction.model_validate(
            {
                "status": "workout",
                "exercises": [
                    {
                        "name": "Bench press",
                        "sets": [
                            {"reps": 8, "weight": 42.5, "weight_unit": "kg"},
                            {"reps": 8, "weight": 42.5, "weight_unit": "kg"},
                        ],
                    }
                ],
            }
        )
        with (
            patch("app.worker.correct_workout", return_value=corrected),
            patch("app.worker.send_message", return_value="53"),
        ):
            process_inbound_event(correction_job)

        with self.session_factory() as session:
            draft = session.scalar(select(WorkoutDraft))
            updated_draft_id = draft.id
            self.assertNotEqual(updated_draft_id, draft_id)
            self.assertEqual(draft.target_session_id, session_id)
            self.assertEqual(
                {
                    workout_set.weight
                    for workout_set in session.scalars(
                        select(WorkoutSet).where(WorkoutSet.session_id == session_id)
                    )
                },
                {40},
            )

        confirm_job = self._create_inbound_job(
            {
                "update_id": 704,
                "callback_query": {
                    "id": "confirm-edit",
                    "from": {"id": 456},
                    "message": {
                        "message_id": 53,
                        "chat": {"id": 789, "type": "private"},
                    },
                    "data": f"workout:confirm:{updated_draft_id}",
                },
            },
            "704",
        )
        with (
            patch("app.worker.answer_callback_query") as answer_callback,
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(confirm_job)

        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(WorkoutDraft)))
            self.assertEqual(
                session.scalar(select(func.count()).select_from(WorkoutSession)),
                1,
            )
            updated_sets = list(
                session.scalars(
                    select(WorkoutSet).where(WorkoutSet.session_id == session_id)
                )
            )
            self.assertEqual(len(updated_sets), 2)
            self.assertEqual({workout_set.weight for workout_set in updated_sets}, {42.5})
        answer_callback.assert_called_once_with("confirm-edit", "Workout updated.")

        edit_again_job = self._create_inbound_job(
            {
                "update_id": 706,
                "callback_query": {
                    "id": "edit-again",
                    "from": {"id": 456},
                    "message": {
                        "message_id": 51,
                        "chat": {"id": 789, "type": "private"},
                    },
                    "data": f"workout:edit:{session_id}",
                },
            },
            "706",
        )
        with (
            patch("app.worker.answer_callback_query"),
            patch("app.worker.remove_inline_keyboard"),
            patch("app.worker.send_message", return_value="54"),
        ):
            process_inbound_event(edit_again_job)
        with self.session_factory() as session:
            pending_edit = session.scalar(select(WorkoutDraft))
            pending_edit_id = pending_edit.id

        cancel_edit_job = self._create_inbound_job(
            {
                "update_id": 707,
                "callback_query": {
                    "id": "cancel-edit",
                    "from": {"id": 456},
                    "message": {
                        "message_id": 54,
                        "chat": {"id": 789, "type": "private"},
                    },
                    "data": f"workout:cancel:{pending_edit_id}",
                },
            },
            "707",
        )
        with (
            patch("app.worker.answer_callback_query") as cancel_answer,
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(cancel_edit_job)
        cancel_answer.assert_called_once_with(
            "cancel-edit", "Edit canceled. The saved workout is unchanged."
        )
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(WorkoutDraft)))
            self.assertEqual(
                {
                    workout_set.weight
                    for workout_set in session.scalars(
                        select(WorkoutSet).where(WorkoutSet.session_id == session_id)
                    )
                },
                {42.5},
            )

    def test_saved_workout_delete_requires_confirmation_and_cancel_preserves_it(self) -> None:
        _, workout = self._create_saved_workout()
        session_id = workout.id
        history_job = self._create_inbound_job(
            {
                "update_id": 701,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789, "type": "private"},
                    "text": "/workouts",
                },
            },
            "701",
        )
        with patch("app.worker.send_message", return_value="51"):
            process_inbound_event(history_job)

        delete_request_job = self._create_inbound_job(
            {
                "update_id": 702,
                "callback_query": {
                    "id": "delete-request",
                    "from": {"id": 456},
                    "message": {
                        "message_id": 51,
                        "chat": {"id": 789, "type": "private"},
                    },
                    "data": f"workout:delete:{session_id}",
                },
            },
            "702",
        )
        with (
            patch("app.worker.answer_callback_query") as answer_callback,
            patch("app.worker.remove_inline_keyboard"),
            patch("app.worker.send_message", return_value="52"),
        ):
            process_inbound_event(delete_request_job)
        answer_callback.assert_called_once_with(
            "delete-request", "Please confirm deletion in the chat."
        )
        delete_prompt = next(
            message
            for message in reversed(self._outbox_messages())
            if message.provider_message_id == "52"
        )
        delete_markup = str(delete_prompt.payload["reply_markup"])
        self.assertIn("workout:delete_confirm:", delete_markup)
        self.assertIn("workout:delete_cancel:", delete_markup)
        with self.session_factory() as session:
            self.assertIsNotNone(session.get(WorkoutSession, session_id))
            self.assertEqual(
                session.scalar(select(func.count()).select_from(WorkoutSet)),
                2,
            )

        cancel_job = self._create_inbound_job(
            {
                "update_id": 703,
                "callback_query": {
                    "id": "delete-cancel",
                    "from": {"id": 456},
                    "message": {
                        "message_id": 52,
                        "chat": {"id": 789, "type": "private"},
                    },
                    "data": f"workout:delete_cancel:{session_id}",
                },
            },
            "703",
        )
        with (
            patch("app.worker.answer_callback_query") as answer_callback,
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(cancel_job)
        answer_callback.assert_called_once_with(
            "delete-cancel", "Deletion canceled. The workout is unchanged."
        )
        with self.session_factory() as session:
            self.assertIsNotNone(session.get(WorkoutSession, session_id))

        confirmed_request_job = self._create_inbound_job(
            {
                "update_id": 704,
                "callback_query": {
                    "id": "delete-request-again",
                    "from": {"id": 456},
                    "message": {
                        "message_id": 51,
                        "chat": {"id": 789, "type": "private"},
                    },
                    "data": f"workout:delete:{session_id}",
                },
            },
            "704",
        )
        with (
            patch("app.worker.answer_callback_query"),
            patch("app.worker.remove_inline_keyboard"),
            patch("app.worker.send_message", return_value="53"),
        ):
            process_inbound_event(confirmed_request_job)

        delete_confirm_job = self._create_inbound_job(
            {
                "update_id": 705,
                "callback_query": {
                    "id": "delete-confirm",
                    "from": {"id": 456},
                    "message": {
                        "message_id": 53,
                        "chat": {"id": 789, "type": "private"},
                    },
                    "data": f"workout:delete_confirm:{session_id}",
                },
            },
            "705",
        )
        with (
            patch("app.worker.answer_callback_query") as answer_callback,
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(delete_confirm_job)
        answer_callback.assert_called_once_with("delete-confirm", "Workout deleted.")
        with self.session_factory() as session:
            self.assertIsNone(session.get(WorkoutSession, session_id))
            self.assertEqual(
                session.scalar(select(func.count()).select_from(WorkoutSet)),
                0,
            )

    def test_other_user_cannot_delete_a_saved_workout(self) -> None:
        _, workout = self._create_saved_workout()
        session_id = workout.id
        forged_callback_job = self._create_inbound_job(
            {
                "update_id": 701,
                "callback_query": {
                    "id": "forged-delete",
                    "from": {"id": 999},
                    "message": {
                        "message_id": 52,
                        "chat": {"id": 789, "type": "private"},
                    },
                    "data": f"workout:delete_confirm:{session_id}",
                },
            },
            "701",
        )
        with (
            patch("app.worker.answer_callback_query") as answer_callback,
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(forged_callback_job)
        answer_callback.assert_called_once_with(
            "forged-delete", "That workout is no longer available."
        )
        with self.session_factory() as session:
            self.assertIsNotNone(session.get(WorkoutSession, session_id))
            self.assertEqual(
                session.scalar(select(func.count()).select_from(WorkoutSet)),
                2,
            )

        group_callback_job = self._create_inbound_job(
            {
                "update_id": 702,
                "callback_query": {
                    "id": "group-delete",
                    "from": {"id": 456},
                    "message": {
                        "message_id": 52,
                        "chat": {"id": -100, "type": "group"},
                    },
                    "data": f"workout:delete_confirm:{session_id}",
                },
            },
            "702",
        )
        with (
            patch("app.worker.answer_callback_query") as group_answer,
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(group_callback_job)
        group_answer.assert_called_once_with(
            "group-delete",
            "For privacy, workout actions are only available in your private chat with RNR.",
        )
        with self.session_factory() as session:
            self.assertIsNotNone(session.get(WorkoutSession, session_id))

    def test_summary_command_reports_weekly_workouts_sets_and_text_chart(self) -> None:
        start_job = self._create_inbound_job(
            {
                "update_id": 123,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789, "type": "private"},
                    "text": "/start",
                },
            }
        )
        with patch("app.worker.send_message", return_value="41"):
            process_inbound_event(start_job)

        with self.session_factory() as session:
            link = session.scalar(
                select(ChannelUserLink).where(
                    ChannelUserLink.provider == "telegram",
                    ChannelUserLink.provider_user_id == "456",
                    ChannelUserLink.provider_chat_id == "789",
                )
            )
            user_id = link.user_id
        now = datetime.now(UTC)
        session_data = ((0, 2), (0, 1), (3, 1), (8, 2), (12, 1))
        with self.session_factory() as session:
            with session.begin():
                for session_index, (days_ago, set_count) in enumerate(session_data):
                    logged_at = now - timedelta(days=days_ago)
                    workout = WorkoutSession(
                        user_id=user_id,
                        started_at=logged_at,
                        created_at=logged_at,
                    )
                    session.add(workout)
                    session.flush()
                    for set_number in range(1, set_count + 1):
                        session.add(
                            WorkoutSet(
                                session_id=workout.id,
                                exercise="Bench press",
                                set_number=set_number,
                                reps=8,
                                weight=40,
                                weight_unit="kg",
                            )
                        )
                    if session_index == 0:
                        session.add_all(
                            [
                                WorkoutSet(
                                    session_id=workout.id,
                                    exercise="Goblet squat",
                                    set_number=1,
                                    reps=10,
                                    weight=20,
                                    weight_unit="kg",
                                ),
                                WorkoutSet(
                                    session_id=workout.id,
                                    exercise="Goblet squat",
                                    set_number=2,
                                    reps=10,
                                    weight=20,
                                    weight_unit="kg",
                                ),
                                WorkoutSet(
                                    session_id=workout.id,
                                    exercise="Farmer carry",
                                    set_number=1,
                                    reps=30,
                                    weight=20,
                                    weight_unit="lb",
                                ),
                            ]
                        )

        summary_job = self._create_inbound_job(
            {
                "update_id": 124,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789, "type": "private"},
                    "text": "/summary@rnr_test_bot",
                },
            },
            "124",
        )
        with patch("app.worker.send_message", return_value="42"), patch(
            "app.worker.extract_workout"
        ) as extract:
            process_inbound_event(summary_job)

        summary = next(
            message.payload["text"]
            for message in reversed(self._outbox_messages())
            if message.provider_message_id == "42"
        )
        self.assertIn("Workout summary (last 7 days, UTC)", summary)
        self.assertIn("Workouts: 3 (+1 vs prior 7 days)", summary)
        self.assertIn("Sets: 7 (+4 vs prior 7 days)", summary)
        self.assertIn(f"{now:%a %b %d} | ██ 2", summary)
        self.assertIn(f"{(now.date() - timedelta(days=3)):%a %b %d} | █ 1", summary)
        self.assertIn("Upper body: 4 sets, 32 reps", summary)
        self.assertIn("Lower body: 2 sets, 20 reps", summary)
        self.assertIn("Unclassified: 1 set, 30 reps", summary)
        self.assertIn("Upper body: Bench press - 4 sets, 32 reps; 40 kg", summary)
        self.assertIn("Lower body: Goblet squat - 2 sets, 20 reps; 20 kg", summary)
        self.assertIn("Unclassified: Farmer carry - 1 set, 30 reps; 20 lb", summary)
        extract.assert_not_called()

    def test_empty_summary_reports_zeros_and_group_chat_is_private(self) -> None:
        private_start_job = self._create_inbound_job(
            {
                "update_id": 123,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789, "type": "private"},
                    "text": "/start",
                },
            }
        )
        with patch("app.worker.send_message", return_value="41"):
            process_inbound_event(private_start_job)

        summary_job = self._create_inbound_job(
            {
                "update_id": 124,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789, "type": "private"},
                    "text": "/summary",
                },
            },
            "124",
        )
        with patch("app.worker.send_message", return_value="42"):
            process_inbound_event(summary_job)
        summary = next(
            message.payload["text"]
            for message in reversed(self._outbox_messages())
            if message.provider_message_id == "42"
        )
        self.assertIn("Workouts: 0 (no change vs prior 7 days)", summary)
        self.assertIn("Sets: 0 (no change vs prior 7 days)", summary)
        self.assertEqual(summary.count("| - 0"), 7)

        group_job = self._create_inbound_job(
            {
                "update_id": 125,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": -100, "type": "group"},
                    "text": "/summary",
                },
            },
            "125",
        )
        with patch("app.worker.send_message", return_value="43"):
            process_inbound_event(group_job)
        group_reply = next(
            message.payload["text"]
            for message in reversed(self._outbox_messages())
            if message.provider_message_id == "43"
        )
        self.assertIn("view your workout summary in a private chat", group_reply)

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

    def test_workout_is_drafted_then_saved_only_after_confirm_button(self) -> None:
        job_id = self._create_inbound_job(
            {
                "update_id": 123,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789, "type": "private"},
                    "text": "I did bench press for 3 sets of 8 reps at 60 kilograms",
                },
            }
        )
        extraction = WorkoutExtraction.model_validate(
            {
                "status": "workout",
                "exercises": [
                    {
                        "name": "Bench press",
                        "sets": [
                            {"reps": 8, "weight": 60, "weight_unit": "kg"},
                            {"reps": 8, "weight": 60, "weight_unit": "kg"},
                            {"reps": 8, "weight": 60, "weight_unit": "kg"},
                        ],
                    }
                ],
            }
        )
        with (
            patch("app.worker.extract_workout", return_value=extraction),
            patch("app.worker.send_message", return_value="51") as send_message,
        ):
            process_inbound_event(job_id)

        with self.session_factory() as session:
            draft = session.scalar(select(WorkoutDraft))
            self.assertIsNotNone(draft)
            self.assertEqual(
                session.scalar(select(func.count()).select_from(WorkoutSession)),
                0,
            )
            outbox = session.scalar(
                select(OutboxMessage).where(OutboxMessage.status == "sent")
            )
            self.assertIn("Confirm & save", str(outbox.payload["reply_markup"]))
            self.assertIn(str(draft.id), str(outbox.payload["reply_markup"]))
        send_message.assert_called_once()

        callback_payload = {
            "update_id": 124,
            "callback_query": {
                "id": "callback-1",
                "from": {"id": 456},
                "message": {
                    "message_id": 51,
                    "chat": {"id": 789, "type": "private"},
                },
                "data": f"workout:confirm:{draft.id}",
            },
        }
        callback_job = self._create_inbound_job(callback_payload, "124")
        with (
            patch("app.worker.answer_callback_query") as answer_callback,
            patch("app.worker.remove_inline_keyboard") as remove_keyboard,
        ):
            process_inbound_event(callback_job)

        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(WorkoutDraft)))
            self.assertEqual(
                session.scalar(select(func.count()).select_from(WorkoutSession)),
                1,
            )
            sets = list(session.scalars(select(WorkoutSet)).all())
            self.assertEqual(len(sets), 3)
            self.assertEqual({workout_set.exercise for workout_set in sets}, {"Bench press"})
            self.assertEqual({workout_set.reps for workout_set in sets}, {8})
            self.assertEqual({workout_set.weight for workout_set in sets}, {60})
        answer_callback.assert_called_once_with("callback-1", "Workout saved.")
        remove_keyboard.assert_called_once_with("789", 51)

        repeated_callback_job = self._create_inbound_job(
            {
                "update_id": 125,
                "callback_query": {
                    "id": "callback-1-repeated",
                    "from": {"id": 456},
                    "message": {
                        "message_id": 51,
                        "chat": {"id": 789, "type": "private"},
                    },
                    "data": f"workout:confirm:{draft.id}",
                },
            },
            "125",
        )
        with (
            patch("app.worker.answer_callback_query") as repeated_answer,
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(repeated_callback_job)
        with self.session_factory() as session:
            self.assertEqual(
                session.scalar(select(func.count()).select_from(WorkoutSession)),
                1,
            )
            self.assertEqual(
                session.scalar(select(func.count()).select_from(WorkoutSet)),
                3,
            )
        repeated_answer.assert_called_once_with(
            "callback-1-repeated",
            "This workout preview has expired or was already handled.",
        )

    def test_cancel_button_discards_draft_without_saving(self) -> None:
        job_id = self._create_inbound_job(
            {
                "update_id": 123,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789, "type": "private"},
                    "text": "I did squats 3 sets of 10 bodyweight",
                },
            }
        )
        extraction = WorkoutExtraction.model_validate(
            {
                "status": "workout",
                "exercises": [
                    {
                        "name": "Squat",
                        "sets": [
                            {"reps": 10, "weight": None, "weight_unit": None},
                        ],
                    }
                ],
            }
        )
        with (
            patch("app.worker.extract_workout", return_value=extraction),
            patch("app.worker.send_message", return_value="52"),
        ):
            process_inbound_event(job_id)

        with self.session_factory() as session:
            draft = session.scalar(select(WorkoutDraft))
        callback_job = self._create_inbound_job(
            {
                "update_id": 124,
                "callback_query": {
                    "id": "callback-2",
                    "from": {"id": 456},
                    "message": {
                        "message_id": 52,
                        "chat": {"id": 789, "type": "private"},
                    },
                    "data": f"workout:cancel:{draft.id}",
                },
            },
            "124",
        )
        with (
            patch("app.worker.answer_callback_query") as answer_callback,
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(callback_job)

        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(WorkoutDraft)))
            self.assertEqual(
                session.scalar(select(func.count()).select_from(WorkoutSession)),
                0,
            )
        answer_callback.assert_called_once_with("callback-2", "Canceled. Nothing was saved.")

    def test_expired_confirmation_discards_draft_without_saving(self) -> None:
        job_id = self._create_inbound_job(
            {
                "update_id": 123,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789, "type": "private"},
                    "text": "I did squats for 3 sets of 10",
                },
            }
        )
        extraction = WorkoutExtraction.model_validate(
            {
                "status": "workout",
                "exercises": [
                    {
                        "name": "Squat",
                        "sets": [{"reps": 10, "weight": None, "weight_unit": None}],
                    }
                ],
            }
        )
        with (
            patch("app.worker.extract_workout", return_value=extraction),
            patch("app.worker.send_message", return_value="53"),
        ):
            process_inbound_event(job_id)

        with self.session_factory() as session:
            draft = session.scalar(select(WorkoutDraft))
            draft_id = draft.id
        with self.session_factory() as session:
            with session.begin():
                draft = session.get(WorkoutDraft, draft_id)
                draft.expires_at = datetime.now(UTC) - timedelta(seconds=1)

        callback_job = self._create_inbound_job(
            {
                "update_id": 124,
                "callback_query": {
                    "id": "expired-callback",
                    "from": {"id": 456},
                    "message": {
                        "message_id": 53,
                        "chat": {"id": 789, "type": "private"},
                    },
                    "data": f"workout:confirm:{draft_id}",
                },
            },
            "124",
        )
        with (
            patch("app.worker.answer_callback_query") as answer_callback,
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(callback_job)

        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(WorkoutDraft)))
            self.assertEqual(
                session.scalar(select(func.count()).select_from(WorkoutSession)),
                0,
            )
            self.assertEqual(
                session.scalar(select(func.count()).select_from(WorkoutSet)),
                0,
            )
        answer_callback.assert_called_once_with(
            "expired-callback",
            "This workout preview expired. Nothing was saved.",
        )

    def test_unclear_workout_requests_clarification_without_creating_preview(self) -> None:
        job_id = self._create_inbound_job(
            {
                "update_id": 123,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789, "type": "private"},
                    "text": "I did a workout at the gym",
                },
            }
        )
        extraction = WorkoutExtraction.model_validate(
            {"status": "needs_clarification", "exercises": []}
        )
        with (
            patch("app.worker.extract_workout", return_value=extraction),
            patch("app.worker.send_message", return_value="54"),
        ):
            process_inbound_event(job_id)

        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(WorkoutDraft)))
            self.assertEqual(
                session.scalar(select(func.count()).select_from(WorkoutSession)),
                0,
            )
            self.assertEqual(
                session.scalar(select(func.count()).select_from(WorkoutSet)),
                0,
            )
            reply = session.scalar(
                select(OutboxMessage).where(
                    OutboxMessage.provider_message_id == "54"
                )
            )
        self.assertIn("Could you clarify", reply.payload["text"])
        self.assertIn("Weights are optional", reply.payload["text"])
        self.assertNotIn("reply_markup", reply.payload)

    def test_correction_updates_preview_and_invalidates_old_confirmation_button(self) -> None:
        initial_job = self._create_inbound_job(
            {
                "update_id": 123,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789, "type": "private"},
                    "text": "Bench press, 3 sets of 8 at 40 kg",
                },
            }
        )
        original = WorkoutExtraction.model_validate(
            {
                "status": "workout",
                "exercises": [
                    {
                        "name": "Bench press",
                        "sets": [
                            {"reps": 8, "weight": 40, "weight_unit": "kg"},
                            {"reps": 8, "weight": 40, "weight_unit": "kg"},
                            {"reps": 8, "weight": 40, "weight_unit": "kg"},
                        ],
                    }
                ],
            }
        )
        with (
            patch("app.worker.extract_workout", return_value=original),
            patch("app.worker.send_message", return_value="51"),
        ):
            process_inbound_event(initial_job)

        with self.session_factory() as session:
            original_draft = session.scalar(select(WorkoutDraft))
            original_draft_id = original_draft.id
            original_created_at = original_draft.created_at
            original_expires_at = original_draft.expires_at

        correction_job = self._create_inbound_job(
            {
                "update_id": 124,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789, "type": "private"},
                    "text": "Bench was 42.5 kg, not 40 kg",
                },
            },
            "124",
        )
        corrected = WorkoutExtraction.model_validate(
            {
                "status": "workout",
                "exercises": [
                    {
                        "name": "Bench press",
                        "sets": [
                            {"reps": 8, "weight": 42.5, "weight_unit": "kg"},
                            {"reps": 8, "weight": 42.5, "weight_unit": "kg"},
                            {"reps": 8, "weight": 42.5, "weight_unit": "kg"},
                        ],
                    }
                ],
            }
        )
        with (
            patch("app.worker.correct_workout", return_value=corrected) as correct,
            patch("app.worker.send_message", return_value="52") as send_message,
        ):
            process_inbound_event(correction_job)

        correct.assert_called_once()
        self.assertEqual(correct.call_args.args[0], "Bench was 42.5 kg, not 40 kg")
        with self.session_factory() as session:
            updated_draft = session.scalar(select(WorkoutDraft))
            self.assertNotEqual(updated_draft.id, original_draft_id)
            self.assertEqual(updated_draft.created_at, original_created_at)
            self.assertEqual(updated_draft.expires_at, original_expires_at)
            self.assertEqual(updated_draft.exercises[0]["sets"][0]["weight"], 42.5)
            self.assertEqual(
                session.scalar(select(func.count()).select_from(WorkoutSession)),
                0,
            )
            updated_preview = session.scalar(
                select(OutboxMessage)
                .where(OutboxMessage.provider_message_id == "52")
            )
            self.assertIn("Updated workout preview", updated_preview.payload["text"])
            self.assertIn("42.5 kg", updated_preview.payload["text"])
            self.assertIn(str(updated_draft.id), str(updated_preview.payload["reply_markup"]))
        send_message.assert_called_once()

        stale_callback_job = self._create_inbound_job(
            {
                "update_id": 125,
                "callback_query": {
                    "id": "stale-callback",
                    "from": {"id": 456},
                    "message": {
                        "message_id": 51,
                        "chat": {"id": 789, "type": "private"},
                    },
                    "data": f"workout:confirm:{original_draft_id}",
                },
            },
            "125",
        )
        with (
            patch("app.worker.answer_callback_query"),
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(stale_callback_job)
        with self.session_factory() as session:
            self.assertIsNotNone(session.scalar(select(WorkoutDraft)))
            self.assertEqual(
                session.scalar(select(func.count()).select_from(WorkoutSession)),
                0,
            )

        confirm_job = self._create_inbound_job(
            {
                "update_id": 126,
                "callback_query": {
                    "id": "updated-callback",
                    "from": {"id": 456},
                    "message": {
                        "message_id": 52,
                        "chat": {"id": 789, "type": "private"},
                    },
                    "data": f"workout:confirm:{updated_draft.id}",
                },
            },
            "126",
        )
        with (
            patch("app.worker.answer_callback_query"),
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(confirm_job)
        with self.session_factory() as session:
            saved_set = session.scalar(select(WorkoutSet))
            self.assertEqual(saved_set.weight, 42.5)
            self.assertIsNone(session.scalar(select(WorkoutDraft)))

    def test_confirmation_button_cannot_save_another_users_draft(self) -> None:
        job_id = self._create_inbound_job(
            {
                "update_id": 123,
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789, "type": "private"},
                    "text": "I did squats 3 sets of 10 bodyweight",
                },
            }
        )
        extraction = WorkoutExtraction.model_validate(
            {
                "status": "workout",
                "exercises": [
                    {
                        "name": "Squat",
                        "sets": [{"reps": 10, "weight": None, "weight_unit": None}],
                    }
                ],
            }
        )
        with (
            patch("app.worker.extract_workout", return_value=extraction),
            patch("app.worker.send_message", return_value="53"),
        ):
            process_inbound_event(job_id)
        with self.session_factory() as session:
            draft = session.scalar(select(WorkoutDraft))

        callback_job = self._create_inbound_job(
            {
                "update_id": 124,
                "callback_query": {
                    "id": "callback-3",
                    "from": {"id": 999},
                    "message": {
                        "message_id": 53,
                        "chat": {"id": 789, "type": "private"},
                    },
                    "data": f"workout:confirm:{draft.id}",
                },
            },
            "124",
        )
        with (
            patch("app.worker.answer_callback_query") as answer_callback,
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(callback_job)

        with self.session_factory() as session:
            self.assertIsNotNone(session.get(WorkoutDraft, draft.id))
            self.assertEqual(
                session.scalar(select(func.count()).select_from(WorkoutSession)),
                0,
            )
        answer_callback.assert_called_once_with(
            "callback-3",
            "This workout preview has expired or was already handled.",
        )


if __name__ == "__main__":
    unittest.main()
