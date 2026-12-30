"""
``GET /logs/download``: the whole log buffer as a file to attach to a bug report.

The JSON route ``/logs`` returns 100 records unless asked for more, and saving
that from a browser gives a JSON blob nobody wants to read.  The download hands
over every record in the buffer, one plain line each.
"""

# pylint: disable=redefined-outer-name

import logging
import re

import pytest
import pytz
from flask import Flask

from src.log_handler import MemoryLogHandler
from src.web_routes import register_log_routes

TIME_ZONE = pytz.timezone("Europe/Berlin")


@pytest.fixture
def handler():
    """A real buffer, so the test sees the records the way the route does."""
    memory = MemoryLogHandler(max_records=500)
    yield memory
    memory.close()


@pytest.fixture
def client(handler):
    """A bare Flask app with only the /logs family, as both servers register it."""
    app = Flask("log_download_test")
    app.config["TESTING"] = True
    register_log_routes(app, handler, TIME_ZONE, "2026-12-26T08:00:00+01:00")
    with app.test_client() as test_client:
        yield test_client


def _record(handler, level, msg, *args):
    handler.emit(logging.LogRecord("__main__", level, __file__, 1, msg, args, None))


def test_it_is_an_attachment_with_a_dated_log_name(client):
    """The browser saves it as a file instead of showing it."""
    response = client.get("/logs/download")

    assert response.status_code == 200
    assert response.mimetype == "text/plain"
    disposition = response.headers["Content-Disposition"]
    assert re.fullmatch(
        r'attachment; filename="eos_connect_\d{8}-\d{6}\.log"', disposition
    )
    assert response.headers["Cache-Control"] == "no-cache, must-revalidate"


def test_every_record_is_one_line_with_timestamp_and_level(client, handler):
    """Timestamp, level and message on one line, so it reads and greps."""
    _record(handler, logging.DEBUG, "[Inverter] Sending request to %s", "/api/x")
    _record(handler, logging.WARNING, "[EVCC] loadpoint %d skipped", 2)

    lines = client.get("/logs/download").get_data(as_text=True).splitlines()

    assert len(lines) == 2
    assert re.fullmatch(
        r"\S+ \[DEBUG\] \[Inverter\] Sending request to /api/x", lines[0]
    )
    assert re.fullmatch(r"\S+ \[WARNING\] \[EVCC\] loadpoint 2 skipped", lines[1])


def test_it_holds_the_whole_buffer_not_the_json_default_of_100(client, handler):
    """No limit: the oldest record in the buffer is the first line."""
    for i in range(300):
        _record(handler, logging.INFO, "line %d", i)

    text = client.get("/logs/download").get_data(as_text=True)

    assert len(text.splitlines()) == 300
    assert text.splitlines()[0].endswith(" line 0")


def test_an_empty_buffer_is_an_empty_file(client):
    """Right after "Clear logs" the download still works."""
    response = client.get("/logs/download")

    assert response.status_code == 200
    assert response.get_data() == b""
