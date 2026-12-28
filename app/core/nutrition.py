from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class PhotoMealObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["food", "unclear"]
    description: str | None = Field(default=None, min_length=1, max_length=1000)

    @model_validator(mode="after")
    def validate_description(self) -> "PhotoMealObservation":
        if self.status == "food":
            if self.description is None or not self.description.strip():
                raise ValueError("A food observation requires a description")
            self.description = self.description.strip()
        elif self.description is not None:
            raise ValueError("Unclear observations cannot include a description")
        return self


class MealIngredient(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=80)
    amount: str = Field(min_length=1, max_length=80)
    preparation: str | None = Field(default=None, min_length=1, max_length=80)


class NutritionExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["meal", "not_meal", "needs_clarification"]
    description: str | None = Field(default=None, min_length=1, max_length=1000)
    calories: int | None = Field(default=None, strict=True, ge=0, le=10000)
    protein_grams: float | None = Field(
        default=None, strict=True, ge=0, le=2000, allow_inf_nan=False
    )
    carbohydrates_grams: float | None = Field(
        default=None, strict=True, ge=0, le=2000, allow_inf_nan=False
    )
    fat_grams: float | None = Field(
        default=None, strict=True, ge=0, le=2000, allow_inf_nan=False
    )
    fiber_grams: float | None = Field(
        default=None, strict=True, ge=0, le=2000, allow_inf_nan=False
    )
    ingredients: list[MealIngredient] | None = Field(default=None, min_length=1, max_length=10)

    @model_validator(mode="after")
    def validate_estimates(self) -> "NutritionExtraction":
        values = (
            self.calories,
            self.protein_grams,
            self.carbohydrates_grams,
            self.fat_grams,
        )
        if self.status == "meal":
            if self.description is None or any(value is None for value in values):
                raise ValueError("A meal requires a description and all nutrient estimates")
            self.description = self.description.strip()
            if not self.description:
                raise ValueError("A meal description cannot be blank")
            if self.ingredients:
                details = "; ".join(_ingredient_description(item) for item in self.ingredients)
                if len(details) > 1000:
                    raise ValueError("Ingredient details are too long")
                self.description = details
        elif self.description is not None or any(
            value is not None for value in (*values, self.fiber_grams)
        ) or self.ingredients is not None:
            raise ValueError("Non-meal responses cannot include estimates")
        return self


def _ingredient_description(ingredient: MealIngredient) -> str:
    preparation = f", {ingredient.preparation}" if ingredient.preparation else ""
    return f"{ingredient.amount} {ingredient.name}{preparation}"


def nutrition_preview(
    extraction: NutritionExtraction,
    *,
    updated: bool = False,
    editing_saved: bool = False,
) -> str:
    if extraction.status != "meal":
        raise ValueError("Only a meal extraction can be previewed")
    assert extraction.calories is not None
    assert extraction.protein_grams is not None
    assert extraction.carbohydrates_grams is not None
    assert extraction.fat_grams is not None
    fiber = (
        f"~{extraction.fiber_grams:g} g"
        if extraction.fiber_grams is not None
        else "not recorded"
    )
    heading = "Updated meal estimate" if updated else "Meal estimate"
    confirmation_note = (
        "Your saved meal stays unchanged until you confirm this update."
        if editing_saved
        else "Nothing is saved until you confirm."
    )
    if extraction.ingredients:
        details = "\n".join(
            f"- {item.amount} {item.name} "
            f"({item.preparation or 'preparation not specified'})"
            for item in extraction.ingredients
        )
        meal_details = f"Ingredients and portions to review:\n{details}\n\n"
        correction_note = (
            "To change an ingredient, amount, or preparation and recalculate, "
            "send /meal followed by your correction."
        )
    else:
        meal_details = f"{extraction.description}\n"
        correction_note = "Send /meal followed by a correction to update this preview."
    return (
        f"{heading} (approximate):\n"
        f"{meal_details}"
        f"Calories: ~{extraction.calories} kcal\n"
        f"Protein: ~{extraction.protein_grams:g} g\n"
        f"Carbohydrates: ~{extraction.carbohydrates_grams:g} g\n"
        f"Fat: ~{extraction.fat_grams:g} g\n\n"
        f"Fiber: {fiber}\n\n"
        "These are estimates, not exact measurements. "
        f"{confirmation_note} "
        f"{correction_note}"
    )