from io import BytesIO

import httpx
import pytest
from PIL import Image

from app.features.accounts.errors import InvalidPicture, PictureTooLarge, UnsupportedPicture
from app.features.accounts.pictures import (
    MAX_PICTURE_BYTES,
    blob_revision,
    normalize_picture,
    picture_media_type,
)
from app.main import create_app


def picture_bytes(format="PNG", size=(24, 32)):
    output = BytesIO()
    image = Image.new("RGB", size, "red")
    save_kwargs = {}
    if format in {"PNG", "JPEG", "WEBP", "TIFF", "HEIF", "AVIF"}:
        exif = Image.Exif()
        exif[270] = "Private metadata"
        save_kwargs["exif"] = exif
    if format == "ICO":
        save_kwargs["sizes"] = [size]
    image.save(output, format=format, **save_kwargs)
    return output.getvalue()


@pytest.mark.parametrize(
    "format,mime",
    [
        ("PNG", "image/png"),
        ("JPEG", "image/jpeg"),
        ("WEBP", "image/webp"),
        ("GIF", "image/gif"),
        ("BMP", "image/bmp"),
        ("TIFF", "image/tiff"),
        ("HEIF", "image/heic"),
        ("AVIF", "image/avif"),
        ("ICO", "image/x-icon"),
        ("PNG", None),
        ("JPEG", "application/octet-stream"),
        ("PNG", "image/jpeg"),
    ],
)
def test_normalization_strips_metadata_resizes_and_converts_to_webp(format, mime):
    size = (32, 16) if format == "ICO" else (1200, 600)
    expected_size = (32, 16) if format == "ICO" else (1024, 512)
    normalized = normalize_picture(picture_bytes(format, size), mime)
    assert picture_media_type(normalized) == "image/webp"
    with Image.open(BytesIO(normalized)) as image:
        assert image.format == "WEBP"
        assert image.size == expected_size
        assert not image.getexif()
        assert "icc_profile" not in image.info


@pytest.mark.parametrize(
    "data,mime,error",
    [
        (b"bad", "image/png", InvalidPicture),
        (b"<svg xmlns='http://www.w3.org/2000/svg'/>", "image/svg+xml", UnsupportedPicture),
        (b"hello", "text/plain", UnsupportedPicture),
        (b"%PDF-1.7", "application/pdf", UnsupportedPicture),
        (b"a" * (MAX_PICTURE_BYTES + 1), "image/png", PictureTooLarge),
    ],
    ids=["corrupt", "svg", "text", "pdf", "oversized"],
)
def test_reject_invalid_images(data, mime, error):
    with pytest.raises(error):
        normalize_picture(data, mime)


def test_normalize_picture_respects_custom_byte_limit():
    sample = picture_bytes("PNG", (24, 32))
    with pytest.raises(PictureTooLarge):
        normalize_picture(sample, "image/png", max_bytes=len(sample) - 1)
    assert picture_media_type(normalize_picture(sample, "image/png", max_bytes=len(sample))) == (
        "image/webp"
    )


def test_media_type_and_revision_support_legacy_jpeg_and_webp():
    legacy_jpeg = picture_bytes("JPEG", (16, 16))
    modern_webp = normalize_picture(legacy_jpeg, "image/jpeg")
    assert picture_media_type(legacy_jpeg) == "image/jpeg"
    assert picture_media_type(modern_webp) == "image/webp"
    assert blob_revision("leagues/1/abc123.jpg") == "abc123"
    assert blob_revision("leagues/1/def456.webp") == "def456"
    assert blob_revision(None) is None


def test_high_megapixel_phone_photo_is_accepted_and_resized():
    phone_photo = picture_bytes("PNG", size=(6000, 4000))
    normalized = normalize_picture(phone_photo, "image/png")
    assert picture_media_type(normalized) == "image/webp"
    with Image.open(BytesIO(normalized)) as image:
        assert image.size == (1024, 683)


def test_large_decoded_image_is_rejected():
    large_picture = picture_bytes(size=(8001, 8000))
    with pytest.raises(InvalidPicture):
        normalize_picture(large_picture, "image/png")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/me/profile/picture",
        "/api/v1/routines/123/picture",
        "/api/v1/leagues/123/picture",
        "/api/v1/leagues/configuration",
        "/api/v1/leagues/123/configuration",
    ],
)
async def test_multipart_entire_body_is_bounded_even_without_content_length(settings, path):
    app = create_app(settings)

    async def chunks():
        for _ in range(7):
            yield b"x" * 1024 * 1024

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            path,
            content=chunks(),
            headers={
                "Content-Type": "multipart/form-data; boundary=x",
                "Origin": "http://localhost:8081",
            },
        )
    assert response.status_code == 413
    assert response.headers["access-control-allow-origin"] == "http://localhost:8081"


@pytest.mark.anyio
async def test_profile_upload_limit_uses_configured_max_image_upload_mb(settings):
    custom = settings.model_copy(update={"max_image_upload_mb": 2})
    app = create_app(custom)

    async def chunks():
        for _ in range(3):
            yield b"x" * 1024 * 1024

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/v1/me/profile/picture",
            content=chunks(),
            headers={"Content-Type": "multipart/form-data; boundary=x"},
        )
    assert response.status_code == 413
    assert response.json() == {"detail": "Picture exceeds 2 MiB limit"}
