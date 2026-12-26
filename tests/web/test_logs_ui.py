"""
Browser tests for the Logs panel and the log download.

The panel's content is covered by the logging API tests.  Checked here: both download
links (Logs panel and bug report), and the filter row, whose input is ``width: 100%``
with padding and a border, so without ``box-sizing: border-box`` it rendered 18px wider
than the column it sits in and pushed a horizontal scrollbar onto the whole panel on
every phone.
"""

import json

import pytest

PHONE = {"width": 402, "height": 874}
DESKTOP = {"width": 1920, "height": 1080}

# Two entries is enough to render the list; the filter row is what is under test.
_LOGS = {
    "logs": [
        {
            "timestamp": "2026-09-05T10:44:54",
            "level": "DEBUG",
            "component": "Main",
            "message": "Memory logging initialised",
        },
        {
            "timestamp": "2026-09-05T10:44:55",
            "level": "ERROR",
            "component": "Interface",
            "message": "a message long enough to need wrapping on a narrow screen " * 3,
        },
    ]
}


def _open_logs(page, viewport):
    # The panel fetches ``logs?limit=…`` relative to the page — not under ``/api``,
    # which is the only prefix the harness stubs, so it 404s without this.
    page.route(
        "**/logs?*",
        lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps(_LOGS)
        ),
    )
    for endpoint in ("**/logs/stats", "**/logs/alerts"):
        page.route(
            endpoint,
            lambda route: route.fulfill(
                status=200, content_type="application/json", body="{}"
            ),
        )
    page.set_viewport_size(viewport)
    page.wait_for_function("typeof showLogsMenu === 'function'")
    page.evaluate("() => showLogsMenu()")
    page.wait_for_selector("#text-filter-input")


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_nothing_overflows_horizontally(page, viewport):
    """Guards the 18px the filter input used to add to its own column."""
    _open_logs(page, viewport)

    overflowing = page.evaluate(
        """() => [...document.getElementById('full_screen_content').querySelectorAll('*')]
              .filter(e => e.scrollWidth > e.clientWidth + 1)
              .map(e => e.tagName + '#' + e.id)"""
    )
    assert overflowing == []


def test_the_download_button_fetches_the_log_file_relative_to_the_page(page):
    """Relative, so it also works behind the Home Assistant ingress prefix."""
    _open_logs(page, DESKTOP)

    button = page.locator("#download-logs-btn")
    assert button.get_attribute("href") == "logs/download"
    assert button.get_attribute("download") is not None


def test_the_filter_input_fits_its_column_on_a_phone(page):
    """It should fill the width, not exceed it — the bug was 100% *plus* padding."""
    _open_logs(page, PHONE)

    box = page.eval_on_selector(
        "#text-filter-input",
        "e => ({ input: e.getBoundingClientRect().width,"
        "        column: e.parentElement.getBoundingClientRect().width })",
    )
    assert box["input"] <= box["column"] + 1
    assert box["input"] > box["column"] * 0.95


def test_the_bug_report_offers_the_complete_log_as_a_file(page):
    """The report itself carries 200 entries; the file is what gets attached."""
    page.wait_for_function("typeof sendBugReport === 'function'")
    page.evaluate("() => sendBugReport()")
    page.wait_for_selector("#bugreport-download-log")

    link = page.locator("#bugreport-download-log")
    assert link.get_attribute("href") == "logs/download"
    assert link.get_attribute("download") is not None


# The bug report pastes into a GitHub issue, whose body holds 65536 characters,
# and the issue form's own text needs room too (``issueTextReserve``).
_REPORT_LIMIT = 65536 - 8000


def _report(page, n_logs, line_len=200, request_chars=0):
    """The copied report for ``n_logs`` entries, with every section selected."""
    page.wait_for_function("typeof sendBugReport === 'function'")
    page.evaluate("() => sendBugReport()")
    page.wait_for_selector("#include_logs")
    return page.evaluate(
        """([n, len, req]) => {
            const logs = Array.from({length: n}, (_, i) => ({
                timestamp: new Date(Date.UTC(2026, 11, 21, 0, 0, i)).toISOString(),
                level: 'DEBUG',
                message: `entry ${i} ` + 'x'.repeat(len),
            }));
            const data = {alerts: [], currentControls: {},
                          optimizeRequest: {blob: 'r'.repeat(req)},
                          optimizeResponse: {}, recentLogs: {logs}};
            return bugReportManager.generateMarkdownFromSelections(data);
        }""",
        [n_logs, line_len, request_chars],
    )


def test_the_report_keeps_the_newest_entries_that_fit_into_an_issue(page):
    """2000 long lines do not fit; the newest do, in order, and the report says so."""
    report = _report(page, 2000)

    assert len(report) <= _REPORT_LIMIT
    assert "entry 1999 " in report
    assert "entry 0 " not in report
    assert report.index("entry 1998 ") < report.index("entry 1999 ")
    assert "of 2000" in report
    assert "Older entries did not fit" in report


def test_every_entry_goes_in_when_they_all_fit(page):
    """Nothing to trim, so no pointer to the file either."""
    report = _report(page, 50)

    assert "Recent Log Entries (all 50," in report
    assert "entry 0 " in report
    assert "did not fit" not in report


def test_a_large_optimization_request_leaves_less_room_for_logs(page):
    """The budget is for the whole report, not for the log section alone."""
    small = _report(page, 2000)
    large = _report(page, 2000, request_chars=40000)

    assert len(large) <= _REPORT_LIMIT
    assert large.count("entry ") < small.count("entry ")


def test_no_room_at_all_still_points_to_the_file(page):
    """Other sections filled the issue; the report says where the log is."""
    report = _report(page, 2000, request_chars=_REPORT_LIMIT)

    assert "Recent Log Entries (none fit)" in report
    assert "entry " not in report
    assert "Download the complete log" in report


def test_the_preview_shows_the_log_text_not_its_markup(page):
    """A log line is data: ``<b>`` in a message stays visible text."""
    _report(page, 0)  # opens the dialog
    page.evaluate("""() => {
            bugReportManager.cachedSystemData = {
                alerts: [], recentLogs: {logs: [{
                    timestamp: '2026-12-21T00:50:00+01:00', level: 'INFO',
                    message: 'value <b>bold</b>'}]}};
            return bugReportManager.previewData('logs');
        }""")
    preview = page.wait_for_selector("#bugreport-log-preview")

    assert "value <b>bold</b>" in preview.inner_text()
    assert preview.query_selector("b") is None
