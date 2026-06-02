"""
conftest.py — shared pytest fixtures.
Sets up a fresh in-memory SQLite DB per test session.
"""

import asyncio
import os
import sys
import pytest

# Point to a temp DB for tests
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:////tmp/test_store_intelligence.db"
os.environ["POS_CSV_PATH"] = "/tmp/test_pos.csv"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../app"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../pipeline"))


@pytest.fixture(scope="session", autouse=True)
def event_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture(scope="session", autouse=True)
async def init_database():
    """Create all tables before any tests run."""
    from database import init_db
    await init_db()


@pytest.fixture
async def client(init_database):
    from httpx import AsyncClient, ASGITransport
    from main import app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
