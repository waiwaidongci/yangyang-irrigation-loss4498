"""Pytest fixtures for the trial-close workflow tests.

The domain tests need no services.  The API tests boot the FastAPI app with
Starlette's TestClient and require PostgreSQL; they skip automatically when
the configured database is unreachable (e.g. a unit-only grading run).
"""
import os
import socket
import sys
from pathlib import Path
from urllib.parse import urlparse

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# Match src.config defaults; the real harness usually supplies these via env.
os.environ.setdefault("DATABASE_URL", "postgresql://lab:lab@localhost:5432/lab")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault(
    "JWT_SECRET", "pytest-trial-jwt-secret-0123456789abcdef0123456789"
)

DEMO_PASSWORD = "Local-irrigation-2026!"


def _database_reachable() -> bool:
    parsed = urlparse(os.environ["DATABASE_URL"])
    host = parsed.hostname or "localhost"
    port = parsed.port or 5432
    try:
        with socket.create_connection((host, port), timeout=2):
            return True
    except OSError:
        return False


DB_READY = _database_reachable()


@pytest.fixture(scope="session")
def client():
    if not DB_READY:
        pytest.skip("PostgreSQL is not reachable; API integration tests skipped.")
    try:
        from fastapi.testclient import TestClient

        from src.app import app
    except ImportError as exc:  # e.g. psycopg-pool absent in a unit-only venv
        pytest.skip(f"App dependencies unavailable: {exc}")
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def actors(client):
    """Ensure the three demo roles exist and mint JWTs directly (no Redis)."""
    from src.database import pool
    from src.models import users
    from src.security import issue_token, password_digest

    tokens = {}
    ids = {}
    with pool.connection() as conn:
        for role in ("analyst", "reviewer", "reader"):
            if users.by_username(conn, role) is None:
                users.insert(conn, role, role, password_digest(DEMO_PASSWORD))
            row = users.by_username(conn, role)
            ids[role] = str(row["id"])
            tokens[role] = issue_token(str(row["id"]))
    return {"tokens": tokens, "ids": ids}


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def blind_rounds(scores=None):
    scores = scores or [0.93, 0.95, 0.92, 0.96, 0.94, 0.97, 0.91, 0.95]
    return [
        {"seq": i + 1,
         "leak_valve": f"GV-{i + 1:02d}",
         "predicted_valve": f"GV-{i + 1:02d}",
         "score": scores[i]}
        for i in range(8)
    ]
