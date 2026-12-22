"""Procesos reales: uvicorn y el worker, con MySQL, un webhook HTTP y un servidor SMTP."""

import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest
from aiosmtpd.controller import Controller
from sqlalchemy import text

from notification_hub.entrypoints import dlq
from tests.integration.test_api import EXAMPLE, URL


def wait_for(condition, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := condition():
            return result
        time.sleep(0.05)
    raise AssertionError("No ocurrió a tiempo")


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def slack():
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            server.received.append(self.rfile.read(int(self.headers["Content-Length"])))
            server.may_answer.wait(10)
            self.send_response(server.status)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.received, server.status = [], 200
    server.may_answer = threading.Event()
    server.may_answer.set()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def mailbox():
    class Handler:
        def __init__(self):
            self.messages = []

        async def handle_DATA(self, server, session, envelope):
            self.messages.append(envelope)
            return "250 OK"

    controller = Controller(Handler(), hostname="127.0.0.1", port=free_port())
    controller.start()
    yield controller
    controller.stop()


@pytest.fixture
def hub(queue, database_url, slack, mailbox):
    port = free_port()
    env = os.environ | {
        "DATABASE_URL": database_url,
        "API_KEYS": json.dumps({"demo": hashlib.sha256(b"clave").hexdigest()}),
        "SLACK_WEBHOOK_URL": f"http://127.0.0.1:{slack.server_port}/",
        "SMTP_HOST": "127.0.0.1",
        "SMTP_PORT": str(mailbox.port),
        "SMTP_STARTTLS": "false",
        "SMTP_FROM": "hub@example.com",
    }
    app = "notification_hub.entrypoints.api:create_app"
    api = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "--factory", app, "--port", str(port)], env=env
    )
    workers = []

    def start_worker():
        command = [sys.executable, "-m", "notification_hub.entrypoints.worker"]
        workers.append(subprocess.Popen(command, env=env))

    start_worker()
    client = httpx.Client(
        base_url=f"http://127.0.0.1:{port}", headers={"Authorization": "Bearer clave"}
    )

    def ready():
        try:
            return client.get("/openapi.json").is_success
        except httpx.TransportError:
            return False

    try:
        wait_for(ready)
        yield SimpleNamespace(post=client.post, workers=workers, start_worker=start_worker)
    finally:
        for process in (api, workers[-1]):
            process.send_signal(signal.SIGTERM)
        api.wait(15)
        assert workers[-1].wait(15) == 0  # se detiene limpio


def test_event_reaches_slack_email_and_sms(hub, slack, mailbox, rows):
    body = EXAMPLE | {
        "channels": ["slack", "email", "sms"],
        "payload": EXAMPLE["payload"] | {"phone": "+525512345678"},
    }
    assert hub.post(URL, json=body).status_code == 202

    wait_for(lambda: [row.status for row in rows()] == ["delivered"] * 3)
    assert "Bienvenido a la plataforma" in json.loads(slack.received[0])["text"]
    [message] = mailbox.handler.messages
    assert message.rcpt_tos == ["dev@example.com"]
    assert b"Bienvenido a la plataforma" in message.content


def test_slack_failure_does_not_affect_email_and_can_be_replayed(
    hub, slack, mailbox, rows, database_url, monkeypatch, capsys
):
    slack.status = 404
    mailbox.handler.messages.clear()
    assert hub.post(URL, json=EXAMPLE).status_code == 202
    statuses = {"slack": "dead", "email": "delivered"}
    wait_for(lambda: {row.channel: row.status for row in rows()} == statuses)

    monkeypatch.setenv("DATABASE_URL", database_url)
    dlq.main(["list", "--channel", "slack"])
    assert json.loads(capsys.readouterr().out)["dead_reason"] == "REJECTED"

    slack.status = 200
    command = [sys.executable, "-m", "notification_hub.entrypoints.dlq", "replay", "--all"]
    assert subprocess.check_output(command, text=True) == "Entregas reencoladas: 1\n"
    wait_for(lambda: {row.status for row in rows()} == {"delivered"})
    assert len(mailbox.handler.messages) == 1


def test_temporary_failure_is_scheduled_for_later(hub, slack, rows):
    slack.status = 503
    hub.post(URL, json=EXAMPLE | {"channels": ["slack"]})
    wait_for(lambda: slack.received and rows()[0].status == "pending")
    [row] = rows()
    assert (row.attempts, row.last_error[:8]) == (1, "HTTP 503")


def test_worker_killed_after_sending_repeats_only_that_delivery(hub, slack, rows, engine):
    """El límite conocido: el webhook de Slack no permite saber si el mensaje ya llegó."""
    slack.may_answer.clear()
    hub.post(URL, json=EXAMPLE)
    wait_for(lambda: slack.received and "delivered" in {row.status for row in rows()})
    hub.workers[-1].kill()  # Slack ya lo recibió y nadie alcanzó a guardarlo
    hub.workers[-1].wait()
    slack.may_answer.set()
    assert {row.channel: row.status for row in rows()} == {
        "slack": "processing",
        "email": "delivered",
    }

    with engine.begin() as db:
        db.execute(
            text(
                "UPDATE deliveries SET available_at = UTC_TIMESTAMP(3) WHERE status = 'processing'"
            )
        )
    hub.start_worker()
    wait_for(lambda: {row.status for row in rows()} == {"delivered"})
    assert {row.channel: row.attempts for row in rows()} == {"slack": 2, "email": 1}
    assert len(slack.received) == 2
