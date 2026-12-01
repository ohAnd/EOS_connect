from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from src.persistence import PvYieldStore
from src.persistence.pv_yield_store import _shift_row, retention_start
from src.config_web.store import ConfigStore
from src.interfaces.pv_autoscaler import PvAutoscaler


@pytest.fixture(name="pv_store")
def pv_store_fixture(tmp_path):
    """A migrated PvYieldStore on a throwaway database."""
    store = ConfigStore(str(tmp_path / "config.db"))
    store.open()
    pv_store = PvYieldStore(store)
    pv_store.ensure_schema()
    try:
        yield pv_store
    finally:
        store.close()


def _record(pv_store, local_dt, **overrides):
    """Insert one hour, defaulting every field from the given local datetime."""
    fields = {
        "timestamp": local_dt.astimezone(timezone.utc).isoformat(),
        "date": local_dt.strftime("%Y-%m-%d"),
        "hour": local_dt.hour,
        "real_counter_kwh": 100.0,
        "real_delta_kwh": 1.0,
        "forecast_kwh": 1.2,
        "local_date": local_dt.strftime("%Y-%m-%d"),
        "local_hour": local_dt.hour,
        "local_offset_minutes": int((local_dt.utcoffset() or timedelta()).total_seconds() / 60),
    }
    fields.update(overrides)
    pv_store.insert_hourly_record(**fields)
    return fields


def test_migrates_legacy_forecast_wh_to_kwh(tmp_path):
    store = ConfigStore(str(tmp_path / "config.db"))
    store.open()
    try:
        store.execute(
            """
            CREATE TABLE pv_yield_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                date TEXT NOT NULL,
                hour INTEGER NOT NULL,
                timeframe_id INTEGER NOT NULL,
                real_counter_kwh REAL,
                real_delta_kwh REAL,
                forecast_wh REAL,
                created_at TEXT NOT NULL
            )
            """
        )
        store.execute(
            """
            INSERT INTO pv_yield_history
                (timestamp, date, hour, timeframe_id, forecast_wh, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("2026-08-15T16:00:00+00:00", "2026-08-15", 18, 4, 8837.1, "now"),
        )

        pv_store = PvYieldStore(store)
        pv_store.ensure_schema()

        columns = {
            row[1]
            for row in store.query("PRAGMA table_info(pv_yield_history)")
        }
        assert "forecast_wh" not in columns
        assert "forecast_kwh" in columns
        row = pv_store.get_latest_record()
        assert row["forecast_kwh"] == 8.8371
    finally:
        store.close()


def test_backfills_local_columns_for_pre_migration_rows(tmp_path):
    """
    Rows written before the local_* columns existed must not read back as NULL.

    Every consumer groups history by local_date; a NULL there produces a phantom
    "no date" day that the UI renders as Jan 1 1970.
    """
    store = ConfigStore(str(tmp_path / "config.db"))
    store.open()
    try:
        store.execute(
            """
            CREATE TABLE pv_yield_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                date TEXT NOT NULL,
                hour INTEGER NOT NULL,
                timeframe_id INTEGER NOT NULL,
                real_counter_kwh REAL,
                real_delta_kwh REAL,
                forecast_kwh REAL,
                created_at TEXT NOT NULL
            )
            """
        )
        store.execute(
            "INSERT INTO pv_yield_history "
            "(timestamp, date, hour, timeframe_id, real_delta_kwh, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("2026-08-15T16:00:00+00:00", "2026-08-15", 18, 4, 3.5, "now"),
        )

        pv_store = PvYieldStore(store)
        pv_store.ensure_schema()

        row = pv_store.get_latest_record()
        assert row["local_date"] == "2026-08-15"
        assert row["local_hour"] == 18
    finally:
        store.close()


def _legacy_schema(store):
    """The table as it stood while `timeframe_id` was still persisted."""
    store.execute(
        """
        CREATE TABLE pv_yield_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            date TEXT NOT NULL,
            hour INTEGER NOT NULL,
            timeframe_id INTEGER NOT NULL,
            real_counter_kwh REAL,
            real_delta_kwh REAL,
            forecast_kwh REAL,
            created_at TEXT NOT NULL,
            local_date TEXT,
            local_hour INTEGER,
            local_offset_minutes INTEGER
        )
        """
    )


def test_drops_the_persisted_timeframe_id_column(tmp_path):
    """
    The timeframe is derived from the local hour, so storing it froze the partitioning.

    A stored id written under the old 6-hour grid would keep retained history bucketed
    the old way while fresh forecasts are scaled the new way - a disagreement that
    raises no error. Dropping the column makes the boundaries a runtime concern.
    """
    store = ConfigStore(str(tmp_path / "config.db"))
    store.open()
    try:
        _legacy_schema(store)
        store.execute(
            "INSERT INTO pv_yield_history "
            "(timestamp, date, hour, timeframe_id, real_counter_kwh, real_delta_kwh, "
            " forecast_kwh, created_at, local_date, local_hour, local_offset_minutes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("2026-08-15T12:00:00+00:00", "2026-08-15", 14, 3, 120.5, 3.5,
             4.0, "now", "2026-08-15", 14, 120),
        )

        pv_store = PvYieldStore(store)
        pv_store.ensure_schema()

        columns = {row[1] for row in store.query("PRAGMA table_info(pv_yield_history)")}
        assert "timeframe_id" not in columns

        # Every other value must survive the table rebuild untouched.
        row = pv_store.get_latest_record()
        assert row["local_hour"] == 14
        assert row["local_date"] == "2026-08-15"
        assert row["real_delta_kwh"] == pytest.approx(3.5)
        assert row["forecast_kwh"] == pytest.approx(4.0)
        assert row["real_counter_kwh"] == pytest.approx(120.5)
        assert row["local_offset_minutes"] == 120

        # The rebuild drops the table, so the indexes must come back with it.
        indexes = {r[1] for r in store.query("PRAGMA index_list(pv_yield_history)")}
        assert {"idx_pv_yield_ts", "idx_pv_yield_date", "idx_pv_yield_local_date"} <= indexes

        # Idempotent: a second start must be a no-op, not a second rebuild.
        pv_store.ensure_schema()
        assert len(pv_store.get_all_history()) == 1
        assert pv_store.get_latest_record()["local_hour"] == 14
    finally:
        store.close()


def test_legacy_rows_are_scored_by_hour_after_the_column_is_dropped(tmp_path):
    """
    The regression the column removal exists to prevent.

    Hour 16 was block 3 under the old grid and is block 4 now. If anything still
    honoured the stored id, this row's yield would be scored against the wrong block.
    """
    store = ConfigStore(str(tmp_path / "config.db"))
    store.open()
    try:
        _legacy_schema(store)
        store.execute(
            "INSERT INTO pv_yield_history "
            "(timestamp, date, hour, timeframe_id, real_delta_kwh, forecast_kwh, "
            " created_at, local_date, local_hour) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("2026-08-15T14:00:00+00:00", "2026-08-15", 16, 3, 2.0, 4.0, "now",
             "2026-08-15", 16),
        )

        pv_store = PvYieldStore(store)
        pv_store.ensure_schema()

        normalized = PvAutoscaler._normalize_row(pv_store.get_latest_record())
        assert normalized["timeframe"] == 4
    finally:
        store.close()


def test_ensure_schema_is_idempotent(pv_store):
    """Re-running migration on an already-current database must be a no-op."""
    _record(pv_store, datetime(2026, 8, 20, 10, 0, tzinfo=timezone.utc))
    pv_store.ensure_schema()
    pv_store.ensure_schema()
    assert len(pv_store.get_all_history()) == 1


def test_same_hour_is_updated_not_duplicated(pv_store):
    """A reconstructed hour gains its forecast when the real value arrives."""
    when = datetime(2026, 8, 20, 10, 0, tzinfo=timezone.utc)
    _record(pv_store, when, real_delta_kwh=2.0, forecast_kwh=None)
    _record(pv_store, when, real_delta_kwh=2.0, forecast_kwh=3.0)

    rows = pv_store.get_all_history()
    assert len(rows) == 1
    assert rows[0]["forecast_kwh"] == pytest.approx(3.0)


def test_null_does_not_overwrite_a_stored_value(pv_store):
    """COALESCE semantics: a later NULL must not erase real data."""
    when = datetime(2026, 8, 20, 10, 0, tzinfo=timezone.utc)
    _record(pv_store, when, forecast_kwh=3.0)
    _record(pv_store, when, forecast_kwh=None)

    assert pv_store.get_latest_record()["forecast_kwh"] == pytest.approx(3.0)


def test_repeated_local_hour_with_different_offsets_is_kept(pv_store):
    """
    Both 02:00 hours of a DST fall-back are distinct records.

    They share (local_date, local_hour) and differ only in UTC offset, so keying the
    upsert on the local hour would discard one hour of measured yield.
    """
    first = datetime(2026, 10, 25, 0, 0, tzinfo=timezone.utc)   # 02:00 CEST
    second = datetime(2026, 10, 25, 1, 0, tzinfo=timezone.utc)  # 02:00 CET
    _record(pv_store, first, date="2026-10-25", hour=2, local_date="2026-10-25",
            local_hour=2, local_offset_minutes=120, real_delta_kwh=5.0)
    _record(pv_store, second, date="2026-10-25", hour=2, local_date="2026-10-25",
            local_hour=2, local_offset_minutes=60, real_delta_kwh=7.0)

    rows = pv_store.get_all_history()
    assert len(rows) == 2
    assert sorted(r["real_delta_kwh"] for r in rows) == pytest.approx([5.0, 7.0])
    assert {r["local_offset_minutes"] for r in rows} == {60, 120}


def test_retention_window_keeps_whole_local_days(pv_store):
    """
    The window is counted in local calendar days, never in hours.

    An hour-based cutoff trimmed the oldest day one hour at a time while today filled
    up, so the overview showed a half-empty day and its timeframes entered the scale
    factors with a few hours missing. Every hour of a kept day must be returned, and a
    day that has left the window must go as a whole.
    """
    for hour in (0, 9, 23):
        _record(pv_store, datetime(2026, 11, 24, hour, tzinfo=timezone.utc), real_delta_kwh=1.0)
        _record(pv_store, datetime(2026, 11, 23, hour, tzinfo=timezone.utc), real_delta_kwh=2.0)
    _record(pv_store, datetime(2026, 12, 1, 10, tzinfo=timezone.utc), real_delta_kwh=3.0)

    oldest = retention_start(date(2026, 12, 1), 7).isoformat()
    assert oldest == "2026-11-24"

    kept = pv_store.get_history_since(oldest)
    assert sorted(r["real_delta_kwh"] for r in kept) == pytest.approx([1.0] * 3 + [3.0])

    assert pv_store.purge_before(oldest) == 3
    assert {r["local_date"] for r in pv_store.get_all_history()} == {"2026-11-24", "2026-12-01"}


def test_retention_window_follows_the_local_date_not_utc(pv_store):
    """
    Local 00:30 in Berlin is 23:30 UTC the evening before. The row belongs to its local
    day, so it stays exactly as long as the rest of that day.
    """
    berlin = ZoneInfo("Europe/Berlin")
    _record(pv_store, datetime(2026, 11, 24, 0, 30, tzinfo=berlin))

    assert len(pv_store.get_history_since("2026-11-24")) == 1
    assert pv_store.purge_before("2026-11-24") == 0
    assert pv_store.purge_before("2026-11-25") == 1


def test_retention_start_counts_complete_days_before_today():
    """retention_days complete days, plus today."""
    assert retention_start(date(2026, 12, 1), 1) == date(2026, 11, 30)
    assert retention_start(date(2026, 3, 1), 7) == date(2026, 2, 22)


def test_duplicate_timestamps_are_repaired_on_migration(tmp_path):
    """A database that already holds duplicates is de-duplicated, keeping the newest."""
    store = ConfigStore(str(tmp_path / "config.db"))
    store.open()
    try:
        pv_store = PvYieldStore(store)
        pv_store.ensure_schema()
        # Bypass the upsert to plant a duplicate the way an older build could.
        store.execute("DROP INDEX IF EXISTS idx_pv_yield_ts")
        for delta in (1.0, 9.0):
            store.execute(
                "INSERT INTO pv_yield_history "
                "(timestamp, date, hour, real_delta_kwh, created_at, "
                " local_date, local_hour) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("2026-08-20T10:00:00+00:00", "2026-08-20", 10, delta, "now",
                 "2026-08-20", 10),
            )
        assert len(pv_store.get_all_history()) == 2

        pv_store.ensure_schema()

        rows = pv_store.get_all_history()
        assert len(rows) == 1
        assert rows[0]["real_delta_kwh"] == pytest.approx(9.0)
    finally:
        store.close()


# ----------------------------------------------------------------------
# Backup restore
# ----------------------------------------------------------------------


def _exported(local_dt, **overrides):
    """A row shaped the way backup export writes it (no id, created_at or counter)."""
    row = {
        "timestamp": local_dt.astimezone(timezone.utc).isoformat(),
        "date": local_dt.strftime("%Y-%m-%d"),
        "hour": local_dt.hour,
        "real_delta_kwh": 1.0,
        "forecast_kwh": 1.2,
        "local_date": local_dt.strftime("%Y-%m-%d"),
        "local_hour": local_dt.hour,
        "local_offset_minutes": 60,
    }
    row.update(overrides)
    return row


def _yesterday(hour=10):
    return datetime.now(timezone.utc).replace(
        hour=hour, minute=0, second=0, microsecond=0
    ) - timedelta(days=1)


def test_get_all_history_ignores_retention_window(pv_store):
    """Export must capture whatever is on disk, not just the scored window."""
    old = datetime.now(timezone.utc) - timedelta(days=90)
    _record(pv_store, old)
    _record(pv_store, _yesterday())

    oldest = retention_start(datetime.now(timezone.utc).date(), 7).isoformat()
    assert len(pv_store.get_history_since(oldest)) == 1
    assert len(pv_store.get_all_history()) == 2


def test_import_rows_restores_measurements(pv_store):
    """A valid row lands with its delta and forecast intact."""
    result = pv_store.import_rows([_exported(_yesterday(9))])

    assert result["imported"] == 1
    assert result["skipped"] == 0
    stored = pv_store.get_all_history()
    assert len(stored) == 1
    assert stored[0]["real_delta_kwh"] == 1.0
    assert stored[0]["forecast_kwh"] == 1.2


def test_import_never_restores_the_meter_counter(pv_store):
    """A restored counter would poison the autoscaler's first live delta."""
    pv_store.import_rows([_exported(_yesterday(), real_counter_kwh=98765.0)])

    assert pv_store.get_all_history()[0]["real_counter_kwh"] is None
    assert pv_store.get_latest_record()["real_counter_kwh"] is None


def test_import_marks_rows_as_imported(pv_store):
    """Restored rows must be distinguishable from locally measured ones."""
    pv_store.import_rows([_exported(_yesterday())])
    assert pv_store.get_all_history()[0]["origin"] == "imported"


def test_measured_rows_have_no_origin(pv_store):
    """The normal collection path leaves origin NULL."""
    _record(pv_store, _yesterday())
    assert pv_store.get_all_history()[0]["origin"] is None


def test_import_does_not_relabel_an_existing_measured_row(pv_store):
    """An hour measured here stays measured even if a backup also carries it."""
    when = _yesterday(11)
    _record(pv_store, when)
    pv_store.import_rows([_exported(when)])

    stored = pv_store.get_all_history()
    assert len(stored) == 1
    assert stored[0]["origin"] is None


def test_import_is_idempotent(pv_store):
    """Restoring the same file twice must not duplicate rows."""
    rows = [_exported(_yesterday(8)), _exported(_yesterday(9))]
    pv_store.import_rows(rows)
    pv_store.import_rows(rows)

    assert len(pv_store.get_all_history()) == 2


def test_import_skips_malformed_rows_and_counts_them(pv_store):
    """One bad row must not cost the others."""
    result = pv_store.import_rows(
        [
            _exported(_yesterday(8)),
            {"date": "2026-08-19"},                                # no timestamp
            _exported(_yesterday(9), real_delta_kwh=-5),           # negative energy
            _exported(_yesterday(10), forecast_kwh="not a number"),
            "definitely not a row",
        ]
    )

    assert result["imported"] == 1
    assert result["skipped"] == 4
    assert len(result["invalid"]) == 4
    assert len(pv_store.get_all_history()) == 1


def test_import_ignores_a_legacy_timeframe_id(pv_store):
    """
    A backup taken before the column was retired must still import.

    Its ``timeframe_id`` was computed under the old 6-hour grid, so honouring it would
    reintroduce exactly the stale bucketing that dropping the column removed. The hour
    is what survives, and every consumer derives the timeframe from it.
    """
    row = _exported(_yesterday(14))
    row["timeframe_id"] = 3  # what the old grid stored for hour 14

    result = pv_store.import_rows([row])

    assert result["imported"] == 1
    stored = pv_store.get_all_history()[0]
    assert "timeframe_id" not in stored
    assert stored["local_hour"] == 14


def test_import_reconstructs_local_fields_from_timestamp(pv_store):
    """A row predating the local_* columns is still usable."""
    when = _yesterday(7)
    row = _exported(when)
    for key in ("date", "hour", "local_date", "local_hour", "local_offset_minutes"):
        del row[key]
    pv_store.import_rows([row])

    stored = pv_store.get_all_history()[0]
    assert stored["local_hour"] == 7
    assert stored["local_date"] == when.strftime("%Y-%m-%d")


def test_import_reports_rows_outside_retention(pv_store):
    """Rows the next purge will delete are counted so the user can react."""
    result = pv_store.import_rows(
        [_exported(_yesterday()), _exported(datetime.now(timezone.utc) - timedelta(days=30))],
        retention_days=7,
    )

    assert result["imported"] == 2
    assert result["outside_retention"] == 1


def test_import_accepts_naive_timestamps_as_utc(pv_store):
    """Older exports wrote timestamps without an offset."""
    result = pv_store.import_rows([_exported(_yesterday(6), timestamp="2026-08-19T06:00:00")])

    assert result["imported"] == 1
    assert pv_store.get_all_history()[0]["timestamp"].startswith("2026-08-19T06:00:00")


def test_plan_import_writes_nothing(pv_store):
    """The dry run must be a pure preview."""
    plan = pv_store.plan_import([_exported(_yesterday())])

    assert plan["valid"] == 1
    assert pv_store.get_all_history() == []


def test_plan_import_handles_empty_and_bogus_input(pv_store):
    """A file with no history section must not be an error."""
    for payload in ([], None, "nonsense", {}):
        plan = pv_store.plan_import(payload)
        assert plan["valid"] == 0
        assert plan["rows"] == []


def test_plan_recommends_seeding_only_past_retention(pv_store):
    """Inside the window the backup can overlap real data, so shifting is not offered."""
    recent = pv_store.plan_import([_exported(_yesterday())], retention_days=7)
    assert recent["age_days"] == 1
    assert recent["seed_recommended"] is False

    stale = pv_store.plan_import(
        [_exported(datetime.now(timezone.utc) - timedelta(days=20))], retention_days=7
    )
    assert stale["age_days"] == 20
    assert stale["seed_recommended"] is True


# ----------------------------------------------------------------------
# Seeded (time-shifted) restore
# ----------------------------------------------------------------------


def _stale_day(days_ago, hours=(8, 12, 16)):
    """One day of exported rows, `days_ago` days in the past."""
    base = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return [_exported(base.replace(hour=h, minute=0, second=0, microsecond=0)) for h in hours]


def test_seed_shifts_newest_row_to_yesterday(pv_store):
    """A three-week-old backup must land inside the retention window."""
    result = pv_store.import_rows(_stale_day(21), retention_days=7, mode="seed")

    assert result["shift_days"] == 20
    assert result["imported"] == 3
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    assert {row["local_date"] for row in pv_store.get_all_history()} == {yesterday}


def test_seed_preserves_hour_and_timeframe(pv_store):
    """Shifting whole days must not move the solar hour."""
    pv_store.import_rows(_stale_day(21, hours=(5, 13, 20)), retention_days=7, mode="seed")

    stored = pv_store.get_all_history()
    # The hour is what the timeframe is derived from, so preserving it preserves the
    # block each row is scored in.
    assert sorted(row["local_hour"] for row in stored) == [5, 13, 20]


def test_seed_marks_rows_as_seeded(pv_store):
    """Seeded factors must never be mistaken for local measurements."""
    pv_store.import_rows(_stale_day(21), retention_days=7, mode="seed")
    assert {row["origin"] for row in pv_store.get_all_history()} == {"seeded"}


def test_seed_keeps_measured_data_the_ratio_needs(pv_store):
    """The measured/forecast pair is the whole point of seeding."""
    pv_store.import_rows(_stale_day(21, hours=(10,)), retention_days=7, mode="seed")

    stored = pv_store.get_all_history()[0]
    assert stored["real_delta_kwh"] == 1.0
    assert stored["forecast_kwh"] == 1.2
    assert stored["real_counter_kwh"] is None


def test_seed_drops_rows_still_outside_the_window(pv_store):
    """Only the newest retention_days survive the shift; the rest are not written."""
    rows = _stale_day(30, hours=(10,)) + _stale_day(21, hours=(10,))
    result = pv_store.import_rows(rows, retention_days=7, mode="seed")

    assert result["imported"] == 1
    assert result["dropped_old"] == 1
    assert len(pv_store.get_all_history()) == 1


def test_seed_never_overwrites_an_existing_row(pv_store):
    """A real measurement outranks a synthetic one landing on the same hour."""
    yesterday = _yesterday(10)
    _record(pv_store, yesterday, real_delta_kwh=9.9)

    result = pv_store.import_rows(_stale_day(21, hours=(10,)), retention_days=7, mode="seed")

    assert result["collisions"] == 1
    assert result["imported"] == 0
    stored = pv_store.get_all_history()
    assert len(stored) == 1
    assert stored[0]["real_delta_kwh"] == 9.9
    assert stored[0]["origin"] is None


def test_seed_is_a_no_op_for_a_fresh_backup(pv_store):
    """Nothing to shift means the rows stay put and stay honest about it."""
    result = pv_store.import_rows([_exported(_yesterday(10))], retention_days=7, mode="seed")

    assert result["shift_days"] == 0
    assert result["origin"] == "imported"
    assert pv_store.get_all_history()[0]["origin"] == "imported"


def test_seed_is_idempotent(pv_store):
    """Running the same seeded restore twice must not double the rows."""
    rows = _stale_day(21)
    first = pv_store.import_rows(rows, retention_days=7, mode="seed")
    second = pv_store.import_rows(rows, retention_days=7, mode="seed")

    assert first["imported"] == 3
    assert second["imported"] == 0
    assert second["collisions"] == 3
    assert len(pv_store.get_all_history()) == 3


def test_shift_recomputes_the_utc_offset_for_the_new_date():
    """Winter rows moved into summer must take the target date's DST offset."""
    winter = {
        "timestamp": "2026-01-15T09:00:00+00:00",
        "date": "2026-01-15",
        "hour": 10,
        "real_delta_kwh": 1.0,
        "forecast_kwh": 1.2,
        "local_date": "2026-01-15",
        "local_hour": 10,
        "local_offset_minutes": 60,  # CET
    }
    shifted = _shift_row(winter, 181, ZoneInfo("Europe/Berlin"))

    assert shifted["local_date"] == "2026-07-15"
    assert shifted["local_hour"] == 10       # local wall clock preserved
    assert shifted["local_offset_minutes"] == 120  # CEST
    assert shifted["timestamp"].startswith("2026-07-15T08:00:00")


def test_shift_keeps_local_hour_across_the_spring_transition():
    """The UTC instant moves by 23h here; the local hour must not move at all."""
    before = {
        "timestamp": "2026-03-28T09:00:00+00:00",
        "date": "2026-03-28",
        "hour": 10,
        "real_delta_kwh": 1.0,
        "forecast_kwh": 1.2,
        "local_date": "2026-03-28",
        "local_hour": 10,
        "local_offset_minutes": 60,
    }
    shifted = _shift_row(before, 1, ZoneInfo("Europe/Berlin"))

    assert shifted["local_hour"] == 10
    assert shifted["local_offset_minutes"] == 120
    assert shifted["timestamp"].startswith("2026-03-29T08:00:00")


def test_seed_uses_local_midnight_boundaries(pv_store):
    """Late-evening rows must not slide into the next local day."""
    pv_store.import_rows(
        _stale_day(21, hours=(23,)), retention_days=7, tz_name="Europe/Berlin", mode="seed"
    )
    stored = pv_store.get_all_history()[0]
    assert stored["local_hour"] == 23
    assert stored["local_date"] == stored["date"]


# ----------------------------------------------------------------------
# Rejecting a hostile or corrupt file
# ----------------------------------------------------------------------


def test_import_rejects_an_unparseable_timestamp(pv_store):
    """The timestamp is the row's key; without a usable one there is no row."""
    result = pv_store.import_rows([_exported(_yesterday(), timestamp="not-a-date")])

    assert result["imported"] == 0
    assert result["skipped"] == 1
    assert "timestamp" in result["invalid"][0]["error"]


@pytest.mark.parametrize("value", [True, {"kwh": 1}, [1], "abc", float("nan"), float("inf")])
def test_import_rejects_non_numeric_energy(pv_store, value):
    """A boolean, a container or a non-finite float is not an energy reading."""
    result = pv_store.import_rows([_exported(_yesterday(), real_delta_kwh=value)])

    assert result["imported"] == 0
    assert result["skipped"] == 1


def test_import_derives_the_hour_when_it_is_garbage(pv_store):
    """An unusable hour falls back to the timestamp rather than sinking the row."""
    when = _yesterday(9)
    result = pv_store.import_rows(
        [_exported(when, hour="lunchtime", local_hour=None, local_offset_minutes=0)]
    )

    assert result["imported"] == 1
    assert pv_store.get_all_history()[0]["local_hour"] == 9


def test_import_derives_the_date_when_it_is_garbage(pv_store):
    """Same for a malformed date: the timestamp is authoritative."""
    when = _yesterday(9)
    result = pv_store.import_rows(
        [_exported(when, date="31.12.2026", local_date="not-a-date", local_offset_minutes=0)]
    )

    assert result["imported"] == 1
    assert pv_store.get_all_history()[0]["local_date"] == when.strftime("%Y-%m-%d")


def test_import_ignores_an_out_of_range_hour(pv_store):
    """Hour 47 is not a clock hour; the timestamp decides instead."""
    when = _yesterday(9)
    result = pv_store.import_rows(
        [_exported(when, hour=47, local_hour=47, local_offset_minutes=0)]
    )

    assert result["imported"] == 1
    assert pv_store.get_all_history()[0]["local_hour"] == 9


def test_plan_reports_a_file_whose_every_row_is_unusable(pv_store):
    """A wholly corrupt history must be counted, not mistaken for an empty one."""
    plan = pv_store.plan_import([{"nope": 1}, {"timestamp": "???"}])

    assert plan["total"] == 2
    assert plan["skipped"] == 2
    assert plan["valid"] == 0
    assert plan["rows"] == []


def test_seed_falls_back_to_utc_for_an_unknown_time_zone(pv_store):
    """A time zone this build does not know must not abort the restore."""
    result = pv_store.import_rows(
        _stale_day(21, hours=(10,)),
        retention_days=7,
        tz_name="Mars/Olympus_Mons",
        mode="seed",
    )

    assert result["imported"] == 1
    assert result["shift_days"] == 20
    assert pv_store.get_all_history()[0]["local_offset_minutes"] == 0


def test_import_accepts_rows_with_an_unknown_forecast(pv_store):
    """
    A NULL forecast is normal, not corrupt.

    The autoscaler stores NULL for an hour whose forecast was implausible or missing,
    and for hours rebuilt by gap reconstruction. Those rows must survive a round trip -
    rejecting them would quietly drop the measured yield they carry.
    """
    result = pv_store.import_rows(
        [_exported(_yesterday(9), forecast_kwh=None, real_delta_kwh=None)]
    )

    assert result["imported"] == 1
    stored = pv_store.get_all_history()[0]
    assert stored["forecast_kwh"] is None
    assert stored["real_delta_kwh"] is None


def test_import_does_not_erase_a_stored_value_with_a_null(pv_store):
    """COALESCE means a NULL in the file completes a row, never blanks it."""
    when = _yesterday(9)
    _record(pv_store, when, real_delta_kwh=2.5, forecast_kwh=3.0)

    pv_store.import_rows([_exported(when, real_delta_kwh=None, forecast_kwh=None)])

    stored = pv_store.get_all_history()[0]
    assert stored["real_delta_kwh"] == 2.5
    assert stored["forecast_kwh"] == 3.0


class TestDstForecastRepair:
    """
    The one-time repair of forecast values recorded against a wall-clock hour.

    Before the slot fix the hourly forecast was indexed by local_hour, which is
    off by one for every hour after a DST change. Those forecast/yield pairs
    feed the scaling factors, so they have to be invalidated rather than used.
    """

    @staticmethod
    def _row(pv_store, timestamp, local_date, local_hour, offset, forecast):
        pv_store.insert_hourly_record(
            timestamp=timestamp,
            date=local_date,
            hour=local_hour,
            real_counter_kwh=10.0,
            real_delta_kwh=1.0,
            forecast_kwh=forecast,
            local_date=local_date,
            local_hour=local_hour,
            local_offset_minutes=offset,
        )

    @staticmethod
    def _as_pre_fix_database(pv_store):
        """Rewind user_version so the repair sees an upgrade, not a fresh install.

        The fixture already ran ensure_schema once, which stamps the version. A
        real pre-fix database has never been stamped at all.
        """
        pv_store._store.execute("PRAGMA user_version = 0")  # pylint: disable=protected-access

    @staticmethod
    def _forecasts(pv_store):
        return {
            row[0]: row[1]
            for row in pv_store._store.query(  # pylint: disable=protected-access
                "SELECT timestamp, forecast_kwh FROM pv_yield_history"
            )
        }

    def test_only_transition_day_forecasts_are_dropped(self, pv_store):
        # A normal day: one offset all day.
        self._row(pv_store, "2026-08-23T10:00:00Z", "2026-08-23", 12, 120, 3.0)
        self._row(pv_store, "2026-08-23T11:00:00Z", "2026-08-23", 13, 120, 4.0)
        # The autumn transition: two offsets on the same local date.
        self._row(pv_store, "2026-10-25T00:00:00Z", "2026-10-25", 2, 120, 0.5)
        self._row(pv_store, "2026-10-25T01:00:00Z", "2026-10-25", 2, 60, 0.6)
        self._row(pv_store, "2026-10-25T12:00:00Z", "2026-10-25", 13, 60, 5.0)

        self._as_pre_fix_database(pv_store)
        pv_store.ensure_schema()  # the upgrade: the repair fires here
        forecasts = self._forecasts(pv_store)

        # The ordinary day keeps its forecasts...
        assert forecasts["2026-08-23T10:00:00Z"] == 3.0
        assert forecasts["2026-08-23T11:00:00Z"] == 4.0
        # ...and the transition day loses only its forecasts.
        assert forecasts["2026-10-25T00:00:00Z"] is None
        assert forecasts["2026-10-25T12:00:00Z"] is None

    def test_the_measurement_survives_the_repair(self, pv_store):
        self._row(pv_store, "2026-10-25T00:00:00Z", "2026-10-25", 2, 120, 0.5)
        self._row(pv_store, "2026-10-25T01:00:00Z", "2026-10-25", 2, 60, 0.6)

        self._as_pre_fix_database(pv_store)
        pv_store.ensure_schema()

        rows = pv_store._store.query(  # pylint: disable=protected-access
            "SELECT real_delta_kwh FROM pv_yield_history"
        )
        assert [row[0] for row in rows] == [1.0, 1.0]

    def test_the_repair_runs_only_once(self, pv_store):
        """A correct row written on a FUTURE DST day must not be nulled again."""
        self._row(pv_store, "2026-10-25T00:00:00Z", "2026-10-25", 2, 120, 0.5)
        self._row(pv_store, "2026-10-25T01:00:00Z", "2026-10-25", 2, 60, 0.6)
        self._as_pre_fix_database(pv_store)
        pv_store.ensure_schema()
        assert self._forecasts(pv_store)["2026-10-25T00:00:00Z"] is None

        # Next year's transition, now recorded correctly.
        self._row(pv_store, "2027-10-31T00:00:00Z", "2027-10-31", 2, 120, 0.7)
        self._row(pv_store, "2027-10-31T01:00:00Z", "2027-10-31", 2, 60, 0.8)
        pv_store.ensure_schema()

        forecasts = self._forecasts(pv_store)
        assert forecasts["2027-10-31T00:00:00Z"] == 0.7
        assert forecasts["2027-10-31T01:00:00Z"] == 0.8


def test_autoscaler_shows_the_oldest_day_complete_until_midnight(pv_store, monkeypatch):
    """
    Late morning, seven days back: the oldest day still has all 24 hours.

    The case seen on a live install at 11:44 Berlin time: the oldest day in the overview
    had shrunk to 12 hours, because an hour-based window had already trimmed the
    morning while today filled up.
    """
    berlin = ZoneInfo("Europe/Berlin")
    start = datetime(2026, 11, 23, tzinfo=berlin)
    for day in range(8):
        for hour in range(24):
            _record(pv_store, (start + timedelta(days=day)).replace(hour=hour))
    for hour in range(11):
        _record(pv_store, datetime(2026, 12, 1, hour, tzinfo=berlin))

    autoscaler = PvAutoscaler(
        {"enabled": False, "retention_days": 7},
        pv_store,
        timezone="Europe/Berlin",
        auto_start=False,
    )
    monkeypatch.setattr(
        autoscaler, "_local_now", lambda: datetime(2026, 12, 1, 11, 44, tzinfo=berlin)
    )

    days = autoscaler.get_aggregated_history()["days"]
    assert [d["date"] for d in days][-1] == "2026-11-24"
    assert len(days) == 7
    assert {d["hours_collected"] for d in days} == {24}
    assert autoscaler.get_todays_partial_data()["hours_collected"] == 11

    autoscaler._purge_expired()  # pylint: disable=protected-access
    assert min(r["local_date"] for r in pv_store.get_all_history()) == "2026-11-24"
