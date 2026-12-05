from decimal import Decimal
import logging

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.database import get_db
from app.extractor import (
    ExtractorConfigError,
    ExtractorUpstreamError,
    extract_invoice_fields,
)
from app.models import Extraction, LineItem
from app.schemas import (
    AcceptedExtractResponse,
    ExtractRequest,
    ExtractResponse,
    HealthResponse,
    InvoiceData,
    RejectedExtractResponse,
)
from app.validator import validate_invoice_payload

settings = get_settings()

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)

app = FastAPI(
    title="Supplier Invoice Intake Service",
    description="Extracts, validates, classifies, and stores supplier invoices.",
    version="0.1.0",
)


def _to_decimal(value: float | None) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value))


@app.get("/health", response_model=HealthResponse, tags=["health"])
def health(db: Session = Depends(get_db)) -> HealthResponse | JSONResponse:
    """Simple health check verifying application and database connectivity."""
    try:
        db.execute(text("SELECT 1"))
        return HealthResponse(status="ok", database="ok")
    except Exception as exc:
        logger.exception("Health check database query failed: %s", exc)
        return JSONResponse(
            status_code=503,
            content={"status": "unhealthy", "database": "unavailable"},
        )


@app.post("/extract", response_model=ExtractResponse, tags=["invoices"])
async def extract_invoice(
    payload: ExtractRequest,
    db: Session = Depends(get_db),
    app_settings: Settings = Depends(get_settings),
) -> ExtractResponse:
    """Extract structured invoice fields from raw text, validate them, and persist the result."""
    try:
        llm_result = await extract_invoice_fields(payload.text, app_settings)
    except ExtractorConfigError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except ExtractorUpstreamError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    if llm_result.parsed_payload is None:
        status_value = "rejected"
        reason: str | None = llm_result.parse_error or "LLM response was not valid JSON"
        normalized_data = InvoiceData()
    else:
        validation = validate_invoice_payload(
            llm_result.parsed_payload,
            tolerance=app_settings.amount_tolerance,
        )
        status_value = "accepted" if validation.is_valid else "rejected"
        reason = validation.reason
        normalized_data = validation.normalized_data

    extraction = Extraction(
        status=status_value,
        reason=reason,
        raw_text=payload.text,
        supplier_name=normalized_data.supplier_name,
        invoice_number=normalized_data.invoice_number,
        invoice_date=normalized_data.invoice_date,
        currency=normalized_data.currency,
        total=_to_decimal(normalized_data.total),
        tax_amount=_to_decimal(normalized_data.tax_amount),
        llm_cost=llm_result.usage.cost,
        llm_prompt_tokens=llm_result.usage.prompt_tokens,
        llm_completion_tokens=llm_result.usage.completion_tokens,
        llm_model=llm_result.model,
        line_items=[
            LineItem(
                position=idx,
                description=item.description,
                quantity=_to_decimal(item.quantity),
                unit_price=_to_decimal(item.unit_price),
                amount=_to_decimal(item.amount),
            )
            for idx, item in enumerate(normalized_data.line_items)
        ],
    )

    db.add(extraction)
    db.commit()
    db.refresh(extraction)

    logger.info(
        "Stored invoice extraction id=%s status=%s cost=%s reason=%s",
        extraction.id,
        status_value,
        llm_result.usage.cost,
        reason,
    )

    if status_value == "accepted":
        return AcceptedExtractResponse(
            id=extraction.id,
            data=normalized_data,
        )

    return RejectedExtractResponse(
        id=extraction.id,
        reason=reason or "Validation failed",
        data=normalized_data,
    )
