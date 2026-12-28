import json
import unittest
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
from pydantic import SecretStr, ValidationError
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.adapters.llm import (
    NutritionExtractionError,
    correct_nutrition,
    describe_meal_photo,
    extract_nutrition,
    extract_photo_nutrition,
)
from app.core.nutrition import NutritionExtraction, PhotoMealObservation, nutrition_preview
from app.db.models import (
    AgentJob,
    Base,
    ChannelUserLink,
    InboundEvent,
    NutritionDraft,
    NutritionGoal,
    NutritionLog,
    NutritionPhotoSetup,
    OutboxMessage,
    ReusableMeal,
    ReusableMealSetup,
    UserProfile,
)
from app.worker import (
    _nutrition_day_bounds,
    _nutrition_trends_reply,
    _weekly_nutrition_reply,
    process_inbound_event,
)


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


def _photo_meal(
    amount: str = "150 g", preparation: str = "grilled", calories: int = 450
) -> NutritionExtraction:
    return NutritionExtraction.model_validate(
        {
            "status": "meal",
            "description": "chicken and rice",
            "calories": calories,
            "protein_grams": 40,
            "carbohydrates_grams": 45,
            "fat_grams": 8,
            "fiber_grams": 1,
            "ingredients": [
                {"name": "chicken", "amount": amount, "preparation": preparation},
                {"name": "rice", "amount": "1 cup", "preparation": None},
            ],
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

    def test_photo_analysis_uses_digitalocean_vision_and_validates_response(self) -> None:
        settings = SimpleNamespace(
            vision_api_key=SecretStr("test-model-key"),
            vision_model="test-vision-model",
        )
        response = httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": '{"status":"food","description":"possibly rice"}'}}
                ]
            },
        )
        with (
            patch("app.adapters.llm.get_settings", return_value=settings),
            patch("app.adapters.llm.httpx.post", return_value=response) as post,
        ):
            result = describe_meal_photo(b"\xff\xd8\xfftest", "image/jpeg", "lunch")
        self.assertEqual(result.description, "possibly rice")
        self.assertEqual(post.call_args.args[0], "https://inference.do-ai.run/v1/chat/completions")
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["model"], "test-vision-model")
        self.assertTrue(
            payload["messages"][1]["content"][1]["image_url"]["url"].startswith(
                "data:image/jpeg;base64,"
            )
        )

        invalid = httpx.Response(
            200, json={"choices": [{"message": {"content": '{"status":"food"}'}}]}
        )
        with (
            patch("app.adapters.llm.get_settings", return_value=settings),
            patch("app.adapters.llm.httpx.post", return_value=invalid),
            self.assertRaises(NutritionExtractionError),
        ):
            describe_meal_photo(b"test", "image/jpeg", None)

    def test_photo_analysis_failure_does_not_expose_key_or_request(self) -> None:
        settings = SimpleNamespace(
            vision_api_key=SecretStr("private-model-key"),
            vision_model="test-vision-model",
        )
        with (
            patch("app.adapters.llm.get_settings", return_value=settings),
            patch(
                "app.adapters.llm.httpx.post",
                side_effect=httpx.ConnectError("private-model-key private photo"),
            ),
            self.assertRaises(NutritionExtractionError) as raised,
        ):
            describe_meal_photo(b"photo bytes", "image/jpeg", "private caption")
        self.assertNotIn("private-model-key", str(raised.exception))
        self.assertNotIn("private photo", str(raised.exception))

    def test_photo_and_corrections_require_reviewable_ingredients(self) -> None:
        settings = SimpleNamespace(
            llm_api_key=SecretStr("key"), llm_agent_endpoint="https://agent.example"
        )
        response = httpx.Response(
            200, json={"choices": [{"message": {"content": _photo_meal().model_dump_json()}}]}
        )
        with (
            patch("app.adapters.llm.get_settings", return_value=settings),
            patch("app.adapters.llm.httpx.post", return_value=response) as post,
        ):
            meal = extract_photo_nutrition("chicken and rice", None, ["150 g chicken"])
            self.assertEqual(meal.ingredients[0].amount if meal.ingredients else None, "150 g")
            correct_nutrition("make chicken 200 g", meal)
            correction = json.loads(post.call_args.kwargs["json"]["messages"][1]["content"])
            self.assertEqual(correction["current_meal"]["ingredients"][0]["amount"], "150 g")

        missing = httpx.Response(
            200, json={"choices": [{"message": {"content": _meal().model_dump_json()}}]}
        )
        with (
            patch("app.adapters.llm.get_settings", return_value=settings),
            patch("app.adapters.llm.httpx.post", return_value=missing),
        ):
            with self.assertRaises(NutritionExtractionError):
                extract_photo_nutrition("chicken", None, ["150 g chicken"])
            with self.assertRaises(NutritionExtractionError):
                correct_nutrition("change chicken", _photo_meal())

        with self.assertRaises(ValidationError):
            _photo_meal(amount=" ")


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

    def _save_meal(
        self,
        description: str = "2 eggs and toast",
        *,
        consumed_at: datetime | None = None,
    ) -> UUID:
        user_id = self._user_id()
        with self.session_factory() as session, session.begin():
            meal = NutritionLog(
                user_id=user_id,
                consumed_at=consumed_at or datetime.now(UTC) - timedelta(days=1),
                description=description,
                calories=350,
                protein_grams=22,
                carbohydrates_grams=30,
                fat_grams=15,
                fiber_grams=5,
            )
            session.add(meal)
            session.flush()
            return meal.id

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

    def test_photo_requires_clarification_preview_and_confirmation(self) -> None:
        photo = {
            "message": {
                "from": {"id": 456},
                "chat": {"id": 789, "type": "private"},
                "photo": [{"file_id": "small"}, {"file_id": "large"}],
                "caption": "lunch",
            }
        }
        photo_job = self._create_job(photo, "301")
        settings = SimpleNamespace(vision_api_key=SecretStr("key"), vision_model="vision")
        with (
            patch("app.worker.get_settings", return_value=settings),
            patch("app.worker.download_photo", return_value=(b"image", "image/jpeg")) as download,
            patch(
                "app.worker.describe_meal_photo",
                return_value=PhotoMealObservation(status="food", description="possibly rice and chicken"),
            ) as describe,
            patch("app.worker.send_message", return_value="301"),
        ):
            process_inbound_event(photo_job)
        download.assert_called_once_with("large")
        describe.assert_called_once_with(b"image", "image/jpeg", "lunch")
        with self.session_factory() as session:
            setup = session.scalar(select(NutritionPhotoSetup))
            assert setup is not None
            photo_created_at = setup.created_at
            self.assertEqual(setup.answers, [])
            self.assertIsNone(session.scalar(select(NutritionDraft)))
            self.assertEqual(session.scalar(select(func.count(NutritionLog.id))), 0)
            prompt = next(
                item.payload["text"] for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "301"
            )
        self.assertIn("confirm or correct", prompt)
        self.assertIn("I won't estimate portions from the photo alone", prompt)

        unclear_job = self._create_job(self._meal_payload("302", "/photo yes, rice"), "302")
        with (
            patch(
                "app.worker.extract_photo_nutrition",
                return_value=NutritionExtraction(status="needs_clarification"),
            ) as extract,
            patch("app.worker.send_message", return_value="302"),
        ):
            process_inbound_event(unclear_job)
        extract.assert_called_once_with("possibly rice and chicken", "lunch", ["yes, rice"])
        with self.session_factory() as session:
            setup = session.scalar(select(NutritionPhotoSetup))
            assert setup is not None
            self.assertEqual(setup.answers, ["yes, rice"])
            self.assertIsNone(session.scalar(select(NutritionDraft)))

        details_job = self._create_job(
            self._meal_payload("303", "/photo 1 cup rice and 150 g grilled chicken"),
            "303",
        )
        with (
            patch("app.worker.extract_photo_nutrition", return_value=_photo_meal()) as extract,
            patch("app.worker.send_message", return_value="303"),
        ):
            process_inbound_event(details_job)
        extract.assert_called_once_with(
            "possibly rice and chicken", "lunch",
            ["yes, rice", "1 cup rice and 150 g grilled chicken"],
        )
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(NutritionPhotoSetup)))
            draft = session.scalar(select(NutritionDraft))
            assert draft is not None
            self.assertEqual(draft.created_at, photo_created_at)
            draft_id = draft.id
            self.assertEqual(session.scalar(select(func.count(NutritionLog.id))), 0)
            preview = next(
                item.payload["text"] for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "303"
            )
        self.assertIn("Meal estimate", preview)
        self.assertIn("Nothing is saved until you confirm", preview)
        self.assertIn("150 g chicken (grilled)", preview)
        self.assertIn("1 cup rice (preparation not specified)", preview)

        for event_id, outcome in (
            ("315", NutritionExtraction(status="needs_clarification")),
            ("316", NutritionExtractionError("invalid review")),
        ):
            job = self._create_job(
                self._meal_payload(event_id, "/meal change the chicken"), event_id
            )
            correction = (
                patch("app.worker.correct_nutrition", side_effect=outcome)
                if isinstance(outcome, Exception)
                else patch("app.worker.correct_nutrition", return_value=outcome)
            )
            with correction, patch("app.worker.send_message", return_value=event_id):
                process_inbound_event(job)
            with self.session_factory() as session:
                draft = session.get(NutritionDraft, draft_id)
                assert draft is not None
                self.assertEqual(draft.ingredients[0]["amount"], "150 g")
                self.assertEqual(draft.calories, 450)
                self.assertEqual(session.scalar(select(func.count(NutritionLog.id))), 0)

        correction_job = self._create_job(
            self._meal_payload("313", "/meal chicken was 200 g and baked"), "313"
        )
        updated = _photo_meal("200 g", "baked", 500)
        with (
            patch("app.worker.correct_nutrition", return_value=updated) as correct,
            patch("app.worker.send_message", return_value="313"),
        ):
            process_inbound_event(correction_job)
        current = correct.call_args.args[1]
        self.assertEqual(current.ingredients[0].amount, "150 g")
        with self.session_factory() as session:
            draft = session.scalar(select(NutritionDraft))
            assert draft is not None
            self.assertNotEqual(draft.id, draft_id)
            new_draft_id = draft.id
            self.assertEqual(draft.ingredients[0]["amount"], "200 g")
            self.assertEqual(draft.calories, 500)
            self.assertEqual(session.scalar(select(func.count(NutritionLog.id))), 0)
            preview = next(
                item.payload["text"] for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "313"
            )
        self.assertIn("200 g chicken (baked)", preview)
        self.assertIn("Calories: ~500 kcal", preview)

        stale = self._create_job(
            self._callback_payload("old-photo-confirm", f"nutrition:confirm:{draft_id}"),
            "314",
        )
        with (
            patch("app.worker.answer_callback_query"),
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(stale)
        with self.session_factory() as session:
            self.assertEqual(session.scalar(select(func.count(NutritionLog.id))), 0)
            self.assertIsNotNone(session.get(NutritionDraft, new_draft_id))

        for event_id in ("304", "305"):
            callback = self._create_job(
                self._callback_payload(
                    f"confirm-photo-{event_id}", f"nutrition:confirm:{new_draft_id}"
                ),
                event_id,
            )
            with (
                patch("app.worker.answer_callback_query"),
                patch("app.worker.remove_inline_keyboard"),
            ):
                process_inbound_event(callback)
        with self.session_factory() as session:
            self.assertEqual(session.scalar(select(func.count(NutritionLog.id))), 1)
            log = session.scalar(select(NutritionLog))
            assert log is not None
            self.assertEqual(log.consumed_at, photo_created_at)
            self.assertEqual(log.description, "200 g chicken, baked; 1 cup rice")
            self.assertEqual(log.calories, 500)

    def test_photo_failure_private_only_and_pending_meal_conflicts(self) -> None:
        settings = SimpleNamespace(vision_api_key=SecretStr("key"), vision_model="vision")
        group_photo = {
            "message": {
                "from": {"id": 456},
                "chat": {"id": -100, "type": "group"},
                "photo": [{"file_id": "group-photo"}],
            }
        }
        job = self._create_job(group_photo, "306")
        with (
            patch("app.worker.download_photo") as download,
            patch("app.worker.describe_meal_photo") as describe,
            patch("app.worker.send_message", return_value="306"),
        ):
            process_inbound_event(job)
        download.assert_not_called()
        describe.assert_not_called()
        with self.session_factory() as session:
            reply = next(
                item.payload["text"] for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "306"
            )
        self.assertIn("private chat", reply)

        private_photo = {
            "message": {
                "from": {"id": 456},
                "chat": {"id": 789, "type": "private"},
                "photo": [{"file_id": "bad-photo"}],
            }
        }
        job = self._create_job(private_photo, "307")
        with (
            patch("app.worker.get_settings", return_value=settings),
            patch("app.worker.download_photo", side_effect=NutritionExtractionError("failed")),
            patch("app.worker.send_message", return_value="307"),
        ):
            process_inbound_event(job)
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(NutritionPhotoSetup)))
            self.assertEqual(session.scalar(select(func.count(NutritionLog.id))), 0)

        user_id = self._user_id()
        with self.session_factory() as session, session.begin():
            session.add(
                NutritionDraft(
                    user_id=user_id, description="existing", calories=100,
                    protein_grams=5, carbohydrates_grams=5, fat_grams=5, fiber_grams=1,
                    expires_at=datetime.now(UTC) + timedelta(minutes=10),
                )
            )
        job = self._create_job(private_photo, "308")
        with (
            patch("app.worker.get_settings", return_value=settings),
            patch("app.worker.download_photo") as download,
            patch("app.worker.send_message", return_value="308"),
        ):
            process_inbound_event(job)
        download.assert_not_called()
        with self.session_factory() as session:
            reply = next(
                item.payload["text"] for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "308"
            )
        self.assertIn("Finish or cancel", reply)

    def test_photo_clarification_expires_or_can_be_canceled(self) -> None:
        user_id = self._user_id()
        for event_id, expiry, command in (
            ("309", datetime.now(UTC) - timedelta(minutes=1), "/photo 100g rice"),
            ("310", datetime.now(UTC) + timedelta(minutes=10), "/cancelphoto"),
        ):
            with self.session_factory() as session, session.begin():
                session.add(
                    NutritionPhotoSetup(
                        user_id=user_id,
                        description="possibly rice",
                        answers=[],
                        expires_at=expiry,
                    )
                )
            job = self._create_job(self._meal_payload(event_id, command), event_id)
            with (
                patch("app.worker.extract_photo_nutrition") as extract,
                patch("app.worker.send_message", return_value=event_id),
            ):
                process_inbound_event(job)
            extract.assert_not_called()
            with self.session_factory() as session:
                self.assertIsNone(session.scalar(select(NutritionPhotoSetup)))
                self.assertEqual(session.scalar(select(func.count(NutritionLog.id))), 0)
                reply = next(
                    item.payload["text"] for item in session.scalars(select(OutboxMessage))
                    if item.provider_message_id == event_id
                )
            self.assertIn("expired" if event_id == "309" else "canceled", reply)

    def test_unconfigured_or_unclear_photo_does_not_create_clarification(self) -> None:
        payload = {
            "message": {
                "from": {"id": 456},
                "chat": {"id": 789, "type": "private"},
                "photo": [{"file_id": "photo"}],
            }
        }
        unconfigured = self._create_job(payload, "311")
        with (
            patch(
                "app.worker.get_settings",
                return_value=SimpleNamespace(vision_api_key=None, vision_model=None),
            ),
            patch("app.worker.download_photo") as download,
            patch("app.worker.send_message", return_value="311"),
        ):
            process_inbound_event(unconfigured)
        download.assert_not_called()

        unclear = self._create_job(payload, "312")
        with (
            patch(
                "app.worker.get_settings",
                return_value=SimpleNamespace(
                    vision_api_key=SecretStr("key"), vision_model="vision"
                ),
            ),
            patch("app.worker.download_photo", return_value=(b"image", "image/jpeg")),
            patch(
                "app.worker.describe_meal_photo",
                return_value=PhotoMealObservation(status="unclear"),
            ),
            patch("app.worker.send_message", return_value="312"),
        ):
            process_inbound_event(unclear)
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(NutritionPhotoSetup)))
            self.assertIsNone(session.scalar(select(NutritionDraft)))
            response = next(
                item.payload["text"] for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "312"
            )
        self.assertIn("couldn't identify the food clearly", response)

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
        self.assertIn("Today's nutrition (UTC; estimated)", summary)
        self.assertIn("Using UTC by default", summary)

    def test_timezone_command_sets_timezone_and_reports_current_setting(self) -> None:
        self._send(
            self._meal_payload("113", "/timezone America/Los_Angeles"),
            "113",
        )
        with self.session_factory() as session:
            profile = session.get(UserProfile, self._user_id())
            self.assertIsNotNone(profile)
            assert profile is not None
            self.assertEqual(profile.timezone, "America/Los_Angeles")

        self._send(self._meal_payload("114", "/timezone"), "114")
        with self.session_factory() as session:
            messages = list(session.scalars(select(OutboxMessage)).all())
        self.assertIn("Timezone set to America/Los_Angeles", messages[-2].payload["text"])
        self.assertIn("Your timezone is America/Los_Angeles", messages[-1].payload["text"])

    def test_invalid_timezone_does_not_change_existing_setting(self) -> None:
        user_id = self._user_id()
        with self.session_factory() as session, session.begin():
            profile = session.get(UserProfile, user_id)
            assert profile is not None
            profile.timezone = "Europe/London"

        self._send(self._meal_payload("115", "/timezone Not/A_Timezone"), "115")
        with self.session_factory() as session:
            profile = session.get(UserProfile, user_id)
            assert profile is not None
            self.assertEqual(profile.timezone, "Europe/London")
            messages = list(session.scalars(select(OutboxMessage)).all())
        self.assertIn("current setting was not changed", messages[-1].payload["text"])

    def test_nutrition_summary_uses_local_day_bounds_and_local_meal_times(self) -> None:
        user_id = self._user_id()
        timezone = ZoneInfo("America/Los_Angeles")
        today = datetime.now(timezone).date()
        day_start, day_end = _nutrition_day_bounds(today, timezone)
        with self.session_factory() as session, session.begin():
            profile = session.get(UserProfile, user_id)
            assert profile is not None
            profile.timezone = timezone.key
            session.add_all(
                [
                    NutritionLog(
                        user_id=user_id,
                        consumed_at=day_start - timedelta(seconds=1),
                        description="before local day",
                        calories=500,
                    ),
                    NutritionLog(
                        user_id=user_id,
                        consumed_at=day_start + timedelta(minutes=30),
                        description="local breakfast",
                        calories=250,
                    ),
                    NutritionLog(
                        user_id=user_id,
                        consumed_at=day_end,
                        description="next local day",
                        calories=700,
                    ),
                ]
            )

        self._send(self._meal_payload("116", "/nutrition"), "116")
        with self.session_factory() as session:
            messages = list(session.scalars(select(OutboxMessage)).all())
            summary = messages[-1].payload["text"]
        self.assertIn("Today's nutrition (America/Los_Angeles; estimated)", summary)
        self.assertIn("Meals: 1", summary)
        self.assertIn("calories ~250 kcal", summary)
        self.assertIn("00:30 - local breakfast", summary)
        self.assertNotIn("before local day", summary)
        self.assertNotIn("next local day", summary)

    def test_local_day_bounds_account_for_daylight_saving_transitions(self) -> None:
        timezone = ZoneInfo("America/Los_Angeles")
        spring_start, spring_end = _nutrition_day_bounds(
            date(2024, 3, 10), timezone
        )
        fall_start, fall_end = _nutrition_day_bounds(
            date(2024, 11, 3), timezone
        )

        self.assertEqual(spring_end - spring_start, timedelta(hours=23))
        self.assertEqual(fall_end - fall_start, timedelta(hours=25))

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

    def test_meals_command_lists_confirmed_meals_with_edit_and_delete_actions(self) -> None:
        meal_id = self._save_meal()
        self._send(self._meal_payload("117", "/meals"), "117")

        with self.session_factory() as session:
            message = next(
                message
                for message in reversed(list(session.scalars(select(OutboxMessage))))
                if message.payload.get("action") == "send_message"
                and "Recent confirmed meals:" in message.payload.get("text", "")
            )
        self.assertIn("2 eggs and toast", message.payload["text"])
        buttons = message.payload["reply_markup"]["inline_keyboard"]
        self.assertEqual(buttons[0][0]["callback_data"], f"nutrition:edit:{meal_id}")
        self.assertEqual(buttons[0][1]["callback_data"], f"nutrition:delete:{meal_id}")

        group_job = self._create_job(
            {
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": -100, "type": "group"},
                    "text": "/meals",
                }
            },
            "118",
        )
        with patch("app.worker.send_message", return_value="group-meals"):
            process_inbound_event(group_job)
        with self.session_factory() as session:
            group_reply = next(
                message.payload["text"]
                for message in reversed(list(session.scalars(select(OutboxMessage))))
                if message.provider_message_id == "group-meals"
            )
        self.assertIn("view or manage saved meals in a private chat", group_reply)
        self.assertNotIn("2 eggs and toast", group_reply)

    def test_meal_history_paginates_and_preserves_local_date_filter(self) -> None:
        user_id = self._user_id()
        selected = date(2024, 3, 10)
        timezone = ZoneInfo("America/Los_Angeles")
        start, end = _nutrition_day_bounds(selected, timezone)
        with self.session_factory() as session, session.begin():
            profile = session.get(UserProfile, user_id)
            assert profile is not None
            profile.timezone = timezone.key
            for index in range(12):
                session.add(
                    NutritionLog(
                        user_id=user_id,
                        consumed_at=start + timedelta(minutes=index),
                        description=f"meal {index}",
                        calories=100,
                    )
                )
            session.add_all(
                [
                    NutritionLog(user_id=user_id, consumed_at=start - timedelta(seconds=1), description="outside before"),
                    NutritionLog(user_id=user_id, consumed_at=end, description="outside after"),
                ]
            )

        self._send(self._meal_payload("130", "/meals 2024-03-10"), "130")
        with self.session_factory() as session:
            first = next(
                message for message in session.scalars(select(OutboxMessage))
                if message.provider_message_id == "130"
            )
            self.assertIn("Date: 2024-03-10 (America/Los_Angeles)", first.payload["text"])
            self.assertIn("meal 11", first.payload["text"])
            self.assertNotIn("meal 0\n", first.payload["text"])
            self.assertNotIn("outside", first.payload["text"])
            keyboard = first.payload["reply_markup"]["inline_keyboard"]
            older = keyboard[-1][0]["callback_data"]
            self.assertEqual(older, "nutrition:page:1:2024-03-10")
            self.assertLessEqual(len(older.encode()), 64)

        next_job = self._create_job(self._callback_payload("older-meals", older), "131")
        with (
            patch("app.worker.answer_callback_query") as answer,
            patch("app.worker.remove_inline_keyboard"),
            patch("app.worker.send_message", return_value="131"),
        ):
            process_inbound_event(next_job)
        answer.assert_called_once_with("older-meals", "Meal history updated.")
        with self.session_factory() as session:
            second = next(
                message for message in session.scalars(select(OutboxMessage))
                if message.provider_message_id == "131"
            )
            self.assertIn("Page 2", second.payload["text"])
            self.assertIn("meal 0", second.payload["text"])
            self.assertIn("meal 1\n", second.payload["text"])
            self.assertNotIn("outside", second.payload["text"])
            self.assertEqual(
                second.payload["reply_markup"]["inline_keyboard"][-1][0]["callback_data"],
                "nutrition:page:0:2024-03-10",
            )

    def test_meal_history_invalid_date_and_empty_page_are_explicit(self) -> None:
        self._send(self._meal_payload("132", "/meals 2024-02-30"), "132")
        self._send(self._meal_payload("133", "/meals 2024-03-10"), "133")
        with self.session_factory() as session:
            messages = list(session.scalars(select(OutboxMessage)))
            invalid = next(message for message in messages if message.provider_message_id == "132")
            empty = next(message for message in messages if message.provider_message_id == "133")
        self.assertIn("valid date", invalid.payload["text"])
        self.assertIn("No confirmed meals found", empty.payload["text"])

    def test_meal_history_keeps_long_descriptions_navigable_and_scoped(self) -> None:
        user_id = self._user_id()
        with self.session_factory() as session, session.begin():
            other_profile = UserProfile()
            session.add(other_profile)
            session.flush()
            session.add(
                NutritionLog(
                    user_id=other_profile.id,
                    consumed_at=datetime.now(UTC),
                    description="another person's meal",
                )
            )
            for index in range(11):
                session.add(
                    NutritionLog(
                        user_id=user_id,
                        consumed_at=datetime.now(UTC) - timedelta(minutes=index),
                        description=f"meal {index} " + ("\U0001f34e" * 1000),
                        calories=10000,
                        protein_grams=2000,
                        carbohydrates_grams=2000,
                        fat_grams=2000,
                        fiber_grams=2000,
                    )
                )
        self._send(self._meal_payload("136", "/meals"), "136")
        with self.session_factory() as session:
            first = next(
                message for message in session.scalars(select(OutboxMessage))
                if message.provider_message_id == "136"
            )
            self.assertLessEqual(len(first.payload["text"]), 3500)
            self.assertLessEqual(len(first.payload["text"].encode("utf-16-le")) // 2, 4096)
            self.assertNotIn("another person's meal", first.payload["text"])
            self.assertEqual(len(first.payload["reply_markup"]["inline_keyboard"]), 11)
            older = first.payload["reply_markup"]["inline_keyboard"][-1][0]["callback_data"]
        next_job = self._create_job(self._callback_payload("older-long", older), "137")
        with (
            patch("app.worker.answer_callback_query"),
            patch("app.worker.remove_inline_keyboard"),
            patch("app.worker.send_message", return_value="137"),
        ):
            process_inbound_event(next_job)
        with self.session_factory() as session:
            second = next(
                message for message in session.scalars(select(OutboxMessage))
                if message.provider_message_id == "137"
            )
        self.assertIn("meal 10", second.payload["text"])
        self.assertNotIn("another person's meal", second.payload["text"])

    def test_meal_page_callback_rejects_group_and_invalid_page(self) -> None:
        self._save_meal("private meal")
        group_callback = self._callback_payload(
            "group-page", "nutrition:page:1:all"
        )
        group_callback["callback_query"]["message"]["chat"] = {
            "id": -100, "type": "group"
        }
        group_job = self._create_job(group_callback, "138")
        with (
            patch("app.worker.answer_callback_query") as answer,
            patch("app.worker.remove_inline_keyboard"),
            patch("app.worker.send_message") as send,
        ):
            process_inbound_event(group_job)
        self.assertIn("only available in your private chat", answer.call_args.args[1])
        send.assert_not_called()
        invalid_job = self._create_job(
            self._callback_payload("invalid-page", "nutrition:page:-1:all"), "139"
        )
        with (
            patch("app.worker.answer_callback_query") as answer,
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(invalid_job)
        self.assertIn("page is invalid", answer.call_args.args[1])

    def test_reusable_meal_snapshot_reuse_confirm_and_delete(self) -> None:
        meal_id = self._save_meal()
        self._send(self._meal_payload("401", "/meals"), "401")
        with self.session_factory() as session:
            history = next(
                item for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "401"
            )
            button = history.payload["reply_markup"]["inline_keyboard"][0][2]
        self.assertEqual(button["callback_data"], f"nutrition:save:{meal_id}")

        selection = self._create_job(self._callback_payload("save", button["callback_data"]), "402")
        with (
            patch("app.worker.answer_callback_query"),
            patch("app.worker.remove_inline_keyboard"),
            patch("app.worker.send_message", return_value="402"),
        ):
            process_inbound_event(selection)
        self._send(self._meal_payload("403", "/savemeal Breakfast"), "403")
        with self.session_factory() as session, session.begin():
            saved = session.scalar(select(ReusableMeal))
            assert saved is not None
            saved_id = saved.id
            self.assertEqual(saved.description, "2 eggs and toast")
            source = session.get(NutritionLog, meal_id)
            assert source is not None
            source.description = "edited original"
            source.calories = 999
            self.assertIsNone(session.scalar(select(ReusableMealSetup)))
        self._send(self._meal_payload("404", "/reusable"), "404")
        with self.session_factory() as session:
            listing = next(
                item for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "404"
            )
            buttons = listing.payload["reply_markup"]["inline_keyboard"][0]
        self.assertEqual(buttons[0]["callback_data"], f"nutrition:reuse:{saved_id}")

        reuse = self._create_job(self._callback_payload("reuse", buttons[0]["callback_data"]), "405")
        with (
            patch("app.worker.extract_nutrition") as extract,
            patch("app.worker.correct_nutrition") as correct,
            patch("app.worker.answer_callback_query"),
            patch("app.worker.remove_inline_keyboard"),
            patch("app.worker.send_message", return_value="405"),
        ):
            process_inbound_event(reuse)
        extract.assert_not_called()
        correct.assert_not_called()
        with self.session_factory() as session:
            draft = session.scalar(select(NutritionDraft))
            assert draft is not None
            draft_id = draft.id
            self.assertEqual(draft.description, "2 eggs and toast")
            self.assertEqual(draft.calories, 350)
            self.assertEqual(session.scalar(select(func.count(NutritionLog.id))), 1)
            preview = next(
                item.payload["text"] for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "405"
            )
        self.assertIn("saved estimates, not a new calculation", preview)
        for event_id in ("406", "407"):
            job = self._create_job(
                self._callback_payload(f"confirm-{event_id}", f"nutrition:confirm:{draft_id}"),
                event_id,
            )
            with patch("app.worker.answer_callback_query"), patch("app.worker.remove_inline_keyboard"):
                process_inbound_event(job)
        with self.session_factory() as session:
            logs = list(session.scalars(select(NutritionLog).where(NutritionLog.id != meal_id)))
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0].calories, 350)
            self.assertGreater(logs[0].consumed_at, datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=2))

        original_delete = self._create_job(
            self._callback_payload("delete-original", f"nutrition:delete_confirm:{meal_id}"),
            "426",
        )
        with patch("app.worker.answer_callback_query"), patch("app.worker.remove_inline_keyboard"):
            process_inbound_event(original_delete)
        with self.session_factory() as session:
            self.assertIsNone(session.get(NutritionLog, meal_id))
            self.assertIsNotNone(session.get(ReusableMeal, saved_id))

        request = self._create_job(
            self._callback_payload("delete-reusable", buttons[1]["callback_data"]), "408"
        )
        with (
            patch("app.worker.answer_callback_query"),
            patch("app.worker.remove_inline_keyboard"),
            patch("app.worker.send_message", return_value="408"),
        ):
            process_inbound_event(request)
        with self.session_factory() as session:
            prompt = next(
                item for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "408"
            )
            delete_data = prompt.payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            self.assertIsNotNone(session.get(ReusableMeal, saved_id))
        delete = self._create_job(self._callback_payload("confirm-delete-reusable", delete_data), "409")
        with patch("app.worker.answer_callback_query"), patch("app.worker.remove_inline_keyboard"):
            process_inbound_event(delete)
        with self.session_factory() as session:
            self.assertIsNone(session.get(ReusableMeal, saved_id))
            self.assertEqual(session.scalar(select(func.count(NutritionLog.id))), 1)

    def test_reusable_names_expiry_permissions_and_incomplete_meals(self) -> None:
        meal_id = self._save_meal()
        user_id = self._user_id()

        def select_meal(event_id: str, target: UUID) -> None:
            job = self._create_job(
                self._callback_payload(f"select-{event_id}", f"nutrition:save:{target}"),
                event_id,
            )
            with (
                patch("app.worker.answer_callback_query"),
                patch("app.worker.remove_inline_keyboard"),
                patch("app.worker.send_message", return_value=event_id),
            ):
                process_inbound_event(job)

        select_meal("410", meal_id)
        self._send(self._meal_payload("411", "/savemeal Breakfast"), "411")
        select_meal("412", meal_id)
        self._send(self._meal_payload("413", "/savemeal BREAKFAST"), "413")
        with self.session_factory() as session, session.begin():
            self.assertEqual(session.scalar(select(func.count(ReusableMeal.id))), 1)
            setup = session.scalar(select(ReusableMealSetup))
            assert setup is not None
            setup.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            duplicate_reply = next(
                item.payload["text"] for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "413"
            )
        self.assertIn("already in use", duplicate_reply)
        self._send(self._meal_payload("414", "/savemeal Lunch"), "414")
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(ReusableMealSetup)))
            self.assertEqual(session.scalar(select(func.count(ReusableMeal.id))), 1)

        with self.session_factory() as session, session.begin():
            other = UserProfile()
            session.add(other)
            session.flush()
            private_meal = NutritionLog(user_id=other.id, description="private", calories=100)
            session.add(private_meal)
            session.flush()
            private_id = private_meal.id
            incomplete = NutritionLog(user_id=user_id, description="incomplete", calories=100)
            session.add(incomplete)
            session.flush()
            incomplete_id = incomplete.id
        for event_id, target, expected in (
            ("415", private_id, "no longer available"),
            ("416", incomplete_id, "missing details"),
        ):
            job = self._create_job(
                self._callback_payload(f"invalid-{event_id}", f"nutrition:save:{target}"),
                event_id,
            )
            with (
                patch("app.worker.answer_callback_query") as answer,
                patch("app.worker.remove_inline_keyboard"),
            ):
                process_inbound_event(job)
            self.assertIn(expected, answer.call_args.args[1])
        group = self._meal_payload("417", "/reusable")
        group["message"]["chat"] = {"id": -100, "type": "group"}
        self._send(group, "417")
        with self.session_factory() as session:
            reply = next(
                item.payload["text"] for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "417"
            )
        self.assertIn("private chat", reply)
        self.assertNotIn("Breakfast", reply)

        select_meal("418", meal_id)
        self._send(self._meal_payload("419", "/cancelsavemeal"), "419")
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(ReusableMealSetup)))
            self.assertEqual(session.scalar(select(func.count(ReusableMeal.id))), 1)

    def test_reusable_pagination_conflicts_and_missing_fiber(self) -> None:
        user_id = self._user_id()
        with self.session_factory() as session, session.begin():
            for index in range(11):
                session.add(ReusableMeal(
                    user_id=user_id, name=f"Meal {index:02}", name_key=f"meal {index:02}",
                    description="oatmeal", calories=150, protein_grams=5,
                    carbohydrates_grams=27, fat_grams=3, fiber_grams=None,
                ))
        self._send(self._meal_payload("420", "/reusable"), "420")
        with self.session_factory() as session:
            listing = next(
                item for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "420"
            )
            keyboard = listing.payload["reply_markup"]["inline_keyboard"]
            reuse_data = keyboard[0][0]["callback_data"]
            self.assertEqual(keyboard[-1][0]["callback_data"], "nutrition:rpage:1")
        page = self._create_job(self._callback_payload("reusable-page", "nutrition:rpage:1"), "421")
        with (
            patch("app.worker.answer_callback_query"),
            patch("app.worker.remove_inline_keyboard"),
            patch("app.worker.send_message", return_value="421"),
        ):
            process_inbound_event(page)
        with self.session_factory() as session:
            page_reply = next(
                item.payload["text"] for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "421"
            )
        self.assertIn("Meal 10", page_reply)

        for event_id in ("422", "423"):
            job = self._create_job(self._callback_payload(f"reuse-{event_id}", reuse_data), event_id)
            with (
                patch("app.worker.answer_callback_query"),
                patch("app.worker.remove_inline_keyboard"),
                patch("app.worker.send_message", return_value=event_id),
            ):
                process_inbound_event(job)
        with self.session_factory() as session:
            draft = session.scalar(select(NutritionDraft))
            assert draft is not None
            draft_id = draft.id
            self.assertIsNone(draft.fiber_grams)
            replies = {
                item.provider_message_id: item.payload["text"]
                for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id in ("422", "423")
            }
        self.assertIn("Fiber: not recorded", replies["422"])
        self.assertIn("already have a meal estimate", replies["423"])
        cancel = self._create_job(
            self._callback_payload("cancel-reuse", f"nutrition:cancel:{draft_id}"), "424"
        )
        with patch("app.worker.answer_callback_query"), patch("app.worker.remove_inline_keyboard"):
            process_inbound_event(cancel)
        with self.session_factory() as session:
            self.assertEqual(session.scalar(select(func.count(NutritionLog.id))), 0)
            self.assertEqual(session.scalar(select(func.count(ReusableMeal.id))), 11)

    def test_nutrition_trends_calendar_weeks_dst_and_incomplete_data(self) -> None:
        user_id = self._user_id()
        with self.session_factory() as session, session.begin():
            profile = session.get(UserProfile, user_id)
            assert profile is not None
            profile.timezone = "America/Los_Angeles"
            session.add(NutritionGoal(
                user_id=user_id, goal="recomp", calories=2000, protein_grams=100,
                carbohydrates_grams=200, fat_grams=60, fiber_grams=30,
            ))
            for when, calories, fiber in (
                (datetime(2024, 3, 11, 6, 59, tzinfo=UTC), 600, None),
                (datetime(2024, 3, 11, 7, 1, tzinfo=UTC), 1000, 10),
                (datetime(2024, 3, 11, 8, 0, tzinfo=UTC), 0, None),
                (datetime(2024, 3, 12, 19, 0, tzinfo=UTC), 200, 5),
                (datetime(2024, 3, 14, 7, 0, tzinfo=UTC), 9999, 1),
            ):
                session.add(NutritionLog(
                    user_id=user_id, consumed_at=when, description="meal",
                    calories=calories, protein_grams=20, carbohydrates_grams=30,
                    fat_grams=10, fiber_grams=fiber,
                ))
            other = UserProfile()
            session.add(other)
            session.flush()
            session.add(NutritionLog(
                user_id=other.id, consumed_at=datetime(2024, 3, 12, 19, tzinfo=UTC),
                calories=8888,
            ))

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                instant = datetime(2024, 3, 13, 12, tzinfo=UTC)
                return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

        with patch("app.worker.datetime", FixedDateTime), self.session_factory() as session:
            reply = _nutrition_trends_reply(session, user_id)
        self.assertIn("2024-02-19 to 2024-02-25: 0/7 days logged", reply)
        self.assertIn("2024-03-04 to 2024-03-10: 1/7 days logged", reply)
        self.assertIn("2024-03-11 to 2024-03-13 (current, partial): 2/3 days logged", reply)
        self.assertIn("Calories: ~1200 kcal total; ~600.0 kcal/logged day (30% of current goal)", reply)
        self.assertIn("Fiber: not recorded", reply)
        self.assertIn("Fiber: ~15 g total; ~7.5 g/logged day (incomplete: 1 missing)", reply)
        self.assertIn("current daily goals, not historical goals", reply)
        self.assertNotIn("9999", reply)
        self.assertNotIn("8888", reply)

        self._send(
            {"message": {
                "from": {"id": 456}, "chat": {"id": -100, "type": "group"},
                "text": "/nutritiontrends",
            }},
            "425",
        )
        with self.session_factory() as session:
            group_reply = next(
                item.payload["text"] for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "425"
            )
        self.assertIn("private chat", group_reply)
        self.assertNotIn("Nutrition trends (", group_reply)

    def test_weekly_summary_uses_local_days_and_flags_missing_nutrients(self) -> None:
        user_id = self._user_id()
        with self.session_factory() as session, session.begin():
            profile = session.get(UserProfile, user_id)
            assert profile is not None
            profile.timezone = "America/Los_Angeles"
            session.add(
                NutritionGoal(
                    user_id=user_id,
                    goal="recomp",
                    calories=2000,
                    protein_grams=100,
                    carbohydrates_grams=200,
                    fat_grams=60,
                    fiber_grams=30,
                )
            )
            for consumed_at, calories, fiber in (
                (datetime(2024, 3, 10, 7, 30, tzinfo=UTC), 400, 5),
                (datetime(2024, 3, 9, 19, 0, tzinfo=UTC), 200, None),
                (datetime(2024, 3, 10, 8, 30, tzinfo=UTC), 600, 5),
                (datetime(2024, 3, 11, 7, 0, tzinfo=UTC), 9000, 9),
            ):
                session.add(
                    NutritionLog(
                        user_id=user_id,
                        consumed_at=consumed_at,
                        description="meal",
                        calories=calories,
                        protein_grams=20,
                        carbohydrates_grams=30,
                        fat_grams=10,
                        fiber_grams=fiber,
                    )
                )

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                instant = datetime(2024, 3, 10, 12, 0, tzinfo=UTC)
                return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

        with patch("app.worker.datetime", FixedDateTime), self.session_factory() as session:
            reply = _weekly_nutrition_reply(session, user_id)
        self.assertIn("2024-03-04 to 2024-03-10 (America/Los_Angeles", reply)
        self.assertIn("Meals logged on 2 of 7 days", reply)
        self.assertIn("2024-03-09: #################### ~600 kcal", reply)
        self.assertIn("2024-03-10: #################### ~600 kcal", reply)
        self.assertIn("2024-03-08: not logged", reply)
        self.assertIn("Calories: ~600.0 kcal/day / 2000 kcal target (30%)", reply)
        self.assertIn("Fiber: ~5.0 g/day (incomplete: 1 meal(s) missing estimate)", reply)
        self.assertNotIn("9000", reply)

    def test_weekly_summary_command_empty_and_private(self) -> None:
        self._send(self._meal_payload("134", "/nutritionweek"), "134")
        self._send(
            {
                "message": {
                    "from": {"id": 456},
                    "chat": {"id": -100, "type": "group"},
                    "text": "/nutritionweek",
                }
            },
            "135",
        )
        with self.session_factory() as session:
            messages = list(session.scalars(select(OutboxMessage)))
            private = next(message for message in messages if message.provider_message_id == "134")
            group = next(message for message in messages if message.provider_message_id == "135")
        self.assertIn("No meals recorded during this period", private.payload["text"])
        self.assertIn("view weekly nutrition in a private chat", group.payload["text"])
        self.assertNotIn("Meals logged on", group.payload["text"])

    def test_weekly_summary_handles_zero_and_missing_estimates_without_targets(self) -> None:
        user_id = self._user_id()
        with self.session_factory() as session, session.begin():
            session.add(
                NutritionLog(
                    user_id=user_id,
                    consumed_at=datetime.now(UTC),
                    calories=0,
                    protein_grams=0,
                    carbohydrates_grams=0,
                    fat_grams=0,
                    fiber_grams=None,
                )
            )
        self._send(self._meal_payload("140", "/nutritionweek"), "140")
        with self.session_factory() as session:
            message = next(
                item for item in session.scalars(select(OutboxMessage))
                if item.provider_message_id == "140"
            )
        self.assertIn("- ~0 kcal", message.payload["text"])
        self.assertIn("Calories: ~0.0 kcal/day", message.payload["text"])
        self.assertIn("Fiber: not recorded", message.payload["text"])
        self.assertIn("Targets not set", message.payload["text"])

    def test_confirmed_meal_edit_requires_correction_and_confirmation(self) -> None:
        consumed_at = datetime.now(UTC) - timedelta(days=2)
        meal_id = self._save_meal(consumed_at=consumed_at)
        edit_job = self._create_job(
            self._callback_payload("edit-saved-meal", f"nutrition:edit:{meal_id}"),
            "119",
        )
        with (
            patch("app.worker.answer_callback_query") as answer_callback,
            patch("app.worker.remove_inline_keyboard"),
            patch("app.worker.send_message", return_value="meal-edit-prompt"),
        ):
            process_inbound_event(edit_job)
        answer_callback.assert_called_once_with(
            "edit-saved-meal", "Edit started. Send a correction or cancel from the message."
        )

        with self.session_factory() as session:
            draft = session.scalar(select(NutritionDraft))
            assert draft is not None
            self.assertEqual(draft.target_log_id, meal_id)
            original = session.get(NutritionLog, meal_id)
            assert original is not None
            self.assertEqual(original.calories, 350)

        corrected = _meal("3 eggs and toast", 420, 30)
        correction_job = self._create_job(
            self._meal_payload("120", "/meal actually 3 eggs"), "120"
        )
        with (
            patch("app.worker.correct_nutrition", return_value=corrected),
            patch("app.worker.send_message", return_value="meal-edit-preview"),
        ):
            process_inbound_event(correction_job)

        with self.session_factory() as session:
            draft = session.scalar(select(NutritionDraft))
            assert draft is not None
            updated_draft_id = draft.id
            self.assertEqual(draft.target_log_id, meal_id)
            self.assertEqual(draft.calories, 420)
            original = session.get(NutritionLog, meal_id)
            assert original is not None
            self.assertEqual(original.calories, 350)

        confirm_job = self._create_job(
            self._callback_payload(
                "confirm-saved-meal-edit",
                f"nutrition:confirm:{updated_draft_id}",
            ),
            "121",
        )
        with (
            patch("app.worker.answer_callback_query") as answer_callback,
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(confirm_job)
        answer_callback.assert_called_once_with(
            "confirm-saved-meal-edit", "Saved meal updated."
        )

        with self.session_factory() as session:
            updated = session.get(NutritionLog, meal_id)
            assert updated is not None
            self.assertEqual(updated.description, "3 eggs and toast")
            self.assertEqual(updated.calories, 420)
            self.assertEqual(updated.protein_grams, 30)
            self.assertEqual(updated.consumed_at, consumed_at.replace(tzinfo=None))
            self.assertEqual(session.scalar(select(func.count(NutritionLog.id))), 1)
            self.assertIsNone(session.scalar(select(NutritionDraft)))

    def test_expired_confirmed_meal_edit_does_not_create_a_new_log(self) -> None:
        meal_id = self._save_meal()
        user_id = self._user_id()
        with self.session_factory() as session, session.begin():
            session.add(
                NutritionDraft(
                    user_id=user_id,
                    target_log_id=meal_id,
                    description="2 eggs and toast",
                    calories=350,
                    protein_grams=22,
                    carbohydrates_grams=30,
                    fat_grams=15,
                    fiber_grams=5,
                    created_at=datetime.now(UTC) - timedelta(hours=1),
                    expires_at=datetime.now(UTC) - timedelta(minutes=1),
                )
            )

        correction_job = self._create_job(
            self._meal_payload("127", "/meal actually 3 eggs"), "127"
        )
        with (
            patch("app.worker.correct_nutrition") as correct,
            patch("app.worker.extract_nutrition") as extract,
            patch("app.worker.send_message", return_value="expired-edit-response"),
        ):
            process_inbound_event(correction_job)
        correct.assert_not_called()
        extract.assert_not_called()
        with self.session_factory() as session:
            saved = session.get(NutritionLog, meal_id)
            assert saved is not None
            self.assertEqual(saved.calories, 350)
            self.assertEqual(session.scalar(select(func.count(NutritionLog.id))), 1)
            self.assertIsNone(session.scalar(select(NutritionDraft)))
            messages = list(session.scalars(select(OutboxMessage)))
        self.assertIn("saved meal is unchanged", messages[-1].payload["text"])

    def test_canceling_confirmed_meal_edit_preserves_saved_log(self) -> None:
        meal_id = self._save_meal()
        edit_job = self._create_job(
            self._callback_payload("edit-to-cancel", f"nutrition:edit:{meal_id}"),
            "122",
        )
        with (
            patch("app.worker.answer_callback_query"),
            patch("app.worker.remove_inline_keyboard"),
            patch("app.worker.send_message", return_value="cancel-meal-edit"),
        ):
            process_inbound_event(edit_job)
        with self.session_factory() as session:
            draft = session.scalar(select(NutritionDraft))
            assert draft is not None
            draft_id = draft.id

        cancel_job = self._create_job(
            self._callback_payload("cancel-saved-meal-edit", f"nutrition:cancel:{draft_id}"),
            "123",
        )
        with (
            patch("app.worker.answer_callback_query") as answer_callback,
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(cancel_job)
        answer_callback.assert_called_once_with(
            "cancel-saved-meal-edit",
            "Meal edit canceled. The saved meal is unchanged.",
        )
        with self.session_factory() as session:
            self.assertIsNotNone(session.get(NutritionLog, meal_id))
            self.assertIsNone(session.scalar(select(NutritionDraft)))

    def test_confirmed_meal_delete_requires_confirmation_and_can_be_canceled(self) -> None:
        meal_id = self._save_meal("lunch")
        delete_request = self._create_job(
            self._callback_payload("request-meal-delete", f"nutrition:delete:{meal_id}"),
            "124",
        )
        with (
            patch("app.worker.answer_callback_query") as answer_callback,
            patch("app.worker.remove_inline_keyboard"),
            patch("app.worker.send_message", return_value="meal-delete-prompt"),
        ):
            process_inbound_event(delete_request)
        answer_callback.assert_called_once_with(
            "request-meal-delete", "Please confirm deletion in the chat."
        )
        with self.session_factory() as session:
            prompt = next(
                message
                for message in reversed(list(session.scalars(select(OutboxMessage))))
                if message.provider_message_id == "meal-delete-prompt"
            )
        self.assertIn("nutrition:delete_confirm:", str(prompt.payload["reply_markup"]))
        self.assertIn("nutrition:delete_cancel:", str(prompt.payload["reply_markup"]))
        with self.session_factory() as session:
            self.assertIsNotNone(session.get(NutritionLog, meal_id))

        cancel_delete = self._create_job(
            self._callback_payload(
                "cancel-meal-delete",
                f"nutrition:delete_cancel:{meal_id}",
            ),
            "125",
        )
        with (
            patch("app.worker.answer_callback_query") as answer_callback,
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(cancel_delete)
        answer_callback.assert_called_once_with(
            "cancel-meal-delete", "Deletion canceled. The meal is unchanged."
        )
        with self.session_factory() as session:
            self.assertIsNotNone(session.get(NutritionLog, meal_id))

        edit_saved = self._create_job(
            self._callback_payload("edit-before-delete", f"nutrition:edit:{meal_id}"),
            "128",
        )
        with (
            patch("app.worker.answer_callback_query"),
            patch("app.worker.remove_inline_keyboard"),
            patch("app.worker.send_message", return_value="meal-edit-before-delete"),
        ):
            process_inbound_event(edit_saved)
        with self.session_factory() as session:
            self.assertIsNotNone(session.scalar(select(NutritionDraft)))

        confirm_delete = self._create_job(
            self._callback_payload(
                "confirm-meal-delete",
                f"nutrition:delete_confirm:{meal_id}",
            ),
            "126",
        )
        with (
            patch("app.worker.answer_callback_query") as answer_callback,
            patch("app.worker.remove_inline_keyboard"),
        ):
            process_inbound_event(confirm_delete)
        answer_callback.assert_called_once_with("confirm-meal-delete", "Meal deleted.")
        with self.session_factory() as session:
            self.assertIsNone(session.get(NutritionLog, meal_id))
            self.assertIsNone(session.scalar(select(NutritionDraft)))


if __name__ == "__main__":
    unittest.main()
