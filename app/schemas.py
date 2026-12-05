from typing import Literal, Union
import uuid

from pydantic import BaseModel, Field, field_validator


class ExtractRequest(BaseModel):
    """Request body for POST /extract."""

    text: str = Field(..., min_length=1, description="Raw supplier invoice text")

    @field_validator("text")
    @classmethod
    def text_must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Invoice text must not be empty or whitespace")
        return value


class LineItemData(BaseModel):
    """Structured line item extracted from an invoice."""

    description: str | None = None
    quantity: float | None = None
    unit_price: float | None = None
    amount: float | None = None


class InvoiceData(BaseModel):
    """Structured invoice payload returned in API responses."""

    supplier_name: str | None = None
    invoice_number: str | None = None
    invoice_date: str | None = None
    currency: str | None = None
    total: float | None = None
    tax_amount: float | None = None
    line_items: list[LineItemData] = Field(default_factory=list)


class AcceptedExtractResponse(BaseModel):
    """Response returned when an extracted invoice passes all validation rules."""

    status: Literal["accepted"] = "accepted"
    data: InvoiceData
    id: uuid.UUID


class RejectedExtractResponse(BaseModel):
    """Response returned when an extracted invoice fails one or more validation rules."""

    status: Literal["rejected"] = "rejected"
    reason: str
    data: InvoiceData
    id: uuid.UUID


ExtractResponse = Union[AcceptedExtractResponse, RejectedExtractResponse]


class HealthResponse(BaseModel):
    """Response returned by GET /health."""

    status: str
    database: str
