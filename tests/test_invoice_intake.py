from decimal import Decimal
import unittest
from unittest.mock import patch

from app.extractor import ExtractionParseError, LLMExtractionOutput, LLMUsage, parse_llm_json
from app.validator import validate_invoice_payload


class ParseLLMJsonTests(unittest.TestCase):
    def test_parses_plain_json(self) -> None:
        raw = '{"supplier_name": "Acme", "total": 100}'
        self.assertEqual(parse_llm_json(raw), {"supplier_name": "Acme", "total": 100})

    def test_parses_markdown_fenced_and_think_block(self) -> None:
        raw = (
            "<think>Let me analyze this invoice carefully...</think>\n"
            "Here is the extracted JSON:\n"
            "```json\n"
            '{"supplier_name": "Acme", "line_items": [{"description": "Item {A}"}]}\n'
            "```\n"
            "Hope this helps!"
        )
        parsed = parse_llm_json(raw)
        self.assertEqual(parsed["supplier_name"], "Acme")
        self.assertEqual(parsed["line_items"][0]["description"], "Item {A}")

    def test_raises_on_unparseable_output(self) -> None:
        with self.assertRaises(ExtractionParseError):
            parse_llm_json("Sorry, I cannot extract fields from this text.")


class ValidateInvoicePayloadTests(unittest.TestCase):
    def test_valid_invoice_accepted(self) -> None:
        payload = {
            "supplier_name": "Acme Corp",
            "invoice_number": "INV-100",
            "invoice_date": "2026-12-01",
            "currency": "usd",
            "total": 110.01,
            "tax_amount": 10.0,
            "line_items": [
                {
                    "description": "Cloud hosting",
                    "quantity": 2,
                    "unit_price": 50,
                    "amount": 100.0,
                }
            ],
        }
        result = validate_invoice_payload(payload, tolerance=0.01)
        self.assertTrue(result.is_valid)
        self.assertIsNone(result.reason)
        self.assertEqual(result.normalized_data.currency, "USD")

    def test_zero_tax_is_accepted(self) -> None:
        payload = {
            "supplier_name": "Acme Corp",
            "invoice_number": "INV-101",
            "invoice_date": "2026-12-01",
            "currency": "EUR",
            "total": 50.0,
            "tax_amount": 0,
            "line_items": [
                {
                    "description": "Consulting",
                    "quantity": 1,
                    "unit_price": 50,
                    "amount": 50.0,
                }
            ],
        }
        result = validate_invoice_payload(payload)
        self.assertTrue(result.is_valid)

    def test_rejects_bad_date_currency_and_total_mismatch(self) -> None:
        payload = {
            "supplier_name": "Acme Corp",
            "invoice_number": "INV-102",
            "invoice_date": "2026-02-30",
            "currency": "$",
            "total": 120.0,
            "tax_amount": 10.0,
            "line_items": [
                {
                    "description": "Widget",
                    "quantity": 1,
                    "unit_price": 100.0,
                    "amount": 100.0,
                }
            ],
        }
        result = validate_invoice_payload(payload)
        self.assertFalse(result.is_valid)
        assert result.reason is not None
        self.assertIn("invoice_date", result.reason)
        self.assertIn("currency", result.reason)
        self.assertIn("does not match total", result.reason)

    def test_rejects_empty_line_items_and_missing_fields(self) -> None:
        payload = {
            "supplier_name": "  ",
            "invoice_number": None,
            "invoice_date": "2026-12-01",
            "currency": "USD",
            "total": 10.0,
            "tax_amount": 0.0,
            "line_items": [],
        }
        result = validate_invoice_payload(payload)
        self.assertFalse(result.is_valid)
        assert result.reason is not None
        self.assertIn("supplier_name", result.reason)
        self.assertIn("invoice_number", result.reason)
        self.assertIn("line_items", result.reason)


try:
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.database import Base, get_db
    from app.main import app
    from app.models import Extraction

    HAS_APP_DEPS = True
except ImportError:  # pragma: no cover - allows stdlib-only check when deps aren't installed locally
    HAS_APP_DEPS = False


@unittest.skipUnless(HAS_APP_DEPS, "FastAPI/SQLAlchemy dependencies not installed locally")
class ApiIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        self.TestingSessionLocal = sessionmaker(
            bind=self.engine, autoflush=False, autocommit=False
        )
        Base.metadata.create_all(bind=self.engine)

        def override_get_db():
            db = self.TestingSessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(app)

    def tearDown(self) -> None:
        app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def test_health_endpoint(self) -> None:
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"status": "ok", "database": "ok"})

    def test_extract_accepted_and_persisted(self) -> None:
        mock_output = LLMExtractionOutput(
            parsed_payload={
                "supplier_name": "Nordic Paper AB",
                "invoice_number": "NP-2026-09",
                "invoice_date": "2026-12-01",
                "currency": "EUR",
                "total": 240.0,
                "tax_amount": 40.0,
                "line_items": [
                    {
                        "description": "A4 Paper Boxes",
                        "quantity": 10,
                        "unit_price": 20.0,
                        "amount": 200.0,
                    }
                ],
            },
            raw_response_text="{}",
            usage=LLMUsage(
                cost=Decimal("0"),
                prompt_tokens=120,
                completion_tokens=45,
                total_tokens=165,
            ),
            model="baidu/ernie-5.5-flash-preview:free",
        )

        with patch("app.main.extract_invoice_fields", return_value=mock_output):
            resp = self.client.post("/extract", json={"text": "Raw invoice text"})

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status"], "accepted")
        self.assertNotIn("reason", body)
        self.assertEqual(body["data"]["supplier_name"], "Nordic Paper AB")

        with self.TestingSessionLocal() as db:
            row = db.query(Extraction).one()
            self.assertEqual(row.status, "accepted")
            self.assertEqual(row.raw_text, "Raw invoice text")
            self.assertEqual(row.llm_cost, Decimal("0"))
            self.assertEqual(len(row.line_items), 1)
            self.assertEqual(row.line_items[0].description, "A4 Paper Boxes")

    def test_extract_rejected_on_validation_failure_and_persisted(self) -> None:
        mock_output = LLMExtractionOutput(
            parsed_payload={
                "supplier_name": "Nordic Paper AB",
                "invoice_number": "NP-2026-10",
                "invoice_date": "2026-12-01",
                "currency": "EUR",
                "total": 999.0,
                "tax_amount": 40.0,
                "line_items": [
                    {
                        "description": "A4 Paper Boxes",
                        "quantity": 10,
                        "unit_price": 20.0,
                        "amount": 200.0,
                    }
                ],
            },
            raw_response_text="{}",
            usage=LLMUsage(
                cost=Decimal("0.00012"),
                prompt_tokens=100,
                completion_tokens=40,
                total_tokens=140,
            ),
            model="baidu/ernie-5.5-flash-preview:free",
        )

        with patch("app.main.extract_invoice_fields", return_value=mock_output):
            resp = self.client.post("/extract", json={"text": "Bad total invoice"})

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status"], "rejected")
        self.assertIn("does not match total", body["reason"])

        with self.TestingSessionLocal() as db:
            row = db.query(Extraction).one()
            self.assertEqual(row.status, "rejected")
            self.assertIn("does not match total", row.reason or "")
            self.assertEqual(row.llm_cost, Decimal("0.00012000"))

    def test_extract_rejected_when_llm_returns_invalid_json(self) -> None:
        mock_output = LLMExtractionOutput(
            parsed_payload=None,
            raw_response_text="not json at all",
            usage=LLMUsage(
                cost=Decimal("0"),
                prompt_tokens=80,
                completion_tokens=15,
                total_tokens=95,
            ),
            model="baidu/ernie-5.5-flash-preview:free",
            parse_error="Could not parse a JSON object from LLM response",
        )

        with patch("app.main.extract_invoice_fields", return_value=mock_output):
            resp = self.client.post("/extract", json={"text": "Garbled invoice"})

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status"], "rejected")
        self.assertIn("Could not parse", body["reason"])

        with self.TestingSessionLocal() as db:
            row = db.query(Extraction).one()
            self.assertEqual(row.status, "rejected")
            self.assertEqual(row.raw_text, "Garbled invoice")
