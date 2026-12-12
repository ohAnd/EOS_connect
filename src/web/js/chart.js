/**
 * Chart Manager for EOS Connect
 * Handles chart creation, updates and display functionality
 * Extracted from legacy index.html
 */

// localStorage: the profile key the user hid the Load Profile band for.
const LOAD_PROFILE_BAND_HIDDEN = 'eos_load_profile_band_hidden';

class ChartManager {
    constructor() {
        this.chartInstance = null;
        // Tooltip titles for the "1 h" view; null shows the axis label.
        this.tooltipTitles = null;
        console.log('[ChartManager] Initialized');
    }

    /**
     * Initialize chart manager
     */
    init() {
        console.log('[ChartManager] Manager initialized');
    }

    /**
     * The battery's maximum charge power in W, from either request dialect.
     *
     * `ac_charge` is a fraction of it; EOS calls the field `max_ladeleistung_w`.
     *
     * @param {Object} request - the optimize request
     * @returns {number} W, 0 when the request has no battery
     */
    static maxChargePowerW(request) {
        const battery = request ? request["pv_akku"] : null;
        if (!battery) {
            return 0;
        }
        return battery.hasOwnProperty("max_ladeleistung_w")
            ? battery["max_ladeleistung_w"]
            : battery["max_charge_power_w"];
    }

    /**
     * Whether the optimizer's horizon starts at the current time.
     *
     * Both the remote ("evopt") and the built-in ("local_evopt") EVopt solver start
     * there rather than at a slot boundary, so the first entry is labelled with the
     * time of the run. The chart and the schedule both ask here.
     *
     * @param {Object} controls - the controls payload
     * @returns {boolean}
     */
    static horizonStartsNow(controls) {
        return ["evopt", "local_evopt"].includes(controls["used_optimization_source"]);
    }

    /**
     * Two sets of managed-load schedules as one, summed per slot.
     *
     * The solver's placements and the forecast contributions are disjoint by design -
     * a load is either something the solver is timing or a fixed part of the household
     * profile, never both - but merging by key would silently drop one if that ever
     * stopped being true, and the symptom would be a band that is quietly too short.
     *
     * @param {Object|undefined} a - {id: [Wh per slot]}
     * @param {Object|undefined} b - {id: [Wh per slot]}
     * @returns {Object} {id: [Wh per slot]}
     */
    static mergeSchedules(a, b) {
        const merged = {};
        for (const source of [a || {}, b || {}]) {
            for (const [id, values] of Object.entries(source)) {
                if (!Array.isArray(values)) {
                    continue;
                }
                const existing = merged[id];
                if (!existing) {
                    merged[id] = values.slice();
                    continue;
                }
                const width = Math.max(existing.length, values.length);
                merged[id] = Array.from({ length: width }, (_, i) =>
                    (Number(existing[i]) || 0) + (Number(values[i]) || 0)
                );
            }
        }
        return merged;
    }

    /**
     * The managed loads, summed and aligned to the chart's x-axis, in Wh.
     *
     * One band rather than one per load: the total is what the Load bar was missing,
     * and the managed-loads overlay already breaks it down per appliance.
     *
     * Separate from `managedLoadSeries` because the same numbers are needed twice and
     * in two forms - drawn as the band, and subtracted from the Load bar - and the one
     * thing this feature cannot afford is two expressions of the same rotation.
     *
     * @param {Object|undefined} schedules - {id: [Wh per slot]} from the response
     * @param {number} slot - Current slot index
     * @param {number} length - Slots the chart is drawing
     * @param {number} timeFrameBase - 900 or 3600
     * @returns {Array<number>} Wh per slot, or empty when there is nothing to draw
     */
    static managedLoadTotals(schedules, slot, length, timeFrameBase) {
        const series = Object.values(schedules || {}).filter(Array.isArray);
        if (!series.length) {
            return [];
        }
        const width = Math.max(...series.map(values => values.length));
        const summed = Array.from({ length: width }, (_, index) =>
            series.reduce((total, values) => total + (Number(values[index]) || 0), 0)
        );
        if (!summed.some(value => value > 0)) {
            return [];
        }
        return Slots.alignToAxis(summed, slot, length, timeFrameBase);
    }

    /**
     * `managedLoadTotals` as the kWh strings the dataset wants.
     *
     * @param {Object|undefined} schedules - {id: [Wh per slot]} from the response
     * @param {number} slot - Current slot index
     * @param {number} length - Slots the chart is drawing
     * @param {number} timeFrameBase - 900 or 3600
     * @returns {Array<string>} kWh per slot, or empty when nothing was scheduled
     */
    static managedLoadSeries(schedules, slot, length, timeFrameBase) {
        return ChartManager
            .managedLoadTotals(schedules, slot, length, timeFrameBase)
            .map(value => (value / 1000).toFixed(3));
    }

    /**
     * Everything the chart draws, one value per slot of its x-axis.
     *
     * Pure: no chart, no DOM, no globals. Energies stay in Wh and prices in
     * currency/Wh, so the series can still be folded before `applySeries` turns them
     * into display units. Every midnight-anchored array goes through
     * `Slots.alignToAxis`, so all of them share the Load bar's rotation.
     *
     * @param {Object} data_request - the optimize request
     * @param {Object} data_response - the optimize response
     * @param {Object} data_controls - the controls payload
     * @param {Object|null} priceInfo - price_info.json
     * @returns {Object} per-slot series, see the return statement
     */
    static buildSlotSeries(data_request, data_response, data_controls, priceInfo = null) {
        const result = data_response["result"];
        const states = data_controls["current_states"] || {};
        const timeFrameBase = data_controls["used_time_frame_base"];
        const serverTime = new Date(data_response["timestamp"]);
        // The slot this response was produced in - the rotation anchor for every
        // midnight-anchored array drawn here.
        const slot = Slots.payloadSlot(data_response, timeFrameBase, serverTime);
        const length = result["Last_Wh_pro_Stunde"].length;
        const align = series => Slots.alignToAxis(series, slot, length, timeFrameBase);
        const evoptInCharge = ChartManager.horizonStartsNow(data_controls);

        // Slot starts in the user's zone. Under EVopt the first entry starts now.
        const starts = Array.from({ length }, (_, i) =>
            Slots.slotStartTime(data_response, slot + i, timeFrameBase)
        );
        if (evoptInCharge && length > 0) {
            starts[0] = serverTime;
        }

        // gesamtlast is the pure household load: EOS puts its AC charging into
        // Last_Wh_pro_Stunde, so gesamtlast reads the same under both backends.
        const household = align(data_request["ems"]["gesamtlast"]);
        const appliance = result["Home_appliance_wh_per_hour"];
        // The managed loads that are part of gesamtlast rather than something the
        // solver placed - a pushed or pulled profile, and any contingent load no
        // backend could time. They come out of the Load bar and go into the band,
        // which leaves the stack total untouched (issue #362).
        const forecastWh = ChartManager.managedLoadTotals(
            data_response["managed_load_forecast"], slot, length, timeFrameBase
        );
        // What a load profile added to gesamtlast: out of the Load bar, into its own band.
        const profileWh = align(data_response["load_profile_forecast"]);
        const loadProfile = profileWh.some(value => value > 0) ? profileWh : [];
        const load = household.map((value, i) =>
            Math.max(0, value - (appliance[i] || 0) - (forecastWh[i] || 0) - (loadProfile[i] || 0))
        );
        // The band: what the solver placed plus what the forecast carries.
        const managed = ChartManager.managedLoadTotals(
            ChartManager.mergeSchedules(
                data_response["managed_loads"], data_response["managed_load_forecast"]
            ),
            slot, length, timeFrameBase
        );

        // Grid and AC charge. EVopt: the planned AC charge comes out of the grid bar.
        // EOS: Last_Wh_pro_Stunde already holds the load the optimizer added, which
        // can differ from the planned AC charge, so that component comes out instead.
        const maxChargeW = ChartManager.maxChargePowerW(data_request);
        const plannedAcWh = align(data_response["ac_charge"]).map(value => value * maxChargeW);
        const grid = [];
        const acCharge = [];
        result["Netzbezug_Wh_pro_Stunde"].forEach((value, i) => {
            const plannedWh = plannedAcWh[i];
            const optimizerAddedWh = evoptInCharge
                ? plannedWh
                : Math.max(0, (result["Last_Wh_pro_Stunde"][i] || 0) - (household[i] || 0));
            let gridWh = value - optimizerAddedWh;
            let acWh = plannedWh;
            if (isNaN(gridWh) || !isFinite(gridWh)) {
                console.warn(`Invalid grid calculation at index ${i}: Netzbezug=${value}, optimizer_added_load=${optimizerAddedWh}, using 0 for grid`);
                gridWh = 0;
                acWh = value; // Treat all as AC charge
            } else if (gridWh < 0) {
                // Below zero the split is meaningless: show the actual grid exchange
                // and the planned AC charge side by side.
                gridWh = value;
            }
            grid.push(gridWh);
            acCharge.push(acWh);
        });

        // PV bars turn gold where dc_charge lets PV charge the battery - only when
        // pv_battery_charge_control_enabled is set in the config.
        const pvChargeFlags = data_response["dc_charge"] && states["pv_battery_charge_control_enabled"]
            ? align(data_response["dc_charge"])
            : null;

        // Dynamic override (PV > Load), when the feature is on.
        let dynOverride = null;
        if (states["dyn_override_discharge_allowed_enabled"]) {
            const width = 2 * Slots.slotsPerDay(timeFrameBase);
            const flags = (states["dyn_override_discharge_allowed_array"] || [])
                .map(value => (value ? 1 : 0))
                .slice(0, width);
            while (flags.length < width) {
                flags.push(0);
            }
            dynOverride = align(flags);
        }

        // forecast_start_index counts from midnight; the price series from `slot`.
        const forecastIndex = priceInfo && priceInfo.forecast_start_index !== null
            && priceInfo.forecast_type !== "all_real"
            ? Slots.offsetFrom(priceInfo.forecast_start_index, slot)
            : null;

        return {
            timeFrameBase,
            slot,
            starts,
            load,
            appliance: appliance.slice(0, length),
            managed,
            loadProfile,
            pv: align(data_request["ems"]["pv_prognose_wh"]),
            pvChargeFlags,
            grid,
            acCharge,
            soc: result["akku_soc_pro_stunde"],
            expense: result["Kosten_Euro_pro_Stunde"],
            income: result["Einnahmen_Euro_pro_Stunde"],
            dischargeAllowed: align(data_response["discharge_allowed"]),
            dynOverride,
            price: result["Electricity_price"],
            forecastIndex,
            forecastType: priceInfo ? priceInfo.forecast_type : null,
        };
    }

    /**
     * A `buildSlotSeries` result folded into clock hours, for the "1 h" view.
     *
     * Every series starts at the response's slot, so the first hour holds only the
     * quarters left in it. Energies and money add up; price and SOC are averaged, as
     * in the schedule; a flag is set for the hour if any quarter has it. Hourly
     * series are returned as they are.
     *
     * @param {Object} series - from buildSlotSeries
     * @returns {Object} the same shape, one entry per hour, with `hourly` set
     */
    static foldSeriesToHours(series) {
        if (Slots.slotsPerHour(series.timeFrameBase) === 1) {
            return series;
        }
        const fold = (values, reduce) =>
            values ? Slots.foldToHours(values, series.slot, series.timeFrameBase, reduce) : values;
        const perHour = Slots.slotsPerHour(series.timeFrameBase);
        return {
            ...series,
            hourly: true,
            starts: fold(series.starts, values => values[0]),
            load: fold(series.load, Slots.SUM),
            appliance: fold(series.appliance, Slots.SUM),
            managed: fold(series.managed, Slots.SUM),
            loadProfile: fold(series.loadProfile, Slots.SUM),
            pv: fold(series.pv, Slots.SUM),
            pvChargeFlags: fold(series.pvChargeFlags, Slots.ANY),
            grid: fold(series.grid, Slots.SUM),
            acCharge: fold(series.acCharge, Slots.SUM),
            soc: fold(series.soc, Slots.MEAN),
            expense: fold(series.expense, Slots.SUM),
            income: fold(series.income, Slots.SUM),
            dischargeAllowed: fold(series.dischargeAllowed, Slots.ANY),
            dynOverride: fold(series.dynOverride, Slots.ANY),
            price: fold(series.price, Slots.MEAN),
            // The hour the forecast starts in counts as forecast, as in the schedule.
            forecastIndex: series.forecastIndex === null ? null
                : Slots.offsetFrom(series.slot + series.forecastIndex, series.slot, perHour),
        };
    }

    /**
     * Write a `buildSlotSeries` result into the chart's datasets, in display units.
     *
     * @param {Object} series - from buildSlotSeries
     */
    applySeries(series) {
        const datasets = this.chartInstance.data.datasets;
        const kWh = values => values.map(value => (value / 1000).toFixed(3));

        this.chartInstance.data.labels = series.starts.map(Slots.hhmm);
        // In the "1 h" view the tooltip names the whole hour, "05:00-05:59".
        this.tooltipTitles = series.hourly
            ? series.starts.map((start, i) => {
                const next = series.starts[i + 1]
                    || new Date(Math.floor(start.getTime() / 3600000 + 1) * 3600000);
                return `${Slots.hhmm(start)}\u2013${Slots.hhmm(new Date(next.getTime() - 60000))}`;
            })
            : null;

        datasets[0].data = kWh(series.load);
        datasets[1].data = kWh(series.appliance);
        // Empty rather than a zero line when there is nothing, so the legend entry
        // does not imply a load.
        datasets[13].data = kWh(series.managed);
        datasets[14].data = kWh(series.loadProfile);

        datasets[2].data = kWh(series.pv);
        if (series.pvChargeFlags) {
            const flags = series.pvChargeFlags;
            datasets[2].backgroundColor = series.pv.map((_, i) => (flags[i] ? '#df6c00' : '#FFA500'));
            datasets[2].borderColor = series.pv.map((_, i) => (flags[i] ? '#ff7b00' : '#FF991C'));
            // dataset[12] is a hidden carrier for the tooltip.
            datasets[12].data = flags;
        } else {
            datasets[2].backgroundColor = '#FFA500';
            datasets[2].borderColor = '#FF991C';
            datasets[12].data = [];
        }

        datasets[3].data = kWh(series.grid);
        datasets[4].data = kWh(series.acCharge);
        datasets[5].data = series.soc;
        datasets[6].data = series.expense;
        datasets[7].data = series.income;
        datasets[8].data = series.dischargeAllowed;
        datasets[9].data = series.dynOverride || [];

        // Electricity price in minor units per kWh, split at the forecast boundary.
        const unit = `${localization.currency_minor_unit}/kWh`;
        const price = series.price.map(value => value * 100000);
        const split = series.forecastIndex;
        datasets[10].label = `Electricity Price (${unit})`;
        datasets[10].borderColor = 'rgba(255, 69, 0, 0.8)';
        datasets[10].borderDash = [];
        if (split !== null) {
            datasets[10].data = price.map((value, i) => (i < split ? value : null));
            Object.assign(datasets[11], {
                data: price.map((value, i) => (i >= split ? value : null)),
                label: `Electricity Price Forecast - ${series.forecastType.replace(/_/g, ' ')} (${unit})`,
                borderColor: 'rgba(167, 167, 167, 0.7)',
                borderWidth: 2,
                type: 'line',
                yAxisID: 'y1',
                stepped: true,
                pointRadius: 0,
                pointHoverRadius: 4,
                fill: false,
                hidden: false,
            });
        } else {
            datasets[10].data = price;
            datasets[11].data = [];
            datasets[11].hidden = true;
        }
        this.chartInstance.options.scales.y1.title.text = `Price (${unit})`;
    }

    /** The profiles on today and tomorrow, as one key: "" when both are Standard. */
    static loadProfileKey(state) {
        return [...new Set([state?.today, state?.tomorrow].filter(Boolean))].sort().join('|');
    }

    /**
     * The Load Profile band shows by itself when a profile is switched on. A user who
     * hides it keeps it hidden - across reloads too - until the profiles change again.
     */
    syncLoadProfileBand(state) {
        const key = ChartManager.loadProfileKey(state);
        if (key !== this.loadProfileKey) {
            const seen = this.loadProfileKey !== undefined;
            this.loadProfileKey = key;
            if (key) {
                if (seen) {
                    localStorage.removeItem(LOAD_PROFILE_BAND_HIDDEN);
                }
                const hidden = localStorage.getItem(LOAD_PROFILE_BAND_HIDDEN) === key;
                this.chartInstance.setDatasetVisibility(14, !hidden);
            }
        }
    }

    /** After a profile was switched on: show the band, even for the same profile again. */
    revealLoadProfileBand() {
        localStorage.removeItem(LOAD_PROFILE_BAND_HIDDEN);
        this.loadProfileKey = undefined;
    }

    /**
     * Update existing chart with new data
     */
    updateChart(data_request, data_response, data_controls, priceInfo = null) {
        if (!this.chartInstance) {
            console.warn('[ChartManager] No chart instance to update');
            return;
        }
        const series = ChartManager.buildSlotSeries(
            data_request, data_response, data_controls, priceInfo
        );
        this.applySeries(
            ViewResolution.get("chart") === "hour" ? ChartManager.foldSeriesToHours(series) : series
        );
        this.syncLoadProfileBand(data_controls?.load_profiles);
        this.chartInstance.update('none'); // Update without animation
    }

    /**
     * Create new chart instance
     */
    createChart(data_request, data_response, data_controls, priceInfo = null) {
        const ctx = document.getElementById('energyChart').getContext('2d');
        this.chartInstance = new Chart(ctx, {
            type: 'bar',
            data: {
                labels: [],
                datasets: [
                    { label: 'Load', data: [], backgroundColor: 'rgba(75, 192, 192, 0.2)', borderColor: 'rgba(75, 192, 192, 1)', borderWidth: 1, stack: 'load' },
                    { label: 'Home Appliance', data: [], backgroundColor: 'rgba(172, 41, 0, 0.4)', borderColor: 'rgba(172, 41, 0, 1)', borderWidth: 1, stack: 'load' },
                    { label: 'PV forecast', data: [], backgroundColor: '#FFA500', borderColor: '#FF991C', borderWidth: 1, stack: 'combined' },
                    { label: 'Grid', data: [], backgroundColor: 'rgba(128, 128, 128, 0.6)', borderColor: 'rgba(211, 211, 211, 0.7)', borderWidth: 1, stack: 'combined' },
                    { label: 'AC Charge', data: [], backgroundColor: 'darkred', borderColor: 'rgba(255, 0, 0, 0.2)', borderWidth: 1, stack: 'combined' },
                    { label: 'Battery SOC', data: [], type: 'line', backgroundColor: 'blue', borderColor: 'lightblue', borderWidth: 1, yAxisID: 'y2', pointRadius: 1, pointHoverRadius: 4, fill: false, hidden: false },
                    { label: 'Expense', data: [], type: 'line', borderColor: 'lightgreen', backgroundColor: 'green', borderWidth: 1, yAxisID: 'y1', stepped: true, hidden: true, pointRadius: 1, pointHoverRadius: 4 },
                    { label: 'Income', data: [], type: 'line', borderColor: 'lightyellow', backgroundColor: 'yellow', borderWidth: 1, yAxisID: 'y1', stepped: true, hidden: true, pointRadius: 1, pointHoverRadius: 4 },
                    { label: 'Discharge Allowed', data: [], type: 'line', borderColor: 'rgba(144, 238, 144, 0.3)', backgroundColor: 'rgba(144, 238, 144, 0.05)', borderWidth: 1, fill: true, yAxisID: 'y3', pointRadius: 1, pointHoverRadius: 4, stepped: true },
                    { label: 'Dynamic Discharge Allowed (PV > Load)', data: [], type: 'line', borderColor: 'rgba(50, 205, 50, 0.6)', backgroundColor: 'rgba(50, 205, 50, 0.1)', borderWidth: 1, fill: true, yAxisID: 'y3', pointRadius: 1, pointHoverRadius: 4, stepped: true, hidden: false },
                    { label: `Electricity Price (${localization.currency_minor_unit}/kWh)`, data: [], type: 'line', borderColor: 'rgba(255, 69, 0, 0.8)', backgroundColor: 'rgba(255, 165, 0, 0.2)', borderWidth: 1, yAxisID: 'y1', stepped: true, pointRadius: 1, pointHoverRadius: 4 },
                    { label: 'Electricity Price - Forecast', data: [], type: 'line', borderColor: 'rgba(167, 167, 167, 0.7)', backgroundColor: 'rgba(220, 20, 60, 0.05)', borderWidth: 2, yAxisID: 'y1', stepped: true, pointRadius: 1, pointHoverRadius: 4, fill: false, hidden: true },
                    { label: 'PV Charge Planned', data: [], type: 'line', borderColor: 'transparent', backgroundColor: 'transparent', borderWidth: 0, fill: false, yAxisID: 'y3', pointRadius: 0, pointHoverRadius: 0, stepped: true, hidden: true },
                    // Loads the optimizer schedules itself. They are not in gesamtlast -
                    // that is the point of scheduling them - so without this band their
                    // energy shows up only in the Grid bar it causes, and the demand side
                    // reads far too low. Appended rather than placed next to Load because
                    // forty-odd datasets[N] references index past it.
                    { label: 'Managed Loads', data: [], backgroundColor: 'rgba(57, 135, 229, 0.35)', borderColor: 'rgba(57, 135, 229, 1)', borderWidth: 1, stack: 'load' },
                    { label: 'Load Profile', data: [], backgroundColor: 'rgba(75, 192, 192, 0.5)', borderColor: 'rgba(75, 192, 192, 1)', borderWidth: 1, stack: 'load' }
                ]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                scales: {
                    y: { beginAtZero: true, title: { display: true, text: 'Energy (kWh)', color: 'lightgray' }, grid: { color: 'rgb(54, 54, 54)' }, ticks: { color: 'lightgray' } },
                    y1: { beginAtZero: true, position: 'right', title: { display: true, text: `Price (${localization.currency_minor_unit}/kWh)`, color: 'lightgray' }, grid: { drawOnChartArea: false }, ticks: { color: 'lightgray', callback: value => value.toFixed(1) } },
                    y2: { beginAtZero: true, position: 'right', title: { display: true, text: 'Battery SOC (%)', color: 'darkgray' }, grid: { drawOnChartArea: false }, ticks: { color: 'darkgray', callback: value => value.toFixed(0) } },
                    y3: { beginAtZero: true, position: 'right', display: false, title: { display: true, text: 'AC Charge', color: 'darkgray' }, grid: { drawOnChartArea: false }, ticks: { color: 'darkgray', callback: value => value.toFixed(2) } },
                    x: { grid: { color: 'rgb(54, 54, 54)' }, ticks: { color: 'lightgray', font: { size: 10 } } }
                },
                plugins: {
                    legend: { display: !isMobile(), onClick: (event, item, legend) => {
                        Chart.defaults.plugins.legend.onClick.call(legend, event, item, legend);
                        if (item.datasetIndex === 14) {
                            if (legend.chart.isDatasetVisible(14)) {
                                localStorage.removeItem(LOAD_PROFILE_BAND_HIDDEN);
                            } else if (this.loadProfileKey) {
                                localStorage.setItem(LOAD_PROFILE_BAND_HIDDEN, this.loadProfileKey);
                            }
                        }
                    }, labels: { color: 'lightgray', filter: item => {
                        if (item.datasetIndex === 14 && !this.loadProfileKey) return false;
                        if (item.text === 'PV Charge Planned') return false;
                        if (item.text === 'Dynamic Discharge Allowed (PV > Load)' &&
                            !(data_controls?.current_states?.dyn_override_discharge_allowed_enabled)) return false;
                        return true;
                    } } },
                    tooltip: {
                        mode: 'index',  // Show all datasets for the hovered x-axis value
                        intersect: false,  // Don't require intersection with data point
                        backgroundColor: 'rgba(0, 0, 0, 0.8)',
                        titleColor: '#fff',
                        bodyColor: '#fff',
                        borderColor: 'rgba(255, 255, 255, 0.3)',
                        borderWidth: 1,
                        padding: 12,
                        displayColors: true,
                        callbacks: {
                            title: items => (items.length && this.tooltipTitles
                                ? this.tooltipTitles[items[0].dataIndex]
                                : (items.length ? items[0].label : '')),
                            label: function (context) {
                                // Default label
                                let label = context.dataset.label || '';
                                // Value with unit
                                let value = context.parsed.y;
                                // Only add unit for "Load" (or for all, if you want)
                                if (label === 'Load')
                                    return `${label}: ${value} kWh`;
                                else if (label === 'Home Appliance')
                                    return `${label}: ${value} kWh`;
                                else if (label === 'Managed Loads' || label === 'Load Profile')
                                    return `${label}: ${value} kWh`;
                                else if (label === 'PV forecast') {
                                    // Dark amber bar = PV may charge the battery (dc_charge=1)
                                    const isBatteryCharge = context.dataset.backgroundColor instanceof Array
                                        ? context.dataset.backgroundColor[context.dataIndex] !== '#FFA500'
                                        : false;
                                    return isBatteryCharge
                                        ? `${label}: ${value} kWh \u26a1 may charge battery`
                                        : `${label}: ${value} kWh`;
                                }
                                else if (label === 'Grid')
                                    return `${label}: ${value} kWh`;
                                else if (label === 'AC Charge')
                                    return `${label}: ${value} kWh`;
                                else if (label === 'Battery SOC')
                                    return `${label}: ${value.toFixed(2)} %`;
                                else if (label === 'Expense')
                                    return `${label}: ${value} ${localization.currency_symbol}`;
                                else if (label === 'Income')
                                    return `${label}: ${value} ${localization.currency_symbol}`;
                                else if (label.startsWith('Electricity Price'))
                                    return `${label}: ${value.toFixed(2)} ${localization.currency_minor_unit}/kWh`;
                                else if (label === 'Discharge Allowed')
                                    return `${label}: ${value}`;
                                else if (label === 'PV Charge Planned')
                                    return null; // hidden carrier, suppress tooltip entry
                                return `${label}: ${value}`;
                            }
                        }
                    }
                },
            }
        });

        // Set global reference for legacy compatibility
        chartInstance = this.chartInstance;

        this.loadProfileKey = undefined; // a new chart: the band follows the stored choice
        this.updateChart(data_request, data_response, data_controls, priceInfo); // Feed the content immediately after creation
    }

    /**
     * Update legend visibility based on screen size
     */
    updateLegendVisibility() {
        if (this.chartInstance) {
            this.chartInstance.options.plugins.legend.display = !isMobile();
            if (!this.chartInstance.options.scales.y.ticks.font)
                this.chartInstance.options.scales.y.ticks.font = {};
            this.chartInstance.options.scales.y.ticks.font.size = isMobile() ? 8 : 12;

            if (!this.chartInstance.options.scales.y1.ticks.font)
                this.chartInstance.options.scales.y1.ticks.font = {};
            this.chartInstance.options.scales.y1.ticks.font.size = isMobile() ? 8 : 12;

            if (!this.chartInstance.options.scales.y2.ticks.font)
                this.chartInstance.options.scales.y2.ticks.font = {};
            this.chartInstance.options.scales.y2.ticks.font.size = isMobile() ? 8 : 12;

            if (!this.chartInstance.options.scales.x.ticks.font)
                this.chartInstance.options.scales.x.ticks.font = {};
            this.chartInstance.options.scales.x.ticks.font.size = isMobile() ? 8 : 12;

            this.chartInstance.options.scales.y.title.display = !isMobile();
            this.chartInstance.options.scales.y1.title.display = !isMobile();
            this.chartInstance.options.scales.y2.title.display = !isMobile();

            this.chartInstance.update();
        }
    }
}

// Legacy compatibility functions
function createChart(data_request, data_response, data_controls, priceInfo = null) {
    if (chartManager) {
        chartManager.createChart(data_request, data_response, data_controls, priceInfo);
    }
}

function updateChart(data_request, data_response, data_controls, priceInfo = null) {
    if (chartManager) {
        chartManager.updateChart(data_request, data_response, data_controls, priceInfo);
    }
}

function updateLegendVisibility() {
    if (chartManager) {
        chartManager.updateLegendVisibility();
    }
}
