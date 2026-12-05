"""
The price placeholder covers the whole horizon, at either resolution.

It was cut from a 48-entry list, so in quarter-hour mode (192 slots) a failed first
fetch served 48 prices beside 192-slot PV, load and feed-in series - a request the
EOS server rejects for its different list lengths.
"""

from datetime import datetime, timezone

import pytest

from src.interfaces.price_interface import PriceInterface

ANCHOR = datetime(2026, 8, 23, 0, 0, tzinfo=timezone.utc)


def _interface(monkeypatch, source, time_frame_base):
    monkeypatch.setattr(
        "src.interfaces.price_interface.PriceInterface._PriceInterface__start_update_service",
        lambda self: None,
    )
    return PriceInterface(
        {
            "source": source,
            "data_url": "http://test.local/prices",
            "data_path": "data",
        },
        time_frame_base=time_frame_base,
        timezone=timezone.utc,
    )


@pytest.mark.parametrize("time_frame_base, slots", [(3600, 48), (900, 192)])
def test_a_failed_first_fetch_serves_a_full_horizon(monkeypatch, time_frame_base, slots):
    iface = _interface(monkeypatch, "timeseries", time_frame_base)
    assert iface.src == "timeseries", "config rejected; the test would not test it"
    monkeypatch.setattr(
        iface,
        "_PriceInterface__retrieve_prices_from_url",
        lambda tgt_duration, start_time=None: [],
    )

    iface.update_prices(slots, ANCHOR)

    prices = iface.get_current_prices()
    assert len(prices) == slots
    assert prices == pytest.approx([0.0001] * slots)


@pytest.mark.parametrize("time_frame_base, slots", [(3600, 48), (900, 192)])
def test_an_unsupported_source_serves_a_full_horizon(monkeypatch, time_frame_base, slots):
    iface = _interface(monkeypatch, "nonexistent_source", time_frame_base)

    iface.update_prices(slots, ANCHOR)

    assert len(iface.get_current_prices()) == slots
