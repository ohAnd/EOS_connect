/**
 * Load profiles: switch a named profile on for a day, and edit the profiles.
 *
 * A profile is twelve blocks of two hours, each an extra average power in W. The
 * backend adds it to the household load forecast of the days it is switched on for
 * (POST controls/load_profile) and stores edited profiles as the load.profiles
 * setting (POST controls/load_profiles). Its state arrives with the controls as
 * data_controls.load_profiles, including the forecast it is added to as average W
 * per block (typical.today / typical.tomorrow).
 */

const LOAD_PROFILE_STANDARD = 'Standard';
const LOAD_PROFILE_BLOCKS = 12;
const LOAD_PROFILE_SLIDER_MAX = 3000;
// The neutral greys of the override menu; teal belongs to the Load bar in the chart.
const LOAD_PROFILE_COLOR = 'lightgray';
const LOAD_PROFILE_SELECTED = 'rgba(211, 211, 211, 0.2)';

class LoadProfilesManager {
    constructor() {
        this.state = null;
        this.start = 'tomorrow';
        this.days = 1;
        this.editIndex = null;
        this.draft = null;
        this.scale = null;
    }

    static escape(text) {
        return String(text).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
    }

    current() {
        const fromControls = typeof data_controls !== 'undefined' && data_controls?.load_profiles;
        return this.state || fromControls || { profiles: [], max_profiles: 8, max_days: 7 };
    }

    /** Keeps the state that arrives with the controls, for an overlay opened later. */
    updateStatus(state) {
        if (state) {
            this.state = state;
        }
    }

    open() {
        this.editIndex = null;
        showFullScreenOverlay(
            `<i class="fas fa-house-signal" style="margin-right: 10px; color: ${LOAD_PROFILE_COLOR};"></i>Load Profile`,
            '<div id="load_profile_panel"></div>'
        );
        this.render();
    }

    render() {
        const panel = document.getElementById('load_profile_panel');
        if (panel) {
            panel.innerHTML = this.editIndex === null ? this.chooserHtml() : this.editorHtml();
        }
    }

    // ------------------------------------------------------------------
    // Choosing
    // ------------------------------------------------------------------

    static toggleStyle(active) {
        return `padding: 10px 18px; font-size: 1em; min-width: 110px; color: white; `
            + `border: 2px solid ${active ? LOAD_PROFILE_COLOR : '#666'}; border-radius: 10px; cursor: pointer; `
            + `background-color: ${active ? LOAD_PROFILE_SELECTED : 'rgba(58, 58, 58, 0.8)'};`;
    }

    /** When a profile adds load, as "08–18", and how much over the day. */
    static summary(blocks) {
        const hours = [];
        let from = null;
        blocks.forEach((watt, index) => {
            if (watt > 0 && from === null) {
                from = index;
            }
            if ((watt <= 0 || index === blocks.length - 1) && from !== null) {
                const to = watt > 0 ? index + 1 : index;
                hours.push(`${String(from * 2).padStart(2, '0')}–${String(to * 2).padStart(2, '0')}`);
                from = null;
            }
        });
        const kwh = blocks.reduce((sum, watt) => sum + watt, 0) * 2 / 1000;
        return hours.length ? `${hours.join(', ')} · +${kwh.toFixed(1)} kWh` : 'adds nothing';
    }

    chooserHtml() {
        const state = this.current();
        const active = (this.start === 'today' ? state.today : state.tomorrow) || null;
        const dayOptions = Array.from({ length: state.max_days || 7 }, (_, i) => i + 1)
            .map(n => `<option value="${n}" ${n === this.days ? 'selected' : ''}>${n === 1 ? 'that day only' : `${n} days from then`}</option>`)
            .join('');
        const choices = [{ name: LOAD_PROFILE_STANDARD, blocks: null }, ...(state.profiles || [])]
            .map((profile, index) => {
                const isActive = profile.blocks ? profile.name === active : !active;
                const id = profile.blocks ? `load_profile_pick_${index - 1}` : 'load_profile_pick_standard';
                const hint = profile.blocks ? LoadProfilesManager.summary(profile.blocks) : 'learned forecast only';
                return `
                    <button id="${id}" data-name="${LoadProfilesManager.escape(profile.name)}"
                        onclick="loadProfilesManager.choose(this.dataset.name)"
                        style="${LoadProfilesManager.toggleStyle(isActive)} min-width: 170px; text-align: left;">
                        <div style="font-weight: bold;">${LoadProfilesManager.escape(profile.name)}</div>
                        <div style="font-size: 0.8em; color: #aaa;">${hint}</div>
                    </button>`;
            }).join('');
        return `
            <div style="display: flex; justify-content: center; gap: 12px; flex-wrap: wrap; margin-bottom: 10px;">
                <button id="load_profile_start_today" onclick="loadProfilesManager.setStart('today')"
                    style="${LoadProfilesManager.toggleStyle(this.start === 'today')}">Today</button>
                <button id="load_profile_start_tomorrow" onclick="loadProfilesManager.setStart('tomorrow')"
                    style="${LoadProfilesManager.toggleStyle(this.start === 'tomorrow')}">Tomorrow</button>
                <select id="load_profile_days" onchange="loadProfilesManager.days = Number(this.value)"
                    style="padding: 8px; border-radius: 8px; background: #333; color: #ddd; border: 1px solid #666;">
                    ${dayOptions}
                </select>
            </div>
            <div id="load_profile_active" style="text-align: center; font-size: 0.9em; color: #888; margin-bottom: 18px;">
                ${this.start === 'today' ? 'Today' : 'Tomorrow'}: ${LoadProfilesManager.escape(active || LOAD_PROFILE_STANDARD)}
            </div>
            <div class="lp-choices">${choices}</div>
            <div style="font-size: 0.85em; color: #888; margin: 20px 0 15px; text-align: center;">
                A profile adds load at the hours it happens, on top of the learned forecast;
                the optimizer plans the battery and the grid for it. It ends on its own.
            </div>
            <div style="display: flex; justify-content: center;">
                <button id="load_profile_edit" onclick="loadProfilesManager.edit(0)"
                    style="padding: 8px 16px; color: #ccc; border: 1px solid #666; border-radius: 8px; cursor: pointer; background: transparent;">
                    <i class="fas fa-sliders" style="margin-right: 8px;"></i>Edit profiles
                </button>
            </div>`;
    }

    setStart(start) {
        this.start = start;
        this.render();
    }

    async choose(name) {
        const response = await this.post('controls/load_profile',
            { profile: name, start: this.start, days: this.days });
        if (!response) {
            return;
        }
        const when = this.start === 'today' ? 'today' : 'tomorrow';
        const span = this.days > 1 ? ` and ${this.days - 1} more day${this.days > 2 ? 's' : ''}` : '';
        this.toast(name === LOAD_PROFILE_STANDARD
            ? `Load profile off from ${when}${span}`
            : `Load profile ${name} for ${when}${span}`, 'info');
        if (name !== LOAD_PROFILE_STANDARD && typeof chartManager !== 'undefined') {
            chartManager.revealLoadProfileBand();
        }
        closeFullScreenOverlay(250);
        if (typeof init === 'function') {
            setTimeout(init, 1500);
        }
    }

    // ------------------------------------------------------------------
    // Editing
    // ------------------------------------------------------------------

    edit(index) {
        const profiles = this.current().profiles || [];
        if (index === 'new') {
            this.draft = { name: '', blocks: Array(LOAD_PROFILE_BLOCKS).fill(0) };
            this.editIndex = profiles.length;
        } else if (profiles.length === 0) {
            return this.edit('new');
        } else {
            this.editIndex = Math.min(index, profiles.length - 1);
            const profile = profiles[this.editIndex];
            this.draft = { name: profile.name, blocks: [...profile.blocks] };
        }
        this.render();
    }

    typical() {
        const typical = this.current().typical || {};
        const tomorrow = typical.tomorrow || [];
        return tomorrow.some(value => value !== null && value !== undefined) ? tomorrow : (typical.today || []);
    }

    editorHtml() {
        const state = this.current();
        const profiles = state.profiles || [];
        const typical = this.typical();
        const sliderMax = Math.max(LOAD_PROFILE_SLIDER_MAX, ...this.draft.blocks);
        const typicalMax = Math.max(0, ...typical.map(value => value || 0));
        // One scale for the forecast and the slider, so the thumb starts where the
        // forecast bar ends and the two read as one stacked bar. In percent of the
        // track, which is upright on a wide screen and lying on a phone (style.css).
        const percent = 100 / (typicalMax + sliderMax);
        const tabs = profiles.map((profile, index) => `
            <button id="load_profile_tab_${index}" onclick="loadProfilesManager.edit(${index})"
                style="${LoadProfilesManager.toggleStyle(index === this.editIndex)} min-width: 0;">
                ${LoadProfilesManager.escape(profile.name)}</button>`).join('')
            + (profiles.length < (state.max_profiles || 8) && this.editIndex < profiles.length ? `
            <button id="load_profile_new" onclick="loadProfilesManager.edit('new')"
                style="${LoadProfilesManager.toggleStyle(false)} min-width: 0;">+ New</button>` : '')
            + (this.editIndex >= profiles.length ? `
            <button style="${LoadProfilesManager.toggleStyle(true)} min-width: 0;">New profile</button>` : '');
        const hour = block => String(block * 2).padStart(2, '0');
        const columns = this.draft.blocks.map((watt, block) => `
                <div class="lp-block">
                    <div class="lp-value" id="load_profile_value_${block}">${watt ? `+${watt}` : ''}</div>
                    <div class="lp-track" id="load_profile_track_${block}"
                        style="--base: ${(typical[block] || 0) * percent}%; --bar: ${watt * percent}%; --range: ${sliderMax * percent}%;">
                        <div class="lp-typical" id="load_profile_typical_${block}" title="Forecast: ${typical[block] ?? '–'} W"></div>
                        <div class="lp-bar" id="load_profile_bar_${block}"></div>
                        <input type="range" class="lp-slider" id="load_profile_block_${block}" min="0" max="${sliderMax}" step="50" value="${watt}"
                            oninput="loadProfilesManager.setBlock(${block}, this.value)"
                            aria-label="Extra power ${hour(block)}–${hour(block + 1)} h">
                    </div>
                    <div class="lp-hour">${hour(block)}<span class="lp-hour-end">–${hour(block + 1)}</span></div>
                </div>`).join('');
        return `
            <div class="lp-tabs">${tabs}</div>
            <div style="display: flex; gap: 10px; align-items: center; justify-content: center; margin-bottom: 15px; flex-wrap: wrap;">
                <label for="load_profile_name" style="color: #aaa;">Name</label>
                <input id="load_profile_name" maxlength="32" value="${LoadProfilesManager.escape(this.draft.name)}"
                    oninput="loadProfilesManager.draft.name = this.value"
                    style="padding: 8px; border-radius: 8px; background: #333; color: #ddd; border: 1px solid #666; width: 220px;">
                <span id="load_profile_sum" style="color: ${LOAD_PROFILE_COLOR};">${this.sumText()}</span>
            </div>
            <div class="lp-blocks">${columns}</div>
            <div style="font-size: 0.8em; color: #888; margin: 10px 0 15px; text-align: center;">
                Extra average power per 2 hours, in W, on top of the
                <span style="color: #aaa;">grey forecast</span> for ${(this.current().typical || {}).tomorrow?.some(v => v !== null) ? 'tomorrow' : 'today'}.
            </div>
            <div id="load_profile_error" style="color: #ff6b6b; text-align: center; min-height: 1.2em; margin-bottom: 10px;"></div>
            <div class="lp-actions">
                <button id="load_profile_back" onclick="loadProfilesManager.back()"
                    style="padding: 10px 18px; color: #ccc; border: 1px solid #666; border-radius: 10px; cursor: pointer; background: transparent;">Back</button>
                ${this.editIndex < profiles.length ? `<button id="load_profile_delete" onclick="loadProfilesManager.remove()"
                    style="padding: 10px 18px; color: #ff6b6b; border: 1px solid #ff6b6b; border-radius: 10px; cursor: pointer; background: transparent;">Delete</button>` : ''}
                <button id="load_profile_save" onclick="loadProfilesManager.save()"
                    style="${LoadProfilesManager.toggleStyle(true)}">Save</button>
            </div>`;
    }

    sumText() {
        const kwh = this.draft.blocks.reduce((sum, watt) => sum + watt, 0) * 2 / 1000;
        return `+${kwh.toFixed(1)} kWh per day`;
    }

    setBlock(block, value) {
        const watt = Number(value) || 0;
        this.draft.blocks[block] = watt;
        const track = document.getElementById(`load_profile_track_${block}`);
        const slider = document.getElementById(`load_profile_block_${block}`);
        if (track && slider) {
            const range = parseFloat(track.style.getPropertyValue('--range'));
            track.style.setProperty('--bar', `${watt / Number(slider.max) * range}%`);
        }
        document.getElementById(`load_profile_value_${block}`).textContent = watt ? `+${watt}` : '';
        document.getElementById('load_profile_sum').textContent = this.sumText();
    }

    back() {
        this.editIndex = null;
        this.render();
    }

    /** The profile list with the draft in place, or a reason it cannot be saved. */
    withDraft() {
        const profiles = (this.current().profiles || []).map(p => ({ name: p.name, blocks: [...p.blocks] }));
        const name = this.draft.name.trim();
        if (!name) {
            return 'The profile needs a name.';
        }
        const taken = profiles.some((p, i) => i !== this.editIndex && p.name.toLowerCase() === name.toLowerCase());
        if (taken || name.toLowerCase() === LOAD_PROFILE_STANDARD.toLowerCase()) {
            return `The name ${name} is taken.`;
        }
        profiles[this.editIndex] = { name, blocks: [...this.draft.blocks] };
        return profiles;
    }

    async save() {
        const profiles = this.withDraft();
        if (typeof profiles === 'string') {
            document.getElementById('load_profile_error').textContent = profiles;
            return;
        }
        if (await this.saveProfiles(profiles)) {
            this.toast(`Load profile ${profiles[this.editIndex].name} saved`, 'info');
            this.edit(this.editIndex);
        }
    }

    async remove() {
        const profiles = (this.current().profiles || []).filter((_, i) => i !== this.editIndex);
        const name = this.current().profiles[this.editIndex].name;
        if (await this.saveProfiles(profiles)) {
            this.toast(`Load profile ${name} deleted`, 'info');
            this.edit(Math.max(0, this.editIndex - 1));
        }
    }

    async saveProfiles(profiles) {
        const state = await this.post('controls/load_profiles', { profiles });
        if (!state) {
            return false;
        }
        this.state = { ...state, typical: this.current().typical };
        this.updateStatus(this.state);
        return true;
    }

    // ------------------------------------------------------------------
    // Plumbing
    // ------------------------------------------------------------------

    async post(url, body) {
        try {
            const response = await fetch(url, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body)
            });
            if (!response.ok) {
                throw new Error(`Error ${response.status}`);
            }
            return await response.json();
        } catch (error) {
            console.error('[LoadProfilesManager] Request failed:', error);
            this.toast('Load profile not changed: ' + error.message, 'error');
            return null;
        }
    }

    toast(message, type) {
        if (typeof controlsManager !== 'undefined' && controlsManager) {
            controlsManager.showToast(message, type, type === 'error' ? 4000 : 3000);
        }
    }
}

// eslint-disable-next-line no-var
var loadProfilesManager = new LoadProfilesManager();
