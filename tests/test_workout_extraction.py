import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from pydantic import SecretStr, ValidationError

from app.adapters.llm import (
    WorkoutExtractionError,
    correct_workout,
    extract_workout,
    extract_workout_sets,
)
from app.core.workout import (
    WorkoutExtraction,
    WorkoutSetBatch,
    classify_exercise,
    format_workout_preview,
)


class WorkoutExtractionTests(unittest.TestCase):
    def test_classifies_common_exercises_conservatively(self) -> None:
        self.assertEqual(classify_exercise("Dumbbell bench press"), "Upper body")
        self.assertEqual(classify_exercise("Cable row"), "Upper body")
        self.assertEqual(classify_exercise("Leg press"), "Lower body")
        self.assertEqual(classify_exercise("Bulgarian split squat"), "Lower body")
        self.assertEqual(classify_exercise("Plank"), "Unclassified")
        self.assertEqual(classify_exercise("Kettlebell swing"), "Unclassified")

    def test_validates_and_formats_strength_workout(self) -> None:
        extraction = WorkoutExtraction.model_validate(
            {
                "status": "workout",
                "exercises": [
                    {
                        "name": " Bench press ",
                        "sets": [
                            {"reps": 8, "weight": 60, "weight_unit": "kilograms"},
                            {"reps": 6, "weight": None, "weight_unit": None},
                        ],
                    },
                    {
                        "name": "Dumbbell curl",
                        "sets": [{"reps": 10, "weight": 20, "weight_unit": "pounds"}],
                    },
                    {
                        "name": "Pull-up",
                        "sets": [{"reps": 8, "weight": None, "weight_unit": None}],
                    },
                ],
            }
        )

        self.assertEqual(extraction.exercises[0].name, "Bench press")
        self.assertEqual(extraction.exercises[0].sets[0].weight_unit, "kg")
        self.assertEqual(extraction.exercises[1].sets[0].weight_unit, "lb")
        preview = format_workout_preview(extraction.exercises)
        self.assertIn("8 reps @ 60 kg", preview)
        self.assertIn("6 reps @ bodyweight / unspecified weight", preview)
        self.assertIn("10 reps @ 20 lb", preview)
        self.assertIn("Pull-up: 8 reps @ bodyweight / unspecified weight", preview)
        edit_preview = format_workout_preview(
            extraction.exercises, updated=True, editing_existing=True
        )
        self.assertIn("Your saved workout won't change until you confirm", edit_preview)

    def test_rejects_inconsistent_or_unbounded_extraction(self) -> None:
        with self.assertRaises(ValidationError):
            WorkoutExtraction.model_validate(
                {
                    "status": "workout",
                    "exercises": [
                        {
                            "name": "Squat",
                            "sets": [{"reps": 10, "weight": 40, "weight_unit": None}],
                        }
                    ],
                }
            )

    def test_calls_digitalocean_agent_chat_endpoint_with_bearer_access_key(self) -> None:
        output = {
            "status": "workout",
            "exercises": [
                {
                    "name": "Squat",
                    "sets": [{"reps": 5, "weight": 80, "weight_unit": "kg"}],
                }
            ],
        }
        response = httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(output)}}]},
        )
        settings = SimpleNamespace(
            llm_api_key=SecretStr("test-agent-access-key"),
            llm_agent_endpoint="https://agent.example/",
        )
        with (
            patch("app.adapters.llm.get_settings", return_value=settings),
            patch("app.adapters.llm.httpx.post", return_value=response) as post,
        ):
            extraction = extract_workout("I squatted 5 reps at 80 kilograms")

        self.assertEqual(extraction.status, "workout")
        self.assertEqual(
            post.call_args.args[0],
            "https://agent.example/api/v1/chat/completions",
        )
        self.assertEqual(
            post.call_args.kwargs["headers"]["Authorization"],
            "Bearer test-agent-access-key",
        )

    def test_sends_current_workout_with_correction_request(self) -> None:
        output = {
            "status": "workout",
            "exercises": [
                {
                    "name": "Bench press",
                    "sets": [{"reps": 8, "weight": 42.5, "weight_unit": "kg"}],
                }
            ],
        }
        response = httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(output)}}]},
        )
        settings = SimpleNamespace(
            llm_api_key=SecretStr("test-agent-access-key"),
            llm_agent_endpoint="https://agent.example",
        )
        current = WorkoutExtraction.model_validate(
            {
                "status": "workout",
                "exercises": [
                    {
                        "name": "Bench press",
                        "sets": [{"reps": 8, "weight": 40, "weight_unit": "kg"}],
                    }
                ],
            }
        )
        with (
            patch("app.adapters.llm.get_settings", return_value=settings),
            patch("app.adapters.llm.httpx.post", return_value=response) as post,
        ):
            updated = correct_workout(
                "Bench was 42.5 kg, not 40 kg", current.exercises
            )

        self.assertEqual(updated.exercises[0].sets[0].weight, 42.5)
        messages = post.call_args.kwargs["json"]["messages"]
        correction_request = json.loads(messages[1]["content"])
        self.assertEqual(correction_request["correction"], "Bench was 42.5 kg, not 40 kg")
        self.assertEqual(
            correction_request["current_workout"][0]["sets"][0]["weight"],
            40,
        )

    def test_extracts_only_new_sets_with_current_exercise_context(self) -> None:
        output = {
            "status": "sets",
            "entries": [
                {
                    "exercise": "Deadlift",
                    "set": {"reps": 6, "weight": 100, "weight_unit": "kg"},
                }
            ],
        }
        response = httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(output)}}]},
        )
        settings = SimpleNamespace(
            llm_api_key=SecretStr("test-agent-access-key"),
            llm_agent_endpoint="https://agent.example",
        )
        with (
            patch("app.adapters.llm.get_settings", return_value=settings),
            patch("app.adapters.llm.httpx.post", return_value=response) as post,
        ):
            batch = extract_workout_sets(
                "6 reps 100 kg", ["Deadlift"], "Deadlift"
            )

        self.assertIsInstance(batch, WorkoutSetBatch)
        self.assertEqual(batch.entries[0].exercise, "Deadlift")
        self.assertEqual(batch.entries[0].set.reps, 6)
        data = json.loads(post.call_args.kwargs["json"]["messages"][1]["content"])
        self.assertEqual(data["current_exercise"], "Deadlift")
        self.assertEqual(data["existing_exercises"], ["Deadlift"])

    def test_invalid_agent_response_fails_without_echoing_workout_text(self) -> None:
        response = httpx.Response(
            200,
            json={"choices": [{"message": {"content": "not json"}}]},
        )
        settings = SimpleNamespace(
            llm_api_key=SecretStr("test-agent-access-key"),
            llm_agent_endpoint="https://agent.example",
        )
        private_text = "my private workout details"
        with (
            patch("app.adapters.llm.get_settings", return_value=settings),
            patch("app.adapters.llm.httpx.post", return_value=response),
        ):
            with self.assertRaises(WorkoutExtractionError) as raised:
                extract_workout(private_text)

        self.assertNotIn(private_text, str(raised.exception))


if __name__ == "__main__":
    unittest.main()
