from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

PlanName = Literal["free", "premium"]
TourStatus = Literal["pending", "completed", "dismissed"]
TourUpdateStatus = Literal["completed", "dismissed"]


class FormCheckQuotaResponse(BaseModel):
    unlimited: bool
    limit: int | None
    used: int
    remaining: int | None
    period_started_at: datetime | None
    resets_at: datetime | None


class AgentAnswerQuotaResponse(BaseModel):
    unlimited: bool
    lifetime_limit: int | None
    used: int
    remaining: int | None


class TourStatusResponse(BaseModel):
    status: TourStatus
    updated_at: datetime | None


class SubscriptionResponse(BaseModel):
    plan: PlanName
    is_premium: bool
    premium_price_eur: str
    billing_period_days: int
    premium_started_at: datetime | None
    premium_period_ends_at: datetime | None
    cancel_at_period_end: bool
    form_checks: FormCheckQuotaResponse
    agent_answers: AgentAnswerQuotaResponse
    tour: TourStatusResponse
    server_time: datetime


class FormCheckConsumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attempt_id: str

    @field_validator("attempt_id")
    @classmethod
    def validate_attempt_id(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed or len(trimmed) > 64:
            raise ValueError("attempt_id must be between 1 and 64 characters")
        return trimmed


class FormCheckConsumeResponse(BaseModel):
    recorded: bool
    counted: bool
    subscription: SubscriptionResponse


class TourUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: TourUpdateStatus
