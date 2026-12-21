import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Literal, Protocol

import httpx
import jwt

from app.core.config import FcmServiceAccountConfig, Settings

logger = logging.getLogger("kinetix.notifications")

_FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
_EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"
ANDROID_DEFAULT_CHANNEL_ID = "kinetix_push_general"

DeliveryOutcome = Literal["delivered", "invalid_token", "failed"]


class PushProviderNotConfigured(Exception):
    """Requested push provider credentials are not configured on this server."""


@dataclass(frozen=True)
class PushMessage:
    title: str
    body: str
    data: dict[str, str] = field(default_factory=dict)


class PushSender(Protocol):
    def supports_provider(self, provider: str) -> bool: ...

    async def send(
        self, provider: str, push_token: str, message: PushMessage
    ) -> DeliveryOutcome: ...

    async def close(self) -> None: ...


class FcmV1Sender:
    """Direct Firebase Cloud Messaging HTTP v1 client using OAuth2 service-account JWTs."""

    def __init__(self, account: FcmServiceAccountConfig, client: httpx.AsyncClient) -> None:
        self._account = account
        self._client = client
        self._lock = asyncio.Lock()
        self._access_token: str | None = None
        self._expires_at: float = 0.0

    async def _get_access_token(self) -> str:
        now = time.time()
        if self._access_token and now + 60 < self._expires_at:
            return self._access_token
        async with self._lock:
            now = time.time()
            if self._access_token and now + 60 < self._expires_at:
                return self._access_token
            issued_at = int(now)
            assertion = jwt.encode(
                {
                    "iss": self._account.client_email,
                    "scope": _FCM_SCOPE,
                    "aud": self._account.token_uri,
                    "iat": issued_at,
                    "exp": issued_at + 3600,
                },
                self._account.private_key,
                algorithm="RS256",
            )
            response = await self._client.post(
                self._account.token_uri,
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": assertion,
                },
            )
            response.raise_for_status()
            payload = response.json()
            token = payload.get("access_token")
            expires_in = int(payload.get("expires_in", 3600))
            if not isinstance(token, str) or not token:
                raise RuntimeError("OAuth2 response omitted access_token")
            self._access_token = token
            self._expires_at = time.time() + max(60, expires_in)
            return token

    async def send(self, push_token: str, message: PushMessage) -> DeliveryOutcome:
        try:
            access_token = await self._get_access_token()
            url = f"https://fcm.googleapis.com/v1/projects/{self._account.project_id}/messages:send"
            body: dict[str, object] = {
                "message": {
                    "token": push_token,
                    "notification": {"title": message.title, "body": message.body},
                    "data": message.data,
                    "android": {
                        "priority": "HIGH",
                        "notification": {
                            "channel_id": ANDROID_DEFAULT_CHANNEL_ID,
                            "default_sound": True,
                        },
                    },
                }
            }
            response = await self._client.post(
                url,
                headers={"Authorization": f"Bearer {access_token}"},
                json={
                    "message": {
                        "token": push_token,
                        "data": {**message.data, "title": message.title, "body": message.body},
                        "android": {"priority": "HIGH"},
                    }
                }
                if message.data.get("kind")
                in (
                    "friend_request",
                    "friend_accepted",
                    "post_like",
                    "post_comment",
                    "league_invitation",
                    "league_accepted",
                    "league_round_result",
                    "league_penalty",
                    "league",
                    "jam_invitation",
                    "jam_ended",
                )
                else body,
            )
            if 200 <= response.status_code < 300:
                return "delivered"
            return _classify_fcm_error(response)
        except Exception:
            logger.warning("FCM push request failed with transport or auth error")
            return "failed"


def _classify_fcm_error(response: httpx.Response) -> DeliveryOutcome:
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    error = payload.get("error") if isinstance(payload, dict) else None
    details = error.get("details") if isinstance(error, dict) else None
    error_codes: set[str] = set()
    if isinstance(details, list):
        for entry in details:
            if isinstance(entry, dict):
                code = entry.get("errorCode")
                if isinstance(code, str):
                    error_codes.add(code)

    if (
        response.status_code == 404
        or "UNREGISTERED" in error_codes
        or "SENDER_ID_MISMATCH" in error_codes
    ):
        return "invalid_token"

    if response.status_code == 400 and isinstance(error, dict):
        message_text = str(error.get("message", "")).lower()
        if "registration token" in message_text or "not a valid fcm" in message_text:
            return "invalid_token"

    logger.warning("FCM rejected notification with status=%d", response.status_code)
    return "failed"


class ExpoPushSender:
    """Expo Push API client supporting ExponentPushToken[...] registrations."""

    def __init__(self, client: httpx.AsyncClient, endpoint: str = _EXPO_PUSH_URL) -> None:
        self._client = client
        self._endpoint = endpoint

    async def send(self, push_token: str, message: PushMessage) -> DeliveryOutcome:
        try:
            response = await self._client.post(
                self._endpoint,
                headers={"Accept": "application/json", "Content-Type": "application/json"},
                json={
                    "to": push_token,
                    "title": message.title,
                    "body": message.body,
                    "data": message.data,
                    "sound": "default",
                    "priority": "high",
                    "channelId": ANDROID_DEFAULT_CHANNEL_ID,
                },
            )
            if not (200 <= response.status_code < 300):
                logger.warning(
                    "Expo push rejected notification with status=%d", response.status_code
                )
                return "failed"
            payload = response.json()
            ticket = payload.get("data") if isinstance(payload, dict) else None
            if isinstance(ticket, list) and ticket:
                ticket = ticket[0]
            if isinstance(ticket, dict):
                if ticket.get("status") == "ok":
                    return "delivered"
                details = ticket.get("details")
                if isinstance(details, dict) and details.get("error") == "DeviceNotRegistered":
                    return "invalid_token"
            return "failed"
        except Exception:
            logger.warning("Expo push request failed with transport error")
            return "failed"


class CompositePushSender:
    def __init__(
        self,
        client: httpx.AsyncClient,
        fcm: FcmV1Sender | None,
        expo: ExpoPushSender,
    ) -> None:
        self._client = client
        self._fcm = fcm
        self._expo = expo

    @classmethod
    def from_settings(
        cls, settings: Settings, transport: httpx.AsyncBaseTransport | None = None
    ) -> CompositePushSender:
        client = httpx.AsyncClient(timeout=settings.push_timeout_seconds, transport=transport)
        fcm_account = settings.fcm_service_account()
        fcm_sender = FcmV1Sender(fcm_account, client) if fcm_account is not None else None
        return cls(client=client, fcm=fcm_sender, expo=ExpoPushSender(client))

    def supports_provider(self, provider: str) -> bool:
        if provider == "fcm":
            return self._fcm is not None
        if provider == "expo":
            return True
        return False

    async def send(self, provider: str, push_token: str, message: PushMessage) -> DeliveryOutcome:
        if provider == "fcm":
            if self._fcm is None:
                return "failed"
            return await self._fcm.send(push_token, message)
        if provider == "expo":
            return await self._expo.send(push_token, message)
        return "failed"

    async def close(self) -> None:
        await self._client.aclose()
