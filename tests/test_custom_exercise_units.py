"""Unit tests for custom exercise schemas and bounded multipart/JSON transport."""

import json

import httpx
import pytest
from fastapi import FastAPI, Request
from pydantic import ValidationError

from app.features.accounts.upload_limit import ProfileUploadLimit
from app.features.training.custom_exercises import (
    MAX_EXERCISE_CONTENT_BYTES,
    parse_create,
    parse_patch,
)
from app.features.training.schemas import CustomExerciseCreate, CustomExercisePatch


def test_custom_exercise_create_normalizes_fields():
    model = CustomExerciseCreate.model_validate(
        {
            "name": "  Bulgarian Split Squat  ",
            "overview": "   ",
            "activity_type": "gym",
            "body_parts": ["  THIGHS ", "thighs", "GLUTES"],
        }
    )
    assert model.name == "Bulgarian Split Squat"
    assert model.overview is None
    assert model.activity_type == "gym"
    assert model.body_parts == ["THIGHS", "GLUTES"]


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "   ", "activity_type": "gym"},
        {"name": "x" * 151, "activity_type": "gym"},
        {"name": "Run", "activity_type": "swimming"},
        {"name": "Run", "activity_type": "cardio", "overview": "x" * 1001},
        {"name": "Squat", "activity_type": "gym", "body_parts": ["  "]},
        {"name": "Squat", "activity_type": "gym", "body_parts": ["x" * 101]},
        {"name": "Squat", "activity_type": "gym", "extra_field": 1},
    ],
)
def test_custom_exercise_create_rejects_invalid_inputs(payload):
    with pytest.raises(ValidationError):
        CustomExerciseCreate.model_validate(payload)


def test_custom_exercise_patch_rejects_explicit_null_required_fields():
    for field in ("name", "activity_type", "body_parts"):
        with pytest.raises(ValidationError):
            CustomExercisePatch.model_validate({field: None})
    patch = CustomExercisePatch.model_validate({"overview": "   ", "remove_picture": True})
    assert patch.overview is None
    assert patch.remove_picture is True


@pytest.fixture
def exercise_transport():
    app = FastAPI()
    app.add_middleware(ProfileUploadLimit)

    @app.post("/api/v1/exercises")
    async def create(request: Request):
        try:
            data, file = await parse_create(request)
            return {"name": data.name, "image": file is not None}
        finally:
            await request.close()

    @app.patch("/api/v1/exercises/{exercise_id}")
    async def patch(exercise_id: int, request: Request):
        try:
            data, file = await parse_patch(request)
            return {
                "id": exercise_id,
                "name": data.name,
                "remove_picture": data.remove_picture,
                "image": file is not None,
            }
        finally:
            await request.close()

    return app


@pytest.mark.anyio
async def test_exercise_transport_accepts_json_and_multipart(exercise_transport):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=exercise_transport), base_url="http://test"
    ) as client:
        created_json = await client.post(
            "/api/v1/exercises",
            json={"name": "Custom Curl", "activity_type": "gym"},
        )
        assert created_json.status_code == 200
        assert created_json.json() == {"name": "Custom Curl", "image": False}

        created_mp = await client.post(
            "/api/v1/exercises",
            files={
                "content": (None, json.dumps({"name": "Custom Sprint", "activity_type": "cardio"})),
                "file": ("photo.png", b"abc", "image/png"),
            },
        )
        assert created_mp.status_code == 200
        assert created_mp.json() == {"name": "Custom Sprint", "image": True}

        patched_image_only = await client.patch(
            "/api/v1/exercises/7",
            files={"file": ("photo.png", b"abc", "image/png")},
        )
        assert patched_image_only.status_code == 200
        assert patched_image_only.json() == {
            "id": 7,
            "name": None,
            "remove_picture": False,
            "image": True,
        }

        empty_patch = await client.patch("/api/v1/exercises/7", json={})
        assert empty_patch.status_code == 422


@pytest.mark.anyio
async def test_exercise_transport_rejects_oversized_and_unsupported(exercise_transport):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=exercise_transport), base_url="http://test"
    ) as client:
        bad_type = await client.post(
            "/api/v1/exercises", content=b"plain", headers={"Content-Type": "text/plain"}
        )
        assert bad_type.status_code == 415

        extra_field = await client.post(
            "/api/v1/exercises",
            files={
                "content": (None, json.dumps({"name": "Curl", "activity_type": "gym"})),
                "other": (None, "nope"),
            },
        )
        assert extra_field.status_code == 422

        too_large = await client.post(
            "/api/v1/exercises",
            files={"content": (None, "x" * (MAX_EXERCISE_CONTENT_BYTES + 1))},
        )
        assert too_large.status_code == 413

        async def chunks():
            for _ in range(7):
                yield b"x" * 1024 * 1024

        patch_too_large = await client.patch(
            "/api/v1/exercises/1",
            content=chunks(),
            headers={"Content-Type": "multipart/form-data; boundary=x"},
        )
        assert patch_too_large.status_code == 413
