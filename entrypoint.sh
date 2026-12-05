#!/bin/sh
set -e

echo "Waiting for PostgreSQL to become ready..."
python -c "from app.database import wait_for_db; wait_for_db()"

echo "Running Alembic migrations..."
alembic upgrade head

echo "Starting FastAPI server..."
exec uvicorn app.main:app --host 0.0.0.0 --port 8000
