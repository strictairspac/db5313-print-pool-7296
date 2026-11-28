from typing import Any

from pydantic import BaseModel, Field


class LoginForm(BaseModel):
    username: str = Field(min_length=1, max_length=40)
    password: str = Field(min_length=1, max_length=128)


class CaseForm(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    payload: dict[str, Any]


class ReviewForm(BaseModel):
    note: str = Field(min_length=1, max_length=500)


class VoucherForm(BaseModel):
    voucher_code: str = Field(min_length=1, max_length=64)
    summary: str = Field(min_length=1, max_length=300)
    evidence_id: int | None = None


class BookingForm(BaseModel):
    request_no: str = Field(min_length=1, max_length=64)
    voucher_code: str = Field(min_length=1, max_length=64)
    start_time: str = Field(min_length=1, max_length=32)
    end_time: str = Field(min_length=1, max_length=32)
    connections: int = Field(ge=1, le=512)


class CapacityForm(BaseModel):
    headroom: int = Field(ge=0, le=100_000)
