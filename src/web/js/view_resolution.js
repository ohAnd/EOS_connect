/**
 * The "15 min | 1 h" switches on the chart and the schedule (#374).
 *
 * Each view keeps its own choice in the browser, so the chart can show the hourly
 * picture while the schedule shows every quarter-hour. The switches only appear when
 * the optimizer runs on 15-minute slots: at hourly slots there is nothing finer to
 * show. Without a stored choice each view shows what it always has - the chart every
 * slot, the schedule one row per hour.
 *
 * Markup: <span class="view-resolution" data-view="chart|schedule"> with one
 * <button data-resolution="slot|hour"> per choice.
 */

class ViewResolution {
    /**
     * @param {string} view - "chart" or "schedule"
     * @returns {string} "slot" or "hour"
     */
    static get(view) {
        try {
            const stored = localStorage.getItem(ViewResolution.STORAGE_PREFIX + view);
            if (stored === "slot" || stored === "hour") {
                return stored;
            }
        } catch (e) {
            // Storage blocked (private window, site data off): use the default.
        }
        return ViewResolution.DEFAULTS[view] || "slot";
    }

    /**
     * @param {string} view - "chart" or "schedule"
     * @param {string} resolution - "slot" or "hour"
     */
    static set(view, resolution) {
        try {
            localStorage.setItem(ViewResolution.STORAGE_PREFIX + view, resolution);
        } catch (e) {
            // Not remembered past this page load; the view still switches.
        }
    }

    /**
     * Show the switches only at 15-minute slots and mark each view's choice.
     *
     * @param {number} timeFrameBase - the optimizer's slot width in seconds
     */
    static sync(timeFrameBase) {
        document.querySelectorAll(".view-resolution").forEach(group => {
            group.hidden = timeFrameBase !== 900;
            const chosen = ViewResolution.get(group.dataset.view);
            group.querySelectorAll("button[data-resolution]").forEach(button => {
                const active = button.dataset.resolution === chosen;
                button.classList.toggle("active", active);
                button.setAttribute("aria-pressed", active ? "true" : "false");
            });
        });
    }

    /**
     * What a click on `button` switches to.
     *
     * Normally the button's own resolution. On a phone the switch shows only the
     * active button, as one badge; a tap there switches to the other resolution.
     *
     * @param {Element} group - the .view-resolution element
     * @param {Element} button - the clicked button
     * @returns {string} "slot" or "hour"
     */
    static target(group, button) {
        const others = [...group.querySelectorAll("button[data-resolution]")]
            .filter(other => other !== button);
        const onlyOneShown = others.every(other => getComputedStyle(other).display === "none");
        if (onlyOneShown && others.length) {
            return others[0].dataset.resolution;
        }
        return button.dataset.resolution;
    }

    /**
     * Wire the buttons. `onChange(view)` redraws that view straight away rather than
     * on the next poll.
     *
     * @param {function(string): void} onChange
     */
    static bind(onChange) {
        document.querySelectorAll(".view-resolution").forEach(group => {
            group.querySelectorAll("button[data-resolution]").forEach(button => {
                button.addEventListener("click", () => {
                    ViewResolution.set(group.dataset.view, ViewResolution.target(group, button));
                    onChange(group.dataset.view);
                });
            });
        });
    }
}

ViewResolution.STORAGE_PREFIX = "eos_view_res_";
ViewResolution.DEFAULTS = { chart: "slot", schedule: "hour" };
