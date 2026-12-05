"""Evaluate invoice extraction and validation against samples_v0.1/expected.json."""

import argparse
import asyncio
from dataclasses import dataclass, field
from decimal import Decimal
import json
import logging
from pathlib import Path
import time
from typing import Any

from app.config import Settings, get_settings
from app.extractor import (
    ExtractorConfigError,
    ExtractorUpstreamError,
    extract_invoice_fields,
)
from app.schemas import InvoiceData, LineItemData
from app.validator import validate_invoice_payload

HEADER_FIELDS = (
    "supplier_name",
    "invoice_number",
    "invoice_date",
    "currency",
    "total",
    "tax_amount",
)
STRING_FIELDS = {"supplier_name", "invoice_number", "invoice_date", "currency"}
NUMERIC_FIELDS = {"total", "tax_amount"}


@dataclass
class FieldDiff:
    field_name: str
    expected: Any
    actual: Any


@dataclass
class InvoiceEvalResult:
    file: str
    expected_status: str
    actual_status: str
    actual_reason: str | None
    expected_reason: str | None
    field_matches: dict[str, bool]
    line_items_matched: bool
    matched_line_count: int
    expected_line_count: int
    actual_line_count: int
    status_matched: bool
    diffs: list[FieldDiff] = field(default_factory=list)
    cost: Decimal | None = None
    total_tokens: int | None = None
    error: str | None = None


def _norm_str(value: Any, *, case_insensitive: bool = False) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).strip().split())
    if not text:
        return None
    return text.lower() if case_insensitive else text


def _numbers_match(actual: float | None, expected: float | None, epsilon: float) -> bool:
    if actual is None and expected is None:
        return True
    if actual is None or expected is None:
        return False
    return abs(float(actual) - float(expected)) <= epsilon


def _strings_match(
    actual: str | None,
    expected: str | None,
    *,
    case_insensitive: bool = False,
) -> bool:
    return _norm_str(actual, case_insensitive=case_insensitive) == _norm_str(
        expected, case_insensitive=case_insensitive
    )


def line_item_matches(
    actual: LineItemData,
    expected: dict[str, Any],
    epsilon: float = 0.01,
) -> bool:
    """Compare a single extracted LineItemData against an expected line-item dict."""
    if not _strings_match(actual.description, expected.get("description"), case_insensitive=True):
        return False
    if not _numbers_match(actual.quantity, expected.get("quantity"), epsilon):
        return False
    if not _numbers_match(actual.unit_price, expected.get("unit_price"), epsilon):
        return False
    if not _numbers_match(actual.amount, expected.get("amount"), epsilon):
        return False
    return True


def match_line_items_unordered(
    actual_items: list[LineItemData],
    expected_items: list[dict[str, Any]],
    epsilon: float = 0.01,
) -> tuple[bool, int]:
    """Find a 1-to-1 matching between actual and expected line items regardless of order.

    Returns (all_matched, matched_count).
    """
    n_exp = len(expected_items)
    n_act = len(actual_items)
    if n_exp == 0 and n_act == 0:
        return True, 0

    # Maximum bipartite matching (Kuhn's algorithm) so order never matters.
    adj: list[list[int]] = [
        [j for j, act in enumerate(actual_items) if line_item_matches(act, exp, epsilon)]
        for exp in expected_items
    ]
    match_act_to_exp: list[int] = [-1] * n_act

    def _dfs(exp_idx: int, seen: list[bool]) -> bool:
        for act_idx in adj[exp_idx]:
            if seen[act_idx]:
                continue
            seen[act_idx] = True
            if match_act_to_exp[act_idx] == -1 or _dfs(match_act_to_exp[act_idx], seen):
                match_act_to_exp[act_idx] = exp_idx
                return True
        return False

    matched = 0
    for exp_idx in range(n_exp):
        if _dfs(exp_idx, [False] * n_act):
            matched += 1

    all_matched = matched == n_exp and n_act == n_exp
    return all_matched, matched


def compare_invoice(
    file_name: str,
    expected: dict[str, Any],
    actual_data: InvoiceData,
    actual_status: str,
    actual_reason: str | None,
    epsilon: float = 0.01,
    cost: Decimal | None = None,
    total_tokens: int | None = None,
    error: str | None = None,
) -> InvoiceEvalResult:
    """Score extracted invoice data and status against a single expected.json entry."""
    field_matches: dict[str, bool] = {}
    diffs: list[FieldDiff] = []

    for fname in HEADER_FIELDS:
        exp_val = expected.get(fname)
        act_val = getattr(actual_data, fname)

        if fname in NUMERIC_FIELDS:
            matched = _numbers_match(act_val, exp_val, epsilon)
        elif fname == "currency":
            matched = _strings_match(act_val, exp_val, case_insensitive=True)
        else:
            matched = _strings_match(act_val, exp_val, case_insensitive=False)

        field_matches[fname] = matched
        if not matched:
            diffs.append(FieldDiff(field_name=fname, expected=exp_val, actual=act_val))

    expected_items: list[dict[str, Any]] = expected.get("line_items") or []
    items_ok, matched_items_count = match_line_items_unordered(
        actual_data.line_items, expected_items, epsilon=epsilon
    )
    if not items_ok:
        diffs.append(
            FieldDiff(
                field_name="line_items",
                expected=expected_items,
                actual=[item.model_dump() for item in actual_data.line_items],
            )
        )

    expected_status = str(expected.get("status", ""))
    status_ok = actual_status == expected_status
    if not status_ok:
        diffs.append(
            FieldDiff(
                field_name="status",
                expected=f"{expected_status} ({expected.get('rejection_reason')})",
                actual=f"{actual_status} ({actual_reason})",
            )
        )

    return InvoiceEvalResult(
        file=file_name,
        expected_status=expected_status,
        actual_status=actual_status,
        actual_reason=actual_reason,
        expected_reason=expected.get("rejection_reason"),
        field_matches=field_matches,
        line_items_matched=items_ok,
        matched_line_count=matched_items_count,
        expected_line_count=len(expected_items),
        actual_line_count=len(actual_data.line_items),
        status_matched=status_ok,
        diffs=diffs,
        cost=cost,
        total_tokens=total_tokens,
        error=error,
    )


async def evaluate_samples(
    samples_dir: Path,
    settings: Settings,
    epsilon: float = 0.01,
) -> list[InvoiceEvalResult]:
    """Run internal extractor + validator across all sample invoices."""
    expected_path = samples_dir / "expected.json"
    invoices_dir = samples_dir / "invoices"

    if not expected_path.is_file():
        raise FileNotFoundError(f"Expected file not found: {expected_path}")
    if not invoices_dir.is_dir():
        raise FileNotFoundError(f"Invoices directory not found: {invoices_dir}")

    expected_entries: list[dict[str, Any]] = json.loads(expected_path.read_text(encoding="utf-8"))
    expected_entries.sort(key=lambda entry: entry["file"])

    results: list[InvoiceEvalResult] = []
    for entry in expected_entries:
        file_name = entry["file"]
        invoice_path = invoices_dir / file_name
        if not invoice_path.is_file():
            raise FileNotFoundError(f"Invoice text file not found: {invoice_path}")

        raw_text = invoice_path.read_text(encoding="utf-8")
        print(f"Processing {file_name}...", flush=True)

        try:
            llm_output = await extract_invoice_fields(raw_text, settings)
        except ExtractorConfigError:
            raise
        except ExtractorUpstreamError as exc:
            results.append(
                compare_invoice(
                    file_name=file_name,
                    expected=entry,
                    actual_data=InvoiceData(),
                    actual_status="error",
                    actual_reason=str(exc),
                    epsilon=epsilon,
                    error=str(exc),
                )
            )
            continue

        if llm_output.parsed_payload is None:
            actual_status = "rejected"
            actual_reason = llm_output.parse_error or "LLM response was not valid JSON"
            actual_data = InvoiceData()
        else:
            validation = validate_invoice_payload(
                llm_output.parsed_payload,
                tolerance=epsilon,
            )
            actual_status = "accepted" if validation.is_valid else "rejected"
            actual_reason = validation.reason
            actual_data = validation.normalized_data

        results.append(
            compare_invoice(
                file_name=file_name,
                expected=entry,
                actual_data=actual_data,
                actual_status=actual_status,
                actual_reason=actual_reason,
                epsilon=epsilon,
                cost=llm_output.usage.cost,
                total_tokens=llm_output.usage.total_tokens,
            )
        )

    return results


def format_report(
    results: list[InvoiceEvalResult],
    model_name: str,
    elapsed_seconds: float,
    epsilon: float,
) -> str:
    """Format a clear human-readable evaluation report."""
    total_docs = len(results)
    lines: list[str] = []
    lines.append("=" * 72)
    lines.append("INVOICE EXTRACTION EVALUATION REPORT")
    lines.append(f"Model: {model_name} | Documents: {total_docs} | Epsilon: {epsilon}")
    lines.append("=" * 72)

    if total_docs == 0:
        lines.append("No documents evaluated.")
        return "\n".join(lines)

    lines.append("\nField Accuracy:")
    for fname in HEADER_FIELDS:
        correct = sum(1 for r in results if r.field_matches.get(fname, False))
        pct = (correct / total_docs) * 100.0
        lines.append(f"  - {fname:<16} {correct:>2}/{total_docs} ({pct:5.1f}%)")

    line_items_correct = sum(1 for r in results if r.line_items_matched)
    line_items_pct = (line_items_correct / total_docs) * 100.0
    total_exp_lines = sum(r.expected_line_count for r in results)
    total_matched_lines = sum(r.matched_line_count for r in results)
    lines.append(
        f"  - {'line_items':<16} {line_items_correct:>2}/{total_docs} ({line_items_pct:5.1f}%) "
        f"[{total_matched_lines}/{total_exp_lines} individual lines matched]"
    )

    status_correct = sum(1 for r in results if r.status_matched)
    status_pct = (status_correct / total_docs) * 100.0
    lines.append(f"  - {'status':<16} {status_correct:>2}/{total_docs} ({status_pct:5.1f}%)")

    pred_accepted = sum(1 for r in results if r.actual_status == "accepted")
    pred_rejected = sum(1 for r in results if r.actual_status == "rejected")
    pred_errors = sum(1 for r in results if r.actual_status == "error")
    exp_accepted = sum(1 for r in results if r.expected_status == "accepted")
    exp_rejected = sum(1 for r in results if r.expected_status == "rejected")

    lines.append("\nClassification Summary:")
    lines.append(
        f"  Predicted -> accepted: {pred_accepted}, rejected: {pred_rejected}"
        + (f", error: {pred_errors}" if pred_errors else "")
    )
    lines.append(f"  Expected  -> accepted: {exp_accepted}, rejected: {exp_rejected}")

    costs = [r.cost for r in results if r.cost is not None]
    tokens = [r.total_tokens for r in results if r.total_tokens is not None]
    lines.append("\nCost & Usage Summary:")
    if costs:
        total_cost = sum(costs, Decimal("0"))
        avg_cost = total_cost / Decimal(len(costs))
        lines.append(
            f"  Total cost: ${total_cost:.6f} | Avg cost/doc: ${avg_cost:.6f} "
            f"(reported on {len(costs)}/{total_docs} docs)"
        )
    else:
        lines.append("  Cost data not reported by provider.")

    if tokens:
        total_tok = sum(tokens)
        avg_tok = total_tok / len(tokens)
        lines.append(f"  Total tokens: {total_tok} | Avg tokens/doc: {avg_tok:.1f}")

    perfect_docs = sum(1 for r in results if not r.diffs and r.error is None)
    overall_pct = (perfect_docs / total_docs) * 100.0
    lines.append("\nOverall Summary:")
    lines.append(
        f"  Exact-match invoices (all fields + line_items + status): "
        f"{perfect_docs}/{total_docs} ({overall_pct:5.1f}%)"
    )
    lines.append(f"  Elapsed time: {elapsed_seconds:.2f}s")

    failed = [r for r in results if r.diffs or r.error is not None]
    lines.append("\nFailed / Mismatched Invoices:")
    if not failed:
        lines.append("  None — all invoices matched expected.json!")
    else:
        for res in failed:
            failed_names = ", ".join(d.field_name for d in res.diffs)
            if res.error:
                lines.append(f"\n  [{res.file}] ERROR: {res.error}")
            else:
                lines.append(f"\n  [{res.file}] Failed on: {failed_names}")
            for diff in res.diffs:
                if diff.field_name == "line_items":
                    lines.append(
                        f"    * line_items (matched {res.matched_line_count}/{res.expected_line_count}, "
                        f"got {res.actual_line_count} item(s)):"
                    )
                    lines.append(f"        expected: {json.dumps(diff.expected, ensure_ascii=False)}")
                    lines.append(f"        actual:   {json.dumps(diff.actual, ensure_ascii=False)}")
                else:
                    lines.append(
                        f"    * {diff.field_name}: expected={diff.expected!r}, actual={diff.actual!r}"
                    )

    lines.append("=" * 72)
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Evaluate invoice extraction against samples_v0.1."
    )
    parser.add_argument(
        "--samples-dir",
        type=Path,
        default=Path("samples_v0.1"),
        help="Path to samples directory containing invoices/ and expected.json",
    )
    parser.add_argument(
        "--epsilon",
        type=float,
        default=0.01,
        help="Floating-point comparison tolerance (default: 0.01)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Show detailed INFO logs from extractor during evaluation",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    settings = get_settings()
    start = time.perf_counter()
    try:
        results = asyncio.run(
            evaluate_samples(
                samples_dir=args.samples_dir,
                settings=settings,
                epsilon=args.epsilon,
            )
        )
    except ExtractorConfigError as exc:
        print(f"Configuration error: {exc}")
        return 1
    except FileNotFoundError as exc:
        print(f"File error: {exc}")
        return 1

    elapsed = time.perf_counter() - start
    print(format_report(results, settings.openrouter_model, elapsed, args.epsilon))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
