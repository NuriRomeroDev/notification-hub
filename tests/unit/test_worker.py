import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from notification_hub.application import processor, worker
from notification_hub.application.worker import ChannelWorker, TokenBucket
from notification_hub.domain.errors import StorageUnavailable
from notification_hub.domain.models import Claim, DeliveryPolicy, Receipt
from tests.fakes import FakeQueue, make_delivery


class SlowChannel:
    name = "slow"

    def __init__(self, policy, seconds=0.0):
        self.policy = policy
        self.seconds = seconds
        self.running = self.peak = self.sent = 0
        self._lock = threading.Lock()

    def send(self, delivery):
        with self._lock:
            self.running += 1
            self.peak = max(self.peak, self.running)
        time.sleep(self.seconds)
        with self._lock:
            self.running -= 1
            self.sent += 1
        return Receipt()


@pytest.fixture(autouse=True)
def short_waits(monkeypatch):
    monkeypatch.setattr(worker, "IDLE_WAIT", 0.01)
    monkeypatch.setattr(processor, "SAVE_RETRY_WAITS", ())


def claims(amount):
    return [Claim(make_delivery(id=str(n)), 1, "lease") for n in range(amount)]


def run_until(channel, queue, done, timeout=5.0):
    stop = threading.Event()
    thread = threading.Thread(target=ChannelWorker(channel, queue, stop).run)
    thread.start()
    deadline = time.monotonic() + timeout
    while not done() and time.monotonic() < deadline:
        time.sleep(0.005)
    stop.set()
    thread.join(timeout)
    assert not thread.is_alive()
    assert done()


def test_sends_everything_within_its_concurrency():
    channel = SlowChannel(DeliveryPolicy(max_per_second=1000, concurrency=3), seconds=0.02)
    queue = FakeQueue(claims(12))
    run_until(channel, queue, lambda: len(queue.calls) == 12)
    assert channel.peak == 3


def test_never_claims_more_than_the_rate_allows():
    channel = SlowChannel(DeliveryPolicy(max_per_second=2, concurrency=10))
    queue = FakeQueue(claims(5))
    with ThreadPoolExecutor(10) as pool:
        ChannelWorker(channel, queue, threading.Event()).poll(pool)
    assert channel.sent == 2
    assert len(queue.claims) == 3


def test_waits_when_the_rate_is_used_up():
    channel = SlowChannel(DeliveryPolicy(max_per_second=20, concurrency=20))
    queue = FakeQueue(claims(24))
    started = time.monotonic()
    run_until(channel, queue, lambda: len(queue.calls) == 24)
    assert time.monotonic() - started >= 0.15  # 20 de golpe y 4 a 20 por segundo


def test_survives_storage_failures():
    class FlakyQueue(FakeQueue):
        failures = 2

        def claim(self, channel, limit):
            if self.failures:
                self.failures -= 1
                raise StorageUnavailable("caída")
            return super().claim(channel, limit)

        def mark_delivered(self, claim, receipt):
            super().mark_delivered(claim, receipt)
            if len(self.calls) == 1:
                raise StorageUnavailable("caída")

    queue = FlakyQueue(claims(2))
    channel = SlowChannel(DeliveryPolicy(max_per_second=100, concurrency=1))
    run_until(channel, queue, lambda: len(queue.calls) == 2)


def test_busy_worker_does_not_claim():
    channel = SlowChannel(DeliveryPolicy(concurrency=1), seconds=0.1)
    queue = FakeQueue(claims(2))
    channel_worker = ChannelWorker(channel, queue, threading.Event())
    with ThreadPoolExecutor(1) as pool:
        channel_worker.poll(pool)
        channel_worker.poll(pool)
        assert len(queue.claims) == 1


def test_bucket_refills_up_to_its_capacity():
    now = [0.0]
    bucket = TokenBucket(2, clock=lambda: now[0])
    bucket.consume(bucket.available())
    assert (bucket.available(), bucket.wait_time()) == (0, 0.5)
    now[0] = 0.5
    assert bucket.available() == 1
    now[0] = 100
    assert bucket.available() == 2


def test_slow_rate_still_sends():
    assert TokenBucket(0.1).available() == 1
