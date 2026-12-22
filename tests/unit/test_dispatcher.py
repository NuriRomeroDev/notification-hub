from datetime import UTC, datetime, timedelta

import pytest
from pydantic import BaseModel

from notification_hub.application.dispatcher import Dispatcher
from notification_hub.domain.errors import ChannelNotAvailable, InvalidPayload, UnknownEventType
from notification_hub.domain.models import Content, EventDefinition
from tests.fakes import FakeQueue


class Greeting(BaseModel):
    message: str


class Mailbox(BaseModel):
    email: str


class Nothing(BaseModel):
    pass


EVENT = EventDefinition(
    name="GREETING",
    payload_schema=Greeting,
    default_channels=("mail",),
    ttl=timedelta(minutes=10),
    render=lambda payload: Content("Hola", payload.message),
)
PAYLOAD = {"message": "¿Qué tal?", "email": "dev@example.com", "extra": 1}


@pytest.fixture
def queue():
    return FakeQueue()


@pytest.fixture
def dispatcher(queue):
    return Dispatcher({"GREETING": EVENT}, {"mail": Mailbox, "chat": Nothing}, queue)


def test_creates_one_delivery_per_requested_channel(dispatcher, queue):
    accepted = dispatcher.dispatch("billing", "GREETING", ["chat", "mail"], PAYLOAD, "key-1")

    [saved] = queue.notifications
    assert (saved.client, saved.idempotency_key) == ("billing", "key-1")
    assert [item.channel for item in accepted.deliveries] == ["chat", "mail"]
    chat, mail = saved.deliveries
    assert chat.recipient == {}
    assert mail.recipient == {"email": "dev@example.com"}
    assert mail.content == Content("Hola", "¿Qué tal?")
    remaining = mail.expires_at - datetime.now(UTC)
    assert timedelta(minutes=9) < remaining <= timedelta(minutes=10)


def test_uses_event_channels_when_none_are_requested(dispatcher, queue):
    dispatcher.dispatch("billing", "GREETING", None, PAYLOAD)
    assert [item.channel for item in queue.notifications[0].deliveries] == ["mail"]


def test_ignores_repeated_channels(dispatcher, queue):
    dispatcher.dispatch("billing", "GREETING", ["mail", "mail"], PAYLOAD)
    assert len(queue.notifications[0].deliveries) == 1


def test_rejects_unknown_event(dispatcher, queue):
    with pytest.raises(UnknownEventType):
        dispatcher.dispatch("billing", "NOPE", None, PAYLOAD)
    assert not queue.notifications


def test_one_unknown_channel_rejects_everything(dispatcher, queue):
    with pytest.raises(ChannelNotAvailable, match="pigeon"):
        dispatcher.dispatch("billing", "GREETING", ["mail", "pigeon"], PAYLOAD)
    assert not queue.notifications


def test_reports_event_and_channel_errors_together(dispatcher, queue):
    with pytest.raises(InvalidPayload) as caught:
        dispatcher.dispatch("billing", "GREETING", ["mail"], {})
    assert [(item.path, item.channel) for item in caught.value.errors] == [
        ("payload.message", None),
        ("payload.email", "mail"),
    ]
    assert not queue.notifications


def test_fingerprint_depends_on_content_not_on_key_order(dispatcher, queue):
    dispatcher.dispatch("billing", "GREETING", ["chat"], {"message": "a", "b": 1})
    dispatcher.dispatch("billing", "GREETING", ["chat"], {"b": 1, "message": "a"})
    dispatcher.dispatch("billing", "GREETING", ["chat"], {"b": 2, "message": "a"})
    first, reordered, different = (item.request_hash for item in queue.notifications)
    assert first == reordered != different
