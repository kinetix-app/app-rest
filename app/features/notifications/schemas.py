import re
from datetime import datetime
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

INSTALLATION_ID_PATTERN = r"^[A-Za-z0-9._-]{8,64}$"
_EXPO_TOKEN_RE = re.compile(r"^(?:ExponentPushToken|ExpoPushToken)\[[A-Za-z0-9._-]{8,256}\]$")
_WHITESPACE_OR_CONTROL_RE = re.compile(r"[\s\x00-\x1f\x7f]")

PushPlatform = Literal["android", "ios"]
PushProvider = Literal["fcm", "expo", "apns"]


class PushDeviceUpsert(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platform: PushPlatform = "android"
    provider: PushProvider = "fcm"
    push_token: str = Field(min_length=16, max_length=4096)

    @field_validator("push_token")
    @classmethod
    def validate_push_token(cls, value: str) -> str:
        token = value.strip()
        if len(token) < 16 or len(token) > 4096:
            raise ValueError("push_token must be between 16 and 4096 characters")
        if _WHITESPACE_OR_CONTROL_RE.search(token):
            raise ValueError("push_token cannot contain whitespace or control characters")
        return token

    @model_validator(mode="after")
    def validate_platform_provider_pair(self) -> Self:
        if self.provider == "apns" and self.platform != "ios":
            raise ValueError("APNs tokens are only valid on iOS")
        if self.provider == "expo" and not _EXPO_TOKEN_RE.match(self.push_token):
            raise ValueError("Expo push tokens must match ExponentPushToken[...] format")
        return self


class PushDeviceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    installation_id: str
    platform: PushPlatform
    provider: PushProvider
    created_at: datetime
    updated_at: datetime


class PushTestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(default="Kinetix test notification", min_length=1, max_length=120)
    body: str = Field(
        default="Push notifications are enabled on this device.", min_length=1, max_length=500
    )
    data: dict[str, str] = Field(default_factory=dict)

    @field_validator("title", "body")
    @classmethod
    def strip_nonempty_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Notification text cannot be blank")
        return cleaned

    @field_validator("data")
    @classmethod
    def validate_data_entries(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > 16:
            raise ValueError("Notification data supports at most 16 entries")
        for key, item in value.items():
            if not key or len(key) > 64 or key.startswith(("google.", "gcm.")):
                raise ValueError("Notification data contains a reserved or oversized key")
            if len(item) > 512:
                raise ValueError("Notification data values cannot exceed 512 characters")
        return value


class PushDeliverySummary(BaseModel):
    attempted: int
    delivered: int
    invalid_removed: int
    failed: int
