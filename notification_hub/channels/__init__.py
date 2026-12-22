from collections.abc import Iterable

from ..domain.ports import Channel
from .email import EmailChannel
from .slack import SlackChannel
from .sms import SmsChannel

# Para agregar un canal: crea su archivo y añade su clase aquí.
CHANNELS: tuple[type[Channel], ...] = (SlackChannel, EmailChannel, SmsChannel)


def select_channels(
    enabled: Iterable[str], available: Iterable[type[Channel]] = CHANNELS
) -> dict[str, type[Channel]]:
    by_name = {channel.name: channel for channel in available}
    if unknown := [name for name in enabled if name not in by_name]:
        raise ValueError(f"ENABLED_CHANNELS incluye canales que no existen: {', '.join(unknown)}")
    return {name: by_name[name] for name in enabled}
