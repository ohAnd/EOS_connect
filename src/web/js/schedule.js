/**
 * Schedule Manager for EOS Connect
 * Handles schedule display and management functionality
 * Extracted from legacy index.html
 */

/** The second icon shown next to an EVCC mode in the first row. */
const EVCC_MODE_PLANNED_ICON = { 3: 1, 4: 2, 5: 2, 6: 0 };

class ScheduleManager {
    constructor() {
        console.log('[ScheduleManager] Initialized');
    }

    /**
     * Initialize schedule manager
     */
    init() {
        console.log('[ScheduleManager] Manager initialized');
    }

    /**
     * The table's rows for the next 24 hours: one per clock hour, or one per slot.
     *
     * Pure: no DOM, no globals. In the hourly view at 15-minute resolution the slots
     * are folded into clock hours. The `result` arrays start at the response's slot
     * and the control arrays (`ac_charge`, `discharge_allowed`, `dc_charge`) at
     * midnight, so each is folded from its own start (#374) and the control arrays are
     * indexed from the response's row. With `resolution` "slot" nothing is folded:
     * 96 quarter-hour rows at 15-minute resolution, the same 24 rows at hourly.
     *
     * @param {Object} data_request - the optimize request
     * @param {Object} data_response - the optimize response
     * @param {Object} data_controls - the controls payload
     * @param {Object|null} priceInfo - price_info.json
     * @param {string} [resolution="hour"] - "hour" or "slot"
     * @returns {Array<Object>} rows, see the map below
     */
    static buildRows(data_request, data_response, data_controls, priceInfo = null, resolution = "hour") {
        const result = data_response["result"];
        const timeFrameBase = data_controls["used_time_frame_base"];
        const serverTime = new Date(data_response["timestamp"]);
        const slot = Slots.payloadSlot(data_response, timeFrameBase, serverTime);
        const perHour = Slots.slotsPerHour(timeFrameBase);
        const perRow = resolution === "slot" ? 1 : perHour;
        const firstRow = Math.floor(slot / perRow);
        const evoptInCharge = ChartManager.horizonStartsNow(data_controls);

        const maxChargeW = ChartManager.maxChargePowerW(data_request);
        const acChargeWh = data_response["ac_charge"].map(value => value * maxChargeW);
        // Battery feed-in, same convention as ac_charge (slot energy against an hour
        // at the battery's limit); absent from EOS-server responses.
        const dischargeToGridWh = (data_response["discharge_to_grid"] || [])
            .map(value => value * maxChargeW);

        const fold = (series, start, reduce) => (perRow > 1
            ? Slots.foldToHours(series, start, timeFrameBase, reduce)
            : series);
        // Flags become 0/1 at 15-minute resolution; hourly data is used as it is.
        const flags = series => (perHour > 1
            ? (perRow > 1 ? fold(series, 0, Slots.ANY) : series.map(value => Slots.ANY([value])))
            : series);

        const price = fold(result["Electricity_price"], slot, Slots.MEAN);
        const soc = fold(result["akku_soc_pro_stunde"], slot, Slots.MEAN);
        const expense = fold(result["Kosten_Euro_pro_Stunde"], slot, Slots.SUM);
        const income = fold(result["Einnahmen_Euro_pro_Stunde"], slot, Slots.SUM);
        const acCharge = fold(acChargeWh, 0, Slots.SUM);
        const dischargeToGrid = fold(dischargeToGridWh, 0, Slots.SUM);
        const dischargeAllowed = flags(data_response["discharge_allowed"]);
        const dcCharge = flags(data_response["dc_charge"] || []);

        const forecastRow = priceInfo && priceInfo.forecast_start_index !== null
            ? Slots.offsetFrom(priceInfo.forecast_start_index, slot, perRow)
            : null;

        return price.slice(0, 24 * perHour / perRow).map((value, index) => {
            const row = firstRow + index;
            const start = evoptInCharge && index === 0
                ? serverTime
                : Slots.slotStartTime(data_response, row * perRow, timeFrameBase);
            return {
                label: Slots.hhmm(start),
                // Whether the row begins a clock hour - the 15-minute table rules those.
                startsHour: (row * perRow) % perHour === 0,
                // What a manual override's end time is compared against.
                at: new Date(serverTime.getTime() + index * perRow * timeFrameBase * 1000),
                mode: acCharge[row]
                    ? 0
                    : (dischargeToGrid[row] > 0
                        ? MODE_DISCHARGE_TO_GRID
                        : (dischargeAllowed[row] === 1 ? 2 : 1)),
                acChargeWh: acCharge[row],
                dischargeToGridWh: dischargeToGrid[row] || 0,
                pvCharge: dcCharge.length > row && dcCharge[row] > 0,
                price: value,
                isForecast: forecastRow !== null && index >= forecastRow,
                expense: Number(expense[index]),
                income: Number(income[index]),
                soc: Number(soc[index]),
            };
        });
    }

    /**
     * Show schedule for next 24 hours
     */
    showSchedule(data_request, data_response, data_controls, priceInfo = null) {
        const states = data_controls["current_states"];
        const resolution = data_controls["used_time_frame_base"] === 900
            ? ViewResolution.get("schedule")
            : "hour";
        const rows = ScheduleManager.buildRows(
            data_request, data_response, data_controls, priceInfo, resolution
        );
        this.render(rows, {
            inverterMode: states["inverter_mode_num"],
            overrideActive: states["override_active"],
            overrideEnd: states["override_end_time"],
            pvChargeControl: states["pv_battery_charge_control_enabled"] || false,
        }, resolution);
    }

    /**
     * Draw the rows into #discharge_scheduler.
     *
     * @param {Array<Object>} rows - from buildRows
     * @param {Object} state - the inverter's live state
     * @param {string} [resolution="hour"] - what the rows are: "hour" or "slot"
     */
    render(rows, state, resolution = "hour") {
        document.getElementById('schedule_currency_symbol').innerText = localization.currency_symbol;
        document.getElementById('price_minor_unit_label').innerText = `${localization.currency_minor_unit}/kWh`;
        document.querySelector('#discharge_scheduler .table-header .table-cell[title]').setAttribute(
            'title',
            `Shows your cost (Pay) and income (Earn) for this time slot. Format: Pay / Earn in ${localization.currency_symbol}.`
        );

        const tableBody = document.querySelector("#discharge_scheduler .table-body");
        // The table is rebuilt every poll; keep the reader where they scrolled to.
        const scroller = tableBody.closest('.content');
        const scrollTop = scroller ? scroller.scrollTop : 0;
        tableBody.innerHTML = '';

        let socBefore = null;

        rows.forEach((entry, index) => {
            // Hourly rows: a gap after every fourth. Quarter-hour rows: one before each
            // clock hour.
            const gap = resolution === "slot"
                ? index > 0 && entry.startsHour
                : (index + 1) % 4 === 0;
            if (gap) {
                const ruled = document.createElement('div');
                ruled.className = 'table-row';
                ruled.style.borderBottom = "1px solid #707070";
                ruled.style.height = "5px";
                tableBody.appendChild(ruled);
                const spacer = document.createElement('div');
                spacer.className = 'table-row';
                spacer.style.height = "5px";
                tableBody.appendChild(spacer);
            }

            const row = document.createElement('div');
            row.className = 'table-row';

            const cell1 = document.createElement('div');
            cell1.className = 'table-cell';
            cell1.innerHTML = entry.label;
            cell1.style.textAlign = "right";
            row.appendChild(cell1);

            const cell2 = document.createElement('div');
            cell2.className = 'table-cell';
            const buttonDiv = document.createElement('div');
            buttonDiv.style.border = "1px solid #ccc";
            buttonDiv.style.borderRadius = "5px";
            buttonDiv.style.borderColor = "darkgray";
            buttonDiv.style.width = "50px";
            buttonDiv.style.display = "inline-block";
            buttonDiv.style.textAlign = "center";

            const icon = mode => "<i class='fa-solid " + EOS_CONNECT_ICONS[mode].icon + "'></i>";
            if (index === 0 && state.inverterMode >= 3 && state.inverterMode <= 6) {
                // EOS Connect overrides the plan for the e-car (EVCC) in the first row.
                buttonDiv.style.color = EOS_CONNECT_ICONS[state.inverterMode].color;
                const planned = EVCC_MODE_PLANNED_ICON[state.inverterMode];
                if (planned !== undefined) {
                    buttonDiv.innerHTML = " " + icon(state.inverterMode) + " " + icon(planned) + " ";
                }
            } else if (state.overrideActive && (state.overrideEnd - (entry.at.getTime() / 1000)) > -(45 * 60)) {
                buttonDiv.style.color = EOS_CONNECT_ICONS[state.inverterMode].color;
                buttonDiv.innerHTML = "<i style='color:orange;' class='fa-solid fa-triangle-exclamation'></i> " + icon(state.inverterMode);
            } else {
                buttonDiv.style.color = EOS_CONNECT_ICONS[entry.mode].color;
                buttonDiv.innerHTML += icon(entry.mode);
                if (entry.acChargeWh) {
                    buttonDiv.innerHTML += " <span style='font-size: xx-small;'>" + (entry.acChargeWh / 1000).toFixed(1) + " kWh</span>";
                    buttonDiv.style.padding = "0 10px";
                    buttonDiv.style.width = "";
                } else if (entry.mode === MODE_DISCHARGE_TO_GRID) {
                    buttonDiv.innerHTML += " <span style='font-size: xx-small;'>" + (entry.dischargeToGridWh / 1000).toFixed(1) + " kWh</span>";
                    buttonDiv.style.padding = "0 10px";
                    buttonDiv.style.width = "";
                } else if (state.pvChargeControl) {
                    buttonDiv.innerHTML += entry.pvCharge
                        ? " <i class='fa-solid fa-solar-panel' title='PV may charge the battery' style='font-size:xx-small; color:#FFA500;'></i>"
                        : " <i class='fa-solid fa-solar-panel' title='PV goes to the grid, not the battery' style='font-size:xx-small; opacity:0.2;'></i>";
                }
            }
            cell2.appendChild(buttonDiv);
            cell2.style.textAlign = "center";
            row.appendChild(cell2);

            const cell3 = document.createElement('div');
            cell3.className = 'table-cell';
            cell3.innerHTML = (entry.price * 100000).toFixed(1);
            cell3.style.textAlign = "center";
            if (entry.isForecast) {
                cell3.style.color = 'rgba(131, 131, 131, 1)';
            }
            row.appendChild(cell3);

            const dim = value => (value >= 0.005 ? 'lightgray' : 'rgba(131, 131, 131, 1)');
            const cell4 = document.createElement('div');
            cell4.className = 'table-cell';
            cell4.innerHTML = `<span style="color: ${dim(entry.expense)}">${entry.expense.toFixed(2)}</span> / ` +
                `<span style="color: ${dim(entry.income)}">${entry.income.toFixed(2)}</span>`;
            cell4.style.textAlign = "center";
            row.appendChild(cell4);

            // SOC: brighter while it falls, darker while it rises.
            const socColor = socBefore === null ? 'lightgray'
                : entry.soc > socBefore ? 'darkgrey'
                : entry.soc < socBefore ? 'white' : 'lightgray';
            socBefore = entry.soc;
            const cell5 = document.createElement('div');
            cell5.className = 'table-cell';
            cell5.innerHTML = '<span style="color: ' + socColor + '">' + entry.soc.toFixed(1) + '</span>';
            cell5.style.textAlign = "center";
            row.appendChild(cell5);

            tableBody.appendChild(row);
        });

        if (scroller) {
            scroller.scrollTop = scrollTop;
        }
    }
}

// Legacy compatibility function
function showSchedule(data_request, data_response, data_controls, priceInfo = null) {
    if (scheduleManager) {
        scheduleManager.showSchedule(data_request, data_response, data_controls, priceInfo);
    }
}
