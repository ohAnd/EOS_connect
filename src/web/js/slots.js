/**
 * Time slots for EOS Connect's dashboard.
 *
 * The backend plans on a grid of slots that starts at the server's local midnight
 * ("anchor") and is 900 or 3600 seconds wide ("time_frame_base"). Two layouts arrive
 * in the browser:
 *
 *   - midnight-anchored: the request's `ems` series and the response's control arrays
 *     (`ac_charge`, `dc_charge`, `discharge_allowed`), two days long;
 *   - current-slot-anchored: the response's `result` series, which start at the slot
 *     the optimization ran in.
 *
 * Every view that lines the two up - the chart, the schedule, the battery and
 * statistics tiles - goes through here. Each of the slot bugs so far (#329, #362,
 * #374) came from a view doing the arithmetic itself, slightly differently.
 */

class Slots {
    /**
     * @param {number} timeFrameBase - slot width in seconds (900 or 3600)
     * @returns {number} slots in one clock hour, at least 1
     */
    static slotsPerHour(timeFrameBase) {
        return Math.max(1, Math.round(3600 / (Number(timeFrameBase) || 3600)));
    }

    /**
     * @param {number} timeFrameBase - slot width in seconds (900 or 3600)
     * @returns {number} slots in one (non-DST) day
     */
    static slotsPerDay(timeFrameBase) {
        return 24 * Slots.slotsPerHour(timeFrameBase);
    }

    /**
     * Move a 48-hour, midnight-based series onto the chart's x-axis.
     *
     * The chart shows the horizon starting *now*, which is the stored array rotated by
     * the current slot and cut to the length of the solved result. The hourly branch is
     * not a plain rotation - it appends tomorrow again - so anything that has to line up
     * with the Load bar has to come through here rather than repeat the expression.
     *
     * @param {Array<number>} series - 192 (quarter-hourly) or 48 (hourly) values
     * @param {number} slot - Current slot index at the running resolution
     * @param {number} length - Slots the chart is drawing
     * @param {number} timeFrameBase - 900 or 3600
     * @returns {Array<number>} Values aligned to the chart's x-axis
     */
    static alignToAxis(series, slot, length, timeFrameBase) {
        const values = series || [];
        if (!values.length) {
            return [];
        }
        return timeFrameBase === 900
            ? values.slice(slot).concat(values.slice(0, slot)).slice(0, length)
            : values.slice(slot).concat(values.slice(24, 48)).slice(0, length);
    }

    /**
     * The absolute slot a backend payload was produced in.
     *
     * The backend publishes it as "current_slot" next to "anchor" (the local
     * midnight its forecast grid counts from): the controls payload carries
     * the live slot, the optimize response the slot of its run. Deriving a
     * slot from getHours() instead runs in the BROWSER's zone and sits one
     * slot off against the midnight-anchored arrays for ~21 hours after each
     * DST transition - getHours() is for labels only, never for indexing a
     * series. The fallback keeps a stale payload without the field rendering
     * the way it used to.
     *
     * @param {Object} payload - data_controls or the optimize response
     * @param {number} timeFrameBase - 900 or 3600
     * @param {Date} [fallbackTime] - time for the legacy wall-clock derivation
     * @returns {number} slot index at the running resolution
     */
    static payloadSlot(payload, timeFrameBase, fallbackTime) {
        const slot = payload ? payload["current_slot"] : undefined;
        if (Number.isInteger(slot)) {
            return slot;
        }
        const time = fallbackTime || new Date();
        return timeFrameBase === 900
            ? time.getHours() * 4 + Math.floor(time.getMinutes() / 15)
            : time.getHours();
    }

    /**
     * When a slot starts, as a Date for user-local display.
     *
     * Uses the payload's "anchor" so the name survives a DST day (slot 16 on
     * the 25-hour day starts at 15:00); without it, falls back to the
     * browser's midnight, which matches the old naming on ordinary days.
     *
     * @param {Object} payload - any payload carrying "anchor"
     * @param {number} slot - slot index at the running resolution
     * @param {number} timeFrameBase - 900 or 3600
     * @returns {Date} start of the slot
     */
    static slotStartTime(payload, slot, timeFrameBase) {
        const anchorMs = payload ? Date.parse(payload["anchor"]) : NaN;
        if (!Number.isNaN(anchorMs)) {
            return new Date(anchorMs + slot * timeFrameBase * 1000);
        }
        const midnight = new Date();
        midnight.setHours(0, 0, 0, 0);
        return new Date(midnight.getTime() + slot * timeFrameBase * 1000);
    }

    /**
     * @param {Date} date
     * @returns {string} "HH:MM" in the browser's zone
     */
    static hhmm(date) {
        return date.getHours().toString().padStart(2, '0') + ":" +
            date.getMinutes().toString().padStart(2, '0');
    }

    /**
     * Fold a series into clock hours.
     *
     * `startSlot` is the absolute slot of `series[0]`: 0 for a midnight-anchored
     * array, the response's slot for a `result` array. A series that starts in the
     * middle of an hour gets a short first bucket with only the slots left in it, so
     * bucket `h` of a midnight array is always clock hour `h`. That distinction is
     * what #374 got wrong. Hourly data is returned as it is.
     *
     * @param {Array<number>} series - one value per slot
     * @param {number} startSlot - absolute slot of series[0]
     * @param {number} timeFrameBase - 900 or 3600
     * @param {function(Array<number>): number} reduce - aggregates one hour's slots
     * @returns {Array<number>} one value per (possibly partial) hour
     */
    static foldToHours(series, startSlot, timeFrameBase, reduce) {
        const values = series || [];
        const perHour = Slots.slotsPerHour(timeFrameBase);
        if (perHour === 1) {
            return values.slice();
        }
        const hours = [];
        let i = 0;
        const leftInFirstHour = perHour - (startSlot % perHour);
        if (leftInFirstHour < perHour && values.length >= leftInFirstHour) {
            hours.push(reduce(values.slice(0, leftInFirstHour)));
            i = leftInFirstHour;
        }
        for (; i < values.length; i += perHour) {
            hours.push(reduce(values.slice(i, i + perHour)));
        }
        return hours;
    }

    /**
     * Where an absolute slot from midnight lands in a series that starts at
     * `startSlot`, counted in steps of `slotsPerStep` (1 = slots, 4 = hours at 15 min).
     * Never negative: a slot already behind the series maps to its first entry.
     *
     * @param {number} absoluteSlot - e.g. price_info.forecast_start_index
     * @param {number} startSlot - absolute slot of the series' first entry
     * @param {number} [slotsPerStep=1]
     * @returns {number} index into the series
     */
    static offsetFrom(absoluteSlot, startSlot, slotsPerStep = 1) {
        return Math.max(
            0,
            Math.floor(absoluteSlot / slotsPerStep) - Math.floor(startSlot / slotsPerStep)
        );
    }
}

/** Reducers for Slots.foldToHours. */
Slots.SUM = values => values.reduce((a, b) => a + b, 0);
Slots.MEAN = values => Slots.SUM(values) / values.length;
Slots.ANY = values => (Slots.MEAN(values) > 0 ? 1 : 0);
