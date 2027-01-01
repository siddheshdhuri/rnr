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
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.fasting import fasting_calendar_start
from app.db.models import (
    Base, CardioActivity, ChannelUserLink, FastingLog, NutritionGoal, NutritionLog, UserProfile, WorkoutSession, WorkoutSet,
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

    def get_workout_frequency(self, init_data: str):
        return self.client.get(
            "/api/workouts/frequency", headers={"Authorization": f"tma {init_data}"}
        )

    def get_nutrition_history(self, init_data: str, offset: int = 0):
        return self.client.get(
            "/api/nutrition/history",
            params={"offset": offset},
            headers={"Authorization": f"tma {init_data}"},
        )

    def get_nutrition_trends(self, init_data: str):
        return self.client.get(
            "/api/nutrition/trends", headers={"Authorization": f"tma {init_data}"}
        )

    def get_exercises(self, init_data: str):
        return self.client.get(
            "/api/exercises", headers={"Authorization": f"tma {init_data}"}
        )

    def get_exercise_progress(self, init_data: str, exercise: str):
        return self.client.get(
            "/api/exercises/progress",
            params={"exercise": exercise},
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

    def test_fasting_history_is_private_paginated_and_timezone_aware(self) -> None:
        with self.sessions.begin() as session:
            me = self.add_user(session, "42")
            other = self.add_user(session, "43")
            session.add(FastingLog(user_id=me.id, started_at=datetime(2026, 3, 8, 6, 30, tzinfo=UTC), goal_hours=16))
            session.add(FastingLog(user_id=other.id, started_at=datetime(2026, 3, 8, 6, 30, tzinfo=UTC), goal_hours=18))
            session.add(FastingLog(
                user_id=other.id, started_at=datetime(2026, 2, 20, tzinfo=UTC),
                ended_at=datetime(2026, 2, 20, 1, tzinfo=UTC),
            ))
            for day in range(11):
                start = datetime(2026, 2, 1, tzinfo=UTC) + timedelta(days=day)
                session.add(FastingLog(user_id=me.id, started_at=start, ended_at=start + timedelta(hours=5)))

        headers = {"Authorization": f"tma {signed_init_data()}"}
        response = self.client.get("/api/fasting", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        data = response.json()
        self.assertEqual(data["active"]["started_at"], "2026-03-08T12:00:00+05:30")
        self.assertEqual(data["active"]["goal_hours"], 16)
        other_headers = {"Authorization": f"tma {signed_init_data(43)}"}
        self.assertEqual(self.client.get("/api/fasting", headers=other_headers).json()["active"]["goal_hours"], 18)
        self.assertEqual(len(data["fasts"]), 10)
        self.assertTrue(all(fast["goal_hours"] is None for fast in data["fasts"]))
        self.assertTrue(data["has_more"])
        self.assertEqual(len(self.client.get("/api/fasting?offset=10", headers=headers).json()["fasts"]), 1)
        self.assertEqual(self.client.get("/api/fasting").status_code, 401)
        self.assertEqual(self.client.get("/api/fasting?offset=-1", headers=headers).status_code, 422)

    def test_fasting_empty_and_database_error(self) -> None:
        with self.sessions.begin() as session:
            self.add_user(session, "42")
        headers = {"Authorization": f"tma {signed_init_data()}"}
        body = self.client.get("/api/fasting", headers=headers).json()
        self.assertIsNone(body["active"])
        self.assertEqual(body["fasts"], [])
        with patch("app.api.miniapp.get_session_factory", side_effect=SQLAlchemyError):
            self.assertEqual(self.client.get("/api/fasting", headers=headers).status_code, 503)

    def test_cardio_history_is_private_paginated_and_timezone_aware(self) -> None:
        with self.sessions.begin() as session:
            me = self.add_user(session, "42")
            other = self.add_user(session, "43")
            session.add(CardioActivity(
                user_id=other.id, activity="other user's run", duration_minutes=25,
                occurred_at=datetime(2026, 3, 10, 6, 30, tzinfo=UTC),
            ))
            session.add(CardioActivity(
                user_id=me.id, activity="walk", duration_minutes=20, distance=0, distance_unit="km",
                occurred_at=datetime(2026, 3, 8, 6, 30, tzinfo=UTC),
            ))
            for day in range(10):
                session.add(CardioActivity(
                    user_id=me.id, activity="run", duration_minutes=30,
                    occurred_at=datetime(2026, 2, 1, tzinfo=UTC) + timedelta(days=day),
                ))
        headers = {"Authorization": f"tma {signed_init_data()}"}
        response = self.client.get("/api/cardio", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        data = response.json()
        self.assertEqual(data["activities"][0]["logged_at"], "2026-03-08T12:00:00+05:30")
        self.assertEqual(data["activities"][0]["distance"], 0)
        self.assertFalse(data["activities"][0]["used_saved_time"])
        self.assertIsNone(data["activities"][1]["distance"])
        self.assertEqual(len(data["activities"]), 10)
        self.assertTrue(data["has_more"])
        self.assertEqual(len(self.client.get("/api/cardio?offset=10", headers=headers).json()["activities"]), 1)
        other_headers = {"Authorization": f"tma {signed_init_data(43)}"}
        self.assertEqual(self.client.get("/api/cardio", headers=other_headers).json()["activities"][0]["activity"], "other user's run")
        self.assertEqual(self.client.get("/api/cardio").status_code, 401)
        self.assertEqual(self.client.get("/api/cardio?offset=-1", headers=headers).status_code, 422)

    def test_cardio_empty_saved_time_and_database_error(self) -> None:
        with self.sessions.begin() as session:
            me = self.add_user(session, "42")
            user_id = me.id
        headers = {"Authorization": f"tma {signed_init_data()}"}
        self.assertEqual(self.client.get("/api/cardio", headers=headers).json()["activities"], [])
        with self.sessions.begin() as session:
            session.add(CardioActivity(user_id=user_id, activity="stairs", duration_minutes=15))
        item = self.client.get("/api/cardio", headers=headers).json()["activities"][0]
        self.assertTrue(item["used_saved_time"])
        self.assertIsNone(item["distance"])
        with patch("app.api.miniapp.get_session_factory", side_effect=SQLAlchemyError):
            self.assertEqual(self.client.get("/api/cardio", headers=headers).status_code, 503)

    def test_fasting_calendar_groups_longest_fast_by_local_end_date(self) -> None:
        with self.sessions.begin() as session:
            me = self.add_user(session, "42")
            me.timezone = "America/New_York"
            other = self.add_user(session, "43")
            session.add_all([
                FastingLog(user_id=me.id, started_at=datetime(2026, 6, 30, 20, tzinfo=UTC),
                           ended_at=datetime(2026, 7, 1, 4, tzinfo=UTC)),
                FastingLog(user_id=me.id, started_at=datetime(2026, 6, 30, 3, tzinfo=UTC),
                           ended_at=datetime(2026, 7, 1, 3, 59, tzinfo=UTC)),
                FastingLog(user_id=me.id, started_at=datetime(2026, 12, 30, 16, 30, tzinfo=UTC),
                           ended_at=datetime(2026, 12, 31, 4, 30, tzinfo=UTC)),
                FastingLog(user_id=me.id, started_at=datetime(2026, 12, 30, 16, 30, tzinfo=UTC),
                           ended_at=datetime(2026, 12, 31, 5, 30, tzinfo=UTC)),
                FastingLog(user_id=me.id, started_at=datetime(2026, 12, 31, 7, tzinfo=UTC),
                           ended_at=datetime(2026, 12, 31, 8, tzinfo=UTC)),
                FastingLog(user_id=me.id, started_at=datetime(2026, 10, 1, 10, tzinfo=UTC),
                           ended_at=datetime(2026, 10, 1, 10, tzinfo=UTC)),
                FastingLog(user_id=me.id, started_at=datetime(2026, 12, 29, 15, tzinfo=UTC),
                           ended_at=datetime(2026, 12, 29, 14, tzinfo=UTC)),
                FastingLog(user_id=me.id, started_at=datetime(2027, 1, 1, 1, 30, tzinfo=UTC),
                           ended_at=datetime(2027, 1, 1, 2, tzinfo=UTC)),
                FastingLog(user_id=me.id, started_at=datetime(2026, 12, 31, 20, tzinfo=UTC)),
                FastingLog(user_id=other.id, started_at=datetime(2026, 12, 30, 5, 30, tzinfo=UTC),
                           ended_at=datetime(2026, 12, 31, 5, 30, tzinfo=UTC)),
            ])

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                instant = datetime(2027, 1, 1, 1, 0, tzinfo=UTC)
                return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

        with patch("app.api.miniapp.datetime", FixedDateTime):
            response = self.client.get(
                "/api/fasting/calendar", headers={"Authorization": f"tma {signed_init_data()}"}
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        body = response.json()
        self.assertEqual((body["timezone"], body["first_date"], body["through_date"]),
                         ("America/New_York", "2026-07-01", "2026-12-31"))
        self.assertEqual(body["days"], [
            {"date": "2026-07-01", "longest_seconds": 28800, "fast_count": 1},
            {"date": "2026-10-01", "longest_seconds": 0, "fast_count": 1},
            {"date": "2026-12-30", "longest_seconds": 43200, "fast_count": 1},
            {"date": "2026-12-31", "longest_seconds": 46800, "fast_count": 2},
        ])
        self.assertEqual(body["invalid_fasts"], 1)

    def test_fasting_calendar_auth_empty_error_and_six_month_boundaries(self) -> None:
        with self.sessions.begin() as session:
            user = self.add_user(session, "42")
            user.timezone = None
        self.assertEqual(self.client.get("/api/fasting/calendar").status_code, 401)
        headers = {"Authorization": f"tma {signed_init_data()}"}
        body = self.client.get("/api/fasting/calendar", headers=headers).json()
        self.assertEqual(body["days"], [])
        self.assertEqual(body["timezone"], "UTC")
        self.assertFalse(body["timezone_configured"])
        with patch("app.api.miniapp.fasting_calendar", side_effect=SQLAlchemyError("private")):
            response = self.client.get("/api/fasting/calendar", headers=headers)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private", response.text)
        self.assertEqual(str(fasting_calendar_start(datetime(2024, 8, 31).date())), "2024-03-01")
        self.assertEqual(str(fasting_calendar_start(datetime(2025, 3, 15).date())), "2024-09-16")

    def test_fasting_calendar_duration_across_daylight_saving_transition(self) -> None:
        with self.sessions.begin() as session:
            me = self.add_user(session, "42")
            me.timezone = "America/New_York"
            session.add(FastingLog(
                user_id=me.id,
                started_at=datetime(2026, 3, 8, 6, 30, tzinfo=UTC),
                ended_at=datetime(2026, 3, 8, 7, 30, tzinfo=UTC),
            ))

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                instant = datetime(2026, 3, 9, 12, 0, tzinfo=UTC)
                return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

        with patch("app.api.miniapp.datetime", FixedDateTime):
            response = self.client.get(
                "/api/fasting/calendar", headers={"Authorization": f"tma {signed_init_data()}"}
            )
        self.assertEqual(response.json()["days"], [
            {"date": "2026-03-08", "longest_seconds": 3600, "fast_count": 1}
        ])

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

    def test_nutrition_history_uses_local_day_and_keeps_unknown_times_separate(self) -> None:
        with self.sessions.begin() as session:
            me = self.add_user(session, "42")
            me.timezone = "America/New_York"
            other = self.add_user(session, "43")
            session.add_all([
                NutritionLog(user_id=me.id, description="Before midnight",
                             consumed_at=datetime(2026, 3, 9, 3, 59, tzinfo=UTC),
                             calories=400, protein_grams=20),
                NutritionLog(user_id=me.id, description="Before DST change",
                             consumed_at=datetime(2026, 3, 8, 6, 30, tzinfo=UTC)),
                NutritionLog(user_id=me.id, description="Today",
                             consumed_at=datetime(2026, 3, 9, 4, 0, tzinfo=UTC)),
                NutritionLog(user_id=me.id, description="Undated",
                             created_at=datetime(2026, 3, 9, 8, 0, tzinfo=UTC)),
                NutritionLog(user_id=other.id, description="Private",
                             consumed_at=datetime(2026, 3, 8, 12, 0, tzinfo=UTC)),
            ])

        with patch("app.api.miniapp.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 3, 9, 12, 0, tzinfo=UTC)
            response = self.get_nutrition_history(signed_init_data())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        body = response.json()
        self.assertEqual(body["timezone"], "America/New_York")
        self.assertEqual([meal["description"] for meal in body["meals"]],
                         ["Undated", "Before midnight", "Before DST change"])
        self.assertTrue(body["meals"][0]["used_saved_time"])
        self.assertFalse(body["meals"][1]["used_saved_time"])
        self.assertEqual(body["meals"][1]["logged_at"], "2026-03-08T23:59:00-04:00")
        self.assertEqual(body["meals"][2]["logged_at"], "2026-03-08T01:30:00-05:00")
        self.assertEqual(body["meals"][1]["calories"], 400)
        self.assertIsNone(body["meals"][1]["fiber_grams"])

    def test_nutrition_history_paginates_and_requires_authentication(self) -> None:
        with self.sessions.begin() as session:
            me = self.add_user(session, "42")
            for day in range(11):
                session.add(NutritionLog(
                    user_id=me.id,
                    consumed_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=day),
                ))
        with patch("app.api.miniapp.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 3, 9, 12, 0, tzinfo=UTC)
            first = self.get_nutrition_history(signed_init_data()).json()
            second = self.get_nutrition_history(signed_init_data(), first["page_size"]).json()
            self.assertEqual(self.get_nutrition_history("", 0).status_code, 401)
            self.assertEqual(self.get_nutrition_history(signed_init_data(999)).status_code, 403)
            self.assertEqual(self.get_nutrition_history(signed_init_data(), -1).status_code, 422)

        self.assertEqual(len(first["meals"]), 10)
        self.assertTrue(first["has_more"])
        self.assertEqual(len(second["meals"]), 1)
        self.assertFalse(second["has_more"])
        self.assertGreater(first["meals"][0]["logged_at"], second["meals"][0]["logged_at"])
        self.assertTrue(
            {meal["id"] for meal in first["meals"]}.isdisjoint(
                {meal["id"] for meal in second["meals"]}
            )
        )

    def test_nutrition_history_reports_database_failure(self) -> None:
        with self.sessions.begin() as session:
            self.add_user(session, "42")
        with patch("app.api.miniapp.nutrition_history", side_effect=SQLAlchemyError("private")):
            response = self.get_nutrition_history(signed_init_data())
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private", response.text)

    def test_nutrition_trends_distinguish_unlogged_zero_and_incomplete_days(self) -> None:
        with self.sessions.begin() as session:
            me = self.add_user(session, "42")
            me.timezone = "America/Los_Angeles"
            other = self.add_user(session, "43")
            session.add_all([
                NutritionLog(user_id=me.id, consumed_at=datetime(2024, 3, 4, 7, 59, tzinfo=UTC),
                             calories=9999),
                NutritionLog(user_id=me.id, consumed_at=datetime(2024, 3, 4, 8, 0, tzinfo=UTC),
                             calories=100, protein_grams=5),
                NutritionLog(user_id=me.id, consumed_at=datetime(2024, 3, 6, 20, 0, tzinfo=UTC),
                             calories=0, protein_grams=0, carbohydrates_grams=0,
                             fat_grams=0, fiber_grams=0),
                NutritionLog(user_id=me.id, consumed_at=datetime(2024, 3, 7, 20, 0, tzinfo=UTC)),
                NutritionLog(user_id=me.id, consumed_at=datetime(2024, 3, 8, 20, 0, tzinfo=UTC),
                             calories=200, protein_grams=15),
                NutritionLog(user_id=me.id, consumed_at=datetime(2024, 3, 8, 21, 0, tzinfo=UTC),
                             calories=None, protein_grams=5),
                NutritionLog(user_id=me.id, consumed_at=datetime(2024, 3, 10, 8, 30, tzinfo=UTC),
                             calories=400, fiber_grams=5),
                NutritionLog(user_id=me.id, consumed_at=datetime(2024, 3, 10, 10, 30, tzinfo=UTC),
                             calories=500, fiber_grams=None),
                NutritionLog(user_id=me.id, consumed_at=datetime(2024, 3, 11, 7, 0, tzinfo=UTC),
                             calories=8888),
                NutritionLog(user_id=me.id, consumed_at=None, calories=7777),
                NutritionLog(user_id=other.id, consumed_at=datetime(2024, 3, 8, 20, 0, tzinfo=UTC),
                             calories=6666),
            ])

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                instant = datetime(2024, 3, 11, 1, 0, tzinfo=UTC)
                return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

        with patch("app.api.miniapp.datetime", FixedDateTime):
            response = self.get_nutrition_trends(signed_init_data())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        body = response.json()
        self.assertEqual(body["timezone"], "America/Los_Angeles")
        self.assertEqual([day["date"] for day in body["days"]],
                         [f"2024-03-{day:02d}" for day in range(4, 11)])
        days = {day["date"]: day for day in body["days"]}
        self.assertEqual(days["2024-03-04"]["totals"]["calories"], 100)
        self.assertEqual(days["2024-03-05"]["meal_count"], 0)
        self.assertTrue(all(value is None for value in days["2024-03-05"]["totals"].values()))
        self.assertEqual(days["2024-03-06"]["totals"]["calories"], 0)
        self.assertEqual(days["2024-03-06"]["meal_count"], 1)
        self.assertIsNone(days["2024-03-07"]["totals"]["calories"])
        self.assertEqual(days["2024-03-07"]["missing"]["calories"], 1)
        self.assertEqual(days["2024-03-08"]["totals"]["calories"], 200)
        self.assertEqual(days["2024-03-08"]["missing"]["calories"], 1)
        self.assertEqual(days["2024-03-08"]["totals"]["protein_grams"], 20)
        self.assertEqual(days["2024-03-10"]["meal_count"], 2)
        self.assertEqual(days["2024-03-10"]["totals"]["calories"], 900)
        self.assertEqual(days["2024-03-10"]["missing"]["fiber_grams"], 1)

    def test_nutrition_trends_auth_empty_and_database_error(self) -> None:
        with self.sessions.begin() as session:
            me = self.add_user(session, "42")
            me.timezone = None
        self.assertEqual(self.get_nutrition_trends("").status_code, 401)
        self.assertEqual(self.get_nutrition_trends(signed_init_data(999)).status_code, 403)
        result = self.get_nutrition_trends(signed_init_data()).json()
        self.assertFalse(result["timezone_configured"])
        self.assertEqual(result["timezone"], "UTC")
        self.assertEqual(len(result["days"]), 7)
        self.assertTrue(all(day["meal_count"] == 0 for day in result["days"]))
        with patch("app.api.miniapp.nutrition_meals_by_day", side_effect=SQLAlchemyError("private")):
            response = self.get_nutrition_trends(signed_init_data())
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private", response.text)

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

    def test_workout_frequency_groups_local_weeks_across_dst_and_limits_users(self) -> None:
        with self.sessions.begin() as session:
            me = self.add_user(session, "42")
            me.timezone = "America/Los_Angeles"
            other = self.add_user(session, "43")
            timestamps = [
                datetime(2024, 2, 19, 7, 59, tzinfo=UTC),
                datetime(2024, 2, 19, 8, 0, tzinfo=UTC),
                datetime(2024, 2, 26, 7, 59, tzinfo=UTC),
                datetime(2024, 2, 26, 8, 0, tzinfo=UTC),
                datetime(2024, 3, 4, 8, 0, tzinfo=UTC),
                datetime(2024, 3, 11, 6, 59, tzinfo=UTC),
                datetime(2024, 3, 11, 7, 0, tzinfo=UTC),
                datetime(2024, 3, 14, 7, 0, tzinfo=UTC),
            ]
            workouts = [WorkoutSession(user_id=me.id, started_at=value) for value in timestamps]
            session.add_all(workouts)
            session.add(WorkoutSession(
                user_id=me.id, created_at=datetime(2024, 3, 14, 6, 59, tzinfo=UTC)
            ))
            session.add(WorkoutSession(
                user_id=other.id, started_at=datetime(2024, 3, 11, 8, 0, tzinfo=UTC)
            ))
            session.flush()
            session.add_all([
                WorkoutSet(session_id=workouts[1].id, exercise="Squat", set_number=1),
                WorkoutSet(session_id=workouts[1].id, exercise="Squat", set_number=2),
            ])

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                instant = datetime(2024, 3, 14, 2, 0, tzinfo=UTC)
                return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

        with patch("app.api.miniapp.datetime", FixedDateTime):
            response = self.get_workout_frequency(signed_init_data())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        body = response.json()
        self.assertEqual(body["timezone"], "America/Los_Angeles")
        self.assertEqual(body["through_date"], "2024-03-13")
        self.assertEqual(
            [(week["week_start"], week["week_end"], week["sessions"], week["is_current"])
             for week in body["weeks"]],
            [
                ("2024-02-19", "2024-02-25", 2, False),
                ("2024-02-26", "2024-03-03", 1, False),
                ("2024-03-04", "2024-03-10", 2, False),
                ("2024-03-11", "2024-03-17", 2, True),
            ],
        )
        without_sets = body["weeks"][1]
        self.assertEqual(without_sets["active_days"], 1)
        self.assertEqual(without_sets["total_sets"], 0)
        self.assertEqual(without_sets["sets_per_active_day"], 0)
        self.assertEqual(without_sets["exercises"], [])

    def test_workout_frequency_auth_empty_and_database_error(self) -> None:
        with self.sessions.begin() as session:
            me = self.add_user(session, "42")
            me.timezone = None
        self.assertEqual(self.get_workout_frequency("").status_code, 401)
        self.assertEqual(self.get_workout_frequency(signed_init_data(999)).status_code, 403)
        result = self.get_workout_frequency(signed_init_data()).json()
        self.assertEqual(result["timezone"], "UTC")
        self.assertFalse(result["timezone_configured"])
        self.assertEqual([week["sessions"] for week in result["weeks"]], [0, 0, 0, 0])
        self.assertEqual([week["is_current"] for week in result["weeks"]], [False, False, False, True])
        self.assertTrue(all(week["total_sets"] == 0 and week["active_days"] == 0
                            and week["sets_per_active_day"] is None
                            and week["exercises"] == [] for week in result["weeks"]))
        with patch("app.api.miniapp.workout_weekly_counts", side_effect=SQLAlchemyError("private")):
            response = self.get_workout_frequency(signed_init_data())
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private", response.text)

    def test_workout_frequency_summarizes_sets_and_distinct_local_active_days(self) -> None:
        with self.sessions.begin() as session:
            me = self.add_user(session, "42")
            me.timezone = "America/New_York"
            other = self.add_user(session, "43")
            first = WorkoutSession(user_id=me.id, started_at=datetime(2024, 3, 4, 5, 0, tzinfo=UTC))
            second = WorkoutSession(user_id=me.id, started_at=datetime(2024, 3, 4, 20, 0, tzinfo=UTC))
            dst = WorkoutSession(user_id=me.id, started_at=datetime(2024, 3, 10, 7, 30, tzinfo=UTC))
            fallback = WorkoutSession(user_id=me.id, created_at=datetime(2024, 3, 10, 3, 0, tzinfo=UTC))
            before = WorkoutSession(user_id=me.id, started_at=datetime(2024, 3, 4, 4, 59, tzinfo=UTC))
            after = WorkoutSession(user_id=me.id, started_at=datetime(2024, 3, 11, 4, 0, tzinfo=UTC))
            private = WorkoutSession(user_id=other.id, started_at=datetime(2024, 3, 4, 6, 0, tzinfo=UTC))
            session.add_all([first, second, dst, fallback, before, after, private])
            session.flush()
            session.add_all([
                WorkoutSet(session_id=first.id, exercise=" Bench  Press ", set_number=1),
                WorkoutSet(session_id=first.id, exercise=" Bench  Press ", set_number=2),
                WorkoutSet(session_id=first.id, exercise="bench press", set_number=3),
                WorkoutSet(session_id=first.id, exercise="Squat", set_number=1),
                WorkoutSet(session_id=second.id, exercise="squat", set_number=1),
                WorkoutSet(session_id=second.id, exercise="squat", set_number=2),
                WorkoutSet(session_id=dst.id, exercise="Row", set_number=1),
                WorkoutSet(session_id=dst.id, exercise=" ", set_number=1),
                WorkoutSet(session_id=before.id, exercise="Other week", set_number=1),
                WorkoutSet(session_id=after.id, exercise="Future week", set_number=1),
                WorkoutSet(session_id=private.id, exercise="Private", set_number=1),
            ])

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                instant = datetime(2024, 3, 10, 12, 0, tzinfo=UTC)
                return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

        with patch("app.api.miniapp.datetime", FixedDateTime):
            result = self.get_workout_frequency(signed_init_data()).json()
        week = result["weeks"][-1]
        self.assertEqual((week["sessions"], week["active_days"], week["total_sets"]), (4, 3, 8))
        self.assertEqual(week["exercise_count"], 3)
        self.assertAlmostEqual(week["sets_per_active_day"], 8 / 3)
        self.assertEqual(week["exercises"], [
            {"name": "Bench Press", "sets": 3},
            {"name": "Squat", "sets": 3},
            {"name": "Exercise not recorded", "sets": 1},
            {"name": "Row", "sets": 1},
        ])
        self.assertEqual(result["weeks"][-2]["exercises"], [{"name": "Other week", "sets": 1}])

    def test_exercise_progress_selects_heaviest_per_session_and_excludes_invalid_sets(self) -> None:
        with self.sessions.begin() as session:
            me = self.add_user(session, "42")
            other = self.add_user(session, "43")
            first = WorkoutSession(user_id=me.id, started_at=datetime(2026, 1, 1, 23, 30, tzinfo=UTC))
            second = WorkoutSession(user_id=me.id, created_at=datetime(2026, 1, 3, 10, 0, tzinfo=UTC))
            unweighted = WorkoutSession(user_id=me.id, started_at=datetime(2026, 1, 4, tzinfo=UTC))
            private = WorkoutSession(user_id=other.id, started_at=datetime(2026, 1, 5, tzinfo=UTC))
            session.add_all([first, second, unweighted, private])
            session.flush()
            session.add_all([
                WorkoutSet(session_id=first.id, exercise=" Bench   Press ", set_number=1,
                           reps=3, weight=120, weight_unit="lb"),
                WorkoutSet(session_id=first.id, exercise="bench press", set_number=2,
                           reps=8, weight=50, weight_unit="kg"),
                WorkoutSet(session_id=first.id, exercise="bench press", set_number=3,
                           reps=6, weight=120, weight_unit="lbs"),
                WorkoutSet(session_id=first.id, exercise="bench press", set_number=4,
                           reps=8, weight=99, weight_unit=None),
                WorkoutSet(session_id=first.id, exercise="bench press", set_number=5,
                           reps=8, weight=99, weight_unit="stone"),
                WorkoutSet(session_id=second.id, exercise="BENCH PRESS", set_number=1,
                           reps=None, weight=45, weight_unit="kilograms"),
                WorkoutSet(session_id=unweighted.id, exercise="bench press", set_number=1,
                           reps=10, weight=None, weight_unit=None),
                WorkoutSet(session_id=private.id, exercise="bench press", set_number=1,
                           reps=1, weight=999, weight_unit="kg"),
                WorkoutSet(session_id=private.id, exercise="Private lift", set_number=1,
                           reps=1, weight=999, weight_unit="kg"),
            ])

        options = self.get_exercises(signed_init_data())
        self.assertEqual(options.status_code, 200)
        self.assertEqual(options.headers["cache-control"], "no-store")
        self.assertEqual([entry["key"] for entry in options.json()["exercises"]], ["bench press"])
        response = self.get_exercise_progress(signed_init_data(), " BENCH  PRESS ")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        body = response.json()
        self.assertEqual(body["timezone"], "Asia/Kolkata")
        self.assertEqual(body["excluded_sets"], 3)
        self.assertEqual(body["sessions_without_valid_weight"], 1)
        self.assertEqual(len(body["points"]), 2)
        first_point, second_point = body["points"]
        self.assertEqual(first_point["logged_at"], "2026-01-02T05:00:00+05:30")
        self.assertAlmostEqual(first_point["weight_kg"], 120 * 0.45359237)
        self.assertEqual((first_point["original_weight"], first_point["original_unit"]), (120, "lbs"))
        self.assertEqual(first_point["reps"], 6)
        self.assertEqual(second_point["weight_kg"], 45)
        self.assertIsNone(second_point["reps"])
        self.assertTrue(second_point["used_saved_time"])
        self.assertEqual(self.get_exercise_progress(signed_init_data(), "Private lift").status_code, 404)

    def test_exercise_progress_handles_empty_history_and_authentication(self) -> None:
        with self.sessions.begin() as session:
            me = self.add_user(session, "42")
            workout = WorkoutSession(user_id=me.id)
            session.add(workout)
            session.flush()
            session.add(WorkoutSet(
                session_id=workout.id, exercise="Pull-up", set_number=1,
                reps=5, weight=None, weight_unit=None,
            ))
        result = self.get_exercise_progress(signed_init_data(), "pull-up").json()
        self.assertEqual(result["points"], [])
        self.assertEqual((result["excluded_sets"], result["sessions_without_valid_weight"]), (1, 1))
        self.assertEqual(self.get_exercises("").status_code, 401)
        self.assertEqual(self.get_exercise_progress("", "pull-up").status_code, 401)
        self.assertEqual(self.get_exercise_progress(signed_init_data(999), "pull-up").status_code, 403)
        self.assertEqual(self.get_exercise_progress(signed_init_data(), "").status_code, 422)

    def test_exercise_progress_reports_database_failure(self) -> None:
        with self.sessions.begin() as session:
            self.add_user(session, "42")
        with patch("app.api.miniapp.exercise_progress", side_effect=SQLAlchemyError("private")):
            response = self.get_exercise_progress(signed_init_data(), "squat")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private", response.text)


if __name__ == "__main__":
    unittest.main()
