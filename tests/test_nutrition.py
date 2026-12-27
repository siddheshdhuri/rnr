import json
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from pydantic import SecretStr, ValidationError
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.adapters.llm import (
    NutritionExtractionError,
    correct_nutrition,
    extract_nutrition,
)
from app.core.nutrition import NutritionExtraction, nutrition_preview
from app.db.models import (
    AgentJob,
    Base,
    ChannelUserLink,
    InboundEvent,
    NutritionDraft,
    NutritionLog,
    OutboxMessage,
)
from app.worker import process_inbound_event


def _meal(
    description: str = "2 eggs and 2 slices of toast",
    calories: int = 350,
    protein_grams: float = 22,
) -> NutritionExtraction:
    return NutritionExtraction.model_validate(
        {
            "status": "meal",
            "description": description,
            "calories": calories,
            "protein_grams": protein_grams,
            "carbohydrates_grams": 30,
            "fat_grams": 15,
            "fiber_grams": 5,
        }
    )


class NutritionExtractionTests(unittest.TestCase):
    def test_requires_all_estimates_for_meal_and_formats_them_as_approximate(self) -> None:
        extraction = _meal()

        preview = nutrition_preview(extraction)
        self.assertIn("Calories: ~350 kcal", preview)
        self.assertIn("Fiber: ~5 g", preview)
        self.assertIn("These are estimates", preview)
        with self.assertRaises(ValidationError):
            NutritionExtraction.model_validate(
                {"status": "meal", "description": "some food"}
            )

    def test_calls_agent_with_meal_extraction_and_correction_payloads(self) -> None:
        settings = SimpleNamespace(
            llm_api_key=SecretStr("test-agent-access-key"),
            llm_agent_endpoint="https://agent.example",
        )
        response = httpx.Response(
            200,
            json={"choices": [{"message": {"content": _meal().model_dump_json()}}]},
        )
        current = _meal()
        with (
            patch("app.adapters.llm.get_settings", return_value=settings),
            patch("app.adapters.llm.httpx.post", return_value=response) as post,
        ):
            result = correct_nutrition("Actually, 3 eggs", current)

        self.assertEqual(result.status, "meal")
        messages = post.call_args.kwargs["json"]["messages"]
        correction = json.loads(messages[1]["content"])
        self.assertEqual(correction["correction"], "Actually, 3 eggs")
        self.assertEqual(correction["current_meal"]["calories"], 350)

    def test_rejects_invalid_agent_estimates(self) -> None:
        response = httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "status": "meal",
                                    "description": "food",
                                    "calories": -10,
                                    "protein_grams": 5,
                                    "carbohydrates_grams": 10,
                                    "fat_grams": 2,
                                }
                            )
                        }
                    }
                ]
            },
        )
        settings = SimpleNamespace(
            llm_api_key=SecretStr("test-agent-access-key"),
            llm_agent_endpoint="https://agent.example",
        )
        with (
            patch("app.adapters.llm.get_settings", return_value=settings),
            patch("app.adapters.llm.httpx.post", return_value=response),
        ):
            with self.assertRaises(NutritionExtractionError):
                extract_nutrition("one meal")

    def test_rejects_meal_response_without_fiber(self) -> None:
        response = httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "status": "meal",
                                    "description": "oatmeal",
                                    "calories": 150,
                                    "protein_grams": 5,
                                    "carbohydrates_grams": 27,
                                    "fat_grams": 3,
                                }
                            )
                        }
                    }
                ]
            },
        )
        settings = SimpleNamespace(
            llm_api_key=SecretStr("test-agent-access-key"),
            llm_agent_endpoint="https://agent.example",
        )
        with (
            patch("app.adapters.llm.get_settings", return_value=settings),
            patch("app.adapters.llm.httpx.post", return_value=response),
        ):
            with self.assertRaises(NutritionExtractionError):
                extract_nutrition("a bowl of oatmeal")


class NutritionWorkerTests(unittest.TestCase):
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
        self._send(
            {
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789, "type": "private"},
                    "text": "/start",
                }
            },
            "100",
        )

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

    def _send(self, payload: dict[str, object], event_id: str) -> None:
        job_id = self._create_job(payload, event_id)
        with patch("app.worker.send_message", return_value=event_id):
            process_inbound_event(job_id)

    def _user_id(self):
        with self.session_factory() as session:
            link = session.scalar(
                select(ChannelUserLink).where(
                    ChannelUserLink.provider_user_id == "456",
                    ChannelUserLink.provider_chat_id == "789",
                )
            )
            assert link is not None
            return link.user_id

    def _meal_payload(self, update_id: str, text: str) -> dict[str, object]:
        return {
            "update_id": int(update_id),
            "message": {
                "from": {"id": 456},
                "chat": {"id": 789, "type": "private"},
                "text": text,
            }
        }

    def _callback_payload(self, callback_id: str, data: str) -> dict[str, object]:
        return {
            "callback_query": {
                "id": callback_id,
                "from": {"id": 456},
                "message": {
                    "message_id": 50,
                    "chat": {"id": 789, "type": "private"},
                },
                "data": data,
            }
        }

    def test_meal_requires_confirmation_and_repeated_taps_only_save_once(self) -> None:
        meal = _meal()
        job_id = self._create_job(self._meal_payload("101", "/meal 2 eggs and toast"), "101")
        with (
            patch("app.worker.extract_nutrition", return_value=meal),
            patch("app.worker.send_message", return_value="101"),
        ):
            process_inbound_event(job_id)

        with self.session_factory() as session:
            draft = session.scalar(select(NutritionDraft))
            self.assertIsNotNone(draft)
            self.assertEqual(session.scalar(select(func.count(NutritionLog.id))), 0)
            outbox = list(session.scalars(select(OutboxMessage)).all())
            self.assertTrue(
                any("Meal estimate" in message.payload["text"] for message in outbox)
            )
            assert draft is not None
            draft_id = draft.id

        callback = self._callback_payload("confirm-meal", f"nutrition:confirm:{draft_id}")
        for event_id in ("102", "103"):
            job_id = self._create_job(callback, event_id)
            with (
                patch("app.worker.answer_callback_query"),
                patch("app.worker.remove_inline_keyboard"),
            ):
                process_inbound_event(job_id)
            callback["callback_query"]["id"] = f"confirm-meal-{event_id}"

        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(NutritionDraft)))
            self.assertEqual(session.scalar(select(func.count(NutritionLog.id))), 1)
            log = session.scalar(select(NutritionLog))
            assert log is not None
            self.assertEqual(log.description, meal.description)
            self.assertEqual(log.calories, 350)
            self.assertEqual(log.fiber_grams, 5)
            self.assertEqual(log.consumed_at, draft.created_at)

    def test_ambiguous_meal_saves_nothing(self) -> None:
        unclear = NutritionExtraction(status="needs_clarification")
        job_id = self._create_job(
            self._meal_payload("104", "/meal some chicken and rice"), "104"
        )
        with (
            patch("app.worker.extract_nutrition", return_value=unclear),
            patch("app.worker.send_message", return_value="104"),
        ):
            process_inbound_event(job_id)

        with self.session_factory() as session:
            self.assertEqual(session.scalar(select(func.count(NutritionDraft.id))), 0)
            self.assertEqual(session.scalar(select(func.count(NutritionLog.id))), 0)
            messages = list(session.scalars(select(OutboxMessage)).all())
            self.assertIn("clearer food or portion", messages[-1].payload["text"])

    def test_correction_rotates_draft_and_old_confirm_button_is_stale(self) -> None:
        original = _meal()
        first_job = self._create_job(
            self._meal_payload("105", "/meal 2 eggs and toast"), "105"
        )
        with (
            patch("app.worker.extract_nutrition", return_value=original),
            patch("app.worker.send_message", return_value="105"),
        ):
            process_inbound_event(first_job)
        with self.session_factory() as session:
            old_draft = session.scalar(select(NutritionDraft))
            assert old_draft is not None
            old_id = old_draft.id

        updated = _meal("3 eggs and toast", 420, 30)
        correction_job = self._create_job(
            self._meal_payload("106", "/meal actually 3 eggs"), "106"
        )
        with (
            patch("app.worker.correct_nutrition", return_value=updated) as correct,
            patch("app.worker.send_message", return_value="106"),
        ):
            process_inbound_event(correction_job)
        correct.assert_called_once()
        with self.session_factory() as session:
            current_draft = session.scalar(select(NutritionDraft))
            assert current_draft is not None
            self.assertNotEqual(current_draft.id, old_id)
            self.assertEqual(current_draft.calories, 420)
            new_id = current_draft.id
            self.assertEqual(session.scalar(select(func.count(NutritionLog.id))), 0)

        stale_callback = self._create_job(
            self._callback_payload("stale", f"nutrition:confirm:{old_id}"), "107"
        )
        with (
            patch("app.worker.answer_callback_query"),
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(stale_callback)
        with self.session_factory() as session:
            self.assertEqual(session.scalar(select(func.count(NutritionLog.id))), 0)
            self.assertIsNotNone(session.get(NutritionDraft, new_id))

    def test_cancel_discards_the_pending_meal(self) -> None:
        job_id = self._create_job(
            self._meal_payload("108", "/meal 2 eggs and toast"), "108"
        )
        with (
            patch("app.worker.extract_nutrition", return_value=_meal()),
            patch("app.worker.send_message", return_value="108"),
        ):
            process_inbound_event(job_id)
        with self.session_factory() as session:
            draft = session.scalar(select(NutritionDraft))
            assert draft is not None
            draft_id = draft.id

        cancel_job = self._create_job(
            self._callback_payload("cancel-meal", f"nutrition:cancel:{draft_id}"),
            "109",
        )
        with (
            patch("app.worker.answer_callback_query"),
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(cancel_job)
        with self.session_factory() as session:
            self.assertEqual(session.scalar(select(func.count(NutritionDraft.id))), 0)
            self.assertEqual(session.scalar(select(func.count(NutritionLog.id))), 0)

    def test_expired_meal_confirmation_saves_nothing(self) -> None:
        user_id = self._user_id()
        with self.session_factory() as session, session.begin():
            draft = NutritionDraft(
                user_id=user_id,
                description="2 eggs",
                calories=140,
                protein_grams=12,
                carbohydrates_grams=1,
                fat_grams=10,
                created_at=datetime.now(UTC) - timedelta(hours=1),
                expires_at=datetime.now(UTC) - timedelta(minutes=1),
            )
            session.add(draft)
            session.flush()
            draft_id = draft.id

        callback_job = self._create_job(
            self._callback_payload("expired-meal", f"nutrition:confirm:{draft_id}"),
            "110",
        )
        with (
            patch("app.worker.answer_callback_query"),
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(callback_job)
        with self.session_factory() as session:
            self.assertEqual(session.scalar(select(func.count(NutritionLog.id))), 0)
            self.assertIsNone(session.get(NutritionDraft, draft_id))

    def test_nutrition_command_shows_today_meals_and_totals(self) -> None:
        user_id = self._user_id()
        now = datetime.now(UTC)
        with self.session_factory() as session, session.begin():
            session.add_all(
                [
                    NutritionLog(
                        user_id=user_id,
                        consumed_at=now - timedelta(hours=2),
                        description="oatmeal and berries",
                        calories=300,
                        protein_grams=15,
                        carbohydrates_grams=45,
                        fat_grams=8,
                        fiber_grams=5,
                    ),
                    NutritionLog(
                        user_id=user_id,
                        consumed_at=now - timedelta(hours=1),
                        description="yogurt",
                        calories=200,
                        protein_grams=20,
                        carbohydrates_grams=15,
                        fat_grams=5,
                    ),
                    NutritionLog(
                        user_id=user_id,
                        consumed_at=now - timedelta(days=1),
                        description="yesterday's dinner",
                        calories=700,
                        fiber_grams=9,
                    ),
                ]
            )

        self._send(
            {
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": 789, "type": "private"},
                    "text": "/nutrition",
                }
            },
            "111",
        )
        with self.session_factory() as session:
            messages = list(session.scalars(select(OutboxMessage)).all())
            summary = next(
                message.payload["text"]
                for message in reversed(messages)
                if "Today's nutrition" in message.payload["text"]
            )
        self.assertIn("calories ~500 kcal", summary)
        self.assertIn("protein ~35 g", summary)
        self.assertIn("fiber ~5 g (1 unrecorded)", summary)
        self.assertIn("oatmeal and berries", summary)
        self.assertIn("fiber not recorded", summary)
        self.assertNotIn("yesterday's dinner", summary)

    def test_nutrition_command_is_private(self) -> None:
        self._send(
            {
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": -100, "type": "group"},
                    "text": "/nutrition",
                }
            },
            "112",
        )
        with self.session_factory() as session:
            messages = list(session.scalars(select(OutboxMessage)).all())
        self.assertIn(
            "For privacy, view nutrition totals in a private chat with RNR.",
            messages[-1].payload["text"],
        )


if __name__ == "__main__":
    unittest.main()
