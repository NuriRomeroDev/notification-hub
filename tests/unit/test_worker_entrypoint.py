import pytest
from pydantic import ValidationError

from notification_hub.entrypoints import worker


def test_does_not_start_with_a_misconfigured_channel(monkeypatch):
    monkeypatch.setattr(worker, "setup_logging", lambda: None)
    monkeypatch.setenv("DATABASE_URL", "mysql+pymysql://hub:hub@127.0.0.1:1/hub")
    monkeypatch.setenv("ENABLED_CHANNELS", '["slack"]')
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    with pytest.raises(ValidationError, match="slack_webhook_url"):
        worker.main()
