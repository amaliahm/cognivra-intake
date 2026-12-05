from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
import math
import re
from typing import Any

from app.schemas import InvoiceData, LineItemData

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CURRENCY_RE = re.compile(r"^[A-Za-z]{3}$")


@dataclass(frozen=True)
class ValidationResult:
    """Outcome of validating an extracted invoice payload."""

    is_valid: bool
    reason: str | None
    normalized_data: InvoiceData


def _clean_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    return str(value).strip() or None


def _coerce_number(value: Any) -> tuple[float | None, bool]:
    """Return (float_value, is_valid_number). Booleans and non-finite values are rejected."""
    if value is None or isinstance(value, bool):
        return None, False
    if isinstance(value, (int, float)):
        fval = float(value)
        if not math.isfinite(fval):
            return None, False
        return fval, True
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None, False
        return float(value), True
    if isinstance(value, str):
        stripped = value.strip().replace(",", "")
        if not stripped:
            return None, False
        try:
            dec = Decimal(stripped)
        except InvalidOperation:
            return None, False
        if not dec.is_finite():
            return None, False
        return float(dec), True
    return None, False


def validate_invoice_payload(
    raw_payload: dict[str, Any],
    tolerance: float = 0.01,
) -> ValidationResult:
    """Validate extracted invoice fields and return normalized data plus any rejection reasons."""
    errors: list[str] = []

    supplier_name = _clean_str(raw_payload.get("supplier_name"))
    if supplier_name is None:
        errors.append("supplier_name is required and must be non-empty")

    invoice_number = _clean_str(raw_payload.get("invoice_number"))
    if invoice_number is None:
        errors.append("invoice_number is required and must be non-empty")

    invoice_date = _clean_str(raw_payload.get("invoice_date"))
    if invoice_date is None:
        errors.append("invoice_date is required and must be non-empty")
    elif not _ISO_DATE_RE.match(invoice_date):
        errors.append(f"invoice_date must be a valid ISO date (YYYY-MM-DD), got '{invoice_date}'")
        invoice_date = None 
    else:
        try:
            date.fromisoformat(invoice_date)
        except ValueError:
            errors.append(f"invoice_date is not a valid calendar date: '{invoice_date}'")
            invoice_date = None

    currency_raw = _clean_str(raw_payload.get("currency"))
    currency: str | None = currency_raw
    if currency_raw is None:
        errors.append("currency is required and must be non-empty")
    elif not _CURRENCY_RE.match(currency_raw):
        errors.append(f"currency must be a 3-letter ISO code, got '{currency_raw}'")
    else:
        currency = currency_raw.upper()

    total_raw = raw_payload.get("total")
    total_val, total_ok = _coerce_number(total_raw)
    if total_raw is None or (isinstance(total_raw, str) and not total_raw.strip()):
        errors.append("total is required and must be non-empty")
    elif not total_ok:
        errors.append(f"total must be a valid finite number, got '{total_raw}'")

    tax_raw = raw_payload.get("tax_amount")
    tax_val, tax_ok = _coerce_number(tax_raw)
    if tax_raw is None or (isinstance(tax_raw, str) and not tax_raw.strip()):
        errors.append("tax_amount is required and must be non-empty")
    elif not tax_ok:
        errors.append(f"tax_amount must be a valid finite number, got '{tax_raw}'")

    raw_items = raw_payload.get("line_items")
    normalized_items: list[LineItemData] = []
    all_item_amounts_ok = True

    if not isinstance(raw_items, list) or len(raw_items) == 0:
        errors.append("line_items is required and must contain at least one item")
        all_item_amounts_ok = False
    else:
        for idx, item in enumerate(raw_items, start=1):
            if not isinstance(item, dict):
                errors.append(f"line_items[{idx}] must be an object")
                all_item_amounts_ok = False
                normalized_items.append(LineItemData())
                continue

            desc = _clean_str(item.get("description"))
            if desc is None:
                errors.append(f"line_items[{idx}].description is required and must be non-empty")

            qty_raw = item.get("quantity")
            qty_val, qty_ok = _coerce_number(qty_raw)
            if qty_raw is None or (isinstance(qty_raw, str) and not qty_raw.strip()):
                errors.append(f"line_items[{idx}].quantity is required")
            elif not qty_ok:
                errors.append(f"line_items[{idx}].quantity must be a valid number, got '{qty_raw}'")

            unit_raw = item.get("unit_price")
            unit_val, unit_ok = _coerce_number(unit_raw)
            if unit_raw is None or (isinstance(unit_raw, str) and not unit_raw.strip()):
                errors.append(f"line_items[{idx}].unit_price is required")
            elif not unit_ok:
                errors.append(
                    f"line_items[{idx}].unit_price must be a valid number, got '{unit_raw}'"
                )

            amt_raw = item.get("amount")
            amt_val, amt_ok = _coerce_number(amt_raw)
            if amt_raw is None or (isinstance(amt_raw, str) and not amt_raw.strip()):
                errors.append(f"line_items[{idx}].amount is required")
                all_item_amounts_ok = False
            elif not amt_ok:
                errors.append(f"line_items[{idx}].amount must be a valid number, got '{amt_raw}'")
                all_item_amounts_ok = False

            normalized_items.append(
                LineItemData(
                    description=desc,
                    quantity=qty_val,
                    unit_price=unit_val,
                    amount=amt_val,
                )
            )

    if total_ok and tax_ok and all_item_amounts_ok and total_val is not None and tax_val is not None:
        items_sum = sum(
            (Decimal(str(item.amount)) for item in normalized_items if item.amount is not None),
            Decimal("0"),
        )
        expected_total = items_sum + Decimal(str(tax_val))
        actual_total = Decimal(str(total_val))
        diff = abs(expected_total - actual_total)
        tol = Decimal(str(tolerance))
        if diff > tol:
            errors.append(
                f"sum(line_items.amount) ({items_sum:.2f}) + tax_amount ({Decimal(str(tax_val)):.2f}) "
                f"= {expected_total:.2f} does not match total ({actual_total:.2f}) "
                f"within tolerance {tol}"
            )

    normalized = InvoiceData(
        supplier_name=supplier_name,
        invoice_number=invoice_number,
        invoice_date=invoice_date,
        currency=currency,
        total=total_val,
        tax_amount=tax_val,
        line_items=normalized_items,
    )

    if errors:
        return ValidationResult(
            is_valid=False,
            reason="; ".join(errors),
            normalized_data=normalized,
        )

    return ValidationResult(
        is_valid=True,
        reason=None,
        normalized_data=normalized,
    )
