from datetime import UTC, datetime, timedelta

from notification_hub.domain.models import (
    Accepted,
    AcceptedDelivery,
    Claim,
    Content,
    Delivery,
    Notification,
)


def make_delivery(**changes) -> Delivery:
    values = {
        "id": "delivery-1",
        "notification_id": "notification-1",
        "event_type": "USER_WELCOME",
        "channel": "slack",
        "recipient": {"email": "dev@example.com", "phone": "+525512345678"},
        "content": Content("Hola", "Bienvenido"),
        "expires_at": datetime.now(UTC) + timedelta(hours=1),
    }
    return Delivery(**(values | changes))


class FakeQueue:
    """Cola en memoria que anota lo que se le pide."""

    def __init__(self, claims: list[Claim] | None = None) -> None:
        self.notifications: list[Notification] = []
        self.claims = claims or []
        self.calls: list[tuple] = []

    def enqueue(self, notification):
        self.notifications.append(notification)
        return Accepted(
            notification.id,
            tuple(AcceptedDelivery(item.id, item.channel) for item in notification.deliveries),
        )

    def claim(self, channel, limit):
        taken, self.claims = self.claims[:limit], self.claims[limit:]
        return taken

    def mark_delivered(self, claim, receipt):
        self.calls.append(("delivered", receipt.provider_id))

    def retry_later(self, claim, delay, error):
        self.calls.append(("retry", delay, error))

    def bury(self, claim, reason, error):
        self.calls.append(("dead", reason, error))
