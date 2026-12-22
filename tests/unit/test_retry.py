import pytest

from notification_hub.domain.models import DeliveryPolicy
from notification_hub.domain.retry import MAX_DELAY, retry_delay


@pytest.mark.parametrize(("attempt", "expected"), [(1, 10), (2, 40), (3, 160), (4, 640)])
def test_delay_grows_with_bounded_jitter(attempt, expected):
    delays = [retry_delay(DeliveryPolicy(), attempt) for _ in range(200)]
    assert all(expected * 0.8 <= delay <= expected * 1.2 for delay in delays)
    assert len(set(delays)) > 1


def test_retry_after_wins_only_when_longer():
    assert retry_delay(DeliveryPolicy(), 1, retry_after=90) == 90
    assert retry_delay(DeliveryPolicy(), 1, retry_after=1) >= 8


def test_provider_cannot_block_a_delivery_for_days():
    assert retry_delay(DeliveryPolicy(), 1, retry_after=999_999) == MAX_DELAY
