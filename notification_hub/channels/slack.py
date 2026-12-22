from pydantic import BaseModel, SecretStr

from ..domain.models import Delivery, DeliveryPolicy, Receipt
from ..domain.ports import Channel
from ..infrastructure.http import post_json
from ..infrastructure.settings import Settings


class SlackSettings(Settings):
    slack_webhook_url: SecretStr


class SlackRecipient(BaseModel):
    """El webhook ya apunta a un canal de Slack: no se pide nada del payload."""


class SlackChannel(Channel):
    name = "slack"
    recipient_schema = SlackRecipient
    policy = DeliveryPolicy(max_per_second=1, concurrency=1)  # límite de Slack por webhook

    def __init__(self) -> None:
        self._url = SlackSettings().slack_webhook_url.get_secret_value()

    def send(self, delivery: Delivery) -> Receipt:
        content = delivery.content
        post_json(self._url, {"text": f"*{_escape(content.title)}*\n{_escape(content.body)}"})
        return Receipt()


def _escape(text: str) -> str:
    """Evita que el payload inserte enlaces o menciones como <!channel>."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
