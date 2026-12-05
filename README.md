# Supplier Invoice Intake Service

A small FastAPI service that accepts raw supplier invoice text, extracts structured fields using **Baidu ERNIE-5.5-Flash-Preview (free)** via OpenRouter, validates the extracted data, classifies each invoice as `accepted` or `rejected`, and stores the results in PostgreSQL 19.0.

## Project Structure

```text
invoice-intake-service/
├── alembic/
│   ├── versions/
│   │   └── 001_initial_tables.py
│   ├── env.py
│   └── script.py.mako
├── app/
│   ├── __init__.py
│   ├── config.py
│   ├── database.py
│   ├── evaluate.py
│   ├── extractor.py
│   ├── main.py
│   ├── models.py
│   ├── schemas.py
│   └── validator.py
├── samples_v0.1/
│   ├── invoices/
│   └── expected.json
├── tests/
│   └── test_invoice_intake.py
├── .env.example
├── alembic.ini
├── docker-compose.yml
├── Dockerfile
├── entrypoint.sh
└── requirements.txt
```

## Quick Start (Docker Compose)

1. Set your OpenRouter API key (either export it in your shell or create a `.env` file):

```bash
cp .env.example .env
# Edit .env and set OPENROUTER_API_KEY=...
```

2. Start PostgreSQL 19.0 and the FastAPI service with one command:

```bash
docker compose up --build
```

On startup, `app` waits for PostgreSQL (`db` healthcheck + Python readiness check), runs `alembic upgrade head`, and starts Uvicorn on port `8000`.

## Evaluation (`samples_v0.1`)

Run the evaluation against the 10 sample invoices in `samples_v0.1/` (calling the internal extractor and validator directly without HTTP):

```bash
docker compose run --rm --no-deps --build app python -m app.evaluate
```

Or, if running in a local Python environment from the project root:

```bash
python -m app.evaluate
```

The command reports per-field accuracy (`supplier_name`, `invoice_number`, `invoice_date`, `currency`, `total`, `tax_amount`, `line_items`, `status`), accepted vs. rejected counts, average LLM cost per document, overall exact-match summary, and per-invoice failure details. Options: `--samples-dir`, `--epsilon` (default `0.01`), and `--verbose`.

## Endpoints

### `GET /health`

Checks service and database connectivity:

```json
{
  "status": "ok",
  "database": "ok"
}
```

### `POST /extract`

Request body:

```json
{
  "text": "Acme Supplies Ltd\nInvoice #INV-2026-0042\nDate: 2026-12-01\nCurrency: USD\n1. Industrial Widget x 2 @ 50.00 = 100.00\nTax: 10.00\nTotal: 110.00"
}
```

Accepted response (`200 OK`):

```json
{
  "status": "accepted",
  "data": {
    "supplier_name": "Acme Supplies Ltd",
    "invoice_number": "INV-2026-0042",
    "invoice_date": "2026-12-01",
    "currency": "USD",
    "total": 110.0,
    "tax_amount": 10.0,
    "line_items": [
      {
        "description": "Industrial Widget",
        "quantity": 2.0,
        "unit_price": 50.0,
        "amount": 100.0
      }
    ]
  },
  "id": "e1b2c3d4-..."
}
```

Rejected response (`200 OK`):

```json
{
  "status": "rejected",
  "reason": "sum(line_items.amount) (100.00) + tax_amount (10.00) = 110.00 does not match total (125.00) within tolerance 0.01",
  "data": {
    "supplier_name": "Acme Supplies Ltd",
    "invoice_number": "INV-2026-0042",
    "invoice_date": "2026-12-01",
    "currency": "USD",
    "total": 125.0,
    "tax_amount": 10.0,
    "line_items": [
      {
        "description": "Industrial Widget",
        "quantity": 2.0,
        "unit_price": 50.0,
        "amount": 100.0
      }
    ]
  },
  "id": "f5a6b7c8-..."
}
```

## Validation Rules & Design Decisions

- **Required & non-empty fields**: `supplier_name`, `invoice_number`, `invoice_date`, `currency`, `total`, `tax_amount`, and at least one entry in `line_items` (each with `description`, `quantity`, `unit_price`, `amount`). Note: `0` is accepted for numeric fields such as `tax_amount` on zero-tax invoices.
- **Date format**: `invoice_date` must be a valid calendar date in strict ISO `YYYY-MM-DD` format. Stored as a string in `extractions.invoice_date` so malformed dates on rejected invoices are preserved verbatim without failing database insertion.
- **Currency**: Normalized to uppercase and required to match a 3-letter alphabetic ISO code (`^[A-Za-z]{3}$`).
- **Totals check**: Uses exact `Decimal` arithmetic to verify `abs((sum(line_items.amount) + tax_amount) - total) <= 0.01`.
- **LLM output resilience**: Strips `<think>...</think>` reasoning blocks, markdown code fences, and surrounding prose before extracting the JSON object. If the LLM output still cannot be parsed as JSON, the invoice is stored and returned as `rejected` with the parse error reason and recorded `llm_cost`.
- **PostgreSQL 19.0 Docker volume**: Mounts `postgres_data` to `/var/lib/postgresql` (required by PostgreSQL 18+ official Docker images).

## Database Tables

- `extractions`: `id`, `status`, `reason`, `raw_text`, `supplier_name`, `invoice_number`, `invoice_date`, `currency`, `total`, `tax_amount`, `llm_cost`, `llm_prompt_tokens`, `llm_completion_tokens`, `llm_model`, `created_at`
- `line_items`: `id`, `extraction_id` (FK -> `extractions.id`), `position`, `description`, `quantity`, `unit_price`, `amount`
