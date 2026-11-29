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
     * The table's rows: one per clock hour, the next 24 hours.
     *
     * Pure: no DOM, no globals. At 15-minute resolution the slots are folded into
     * clock hours. The `result` arrays start at the response's slot and the control
     * arrays (`ac_charge`, `discharge_allowed`, `dc_charge`) at midnight, so each is
     * folded from its own start (#374) and the control arrays are indexed from the
     * response's hour.
     *
     * @param {Object} data_request - the optimize request
     * @param {Object} data_response - the optimize response
     * @param {Object} data_controls - the controls payload
     * @param {Object|null} priceInfo - price_info.json
     * @returns {Array<Object>} rows, see the map below
     */
    static buildRows(data_request, data_response, data_controls, priceInfo = null) {
        const result = data_response["result"];
        const timeFrameBase = data_controls["used_time_frame_base"];
        const serverTime = new Date(data_response["timestamp"]);
        const slot = Slots.payloadSlot(data_response, timeFrameBase, serverTime);
        const perHour = Slots.slotsPerHour(timeFrameBase);
        const firstHour = Math.floor(slot / perHour);
        const evoptInCharge = data_controls["used_optimization_source"] === "evopt";

        const maxChargeW = ChartManager.maxChargePowerW(data_request);
        const acChargeWh = data_response["ac_charge"].map(value => value * maxChargeW);

        const fromSlot = (series, reduce) =>
            Slots.foldToHours(series, slot, timeFrameBase, reduce);
        const fromMidnight = (series, reduce) =>
            Slots.foldToHours(series, 0, timeFrameBase, reduce);
        // Hourly data is used as it is - the flags are not normalised to 0/1 there.
        const flags = series => (perHour > 1 ? fromMidnight(series, Slots.ANY) : series);

        const price = fromSlot(result["Electricity_price"], Slots.MEAN);
        const soc = fromSlot(result["akku_soc_pro_stunde"], Slots.MEAN);
        const expense = fromSlot(result["Kosten_Euro_pro_Stunde"], Slots.SUM);
        const income = fromSlot(result["Einnahmen_Euro_pro_Stunde"], Slots.SUM);
        const acCharge = fromMidnight(acChargeWh, Slots.SUM);
        const dischargeAllowed = flags(data_response["discharge_allowed"]);
        const dcCharge = flags(data_response["dc_charge"] || []);

        const forecastRow = priceInfo && priceInfo.forecast_start_index !== null
            ? Slots.offsetFrom(priceInfo.forecast_start_index, slot, perHour)
            : null;

        return price.slice(0, 24).map((value, index) => {
            const hour = firstHour + index;
            const start = evoptInCharge && index === 0
                ? serverTime
                : Slots.slotStartTime(data_response, hour * perHour, timeFrameBase);
            return {
                label: Slots.hhmm(start),
                // What a manual override's end time is compared against.
                at: new Date(serverTime.getTime() + index * 3600 * 1000),
                mode: acCharge[hour] ? 0 : (dischargeAllowed[hour] === 1 ? 2 : 1),
                acChargeWh: acCharge[hour],
                pvCharge: dcCharge.length > hour && dcCharge[hour] > 0,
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
        this.render(ScheduleManager.buildRows(data_request, data_response, data_controls, priceInfo), {
            inverterMode: states["inverter_mode_num"],
            overrideActive: states["override_active"],
            overrideEnd: states["override_end_time"],
            pvChargeControl: states["pv_battery_charge_control_enabled"] || false,
        });
    }

    /**
     * Draw the rows into #discharge_scheduler.
     *
     * @param {Array<Object>} rows - from buildRows
     * @param {Object} state - the inverter's live state
     */
    render(rows, state) {
        document.getElementById('schedule_currency_symbol').innerText = localization.currency_symbol;
        document.getElementById('price_minor_unit_label').innerText = `${localization.currency_minor_unit}/kWh`;
        document.querySelector('#discharge_scheduler .table-header .table-cell[title]').setAttribute(
            'title',
            `Shows your cost (Pay) and income (Earn) for this time slot. Format: Pay / Earn in ${localization.currency_symbol}.`
        );

        const tableBody = document.querySelector("#discharge_scheduler .table-body");
        tableBody.innerHTML = '';

        let socBefore = null;

        rows.forEach((entry, index) => {
            // A gap after every fourth row.
            if ((index + 1) % 4 === 0) {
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
            if (index === 0 && state.inverterMode > 2) {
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
                } else if (state.pvChargeControl) {
                    buttonDiv.innerHTML += entry.pvCharge
                        ? " <i class='fa-solid fa-solar-panel' title='PV charging battery' style='font-size:xx-small; color:#FFA500;'></i>"
                        : " <i class='fa-solid fa-solar-panel' title='No PV charging planned' style='font-size:xx-small; opacity:0.2;'></i>";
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
    }
}

// Legacy compatibility function
function showSchedule(data_request, data_response, data_controls, priceInfo = null) {
    if (scheduleManager) {
        scheduleManager.showSchedule(data_request, data_response, data_controls, priceInfo);
    }
}
