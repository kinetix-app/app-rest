"""Unit tests for push notification settings, schemas, and FCM/Expo transport senders."""

import json

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr, ValidationError

from app.core.config import Settings
from app.features.notifications.schemas import PushDeviceUpsert, PushTestRequest
from app.features.notifications.sender import CompositePushSender, PushMessage


@pytest.fixture(scope="module")
def rsa_pem_pair() -> tuple[str, rsa.RSAPublicKey]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    return pem, private_key.public_key()


def _make_settings(fcm_json: str | None = None) -> Settings:
    return Settings(
        _env_file=None,
        auth_mode="basic",
        database_url="postgresql://user:test-only-password@127.0.0.1:1/test",
        fcm_service_account_json=SecretStr(fcm_json) if fcm_json is not None else None,
    )


def test_fcm_service_account_settings_validation(rsa_pem_pair):
    pem, _ = rsa_pem_pair
    empty = _make_settings("")
    assert empty.fcm_service_account() is None

    valid_json = json.dumps(
        {
            "project_id": "kinetix-dev",
            "client_email": "firebase-adminsdk@kinetix-dev.iam.gserviceaccount.com",
            "private_key": pem,
        }
    )
    parsed = _make_settings(valid_json).fcm_service_account()
    assert parsed is not None
    assert parsed.project_id == "kinetix-dev"
    assert parsed.token_uri == "https://oauth2.googleapis.com/token"

    # Supports Render-pasted single-quoted JSON, raw newlines, base64, and whitespace-only empty.
    import base64

    assert _make_settings("   ").fcm_service_account() is None
    assert _make_settings(f"'{valid_json}'").fcm_service_account() == parsed
    b64 = base64.b64encode(valid_json.encode("utf-8")).decode("ascii")
    assert _make_settings(b64).fcm_service_account() == parsed
    raw_newlines = valid_json.replace("\\n", "\n")
    assert _make_settings(raw_newlines).fcm_service_account() == parsed

    for invalid in (
        "not-json",
        "[]",
        json.dumps({"project_id": "kinetix-dev"}),
        json.dumps(
            {
                "project_id": "kinetix-dev",
                "client_email": "svc@kinetix.test",
                "private_key": pem,
                "token_uri": "http://insecure.example/token",
            }
        ),
    ):
        with pytest.raises(ValidationError):
            _make_settings(invalid)


def test_push_device_and_test_request_schema_validation():
    fcm = PushDeviceUpsert(push_token="  fcm_device_token_1234567890  ")
    assert fcm.platform == "android"
    assert fcm.provider == "fcm"
    assert fcm.push_token == "fcm_device_token_1234567890"

    expo = PushDeviceUpsert(
        platform="android",
        provider="expo",
        push_token="ExponentPushToken[abcdefghijklmnop1234]",
    )
    assert expo.provider == "expo"

    with pytest.raises(ValidationError):
        PushDeviceUpsert(push_token="too-short")
    with pytest.raises(ValidationError):
        PushDeviceUpsert(push_token="contains whitespace inside token 12345")
    with pytest.raises(ValidationError):
        PushDeviceUpsert(platform="android", provider="apns", push_token="a" * 32)
    with pytest.raises(ValidationError):
        PushDeviceUpsert(platform="android", provider="expo", push_token="raw_non_expo_token_12345")

    req = PushTestRequest(title="  Hello  ", body="  World  ", data={"kind": "ping"})
    assert (req.title, req.body) == ("Hello", "World")

    with pytest.raises(ValidationError):
        PushTestRequest(title="   ")
    with pytest.raises(ValidationError):
        PushTestRequest(data={"google.reserved": "1"})


@pytest.mark.anyio
async def test_fcm_v1_sender_signs_jwt_caches_oauth_and_classifies_errors(rsa_pem_pair):
    pem, public_key = rsa_pem_pair
    oauth_calls = 0
    fcm_calls: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal oauth_calls
        if str(request.url) == "https://oauth2.googleapis.com/token":
            oauth_calls += 1
            form = dict(item.split("=", 1) for item in request.content.decode("utf-8").split("&"))
            assertion = httpx.QueryParams(request.content.decode("utf-8"))["assertion"]
            assert form["grant_type"].startswith("urn%3Aietf%3Aparams%3Aoauth")
            claims = jwt.decode(
                assertion,
                public_key,
                algorithms=["RS256"],
                audience="https://oauth2.googleapis.com/token",
            )
            assert claims["iss"] == "svc@kinetix-dev.iam.gserviceaccount.com"
            return httpx.Response(200, json={"access_token": "ya29.test_token", "expires_in": 3600})

        assert request.headers["Authorization"] == "Bearer ya29.test_token"
        payload = json.loads(request.content.decode("utf-8"))
        fcm_calls.append(payload)
        target = payload["message"]["token"]
        if target == "valid_fcm_token_001":
            return httpx.Response(200, json={"name": "projects/kinetix-dev/messages/1"})
        if target == "unregistered_fcm_token":
            return httpx.Response(
                404,
                json={
                    "error": {
                        "code": 404,
                        "status": "NOT_FOUND",
                        "details": [
                            {
                                "@type": "type.googleapis.com/google.firebase.fcm.v1.FcmError",
                                "errorCode": "UNREGISTERED",
                            }
                        ],
                    }
                },
            )
        if target == "bad_argument_token":
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": 400,
                        "message": "The registration token is not a valid FCM registration token",
                        "status": "INVALID_ARGUMENT",
                    }
                },
            )
        return httpx.Response(503, json={"error": {"code": 503, "status": "UNAVAILABLE"}})

    settings = _make_settings(
        json.dumps(
            {
                "project_id": "kinetix-dev",
                "client_email": "svc@kinetix-dev.iam.gserviceaccount.com",
                "private_key": pem,
            }
        )
    )
    sender = CompositePushSender.from_settings(settings, transport=httpx.MockTransport(handler))
    try:
        assert sender.supports_provider("fcm") is True
        msg = PushMessage(title="Workout ready", body="Let's go", data={"type": "test"})
        assert await sender.send("fcm", "valid_fcm_token_001", msg) == "delivered"
        assert await sender.send("fcm", "unregistered_fcm_token", msg) == "invalid_token"
        assert await sender.send("fcm", "bad_argument_token", msg) == "invalid_token"
        assert await sender.send("fcm", "transient_error_token", msg) == "failed"
        # OAuth2 access token must be reused across all four sends.
        assert oauth_calls == 1
        assert len(fcm_calls) == 4
    finally:
        await sender.close()


@pytest.mark.anyio
async def test_expo_push_sender_and_unconfigured_fcm_fallback():
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        token = body["to"]
        if token == "ExponentPushToken[valid1234567890]":
            return httpx.Response(200, json={"data": {"status": "ok", "id": "ticket-1"}})
        if token == "ExponentPushToken[expired123456789]":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "status": "error",
                        "details": {"error": "DeviceNotRegistered"},
                    }
                },
            )
        return httpx.Response(500, text="Server error")

    sender = CompositePushSender.from_settings(
        _make_settings(), transport=httpx.MockTransport(handler)
    )
    try:
        assert sender.supports_provider("fcm") is False
        assert sender.supports_provider("expo") is True
        assert sender.supports_provider("apns") is False
        msg = PushMessage(title="Hi", body="There")
        assert await sender.send("fcm", "any_fcm_token_123456", msg) == "failed"
        assert await sender.send("apns", "any_apns_token_123456", msg) == "failed"
        assert await sender.send("expo", "ExponentPushToken[valid1234567890]", msg) == "delivered"
        assert (
            await sender.send("expo", "ExponentPushToken[expired123456789]", msg) == "invalid_token"
        )
        assert await sender.send("expo", "ExponentPushToken[servererr123456]", msg) == "failed"
    finally:
        await sender.close()
