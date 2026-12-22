import hashlib
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from notification_hub.application.dispatcher import Dispatcher
from notification_hub.channels import CHANNELS
from notification_hub.entrypoints.api import build_app
from notification_hub.events import EVENTS
from notification_hub.infrastructure.mysql_queue import MySQLQueue, connect

SCHEMA = Path(__file__).parent.parent / "schema.sql"


@pytest.fixture(scope="session")
def database_url():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.fail("Define TEST_DATABASE_URL o usa: docker compose run --rm tests")
    return url


@pytest.fixture(scope="session")
def engine(database_url):
    engine = connect(database_url)
    with engine.begin() as db:
        db.execute(text("DROP TABLE IF EXISTS deliveries, notifications"))
        for statement in SCHEMA.read_text().split(";\n"):
            if statement.strip():
                db.execute(text(statement))
    yield engine
    engine.dispose()


@pytest.fixture
def queue(engine):
    with engine.begin() as db:
        db.execute(text("DELETE FROM deliveries"))
        db.execute(text("DELETE FROM notifications"))
    return MySQLQueue(engine)


@pytest.fixture
def rows(engine):
    """Lee las entregas guardadas."""

    def read():
        with engine.begin() as db:
            return db.execute(text("SELECT * FROM deliveries ORDER BY id")).all()

    return read


@pytest.fixture
def make_client():
    """La API real sobre la cola indicada, con dos servicios autorizados."""

    def make(queue, channels=CHANNELS, events=EVENTS, key="clave-billing"):
        dispatcher = Dispatcher(
            {event.name: event for event in events},
            {channel.name: channel.recipient_schema for channel in channels},
            queue,
        )
        keys = {
            name: hashlib.sha256(f"clave-{name}".encode()).hexdigest()
            for name in ("billing", "users")
        }
        return TestClient(
            build_app(dispatcher, keys),
            headers={"Authorization": f"Bearer {key}"},
            raise_server_exceptions=False,
        )

    return make
