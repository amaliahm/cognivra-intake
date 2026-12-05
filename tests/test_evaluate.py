from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.config import Settings
from app.evaluate import (
    compare_invoice,
    evaluate_samples,
    format_report,
    match_line_items_unordered,
)
from app.extractor import LLMExtractionOutput, LLMUsage
from app.schemas import InvoiceData, LineItemData


class EvaluateMatchingTests(unittest.TestCase):
    def test_unordered_line_items_match_with_epsilon(self) -> None:
        actual = [
            LineItemData(description="Loyalty Discount", quantity=1, unit_price=-50.0, amount=-50.0),
            LineItemData(description="Pallet transport, zone 2", quantity=5, unit_price=118.4, amount=592.005),
        ]
        expected = [
            {"description": "Pallet transport, zone 2", "quantity": 5, "unit_price": 118.4, "amount": 592.0},
            {"description": "Loyalty discount", "quantity": 1, "unit_price": -50.0, "amount": -50.0},
        ]
        matched, count = match_line_items_unordered(actual, expected, epsilon=0.01)
        self.assertTrue(matched)
        self.assertEqual(count, 2)

    def test_compare_invoice_reports_mismatched_fields_and_cost(self) -> None:
        expected = {
            "file": "invoice_04.txt",
            "status": "rejected",
            "rejection_reason": "Line items plus tax do not add up to the stated total.",
            "supplier_name": "Sample Print Works",
            "invoice_number": "PW-00731",
            "invoice_date": "2026-10-21",
            "currency": "SAR",
            "total": 4539.0,
            "tax_amount": 579.0,
            "line_items": [
                {"description": "Brochure printing", "quantity": 2, "unit_price": 1450.0, "amount": 2900.0},
            ],
        }
        actual = InvoiceData(
            supplier_name="Sample Print Works",
            invoice_number="PW-00731",
            invoice_date="2026-10-21",
            currency="USD",
            total=4539.0,
            tax_amount=579.0,
            line_items=[
                LineItemData(description="Brochure printing", quantity=2, unit_price=1450.0, amount=2900.0),
            ],
        )
        res = compare_invoice(
            file_name="invoice_04.txt",
            expected=expected,
            actual_data=actual,
            actual_status="rejected",
            actual_reason="Total mismatch",
            epsilon=0.01,
            cost=Decimal("0.0005"),
            total_tokens=200,
        )
        self.assertTrue(res.status_matched)
        self.assertTrue(res.line_items_matched)
        self.assertFalse(res.field_matches["currency"])
        self.assertEqual([d.field_name for d in res.diffs], ["currency"])

        report = format_report([res], "baidu/ernie-5.5-flash-preview:free", 1.25, 0.01)
        self.assertIn("invoice_04.txt", report)
        self.assertIn("currency", report)
        self.assertIn("Avg cost/doc: $0.000500", report)


class EvaluateSamplesIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_evaluate_samples_calls_internal_extractor(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            samples_dir = Path(tmpdir)
            invoices_dir = samples_dir / "invoices"
            invoices_dir.mkdir()
            (invoices_dir / "invoice_01.txt").write_text("Raw invoice 1", encoding="utf-8")

            expected = [
                {
                    "file": "invoice_01.txt",
                    "status": "accepted",
                    "rejection_reason": None,
                    "supplier_name": "Acme Co",
                    "invoice_number": "INV-1",
                    "invoice_date": "2026-10-05",
                    "currency": "USD",
                    "total": 110.0,
                    "tax_amount": 10.0,
                    "line_items": [
                        {"description": "Widget", "quantity": 2, "unit_price": 50.0, "amount": 100.0}
                    ],
                }
            ]
            (samples_dir / "expected.json").write_text(json.dumps(expected), encoding="utf-8")

            mock_output = LLMExtractionOutput(
                parsed_payload={
                    "supplier_name": "Acme Co",
                    "invoice_number": "INV-1",
                    "invoice_date": "2026-10-05",
                    "currency": "USD",
                    "total": 110.0,
                    "tax_amount": 10.0,
                    "line_items": [
                        {"description": "Widget", "quantity": 2, "unit_price": 50.0, "amount": 100.0}
                    ],
                },
                raw_response_text="{}",
                usage=LLMUsage(cost=Decimal("0"), prompt_tokens=100, completion_tokens=50, total_tokens=150),
                model="baidu/ernie-5.5-flash-preview:free",
            )

            with patch("app.evaluate.extract_invoice_fields", return_value=mock_output):
                results = await evaluate_samples(samples_dir, Settings(openrouter_api_key="test"))

            self.assertEqual(len(results), 1)
            self.assertEqual(results[0].diffs, [])
            self.assertEqual(results[0].actual_status, "accepted")
