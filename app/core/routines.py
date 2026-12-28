import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.workout import ExerciseDraft, WorkoutExtraction, WorkoutSetDraft


class PlannedSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target: WorkoutSetDraft
    status: Literal["pending", "done", "skipped"] = "pending"


class PlannedExercise(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    sets: list[PlannedSet] = Field(min_length=1, max_length=30)


class ActiveRoutine(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=60)
    exercises: list[PlannedExercise] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def validate_exercises(self) -> "ActiveRoutine":
        names = [exercise.name.casefold() for exercise in self.exercises]
        if len(set(names)) != len(names):
            raise ValueError("Routine exercise names must be unique")
        if sum(len(exercise.sets) for exercise in self.exercises) > 30:
            raise ValueError("Routine contains too many sets")
        return self


def parse_set(value: str) -> WorkoutSetDraft:
    match = re.fullmatch(
        r"\s*(\d+)\s+(bodyweight|\d+(?:\.\d+)?\s*(?:kg|lb))\s*",
        value,
        flags=re.IGNORECASE,
    )
    if match is None:
        raise ValueError("Use reps followed by a weight in kg/lb or bodyweight")
    weight_text = match.group(2).casefold().replace(" ", "")
    weight = None if weight_text == "bodyweight" else float(weight_text[:-2])
    unit = None if weight is None else weight_text[-2:]
    return WorkoutSetDraft(reps=int(match.group(1)), weight=weight, weight_unit=unit)


def parse_routine(value: str) -> tuple[str, list[ExerciseDraft]]:
    try:
        name, definition = value.split("|", maxsplit=1)
    except ValueError:
        raise ValueError("Include a name and exercise definitions separated by |") from None
    name = " ".join(name.split())
    if not name or len(name) > 60 or len(name.casefold()) > 120 or "\x00" in name:
        raise ValueError("Routine name must be 1 to 60 characters")
    exercises: list[ExerciseDraft] = []
    for item in definition.split(";"):
        try:
            exercise_name, sets_text = item.split(":", maxsplit=1)
        except ValueError:
            raise ValueError("Each exercise needs a name and set prescription") from None
        match = re.fullmatch(r"\s*(\d+)\s*[xX×]\s*(.+?)\s*@\s*(.+?)\s*", sets_text)
        if match is None:
            raise ValueError("Use 3 x 8 @ 100 kg for each exercise")
        count = int(match.group(1))
        if not 1 <= count <= 30:
            raise ValueError("Set count must be between 1 and 30")
        target = parse_set(f"{match.group(2)} {match.group(3)}")
        exercises.append(ExerciseDraft(name=exercise_name, sets=[target] * count))
    extraction = WorkoutExtraction(status="workout", exercises=exercises)
    plan = build_active_routine(name, extraction.exercises)
    return name, [
        ExerciseDraft(name=exercise.name, sets=[item.target for item in exercise.sets])
        for exercise in plan.exercises
    ]


def build_active_routine(name: str, exercises: list[ExerciseDraft]) -> ActiveRoutine:
    return ActiveRoutine(
        name=name,
        exercises=[
            PlannedExercise(
                name=exercise.name,
                sets=[PlannedSet(target=target) for target in exercise.sets],
            )
            for exercise in exercises
        ],
    )
