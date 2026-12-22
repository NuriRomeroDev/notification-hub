from notification_hub.channels import CHANNELS
from notification_hub.events import EVENTS, PASSWORD_RESET, USER_WELCOME


def test_welcome_carries_the_message():
    payload = USER_WELCOME.payload_schema(user_id="1", message="Hola")
    assert USER_WELCOME.render(payload).body == "Hola"


def test_password_reset_carries_the_link():
    payload = PASSWORD_RESET.payload_schema(reset_url="https://example.com/r/1")
    assert "https://example.com/r/1" in PASSWORD_RESET.render(payload).body


def test_names_are_unique_and_default_channels_exist():
    channels = {channel.name for channel in CHANNELS}
    assert len(channels) == len(CHANNELS)
    assert len({event.name for event in EVENTS}) == len(EVENTS)
    assert all(set(event.default_channels) <= channels for event in EVENTS)
