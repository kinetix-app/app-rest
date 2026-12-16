import asyncio
from dataclasses import dataclass

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.features.notifications.models import PushDevice
from app.features.notifications.schemas import (
    PushDeliverySummary,
    PushDeviceResponse,
    PushDeviceUpsert,
)
from app.features.notifications.sender import PushMessage, PushProviderNotConfigured, PushSender


@dataclass(frozen=True)
class _DeviceTarget:
    id: int
    provider: str
    push_token: str


async def list_push_devices(session: AsyncSession, user_id: int) -> list[PushDeviceResponse]:
    rows = (
        await session.scalars(
            select(PushDevice).where(PushDevice.user_id == user_id).order_by(PushDevice.id)
        )
    ).all()
    return [PushDeviceResponse.model_validate(row) for row in rows]


async def register_push_device(
    session: AsyncSession,
    user_id: int,
    installation_id: str,
    payload: PushDeviceUpsert,
) -> PushDeviceResponse:
    # A physical push token identifies at most one active client installation. Reassign cleanly
    # if another account previously used this device without completing online sign-out.
    await session.execute(
        delete(PushDevice).where(
            PushDevice.push_token == payload.push_token,
            or_(
                PushDevice.user_id != user_id,
                PushDevice.installation_id != installation_id,
            ),
        )
    )
    await session.flush()

    existing = await session.scalar(
        select(PushDevice)
        .where(
            PushDevice.user_id == user_id,
            PushDevice.installation_id == installation_id,
        )
        .with_for_update()
    )
    if existing is None:
        device = PushDevice(
            user_id=user_id,
            installation_id=installation_id,
            platform=payload.platform,
            provider=payload.provider,
            push_token=payload.push_token,
        )
        session.add(device)
    else:
        existing.platform = payload.platform
        existing.provider = payload.provider
        existing.push_token = payload.push_token
        existing.updated_at = func.now()
        device = existing

    await session.commit()
    await session.refresh(device)
    return PushDeviceResponse.model_validate(device)


async def unregister_push_device(session: AsyncSession, user_id: int, installation_id: str) -> None:
    await session.execute(
        delete(PushDevice).where(
            PushDevice.user_id == user_id,
            PushDevice.installation_id == installation_id,
        )
    )
    await session.commit()


async def send_notification_to_user(
    session_factory: async_sessionmaker[AsyncSession],
    sender: PushSender,
    user_id: int,
    message: PushMessage,
    *,
    require_configured_providers: bool = False,
) -> PushDeliverySummary:
    # Finish the database read transaction before performing slow external push HTTP requests.
    async with session_factory() as read_session:
        rows = (
            await read_session.scalars(
                select(PushDevice).where(PushDevice.user_id == user_id).order_by(PushDevice.id)
            )
        ).all()
        targets = [
            _DeviceTarget(id=row.id, provider=row.provider, push_token=row.push_token)
            for row in rows
        ]

    if not targets:
        return PushDeliverySummary(attempted=0, delivered=0, invalid_removed=0, failed=0)

    if require_configured_providers and any(
        not sender.supports_provider(target.provider) for target in targets
    ):
        raise PushProviderNotConfigured

    outcomes = await asyncio.gather(
        *(sender.send(target.provider, target.push_token, message) for target in targets)
    )

    delivered = 0
    failed = 0
    invalid_targets: list[_DeviceTarget] = []
    for target, outcome in zip(targets, outcomes, strict=True):
        if outcome == "delivered":
            delivered += 1
        elif outcome == "invalid_token":
            invalid_targets.append(target)
        else:
            failed += 1

    if invalid_targets:
        async with session_factory() as cleanup_session:
            for target in invalid_targets:
                # Match both row ID and token snapshot so concurrent rotations are preserved.
                await cleanup_session.execute(
                    delete(PushDevice).where(
                        PushDevice.id == target.id,
                        PushDevice.push_token == target.push_token,
                    )
                )
            await cleanup_session.commit()

    return PushDeliverySummary(
        attempted=len(targets),
        delivered=delivered,
        invalid_removed=len(invalid_targets),
        failed=failed,
    )
