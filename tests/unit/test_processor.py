import logging
from datetime import UTC, datetime, timedelta

import pytest

from notification_hub.application import processor
from notification_hub.application.processor import Processor
from notification_hub.domain.errors import PermanentError, StorageUnavailable, TransientError
from notification_hub.domain.models import Claim, DeadReason, DeliveryPolicy, Receipt
from tests.fakes import FakeQueue, make_delivery


class StubChannel:
    name = "stub"
    policy = DeliveryPolicy(max_attempts=3)

    def __init__(self, error=None):
        self.error = error
        self.sent = 0

    def send(self, delivery):
        self.sent += 1
        if self.error:
            raise self.error
        return Receipt("provider-1")


def run(error=None, attempt=1, **delivery):
    queue, channel = FakeQueue(), StubChannel(error)
    Processor(channel, queue).process(Claim(make_delivery(**delivery), attempt, "lease"))
    [call] = queue.calls
    return call, channel.sent


def test_success_saves_the_receipt():
    assert run() == (("delivered", "provider-1"), 1)


def test_transient_error_is_retried():
    (action, delay, error), _ = run(TransientError("HTTP 503"))
    assert (action, error) == ("retry", "HTTP 503")
    assert 8 <= delay <= 12


def test_retry_after_is_respected():
    (_, delay, _), _ = run(TransientError("HTTP 429", retry_after=120))
    assert delay == 120


def test_unclassified_error_is_retried():
    (action, _, error), _ = run(KeyError("result"))
    assert (action, error) == ("retry", "KeyError('result')")


@pytest.mark.parametrize("error", [TransientError("x"), RuntimeError("x")])
def test_last_attempt_goes_to_the_dlq(error):
    (action, reason, _), _ = run(error, attempt=3)
    assert (action, reason) == ("dead", DeadReason.ATTEMPTS_EXHAUSTED)


def test_permanent_error_goes_straight_to_the_dlq():
    assert run(PermanentError("HTTP 404"))[0] == ("dead", DeadReason.REJECTED, "HTTP 404")


def test_expired_delivery_is_not_sent():
    (_, reason, _), sent = run(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    assert (reason, sent) == (DeadReason.EXPIRED, 0)


def test_message_that_kills_workers_stops_being_sent():
    (_, reason, _), sent = run(attempt=4)
    assert (reason, sent) == (DeadReason.ATTEMPTS_EXHAUSTED, 0)


def test_logs_carry_no_personal_data(caplog):
    caplog.set_level(logging.INFO)
    run(TransientError("rechazado dev@example.com"))
    [record] = caplog.records
    assert record.outcome == "retry"
    assert "dev@example.com" not in str(vars(record))
    assert "Bienvenido" not in str(vars(record))


class UnreliableQueue(FakeQueue):
    def __init__(self, failures):
        super().__init__()
        self.failures = failures

    def mark_delivered(self, claim, receipt):
        if self.failures:
            self.failures -= 1
            raise StorageUnavailable("caída")
        super().mark_delivered(claim, receipt)


@pytest.fixture
def waits(monkeypatch):
    waits = []
    monkeypatch.setattr(processor.time, "sleep", waits.append)
    return waits


def test_storage_failure_after_sending_does_not_send_again(waits):
    queue, channel = UnreliableQueue(failures=2), StubChannel()
    Processor(channel, queue).process(Claim(make_delivery(), 1, "lease"))
    assert queue.calls == [("delivered", "provider-1")]
    assert channel.sent == 1
    assert waits == [1, 2]


def test_gives_up_saving_when_storage_stays_down(waits):
    queue, channel = UnreliableQueue(failures=99), StubChannel()
    with pytest.raises(StorageUnavailable):
        Processor(channel, queue).process(Claim(make_delivery(), 1, "lease"))
    assert channel.sent == 1
    assert sum(waits) == 31
