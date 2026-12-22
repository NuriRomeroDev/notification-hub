import json
import logging
import sys

from notification_hub.infrastructure.logs import JsonFormatter, setup_logging


def test_formats_extras_and_exceptions_as_json():
    try:
        raise ValueError("falló")
    except ValueError:
        record = logging.LogRecord("x", logging.ERROR, "", 1, "hola %s", ("mundo",), sys.exc_info())
    record.delivery_id = "1"
    entry = json.loads(JsonFormatter().format(record))
    assert (entry["message"], entry["delivery_id"], entry["level"]) == ("hola mundo", "1", "ERROR")
    assert "ValueError: falló" in entry["exception"]


def test_provider_urls_are_not_logged():
    root = logging.getLogger()
    before = root.handlers[:], root.level
    try:
        setup_logging()
        assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
    finally:
        root.handlers[:], _ = before
        root.setLevel(before[1])
