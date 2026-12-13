"""
Battery feed-in planned by the EOS server (#249).

GENETIC plans discharging the battery into the grid only with its own setting
``feedintariff.direct_marketing_enabled`` on, and answers it per slot as
``battery_grid_export_allowed`` and ``battery_grid_export_factor`` - the share of
the rated discharge power that goes into the grid, after the house is covered.

EOS Connect writes that setting from its own (the setting and the inverter's
ability) on every run, and turns the answer into the two arrays the control layer
already reads for EVopt: ``discharge_to_grid`` on the battery side (Fronius) and
``discharge_to_grid_export`` on the grid side (Victron).
"""

# pylint: disable=protected-access

import logging
from unittest.mock import Mock, patch

import pytest
import pytz
import requests

from src.interfaces.optimization_backends.optimization_backend_eos_genetic import (
    EOSGeneticPath,
    supports_battery_feed_in,
)

MODULE = "src.interfaces.optimization_backends.optimization_backend_eos_genetic"
BERLIN = pytz.timezone("Europe/Berlin")
FEED_IN_KEY = "feedintariff/direct_marketing_enabled"


def _path(time_frame_base=3600, writes=None, battery_feed_in=True, allowed=True):
    recorded = writes if writes is not None else []

    def set_config(key, value):
        recorded.append((key, value))
        return True

    path = EOSGeneticPath(
        "http://eos:8503",
        time_frame_base,
        BERLIN,
        lambda key: None,
        set_config,
        battery_feed_in=battery_feed_in,
    )
    path.discharge_to_grid = allowed
    return path


def _request(load, pv, max_power=4000):
    return {
        "ems": {"gesamtlast": list(load), "pv_prognose_wh": list(pv)},
        "pv_akku": {"max_charge_power_w": max_power},
    }


# ----------------------------------------------------------------------
# Which server can plan it
# ----------------------------------------------------------------------


class TestCapability:
    """Asked from the server's schema: 0.4.0rc3 lists the answer fields but never fills them."""

    @staticmethod
    def _openapi(properties):
        response = Mock()
        response.json.return_value = {
            "components": {
                "schemas": {"FeedInTariffCommonSettings": {"properties": properties}}
            }
        }
        response.raise_for_status = Mock()
        return response

    def test_a_server_with_the_setting_can(self):
        with patch(
            MODULE + ".requests.get",
            return_value=self._openapi({"direct_marketing_enabled": {}, "provider": {}}),
        ):
            assert supports_battery_feed_in("http://eos:8503") is True

    def test_a_server_without_it_cannot(self):
        with patch(MODULE + ".requests.get", return_value=self._openapi({"provider": {}})):
            assert supports_battery_feed_in("http://eos:8503") is False

    def test_an_unreachable_server_cannot(self):
        with patch(
            MODULE + ".requests.get",
            side_effect=requests.exceptions.ConnectionError("refused"),
        ):
            assert supports_battery_feed_in("http://eos:8503") is False


# ----------------------------------------------------------------------
# The server's own setting follows EOS Connect's
# ----------------------------------------------------------------------


class TestPermission:
    """Written every run, so the plan never sells what the inverter cannot deliver."""

    @pytest.mark.parametrize("allowed", [True, False])
    def test_the_permission_is_written_every_run(self, allowed):
        writes = []
        path = _path(writes=writes, allowed=allowed)
        path._apply_run_settings({"ems": {}})
        path._apply_run_settings({"ems": {}})
        assert writes.count((FEED_IN_KEY, allowed)) == 2

    def test_a_server_without_feed_in_is_not_written_to(self):
        writes = []
        _path(writes=writes, battery_feed_in=False)._apply_run_settings({"ems": {}})
        assert not any(key == FEED_IN_KEY for key, _ in writes)

    def test_a_setting_the_server_cannot_follow_is_reported_once(self, caplog):
        path = _path(battery_feed_in=False, allowed=True)
        with caplog.at_level(logging.WARNING):
            path._apply_run_settings({"ems": {}})
            path._apply_run_settings({"ems": {}})
        assert sum("cannot plan battery feed-in" in r.message for r in caplog.records) == 1

    def test_nothing_is_reported_while_the_setting_is_off(self, caplog):
        with caplog.at_level(logging.WARNING):
            _path(battery_feed_in=False, allowed=False)._apply_run_settings({"ems": {}})
        assert not any("battery feed-in" in r.message for r in caplog.records)


# ----------------------------------------------------------------------
# The answer in the shape the control layer reads
# ----------------------------------------------------------------------


class TestFeedInArrays:
    """
    ``factor`` is the grid's share of the rated discharge power. EOS covers the
    house first and exports from what is left, so the battery discharges the
    house's share plus the export - and the export never exceeds what is left.
    """

    def test_the_export_and_the_battery_side_on_an_hourly_slot(self):
        solution = {
            "battery_grid_export_allowed": [0, 1],
            "battery_grid_export_factor": [0.0, 0.5],
        }
        # Slot 1: 1000 Wh load, no PV, 4000 W battery -> house share 0.25.
        normalized = _path()._normalize(
            solution, 0, 2, _request(load=[0, 1000], pv=[0, 0])
        )
        assert normalized["discharge_to_grid_export"] == [0.0, 0.5]
        assert normalized["discharge_to_grid"] == [0.0, 0.75]

    def test_pv_covering_the_house_leaves_the_battery_to_the_grid(self):
        solution = {"battery_grid_export_allowed": [1], "battery_grid_export_factor": [0.5]}
        normalized = _path()._normalize(solution, 0, 1, _request(load=[800], pv=[1200]))
        assert normalized["discharge_to_grid"] == [0.5]
        assert normalized["discharge_to_grid_export"] == [0.5]

    def test_the_export_is_what_the_house_leaves(self):
        """At factor 1.0 a 3000 Wh house leaves a quarter of a 4000 W battery."""
        solution = {"battery_grid_export_allowed": [1], "battery_grid_export_factor": [1.0]}
        normalized = _path()._normalize(solution, 0, 1, _request(load=[3000], pv=[0]))
        assert normalized["discharge_to_grid"] == [1.0]
        assert normalized["discharge_to_grid_export"] == [pytest.approx(0.25)]

    def test_no_factors_means_full_power(self):
        """EOS: without the array it "exports at full power wherever allowed"."""
        solution = {"battery_grid_export_allowed": [1, 0]}
        normalized = _path()._normalize(solution, 0, 2, _request(load=[0, 0], pv=[0, 0]))
        assert normalized["discharge_to_grid_export"] == [1.0, 0.0]

    def test_a_quarter_hour_is_a_quarter_of_the_energy(self):
        """The ac_charge convention: share × max_charge_power_w is the slot's Wh."""
        solution = {"battery_grid_export_allowed": [1], "battery_grid_export_factor": [1.0]}
        # 250 Wh load in 15 min = 1000 W of a 4000 W battery.
        normalized = _path(900)._normalize(solution, 0, 1, _request(load=[250], pv=[0]))
        assert normalized["discharge_to_grid"] == [0.25]
        assert normalized["discharge_to_grid_export"] == [pytest.approx(0.1875)]

    def test_the_first_slot_is_only_the_part_left(self):
        solution = {
            "battery_grid_export_allowed": [1, 1],
            "battery_grid_export_factor": [1.0, 1.0],
            "first_slot_fraction": 0.5,
        }
        normalized = _path()._normalize(solution, 0, 2, _request(load=[0, 0], pv=[0, 0]))
        assert normalized["discharge_to_grid_export"] == [0.5, 1.0]

    def test_the_arrays_are_anchored_at_midnight(self):
        """The answer starts at now; the forecasts and the control layer at midnight."""
        solution = {"battery_grid_export_allowed": [1], "battery_grid_export_factor": [0.5]}
        # Slot 2 is "now"; its load is 1000 Wh.
        normalized = _path()._normalize(
            solution, 2, 4, _request(load=[0, 0, 1000, 0], pv=[0, 0, 0, 0])
        )
        assert normalized["discharge_to_grid"] == [0.0, 0.0, 0.75, 0.75]
        assert normalized["discharge_to_grid_export"] == [0.0, 0.0, 0.5, 0.5]

    def test_an_export_not_allowed_this_run_is_dropped(self):
        """A server whose own setting is still on must not make the inverter sell."""
        solution = {"battery_grid_export_allowed": [1], "battery_grid_export_factor": [1.0]}
        normalized = _path(allowed=False)._normalize(
            solution, 0, 1, _request(load=[0], pv=[0])
        )
        assert normalized["discharge_to_grid"] == [0.0]
        assert normalized["discharge_to_grid_export"] == [0.0]

    def test_a_server_that_plans_no_feed_in_adds_nothing(self):
        normalized = _path()._normalize({"ac_charge": [0.0]}, 0, 1, _request([0], [0]))
        assert "discharge_to_grid" not in normalized
        assert "discharge_to_grid_export" not in normalized

    def test_without_forecasts_the_battery_side_is_the_export(self):
        solution = {"battery_grid_export_allowed": [1], "battery_grid_export_factor": [0.5]}
        normalized = _path()._normalize(solution, 0, 1, None)
        assert normalized["discharge_to_grid"] == [0.5]


# ----------------------------------------------------------------------
# Through the backend
# ----------------------------------------------------------------------


def test_the_backend_hands_the_permission_to_the_genetic_path():
    from src.interfaces.optimization_backends.optimization_backend_eos import (  # pylint: disable=import-outside-toplevel
        EOSBackend,
    )

    backend = EOSBackend.__new__(EOSBackend)
    backend.time_zone = BERLIN
    backend._ac_charge_limit_supported = True
    backend.battery_discharge_to_grid = True
    backend._genetic_path = Mock()
    backend._genetic_path.optimize.return_value = ({}, 1.0)
    backend.optimize({"ems": {}}, timeout=5)
    assert backend._genetic_path.discharge_to_grid is True


def test_the_backend_starts_without_feed_in():
    """Until the first run is gated, the plan keeps the battery for the house."""
    from src.interfaces.optimization_backends.optimization_backend_eos import (  # pylint: disable=import-outside-toplevel
        EOSBackend,
    )

    with patch(
        "src.interfaces.optimization_backends.optimization_backend_eos.EOSBackend"
        "._retrieve_eos_version",
        return_value="0.0.2",
    ):
        backend = EOSBackend("http://eos:8503", 3600, BERLIN)
    assert backend.battery_discharge_to_grid is False
