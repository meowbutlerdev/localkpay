"""Pydantic models for chaos fault injection."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

FaultMode = Literal["delay", "http_error", "timeout", "commit_then_fail"]


class FaultRuleCreate(BaseModel):
    """Request model for registering a chaos fault rule."""

    path: str = Field(..., min_length=1)
    method: str | None = Field(default=None)
    provider: str | None = Field(default=None)
    mode: FaultMode
    status_code: int = Field(default=504, ge=400, le=599)
    delay_ms: int = Field(default=0, ge=0)
    times: int = Field(default=1, ge=0, description="0 means unlimited")
    error_code: str | None = Field(default=None)
    error_message: str | None = Field(default=None)


class FaultRule(FaultRuleCreate):
    """Persisted chaos fault rule."""

    id: str
    hit_count: int = 0
    created_at: str
