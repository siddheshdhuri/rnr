import base64
import json
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

from fastapi.testclient import TestClient
from nacl.signing import SigningKey
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.models import (
    Base, ChannelUserLink, NutritionGoal, NutritionLog, UserProfile, WorkoutSession, WorkoutSet,
)
from app.main import app

BOT_ID = 123456
SIGNING_KEY = SigningKey.generate()


def signed_init_data(
    user_id: int = 42, *, bot_id: int = BOT_ID, age: timedelta = timedelta()
) -> str:
    fields = {
        "auth_date": str(int((datetime.now(UTC) - age).timestamp())),
        "query_id": "query",
        "user": json.dumps({"id": user_id, "first_name": "Test"}),
    }
    check_string = "\n".join(
        [f"{bot_id}:WebAppData", *(f"{key}={fields[key]}" for key in sorted(fields))]
    )
    signature = SIGNING_KEY.sign(check_string.encode()).signature
    fields["signature"] = base64.urlsafe_b64encode(signature).decode().rstrip("=")
    fields["hash"] = "unused"
    return urlencode(fields)


class MiniAppApiTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        Base.metadata.create_all(engine)
        self.sessions = sessionmaker(bind=engine, expire_on_commit=False)
        for patcher in (
            patch("app.api.auth.get_session_factory", return_value=self.sessions),
            patch("app.api.miniapp.get_session_factory", return_value=self.sessions),
            patch(
                "app.api.auth.get_settings",
                return_value=SimpleNamespace(telegram_bot_id=BOT_ID),
            ),
            patch(
                "app.api.auth.TELEGRAM_PUBLIC_KEY",
                SIGNING_KEY.verify_key.encode().hex(),
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def add_user(self, session: Session, telegram_id: str) -> UserProfile:
        profile = UserProfile(timezone="Asia/Kolkata")
        session.add(profile)
        session.flush()
        session.add(
            ChannelUserLink(
                user_id=profile.id,
                provider="telegram",
                provider_user_id=telegram_id,
                provider_chat_id=telegram_id,
            )
        )
        return profile

    def get_day(self, init_data: str):
        return self.client.get(
            "/api/nutrition/day", headers={"Authorization": f"tma {init_data}"}
        )

    def get_workouts(self, init_data: str, offset: int = 0):
        return self.client.get(
            "/api/workouts",
            params={"offset": offset},
            headers={"Authorization": f"tma {init_data}"},
        )

    def test_rejects_untrusted_requests(self) -> None:
        with self.sessions.begin() as session:
            self.add_user(session, "42")
        cases = {
            "tampered": signed_init_data().replace("Test", "Evil"),
            "other bot": signed_init_data(bot_id=BOT_ID + 1),
            "expired": signed_init_data(age=timedelta(hours=25)),
            "empty": "",
            "garbage": "not-init-data",
        }

        for label, init_data in cases.items():
            with self.subTest(label):
                self.assertEqual(self.get_day(init_data).status_code, 401)
        self.assertEqual(self.client.get("/api/nutrition/day").status_code, 401)

    def test_unknown_telegram_user_is_told_to_start_the_bot(self) -> None:
        response = self.get_day(signed_init_data(999))

        self.assertEqual(response.status_code, 403)
        self.assertIn("/start", response.json()["detail"])

    def test_returns_only_the_signed_in_users_meals_for_today(self) -> None:
        now = datetime.now(UTC)
        with self.sessions.begin() as session:
            me = self.add_user(session, "42")
            other = self.add_user(session, "43")
            session.add_all(
                [
                    NutritionLog(
                        user_id=me.id, consumed_at=now, description="Oats",
                        calories=400, protein_grams=20,
                    ),
                    NutritionLog(
                        user_id=me.id, consumed_at=now, description="Snack", calories=100,
                    ),
                    NutritionLog(
                        user_id=me.id, consumed_at=now - timedelta(days=2),
                        description="Old", calories=900,
                    ),
                    NutritionLog(
                        user_id=other.id, consumed_at=now, description="Theirs",
                        calories=700,
                    ),
                    NutritionGoal(
                        user_id=me.id, goal="fat_loss", calories=2000, protein_grams=150,
                        carbohydrates_grams=200, fat_grams=60, fiber_grams=35,
                    ),
                ]
            )

        response = self.get_day(signed_init_data())

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["timezone"], "Asia/Kolkata")
        self.assertEqual({meal["description"] for meal in body["meals"]}, {"Oats", "Snack"})
        self.assertEqual(body["totals"]["calories"], 500)
        self.assertEqual(body["totals"]["protein_grams"], 20)
        self.assertEqual(body["missing"]["protein_grams"], 1)
        self.assertIsNone(body["totals"]["fiber_grams"])
        self.assertEqual(body["goal"]["calories"], 2000)
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_workouts_are_user_scoped_and_show_local_times_and_set_details(self) -> None:
        with self.sessions.begin() as session:
            me = self.add_user(session, "42")
            other = self.add_user(session, "43")
            workout = WorkoutSession(
                user_id=me.id,
                started_at=datetime(2026, 1, 1, 22, 0, tzinfo=UTC),
                ended_at=datetime(2026, 1, 1, 23, 0, tzinfo=UTC),
            )
            private = WorkoutSession(user_id=other.id)
            session.add_all([workout, private])
            session.flush()
            session.add_all([
                WorkoutSet(session_id=workout.id, exercise="Squat", set_number=2,
                           reps=None, weight=None, weight_unit=None),
                WorkoutSet(session_id=workout.id, exercise="Squat", set_number=1,
                           reps=8, weight=40, weight_unit="kg"),
                WorkoutSet(session_id=private.id, exercise="Private", set_number=1,
                           reps=5, weight=20, weight_unit="lb"),
            ])

        response = self.get_workouts(signed_init_data())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        body = response.json()
        self.assertEqual(body["timezone"], "Asia/Kolkata")
        self.assertEqual(len(body["workouts"]), 1)
        saved = body["workouts"][0]
        self.assertEqual(saved["logged_at"], "2026-01-02T03:30:00+05:30")
        self.assertEqual(saved["ended_at"], "2026-01-02T04:30:00+05:30")
        self.assertFalse(saved["used_saved_time"])
        self.assertEqual([e["name"] for e in saved["exercises"]], ["Squat"])
        sets = saved["exercises"][0]["sets"]
        self.assertEqual([item["set_number"] for item in sets], [1, 2])
        self.assertEqual((sets[0]["reps"], sets[0]["weight"], sets[0]["weight_unit"]), (8, 40, "kg"))
        self.assertIsNone(sets[1]["reps"])
        self.assertIsNone(sets[1]["weight"])
        self.assertFalse(body["has_more"])

    def test_workout_history_is_paginated_and_handles_missing_start_and_sets(self) -> None:
        with self.sessions.begin() as session:
            me = self.add_user(session, "42")
            for day in range(11):
                session.add(WorkoutSession(
                    user_id=me.id, created_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=day)
                ))

        first = self.get_workouts(signed_init_data()).json()
        second = self.get_workouts(signed_init_data(), offset=first["page_size"]).json()
        self.assertEqual(len(first["workouts"]), 10)
        self.assertTrue(first["has_more"])
        self.assertEqual(len(second["workouts"]), 1)
        self.assertFalse(second["has_more"])
        self.assertTrue(first["workouts"][0]["used_saved_time"])
        self.assertEqual(first["workouts"][0]["exercises"], [])
        self.assertGreater(first["workouts"][0]["logged_at"], second["workouts"][0]["logged_at"])
        self.assertTrue(
            {w["id"] for w in first["workouts"]}.isdisjoint({w["id"] for w in second["workouts"]})
        )

    def test_workout_history_requires_authentication_and_valid_offset(self) -> None:
        with self.sessions.begin() as session:
            self.add_user(session, "42")
        self.assertEqual(self.get_workouts("").status_code, 401)
        self.assertEqual(self.get_workouts(signed_init_data(999)).status_code, 403)
        self.assertEqual(self.get_workouts(signed_init_data(), offset=-1).status_code, 422)
        self.assertEqual(self.get_workouts(signed_init_data()).json()["workouts"], [])


if __name__ == "__main__":
    unittest.main()
