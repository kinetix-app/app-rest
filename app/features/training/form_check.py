"""Catalogue exercises that the application's on-device AI form check can analyse.

The application runs the analysis on the phone and keeps one profile per exercise; this list
names the catalogue exercises those profiles cover, so the API can flag and filter them. Add a
name here (and a migration that sets the flag on existing rows) when the application gains a
profile for a new exercise.
"""

import re


def normalize_exercise_name(value: str) -> str:
    """Lowercase ASCII letters and digits; every other run of characters is one space."""
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


FORM_CHECK_EXERCISE_NAMES = frozenset(
    {
        "arnold press",
        "back squat",
        "barbell back squat",
        "barbell hip thrust",
        "barbell squat",
        "bench dip",
        "biceps curl",
        "chair dip",
        "close grip push up",
        "cross body hammer curl",
        "crunch",
        "crunch floor",
        "crunches",
        "decline push up",
        "diamond push up",
        "dip on floor with chair",
        "dumbbell arnold press",
        "dumbbell curl",
        "dumbbell front raise",
        "dumbbell goblet squat",
        "dumbbell hammer curl",
        "dumbbell lateral raise",
        "dumbbell one arm bent over row",
        "dumbbell row",
        "dumbbell shoulder press",
        "elevanted push up",
        "elevated push up",
        "floor crunch",
        "front raise",
        "goblet squat",
        "hammer curl",
        "hip thrust",
        "hip thrusts",
        "incline push up",
        "lateral raise",
        "military press",
        "one arm bent over row",
        "one arm dumbbell row",
        "push up",
        "pushup",
        "seated shoulder press",
        "shoulder press",
        "side lateral raise",
        "squat",
        "sumo squat",
        "tricep dip",
        "triceps dip",
        "triceps dips",
        "wide grip push up",
        "wide hand push up",
        "wide push up",
    }
)


def supports_form_check(name: str) -> bool:
    """Whether a catalogue exercise with this name can be analysed by AI form check."""
    return normalize_exercise_name(name) in FORM_CHECK_EXERCISE_NAMES
