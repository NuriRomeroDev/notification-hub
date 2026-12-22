import json
import logging
import smtplib
import threading
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from pydantic import ValidationError

from notification_hub.channels import email as email_module
from notification_hub.channels import select_channels
from notification_hub.channels.email import EmailChannel
from notification_hub.channels.slack import SlackChannel
from notification_hub.channels.sms import SmsChannel, SmsRecipient
from notification_hub.domain.errors import PermanentError, TransientError
from notification_hub.domain.models import Content
from notification_hub.infrastructure import http
from tests.fakes import make_delivery


@pytest.fixture
def provider():
    """Proveedor HTTP local: responde lo que se le pida y guarda lo que recibe."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            server.received.append(json.loads(body))
            status, headers, text = server.reply
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(text)))
            self.end_headers()
            self.wfile.write(text.encode())

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.received = []
    server.reply = (200, {}, "ok")
    server.url = f"http://127.0.0.1:{server.server_port}/secreto"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def slack(provider, monkeypatch):
    monkeypatch.setenv("SLACK_WEBHOOK_URL", provider.url)
    return SlackChannel()


def test_slack_escapes_mentions_and_links(slack, provider):
    slack.send(make_delivery(content=Content("A & B", "<!channel> <http://x|y>")))
    assert provider.received == [{"text": "*A &amp; B*\n&lt;!channel&gt; &lt;http://x|y&gt;"}]


@pytest.mark.parametrize("status", [408, 429, 500, 503])
def test_temporary_http_failures(slack, provider, status):
    provider.reply = (status, {}, "")
    with pytest.raises(TransientError, match=str(status)):
        slack.send(make_delivery())


@pytest.mark.parametrize("status", [302, 400, 403, 404, 410])
def test_permanent_http_failures(slack, provider, status):
    provider.reply = (status, {"Location": provider.url}, "no_service")
    with pytest.raises(PermanentError, match="no_service"):
        slack.send(make_delivery())
    assert len(provider.received) == 1  # no sigue la redirección


def test_retry_after_in_seconds_date_or_garbage(slack, provider):
    def retry_after(value):
        provider.reply = (429, {"Retry-After": value}, "")
        with pytest.raises(TransientError) as caught:
            slack.send(make_delivery())
        return caught.value.retry_after

    assert retry_after("30") == 30
    in_a_minute = format_datetime(datetime.now(UTC) + timedelta(minutes=1), usegmt=True)
    assert 50 < retry_after(in_a_minute) <= 60
    assert retry_after("pronto") is None


def test_network_failure_does_not_reveal_the_url(monkeypatch):
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "http://127.0.0.1:1/secreto")
    with pytest.raises(TransientError) as caught:
        SlackChannel().send(make_delivery())
    assert str(caught.value) == "ConnectError"


def test_post_json_returns_parsed_json(provider):
    provider.reply = (200, {"Content-Type": "application/json"}, '{"id": 7}')
    assert http.post_json(provider.url, {}) == {"id": 7}


def test_strange_success_response_is_not_a_failure(provider):
    provider.reply = (200, {"Content-Type": "application/json"}, "<html>")
    assert http.post_json(provider.url, {}) == "<html>"


class FakeSMTP:
    """Sustituye a smtplib.SMTP. Las pruebas de integración usan un servidor real."""

    error = None

    def __init__(self, *args, **kwargs):
        self.steps = []
        FakeSMTP.last = self

    def quit(self):
        self.steps.append("quit")
        raise smtplib.SMTPResponseException(421, b"cerrando")

    def close(self):
        self.steps.append("close")

    def starttls(self, context):
        self.steps.append("starttls")

    def login(self, user, password):
        self.steps.append(f"login {user} {password}")

    def send_message(self, message):
        if FakeSMTP.error:
            raise FakeSMTP.error
        self.message = message


@pytest.fixture
def email_channel(monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_FROM", "hub@example.com")
    monkeypatch.setenv("SMTP_USER", "hub")
    monkeypatch.setenv("SMTP_PASSWORD", "s3cret")
    monkeypatch.setattr(email_module.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(FakeSMTP, "error", None)
    return EmailChannel()


def test_email_message(email_channel):
    receipt = email_channel.send(
        make_delivery(content=Content("Hola\r\nBcc: otra@example.com", "<b>ñ</b>"))
    )
    message = FakeSMTP.last.message
    assert message["To"] == "dev@example.com"
    assert message["Subject"] == "Hola Bcc: otra@example.com"
    assert message["Bcc"] is None
    assert message["Date"]
    assert message["Message-ID"] == receipt.provider_id == "<delivery-1@example.com>"
    assert message.get_content_type() == "text/plain"
    assert message.get_content().strip() == "<b>ñ</b>"
    assert FakeSMTP.last.steps == ["starttls", "login hub s3cret", "quit", "close"]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (smtplib.SMTPRecipientsRefused({"dev@example.com": (450, b"lleno")}), TransientError),
        (smtplib.SMTPRecipientsRefused({"dev@example.com": (550, b"no existe")}), PermanentError),
        (smtplib.SMTPDataError(451, b"intenta luego"), TransientError),
        (smtplib.SMTPAuthenticationError(535, b"clave"), PermanentError),
        (smtplib.SMTPNotSupportedError("SMTPUTF8"), PermanentError),
        (smtplib.SMTPServerDisconnected("adiós"), TransientError),
        (TimeoutError(), TransientError),
    ],
)
def test_email_failures(email_channel, monkeypatch, error, expected):
    monkeypatch.setattr(FakeSMTP, "error", error)
    with pytest.raises(expected) as caught:
        email_channel.send(make_delivery())
    assert "dev@example.com" not in str(caught.value)


def test_sms_is_simulated_without_logging_the_phone(caplog):
    caplog.set_level(logging.INFO)
    assert SmsChannel().send(make_delivery()).provider_id == "simulated-delivery-1"
    assert "+525512345678" not in str(vars(caplog.records[0]))


@pytest.mark.parametrize("phone", ["5512345678", "+05512345678", "+52 55 1234", "+1234567\n"])
def test_sms_requires_international_format(phone):
    with pytest.raises(ValidationError):
        SmsRecipient(phone=phone)


def test_missing_setting_is_named_without_leaking_others(monkeypatch):
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.setenv("SMTP_FROM", "hub@example.com")
    monkeypatch.setenv("SMTP_PASSWORD", "s3cret")
    with pytest.raises(ValidationError) as caught:
        EmailChannel()
    assert "smtp_host" in str(caught.value)
    assert "s3cret" not in str(caught.value)


def test_unknown_enabled_channel_is_rejected():
    with pytest.raises(ValueError, match="pigeon"):
        select_channels(["slack", "pigeon"])
    assert select_channels(["sms"]) == {"sms": SmsChannel}
