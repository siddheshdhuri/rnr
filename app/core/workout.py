import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def normalize_weight_unit(value: str) -> str:
    normalized = value.casefold().strip()
    if normalized in ("kg", "kilogram", "kilograms"):
        return "kg"
    if normalized in ("lb", "lbs", "pound", "pounds"):
        return "lb"
    return normalized


class WorkoutSetDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reps: int = Field(ge=1, le=200, strict=True)
    weight: float | None = Field(default=None, gt=0, le=1000)
    weight_unit: Literal["kg", "lb"] | None = None

    @field_validator("weight", mode="before")
    @classmethod
    def validate_weight_number(cls, value: object) -> object:
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, (int, float))
        ):
            raise ValueError("weight must be a number or null")
        return value

    @field_validator("weight_unit", mode="before")
    @classmethod
    def normalize_weight_unit(cls, value: object) -> object:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("weight_unit must be kg, lb, or null")
        return normalize_weight_unit(value)

    @model_validator(mode="after")
    def require_unit_for_weight(self) -> "WorkoutSetDraft":
        if (self.weight is None) != (self.weight_unit is None):
            raise ValueError("weight and weight_unit must both be set or both be null")
        return self


class ExerciseDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    sets: list[WorkoutSetDraft] = Field(min_length=1, max_length=30)

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("exercise name cannot be blank")
        return normalized


class WorkoutExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["workout", "not_workout", "needs_clarification"]
    exercises: list[ExerciseDraft] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def validate_extraction(self) -> "WorkoutExtraction":
        if self.status == "workout" and not self.exercises:
            raise ValueError("workout extraction must include exercises")
        if self.status != "workout" and self.exercises:
            raise ValueError("non-workout extraction must not include exercises")
        if sum(len(exercise.sets) for exercise in self.exercises) > 30:
            raise ValueError("workout contains too many sets")
        return self


class WorkoutSetEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exercise: str = Field(min_length=1, max_length=80)
    set: WorkoutSetDraft

    @field_validator("exercise")
    @classmethod
    def normalize_exercise(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("exercise name cannot be blank")
        return normalized


class WorkoutSetBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["sets", "not_workout", "needs_clarification"]
    entries: list[WorkoutSetEntry] = Field(default_factory=list, max_length=30)

    @model_validator(mode="after")
    def validate_batch(self) -> "WorkoutSetBatch":
        if self.status == "sets" and not self.entries:
            raise ValueError("a set batch must include at least one set")
        if self.status != "sets" and self.entries:
            raise ValueError("non-set responses must not include set entries")
        return self


def classify_exercise(name: str) -> Literal["Upper body", "Lower body", "Unclassified"]:
    normalized = " ".join(re.findall(r"[a-z0-9]+", name.casefold()))
    tokens = set(normalized.split())
    compact = normalized.replace(" ", "")

    lower_body_terms = {
        "calf",
        "calves",
        "deadlift",
        "glute",
        "hamstring",
        "hip",
        "leg",
        "lunge",
        "quad",
        "quads",
        "rdl",
        "romanian",
        "squat",
        "stepup",
    }
    if tokens & lower_body_terms or "bulgarian" in tokens or "stepup" in compact:
        return "Lower body"

    upper_body_terms = {
        "arm",
        "arms",
        "back",
        "bench",
        "bicep",
        "biceps",
        "chinup",
        "chest",
        "curl",
        "delt",
        "deltoid",
        "dip",
        "fly",
        "flye",
        "lat",
        "military",
        "overhead",
        "pec",
        "press",
        "pullup",
        "pulldown",
        "push",
        "pushup",
        "rear",
        "row",
        "shoulder",
        "tricep",
        "triceps",
    }
    if tokens & upper_body_terms or any(
        term in compact for term in ("pullup", "chinup", "pulldown", "pushup")
    ):
        return "Upper body"
    return "Unclassified"


def format_workout_preview(
    exercises: list[ExerciseDraft],
    *,
    updated: bool = False,
    editing_existing: bool = False,
) -> str:
    header = "Updated workout preview:" if updated else "Please confirm this workout:"
    lines = [header]
    for exercise in exercises:
        set_summaries = []
        for workout_set in exercise.sets:
            weight = (
                f"{workout_set.weight:g} {workout_set.weight_unit}"
                if workout_set.weight is not None
                else "bodyweight / unspecified weight"
            )
            set_summaries.append(f"{workout_set.reps} reps @ {weight}")
        lines.append(f"{exercise.name}: " + "; ".join(set_summaries))
    if editing_existing:
        lines.append(
            "Your saved workout won't change until you confirm. "
            "This edit expires in 30 minutes."
        )
    else:
        lines.append("Nothing is saved until you confirm. This draft expires in 30 minutes.")
    return "\n".join(lines)