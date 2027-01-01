"""Parsing for standalone cardio entries."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class CardioInput:
    activity: str
    duration_minutes: int
    distance: float | None
    distance_unit: str | None
    time_spec: str | None


def parse_cardio(value: str) -> CardioInput:
    match = re.fullmatch(
        r"\s*(.+?)\s+([0-9]{1,4})\s*(?:min(?:ute)?s?|m)"
        r"(?:\s+([0-9]{1,5}(?:\.[0-9]{1,3})?)\s*((?a:km|mi)))?"
        r"(?:\s+@(\S+))?\s*",
        value,
        re.IGNORECASE,
    )
    if match is None:
        raise ValueError("Invalid cardio entry")
    activity = " ".join(match.group(1).split())
    minutes = int(match.group(2))
    distance = float(match.group(3)) if match.group(3) is not None else None
    if (
        not activity or len(activity) > 80 or not 1 <= minutes <= 1440
        or re.search(r"(?<!\w)[0-9]+\s*(?:min(?:ute)?s?|m)(?!\w)", activity, re.IGNORECASE)
    ):
        raise ValueError("Invalid activity or duration")
    if distance is not None and distance > 10000:
        raise ValueError("Invalid distance")
    return CardioInput(
        activity=activity,
        duration_minutes=minutes,
        distance=distance,
        distance_unit=match.group(4).lower() if match.group(4) else None,
        time_spec=match.group(5),
    )
