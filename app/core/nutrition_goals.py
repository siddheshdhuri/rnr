from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


NutritionGoalType = Literal["fat_loss", "recomp", "muscle_gain", "endurance"]


class NutritionGoalInputs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    age: int = Field(strict=True, ge=18, le=100)
    equation_sex: Literal["female", "male"]
    height_cm: float = Field(strict=True, ge=130, le=230, allow_inf_nan=False)
    weight_kg: float = Field(strict=True, ge=35, le=300, allow_inf_nan=False)
    training_sessions_per_week: int = Field(strict=True, ge=0, le=14)
    average_steps_per_day: int = Field(strict=True, ge=0, le=50000)
    goal: NutritionGoalType


class NutritionTargets(BaseModel):
    model_config = ConfigDict(extra="forbid")

    estimated_maintenance_calories: int = Field(ge=1, le=10000)
    calorie_adjustment_percent: int = Field(ge=-10, le=10)
    calories: int = Field(ge=1200, le=10000)
    protein_grams: int = Field(ge=1, le=1000)
    carbohydrates_grams: int = Field(ge=0, le=2000)
    fat_grams: int = Field(ge=1, le=1000)
    fiber_grams: int = Field(ge=1, le=100)
    goal: NutritionGoalType


_GOAL_LABELS = {
    "fat_loss": "Fat loss",
    "recomp": "Maintenance / recomp",
    "muscle_gain": "Muscle gain",
    "endurance": "Endurance / performance",
}


def goal_label(goal: str) -> str:
    return _GOAL_LABELS.get(goal, "Custom goal")


def _activity_factor(
    training_sessions_per_week: int,
    average_steps_per_day: int,
) -> float:
    step_factor = (
        1.65
        if average_steps_per_day >= 10000
        else 1.50
        if average_steps_per_day >= 7500
        else 1.35
        if average_steps_per_day >= 5000
        else 1.20
    )
    training_factor = (
        1.65
        if training_sessions_per_week >= 5
        else 1.50
        if training_sessions_per_week >= 3
        else 1.35
        if training_sessions_per_week >= 1
        else 1.20
    )
    return max(step_factor, training_factor)


def _round_to_nearest_50(value: float) -> int:
    return int(value / 50 + 0.5) * 50


def calculate_nutrition_targets(inputs: NutritionGoalInputs) -> NutritionTargets:
    sex_adjustment = 5 if inputs.equation_sex == "male" else -161
    resting_calories = (
        10 * inputs.weight_kg
        + 6.25 * inputs.height_cm
        - 5 * inputs.age
        + sex_adjustment
    )
    maintenance = _round_to_nearest_50(
        resting_calories
        * _activity_factor(
            inputs.training_sessions_per_week,
            inputs.average_steps_per_day,
        )
    )

    adjustment_by_goal: dict[NutritionGoalType, int] = {
        "fat_loss": -10,
        "recomp": 0,
        "muscle_gain": 10,
        "endurance": 0,
    }
    target_calories = _round_to_nearest_50(
        maintenance * (1 + adjustment_by_goal[inputs.goal] / 100)
    )
    if target_calories < 1200:
        raise ValueError(
            "The estimate is below the calculator's 1,200 kcal minimum. "
            "Use a registered dietitian or clinician to set an appropriate target."
        )

    protein_per_kg = 2.0 if inputs.goal == "fat_loss" else 1.8
    protein_grams = round(inputs.weight_kg * protein_per_kg)
    fat_percent_by_goal: dict[NutritionGoalType, int] = {
        "fat_loss": 25,
        "recomp": 30,
        "muscle_gain": 25,
        "endurance": 25,
    }
    fat_grams = round(
        target_calories * fat_percent_by_goal[inputs.goal] / 100 / 9
    )
    carbohydrate_calories = (
        target_calories - protein_grams * 4 - fat_grams * 9
    )
    if carbohydrate_calories < 0:
        raise ValueError(
            "The estimate cannot fit the proposed protein and fat targets. "
            "Use a registered dietitian or clinician to set appropriate targets."
        )
    carbohydrates_grams = round(carbohydrate_calories / 4)
    fiber_by_goal: dict[NutritionGoalType, int] = {
        "fat_loss": 35,
        "recomp": 30,
        "muscle_gain": 30,
        "endurance": 25,
    }
    return NutritionTargets(
        estimated_maintenance_calories=maintenance,
        calorie_adjustment_percent=adjustment_by_goal[inputs.goal],
        calories=target_calories,
        protein_grams=protein_grams,
        carbohydrates_grams=carbohydrates_grams,
        fat_grams=fat_grams,
        fiber_grams=fiber_by_goal[inputs.goal],
        goal=inputs.goal,
    )
