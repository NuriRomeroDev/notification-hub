"""Agrega un canal y un evento desde fuera, sin tocar una línea del Hub."""

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal

from pydantic import BaseModel

from notification_hub.application.worker import ChannelWorker
from notification_hub.channels import CHANNELS
from notification_hub.domain.models import Content, Delivery, EventDefinition, Receipt
from notification_hub.domain.ports import Channel
from notification_hub.events import EVENTS

URL = "/v1/notifications/dispatch"


class TelegramRecipient(BaseModel):
    telegram_chat_id: str


class TelegramChannel(Channel):
    name = "telegram"
    recipient_schema = TelegramRecipient

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send(self, delivery: Delivery) -> Receipt:
        self.sent.append((delivery.recipient["telegram_chat_id"], delivery.content.body))
        return Receipt(provider_id="42")


class PaymentFailedPayload(BaseModel):
    order_id: str
    amount: Decimal


PAYMENT_FAILED = EventDefinition(
    name="PAYMENT_FAILED",
    payload_schema=PaymentFailedPayload,
    default_channels=("telegram",),
    ttl=timedelta(hours=24),
    render=lambda payload: Content(
        title="No pudimos procesar tu pago",
        body=f"El pago de {payload.amount} del pedido {payload.order_id} fue rechazado.",
    ),
)


def deliver(channel, queue):
    with ThreadPoolExecutor(1) as pool:
        ChannelWorker(channel, queue, threading.Event()).poll(pool)


def test_new_channel_works_with_existing_events(make_client, queue, rows):
    client = make_client(queue, channels=(*CHANNELS, TelegramChannel))
    body = {
        "event_type": "USER_WELCOME",
        "channels": ["telegram"],
        "payload": {"user_id": "1", "message": "Hola", "telegram_chat_id": "99"},
    }
    assert client.post(URL, json=body).status_code == 202

    telegram = TelegramChannel()
    deliver(telegram, queue)
    assert telegram.sent == [("99", "Hola")]
    [row] = rows()
    assert (row.status, row.provider_id) == ("delivered", "42")


def test_new_channel_gets_payload_validation_for_free(make_client, queue):
    client = make_client(queue, channels=(*CHANNELS, TelegramChannel))
    body = {
        "event_type": "USER_WELCOME",
        "channels": ["telegram"],
        "payload": {"user_id": "1", "message": "Hola"},
    }
    response = client.post(URL, json=body)
    assert response.status_code == 422
    assert response.json()["errors"][0]["path"] == "payload.telegram_chat_id"


def test_new_event_uses_its_own_default_channels(make_client, queue):
    client = make_client(
        queue, channels=(*CHANNELS, TelegramChannel), events=(*EVENTS, PAYMENT_FAILED)
    )
    body = {
        "event_type": "PAYMENT_FAILED",
        "payload": {"order_id": "A-1", "amount": "99.90", "telegram_chat_id": "99"},
    }
    assert client.post(URL, json=body).status_code == 202

    telegram = TelegramChannel()
    deliver(telegram, queue)
    assert telegram.sent == [("99", "El pago de 99.90 del pedido A-1 fue rechazado.")]
