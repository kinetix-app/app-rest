from io import BytesIO

import httpx
import pytest
from PIL import Image
from pydantic import ValidationError

from app.core.config import Settings
from app.features.posts.media import MAX_POST_REQUEST_BYTES, normalize_post_image
from app.features.posts.schemas import FEED_DESCRIPTION_LIMIT
from app.features.posts.service import _format_description
from app.main import create_app


def test_post_images_keep_feed_resolution_without_metadata():
    output = BytesIO()
    exif = Image.Exif()
    exif[270] = "Private metadata"
    Image.new("RGB", (3000, 1500), "green").save(output, format="PNG", exif=exif)
    with Image.open(BytesIO(normalize_post_image(output.getvalue(), "image/png"))) as image:
        assert image.format == "WEBP"
        assert image.size == (1440, 720)
        assert not image.getexif()


@pytest.mark.anyio
async def test_post_upload_body_is_bounded_even_without_content_length(settings):
    app = create_app(settings)

    async def chunks():
        sent = 0
        while sent <= MAX_POST_REQUEST_BYTES:
            yield b"x" * 1024 * 1024
            sent += 1024 * 1024

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/v1/posts",
            content=chunks(),
            headers={
                "Content-Type": "multipart/form-data; boundary=x",
                "Origin": "http://localhost:8081",
            },
        )
    assert response.status_code == 413
    assert response.json() == {"detail": "Post upload exceeds 25 MiB limit"}
    assert response.headers["access-control-allow-origin"] == "http://localhost:8081"


@pytest.mark.anyio
async def test_post_upload_body_respects_configured_max_image_upload_mb(settings):
    custom = settings.model_copy(update={"max_image_upload_mb": 2})
    app = create_app(custom)

    async def chunks():
        for _ in range(11):
            yield b"x" * 1024 * 1024

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/v1/posts",
            content=chunks(),
            headers={"Content-Type": "multipart/form-data; boundary=x"},
        )
    assert response.status_code == 413
    assert response.json() == {"detail": "Post upload exceeds 10 MiB limit"}


def test_post_container_must_differ_from_other_containers():
    with pytest.raises(ValidationError, match="post containers must be different"):
        Settings(
            _env_file=None,
            database_url="postgresql://user:test-only-password@127.0.0.1/test",
            azure_storage_post_container="profile-pictures",
        )


def test_feed_description_truncates_over_limit_and_reports_flag():
    exact = "a" * FEED_DESCRIPTION_LIMIT
    assert _format_description(exact, truncate=True) == (exact, False)

    long_text = "b" * (FEED_DESCRIPTION_LIMIT + 40)
    truncated, flag = _format_description(long_text, truncate=True)
    assert len(truncated) == FEED_DESCRIPTION_LIMIT
    assert flag is True

    full, full_flag = _format_description(long_text, truncate=False)
    assert full == long_text
    assert full_flag is False
