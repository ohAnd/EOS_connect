"""
The check that holds the optimization back while an input series is still empty (#412).

After a start the PV forecast's first fetch can take longer than any fixed wait. The
first run then sent ``pv_prognose_wh: []``: the EOS server answered 422, EVopt planned
for a day without sun. These tests pin what counts as "not there yet", what is only
reported, and what the dashboard is told while it waits.
"""

import pytest

from src.input_readiness import (
    INPUT_RETRY_SECONDS,
    InputGap,
    describe,
    empty_series_in_request,
    find_input_gaps,
    missing_inputs,
    waiting_response,
)

HOURLY = 48
QUARTER_HOURLY = 192


class TestFindInputGaps:
    def test_complete_series_have_no_gaps(self):
        series = {"pv_prognose_wh": [1.0] * HOURLY, "strompreis_euro_pro_wh": [0.3] * HOURLY}
        assert not find_input_gaps(series, HOURLY)

    @pytest.mark.parametrize("value", [None, [], ()])
    def test_nothing_delivered_is_missing(self, value):
        gaps = find_input_gaps({"pv_prognose_wh": value}, HOURLY)
        assert gaps == [InputGap("pv_prognose_wh", "PV forecast", 0, HOURLY)]
        assert gaps[0].missing

    def test_a_short_series_is_a_gap_but_not_missing(self):
        gaps = find_input_gaps({"strompreis_euro_pro_wh": [0.3] * 40}, HOURLY)
        assert len(gaps) == 1
        assert gaps[0].have == 40
        assert not gaps[0].missing
        assert not missing_inputs(gaps)

    def test_the_hourly_length_is_short_in_quarter_hour_mode(self):
        # The price fallback served 48 values while every other series had 192.
        gaps = find_input_gaps({"strompreis_euro_pro_wh": [0.3] * HOURLY}, QUARTER_HOURLY)
        assert [gap.have for gap in gaps] == [HOURLY]

    def test_a_longer_series_is_fine(self):
        assert not find_input_gaps({"gesamtlast": [400.0] * 96}, HOURLY)

    def test_only_the_empty_ones_hold_the_run_back(self):
        gaps = find_input_gaps(
            {
                "pv_prognose_wh": [],
                "strompreis_euro_pro_wh": [0.3] * 10,
                "einspeiseverguetung_euro_pro_wh": [0.08] * HOURLY,
            },
            HOURLY,
        )
        assert [gap.key for gap in missing_inputs(gaps)] == ["pv_prognose_wh"]

    def test_an_unknown_key_is_named_by_its_key(self):
        assert find_input_gaps({"something": []}, HOURLY)[0].label == "something"


class TestEmptySeriesInRequest:
    def test_the_412_request_is_caught(self):
        request = {"ems": {"pv_prognose_wh": [], "gesamtlast": [400.0] * HOURLY}}
        assert [gap.key for gap in empty_series_in_request(request)] == ["pv_prognose_wh"]

    def test_a_complete_request_passes(self):
        request = {
            "ems": {
                "pv_prognose_wh": [0.0] * HOURLY,
                "strompreis_euro_pro_wh": [0.3] * HOURLY,
                "einspeiseverguetung_euro_pro_wh": [0.08] * HOURLY,
                "gesamtlast": [400.0] * HOURLY,
            }
        }
        assert not empty_series_in_request(request)

    @pytest.mark.parametrize(
        "request_",
        [{}, {"ems": {}}, {"ems": None}, None, {"ems": {"gesamtlast": [1.0]}}],
        ids=["no-ems", "empty-ems", "ems-none", "none", "short-but-present"],
    )
    def test_only_an_empty_list_is_judged(self, request_):
        # Leaving a series out is the caller's choice; an empty list is a source that
        # has not delivered. Length is the run loop's business, not this net's.
        assert not empty_series_in_request(request_)

    def test_zeros_are_data(self):
        # Zero PV at night, or for an installation without PV, is a real forecast.
        assert not empty_series_in_request({"ems": {"pv_prognose_wh": [0.0] * HOURLY}})


class TestWaitingResponse:
    def test_one_missing_input(self):
        gaps = [InputGap("pv_prognose_wh", "PV forecast", 0, HOURLY)]
        response = waiting_response(gaps)
        assert response["status"] == "Waiting for input data"
        assert "Not available yet: PV forecast." in response["message"]
        assert "as soon as the data is there" in response["message"]
        assert f"next check in {INPUT_RETRY_SECONDS} s" in response["message"]
        assert response["waiting_for"] == ["pv_prognose_wh"]

    def test_several_missing_inputs(self):
        gaps = [
            InputGap("pv_prognose_wh", "PV forecast", 0, HOURLY),
            InputGap("strompreis_euro_pro_wh", "electricity prices", 0, HOURLY),
        ]
        response = waiting_response(gaps)
        assert "Not available yet: PV forecast and electricity prices." in response["message"]

    def test_three_names_read_as_a_list(self):
        gaps = [
            InputGap("pv_prognose_wh", "PV forecast", 0, HOURLY),
            InputGap("strompreis_euro_pro_wh", "electricity prices", 0, HOURLY),
            InputGap("einspeiseverguetung_euro_pro_wh", "feed-in prices", 0, HOURLY),
        ]
        assert (
            "Not available yet: PV forecast, electricity prices and feed-in prices."
            in waiting_response(gaps)["message"]
        )

    def test_it_renders_as_a_dashboard_status(self):
        # data.js:getErrorInfo shows `status` as title and `message` as text, and the
        # overlay stays up while there is no `result` - so no frontend change needed.
        response = waiting_response([InputGap("pv_prognose_wh", "PV forecast", 0, 1)])
        assert "result" not in response
        assert response["status"] and response["message"]


def test_describe_joins_the_labels():
    gaps = [InputGap("a", "PV forecast", 0, 1), InputGap("b", "feed-in prices", 0, 1)]
    assert describe(gaps) == "PV forecast, feed-in prices"
