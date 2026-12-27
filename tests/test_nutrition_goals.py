import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.nutrition_goals import (
    NutritionGoalInputs,
    calculate_nutrition_targets,
)
from app.db.models import (
    AgentJob,
    Base,
    ChannelUserLink,
    InboundEvent,
    NutritionGoal,
    NutritionGoalSetup,
    NutritionLog,
    OutboxMessage,
)
from app.worker import process_inbound_event


class NutritionGoalCalculatorTests(unittest.TestCase):
    def test_builds_conservative_estimates_from_validated_user_inputs(self) -> None:
        inputs = NutritionGoalInputs(
            age=30,
            equation_sex="male",
            height_cm=180,
            weight_kg=80,
            training_sessions_per_week=4,
            average_steps_per_day=8000,
            goal="fat_loss",
        )

        targets = calculate_nutrition_targets(inputs)

        self.assertEqual(targets.estimated_maintenance_calories, 2650)
        self.assertEqual(targets.calorie_adjustment_percent, -10)
        self.assertEqual(targets.calories, 2400)
        self.assertEqual(targets.protein_grams, 160)
        self.assertEqual(targets.fat_grams, 67)
        self.assertEqual(targets.carbohydrates_grams, 289)
        self.assertEqual(targets.fiber_grams, 35)

    def test_rejects_underage_inputs(self) -> None:
        with self.assertRaises(ValidationError):
            NutritionGoalInputs(
                age=17,
                equation_sex="female",
                height_cm=165,
                weight_kg=60,
                training_sessions_per_week=2,
                average_steps_per_day=7000,
                goal="recomp",
            )

    def test_rejects_estimates_below_general_calorie_floor(self) -> None:
        inputs = NutritionGoalInputs(
            age=75,
            equation_sex="female",
            height_cm=130,
            weight_kg=35,
            training_sessions_per_week=0,
            average_steps_per_day=0,
            goal="fat_loss",
        )
        with self.assertRaisesRegex(ValueError, "1,200 kcal minimum"):
            calculate_nutrition_targets(inputs)


class NutritionGoalWorkerTests(unittest.TestCase):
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
        self._send("/start", "200")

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

    def _message_payload(self, text: str) -> dict[str, object]:
        return {
            "message": {
                "from": {"id": 456},
                "chat": {"id": 789, "type": "private"},
                "text": text,
            }
        }

    def _send(self, text: str, event_id: str) -> None:
        job_id = self._create_job(self._message_payload(text), event_id)
        with patch("app.worker.send_message", return_value=event_id):
            process_inbound_event(job_id)

    def _confirm_setup(self, setup_id: UUID, event_id: str) -> None:
        job_id = self._create_job(
            {
                "callback_query": {
                    "id": f"goal-confirm-{event_id}",
                    "from": {"id": 456},
                    "message": {
                        "message_id": 91,
                        "chat": {"id": 789, "type": "private"},
                    },
                    "data": f"nutrition_goals:confirm:{setup_id}",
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

    def test_setup_collects_inputs_and_saves_only_after_confirmation(self) -> None:
        self._send("/setgoals", "201")
        responses = (
            "30",
            "male",
            "180",
            "80",
            "4",
            "8000",
            "fat loss",
        )
        for index, response in enumerate(responses, start=202):
            job_id = self._create_job(
                self._message_payload(response), str(index)
            )
            with (
                patch("app.worker.extract_workout") as extract_workout,
                patch("app.worker.extract_workout_sets") as extract_set,
                patch("app.worker.send_message", return_value=str(index)),
            ):
                process_inbound_event(job_id)
            extract_workout.assert_not_called()
            extract_set.assert_not_called()

        with self.session_factory() as session:
            setup = session.scalar(select(NutritionGoalSetup))
            self.assertIsNotNone(setup)
            assert setup is not None
            self.assertEqual(setup.step, "confirm")
            self.assertEqual(session.scalar(select(NutritionGoal)), None)
            preview = next(
                message.payload["text"]
                for message in reversed(list(session.scalars(select(OutboxMessage))))
                if "Proposed daily nutrition targets" in message.payload["text"]
            )
            self.assertIn("~2400 kcal", preview)
            self.assertIn("Protein: ~160 g", preview)
            self.assertIn("These are approximate starting points", preview)
            self.assertNotIn("height_cm", preview)
            setup_id = setup.id

        self._confirm_setup(setup_id, "209")
        with self.session_factory() as session:
            goal = session.scalar(select(NutritionGoal))
            self.assertIsNotNone(goal)
            assert goal is not None
            self.assertEqual(goal.goal, "fat_loss")
            self.assertEqual(goal.calories, 2400)
            self.assertEqual(goal.protein_grams, 160)
            self.assertEqual(goal.carbohydrates_grams, 289)
            self.assertEqual(goal.fat_grams, 67)
            self.assertEqual(goal.fiber_grams, 35)
            self.assertIsNone(session.scalar(select(NutritionGoalSetup)))

    def test_daily_summary_displays_target_progress_and_unrecorded_nutrients(self) -> None:
        user_id = self._user_id()
        with self.session_factory() as session, session.begin():
            session.add(
                NutritionGoal(
                    user_id=user_id,
                    goal="recomp",
                    calories=2200,
                    protein_grams=130,
                    carbohydrates_grams=250,
                    fat_grams=75,
                    fiber_grams=30,
                )
            )
            session.add(
                NutritionLog(
                    user_id=user_id,
                    consumed_at=datetime.now(UTC),
                    description="lunch",
                    calories=600,
                    protein_grams=40,
                    carbohydrates_grams=70,
                    fat_grams=20,
                    fiber_grams=8,
                )
            )

        self._send("/nutrition", "210")
        with self.session_factory() as session:
            messages = list(session.scalars(select(OutboxMessage)).all())
            reply = next(
                message.payload["text"]
                for message in reversed(messages)
                if "Daily targets and progress" in message.payload["text"]
            )
        self.assertIn("Calories: ~600 / 2200 kcal (27%; ~1600 kcal remaining", reply)
        self.assertIn("Protein: ~40 / 130 g", reply)
        self.assertIn("Fiber: ~8 / 30 g", reply)
        self.assertIn("based only on meals logged here", reply)

    def test_daily_summary_shows_remaining_targets_when_no_meals_are_logged(self) -> None:
        user_id = self._user_id()
        with self.session_factory() as session, session.begin():
            session.add(
                NutritionGoal(
                    user_id=user_id,
                    goal="endurance",
                    calories=2400,
                    protein_grams=140,
                    carbohydrates_grams=330,
                    fat_grams=67,
                    fiber_grams=25,
                )
            )

        self._send("/nutrition", "214")
        with self.session_factory() as session:
            messages = list(session.scalars(select(OutboxMessage)).all())
            reply = next(
                message.payload["text"]
                for message in reversed(messages)
                if "Daily targets and progress" in message.payload["text"]
            )
        self.assertIn("No meals recorded yet today", reply)
        self.assertIn("Calories: ~0 / 2400 kcal (0%; ~2400 kcal remaining", reply)
        self.assertIn("Fiber: ~0 / 25 g (0%; ~25 g remaining", reply)
        self.assertIn("remaining based on logged meals", reply)

    def test_canceling_setup_does_not_change_saved_targets(self) -> None:
        user_id = self._user_id()
        with self.session_factory() as session, session.begin():
            existing = NutritionGoal(
                user_id=user_id,
                goal="recomp",
                calories=2000,
                protein_grams=120,
                carbohydrates_grams=220,
                fat_grams=70,
                fiber_grams=30,
            )
            session.add(existing)
            session.flush()
            existing_id = existing.id

        self._send("/setgoals", "211")
        self._send("/cancelgoals", "212")
        with self.session_factory() as session:
            goal = session.get(NutritionGoal, existing_id)
            self.assertIsNotNone(goal)
            self.assertEqual(goal.calories, 2000)
            self.assertIsNone(session.scalar(select(NutritionGoalSetup)))

    def test_clear_goals_removes_saved_targets(self) -> None:
        user_id = self._user_id()
        with self.session_factory() as session, session.begin():
            session.add(
                NutritionGoal(
                    user_id=user_id,
                    goal="endurance",
                    calories=2500,
                    protein_grams=140,
                    carbohydrates_grams=350,
                    fat_grams=70,
                    fiber_grams=25,
                )
            )

        self._send("/cleargoals", "213")
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(NutritionGoal)))


if __name__ == "__main__":
    unittest.main()
