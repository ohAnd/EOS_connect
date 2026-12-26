/**
 * Logging Manager for EOS Connect
 * Handles logging display and management functionality
 * This will be extended later for the new logging feature
 */

class LoggingManager {
    constructor() {
        this.logs = [];
        this.alerts = [];
        this.lastUpdate = null;
        this.autoRefreshInterval = null;
        this.alertsAutoRefreshInterval = null;
        this.notificationInterval = null;
        this.isAutoRefreshEnabled = false;
        this.autoRefreshDelay = 2000; // 2 seconds - much more reasonable
        this.isRefreshing = false; // Prevent overlapping refresh calls
        this.lastLogCount = 0; // Track log count for incremental updates
        this.lastAlertCount = 0; // Track alert count for incremental updates
        this.userHasScrolled = false; // Track if user manually scrolled away from bottom
        this.lastLogIds = new Set(); // Track seen log IDs to prevent duplicates
        this.currentFilter = null; // Track current active filter
        this.filteredLogIds = new Set(); // Track filtered log IDs separately
        this.currentComponentFilters = new Set(); // Track selected components (multi-select)
        this.availableComponents = new Set(); // Track discovered components
        this.currentNotificationStatus = null; // Track current notification status ('error', 'warning', or null)
        this.currentTextFilter = ''; // Track text filter input

        // Initialize predefined components immediately
        this.initializeComponents();

        console.log('[LoggingManager] Initialized');
    }

    /**
     * Initialize logging manager
     */
    init() {
        console.log('[LoggingManager] Manager initialized');

        // Start notification monitoring
        this.startNotificationMonitoring();
    }

    /**
     * Initialize predefined components (static list to prevent dropdown flicker)
     */
    initializeComponents() {
        // Only use predefined components - no dynamic extraction to prevent flicker
        const predefinedComponents = [
            'Main', 'BASE-CTRL', 'BATTERY-IF', 'BATTERY-PRICE', 'EVCC',
            'Inverter', 'InverterV2', 'LOAD-IF', 'MQTT', 'PortInterface',
            'PRICE-IF', 'PV-IF', 'PV-AUTO', 'OPTIMIZATION', 'OPT-EOS', 'OPT-EVopt', 'Config', 'Web'
        ];

        // Clear and add only predefined components
        this.availableComponents.clear();
        predefinedComponents.forEach(comp => this.availableComponents.add(comp));
    }

    /**
     * Check if log matches all active filters (component + text)
     */
    matchesComponentFilter(log) {
        // Check component filter
        if (this.currentComponentFilters.size > 0) {
            const logText = `${log.logger || ''} ${log.message || ''}`;
            const matchesComponent = Array.from(this.currentComponentFilters).some(component => {
                return logText.includes(`[${component}]`) || logText.includes(component);
            });
            if (!matchesComponent) return false;
        }

        // Check text filter
        if (this.currentTextFilter && this.currentTextFilter.trim() !== '') {
            const logText = `${log.logger || ''} ${log.message || ''} ${log.level || ''} ${log.timestamp || ''}`;
            const searchTerm = this.currentTextFilter.toLowerCase();
            if (!logText.toLowerCase().includes(searchTerm)) {
                return false;
            }
        }

        return true; // Matches all active filters
    }

    /**
     * Create component filter dropdown with multi-select capability
     */
    createComponentFilterDropdown(isMobile = false) {
        if (this.availableComponents.size === 0) {
            return '';
        }

        const components = Array.from(this.availableComponents).sort();
        const selectedComponents = Array.from(this.currentComponentFilters);

        // Create display text - shortened for mobile
        let displayText = 'All Components';
        if (selectedComponents.length === 1) {
            displayText = isMobile ? selectedComponents[0].substring(0, 8) + (selectedComponents[0].length > 8 ? '...' : '') : selectedComponents[0];
        } else if (selectedComponents.length > 1) {
            displayText = `${selectedComponents.length} Comp${isMobile ? 's' : 'onents'}`;
        } else if (isMobile) {
            displayText = 'All Comp';
        }

        // Create checkbox options
        const checkboxOptions = components.map(comp => {
            const isChecked = this.currentComponentFilters.has(comp);
            return `
                <label style="display: block; padding: ${isMobile ? '4px 8px' : '6px 12px'}; color: white; cursor: pointer; white-space: nowrap; border-bottom: 1px solid #555; font-size: ${isMobile ? '0.8em' : '1em'};"
                       onmouseover="this.style.backgroundColor='#555'" 
                       onmouseout="this.style.backgroundColor='transparent'">
                    <input type="checkbox" ${isChecked ? 'checked' : ''} 
                           onchange="loggingManager.toggleComponent('${comp}', this.checked)"
                           style="margin-right: ${isMobile ? '6px' : '8px'};">
                    ${comp}
                </label>
            `;
        }).join('');

        const buttonWidth = isMobile ? '120px' : '200px';
        const dropdownWidth = isMobile ? '150px' : '200px';

        return `
            <div style="position: relative; display: inline-block;">
                <button id="component-filter-btn" onclick="loggingManager.toggleComponentDropdown()" 
                        style="padding: ${isMobile ? '3px 6px' : '4px 8px'}; background-color: #444; color: white; border: 1px solid #666; border-radius: 4px; cursor: pointer; min-width: ${buttonWidth}; text-align: left; position: relative; font-size: ${isMobile ? '0.85em' : '1em'};">
                    ${displayText}
                    <span style="float: right;">▼</span>
                </button>
                <div id="component-dropdown" style="display: none; position: absolute; top: 100%; left: 0; min-width: ${dropdownWidth}; background-color: #333; border: 1px solid #666; border-radius: 4px; z-index: 1000; max-height: ${isMobile ? '200px' : '250px'}; overflow-y: auto; box-shadow: 0 4px 8px rgba(0,0,0,0.3);">
                    <label style="display: block; padding: ${isMobile ? '4px 8px' : '6px 12px'}; color: white; cursor: pointer; border-bottom: 2px solid #555; font-weight: bold; background-color: #3a3a3a; font-size: ${isMobile ? '0.8em' : '1em'};"
                           onmouseover="this.style.backgroundColor='#555'" 
                           onmouseout="this.style.backgroundColor='#3a3a3a'">
                        <input type="checkbox" ${selectedComponents.length === 0 ? 'checked' : ''} 
                               onchange="loggingManager.clearAllComponents(this.checked)"
                               style="margin-right: ${isMobile ? '6px' : '8px'};">
                        All Components
                    </label>
                    ${checkboxOptions}
                </div>
            </div>
        `;
    }

    /**
     * Toggle component dropdown visibility
     */
    toggleComponentDropdown() {
        const dropdown = document.getElementById('component-dropdown');
        if (dropdown) {
            const isVisible = dropdown.style.display !== 'none';
            dropdown.style.display = isVisible ? 'none' : 'block';

            // Close dropdown when clicking outside
            if (!isVisible) {
                setTimeout(() => {
                    document.addEventListener('click', this.closeComponentDropdown.bind(this), { once: true });
                }, 100);
            }
        }
    }

    /**
     * Close component dropdown when clicking outside
     */
    closeComponentDropdown(event) {
        const dropdown = document.getElementById('component-dropdown');
        const button = document.getElementById('component-filter-btn');

        if (dropdown && button &&
            !dropdown.contains(event.target) &&
            !button.contains(event.target)) {
            dropdown.style.display = 'none';
        }
    }

    /**
     * Toggle individual component filter
     */
    async toggleComponent(component, isChecked) {
        if (isChecked) {
            this.currentComponentFilters.add(component);
        } else {
            this.currentComponentFilters.delete(component);
        }

        console.log('[LoggingManager] Component filter toggled:', component, isChecked, 'Active filters:', Array.from(this.currentComponentFilters));

        // Update button text
        this.updateComponentButton();

        // Apply filters
        await this.applyAllFilters();
    }

    /**
     * Clear all component filters
     */
    async clearAllComponents(isChecked) {
        if (isChecked) {
            this.currentComponentFilters.clear();

            // Uncheck all component checkboxes
            const dropdown = document.getElementById('component-dropdown');
            if (dropdown) {
                const checkboxes = dropdown.querySelectorAll('input[type="checkbox"]:not(:first-child)');
                checkboxes.forEach(cb => cb.checked = false);
            }

            console.log('[LoggingManager] All component filters cleared');

            // Update button text
            this.updateComponentButton();

            // Apply filters
            await this.applyAllFilters();
        }
    }

    /**
     * Update component button display text
     */
    updateComponentButton() {
        const button = document.getElementById('component-filter-btn');
        if (button) {
            const selectedComponents = Array.from(this.currentComponentFilters);
            let displayText = 'All Components';

            if (selectedComponents.length === 1) {
                displayText = selectedComponents[0];
            } else if (selectedComponents.length > 1) {
                displayText = `${selectedComponents.length} Components`;
            }

            button.innerHTML = `${displayText}<span style="float: right;">▼</span>`;
        }
    }

    /**
     * Apply both level and component filters
     */
    async applyAllFilters() {
        try {
            // Get current level filter
            const levelSelect = document.getElementById('log-level-filter');
            const levelFilter = levelSelect ? (levelSelect.value === '' ? null : levelSelect.value) : null;

            // Store scroll state for both containers and text input state
            const container = document.getElementById('log-entries-container');
            const componentSelect = document.getElementById('component-filter');
            const textInput = document.getElementById('text-filter-input');
            let preservedScrollState = null;
            let componentScrollTop = 0;
            let textInputState = null;

            if (container) {
                const wasAtBottom = Math.abs(container.scrollTop - (container.scrollHeight - container.clientHeight)) < 10;
                preservedScrollState = {
                    wasAtBottom: wasAtBottom,
                    userHasScrolled: this.userHasScrolled,
                    scrollTop: container.scrollTop,
                    scrollHeight: container.scrollHeight
                };
            }

            if (componentSelect && componentSelect.options && componentSelect.selectedIndex >= 0) {
                componentScrollTop = componentSelect.scrollTop || 0;
            }

            // Preserve text input state
            if (textInput) {
                textInputState = {
                    value: textInput.value,
                    selectionStart: textInput.selectionStart,
                    selectionEnd: textInput.selectionEnd,
                    focused: textInput === document.activeElement
                };
            }

            // Fetch logs with level filter
            await this.fetchLogs(levelFilter);

            // Apply client-side filtering (component + text)
            let filteredLogs = this.logs;
            if (this.currentComponentFilters.size > 0 || this.currentTextFilter) {
                filteredLogs = this.logs.filter(log => this.matchesComponentFilter(log));
            }

            // Update display with filtered logs
            this.displayFilteredLogs(filteredLogs, levelFilter, preservedScrollState, componentScrollTop, textInputState);

        } catch (error) {
            console.error('[LoggingManager] Error applying filters:', error);
        }
    }

    /**
     * Display filtered logs with preserved scroll state and text input state
     */
    displayFilteredLogs(filteredLogs, levelFilter, preservedScrollState, componentScrollTop = 0, textInputState = null) {
        const container = document.getElementById('log-entries-container');
        if (!container) return;

        // Create filter description
        const levelText = levelFilter ? ` (${levelFilter} level)` : '';
        const componentText = this.currentComponentFilters.size > 0 ? ` [${Array.from(this.currentComponentFilters).join(', ')}]` : '';
        const textFilterText = this.currentTextFilter ? ` matching "${this.currentTextFilter}"` : '';
        const filterDescription = `${levelText}${componentText}${textFilterText}`;

        // Update content
        if (filteredLogs.length === 0) {
            container.innerHTML = `<div style="text-align: center; color: #888; padding: 20px;">No logs available${filterDescription}</div>`;
        } else {
            const logEntries = filteredLogs.map(log => this.formatLogEntry(log)).join('');
            container.innerHTML = logEntries;
        }

        // Update count display
        const countDisplay = container.parentElement.querySelector('div[style*="color: #888"]');
        if (countDisplay) {
            countDisplay.textContent = `Showing ${filteredLogs.length} log entries${filterDescription}`;
        }

        // Restore scroll position
        setTimeout(() => {
            if (preservedScrollState) {
                if (preservedScrollState.wasAtBottom || !preservedScrollState.userHasScrolled) {
                    container.scrollTop = container.scrollHeight;
                    this.userHasScrolled = false;
                } else {
                    const newHeight = container.scrollHeight;
                    if (newHeight > 0) {
                        const relativePosition = preservedScrollState.scrollTop / preservedScrollState.scrollHeight;
                        container.scrollTop = Math.max(0, newHeight * relativePosition);
                        this.userHasScrolled = preservedScrollState.userHasScrolled;
                    }
                }
            } else {
                container.scrollTop = container.scrollHeight;
                this.userHasScrolled = false;
            }

            this.setupScrollListener(container);

            // Restore text input state
            if (textInputState) {
                const newTextInput = document.getElementById('text-filter-input');
                if (newTextInput) {
                    newTextInput.value = textInputState.value;
                    if (textInputState.focused) {
                        newTextInput.focus();
                        newTextInput.setSelectionRange(textInputState.selectionStart, textInputState.selectionEnd);
                    }
                }
            }
        }, 50);

        // Component dropdown is static now - no need to update it
    }

    /**
     * Update component dropdown with latest components (preserves selections and state)
     */
    updateComponentDropdown() {
        const existingContainer = document.querySelector('#component-filter-btn')?.parentElement;
        if (existingContainer && this.availableComponents.size > 0) {
            // Store current dropdown visibility and scroll state
            const existingDropdown = document.getElementById('component-dropdown');
            const isDropdownVisible = existingDropdown && existingDropdown.style.display !== 'none';
            const dropdownScrollTop = existingDropdown ? existingDropdown.scrollTop : 0;

            const isMobile = window.innerWidth <= 768;
            const newDropdown = this.createComponentFilterDropdown(isMobile);
            const tempDiv = document.createElement('div');
            tempDiv.innerHTML = newDropdown;
            const newContainer = tempDiv.firstElementChild;

            if (newContainer) {
                existingContainer.parentNode.replaceChild(newContainer, existingContainer);

                // Restore dropdown visibility and scroll state if it was open
                if (isDropdownVisible) {
                    const newDropdownElement = document.getElementById('component-dropdown');
                    if (newDropdownElement) {
                        newDropdownElement.style.display = 'block';
                        setTimeout(() => {
                            newDropdownElement.scrollTop = dropdownScrollTop;
                        }, 10);
                    }
                }
            }
        }
    }

    /**
     * Fetch logs from API
     */
    async fetchLogs(level = null, limit = 20000) {
        try {
            let url = 'logs';
            const params = new URLSearchParams();
            if (level) params.append('level', level);
            if (limit) params.append('limit', limit.toString());
            if (params.toString()) url += '?' + params.toString();

            console.log(`[LoggingManager] Fetching from: ${url}`);
            console.log(`[LoggingManager] Level filter: ${level}`);

            const response = await fetch(url);
            if (!response.ok) {
                throw new Error(`HTTP error! status: ${response.status}`);
            }
            const data = await response.json();

            console.log(`[LoggingManager] Received ${data.logs?.length || 0} logs`);
            if (data.logs?.length > 0) {
                const levels = [...new Set(data.logs.map(log => log.level))];
                console.log(`[LoggingManager] Log levels in response: ${levels.join(', ')}`);
            }

            this.logs = data.logs || [];
            this.lastUpdate = new Date();

            return data;
        } catch (error) {
            console.error('[LoggingManager] Error fetching logs:', error);
            throw error;
        }
    }

    /**
     * Fetch alerts from API
     */
    async fetchAlerts() {
        try {
            const response = await fetch('logs/alerts');
            if (!response.ok) {
                throw new Error(`HTTP error! status: ${response.status}`);
            }
            const data = await response.json();
            this.alerts = data.alerts || [];
            return data;
        } catch (error) {
            console.error('[LoggingManager] Error fetching alerts:', error);
            throw error;
        }
    }

    /**
     * Fetch buffer statistics from API
     */
    async fetchStats() {
        try {
            const response = await fetch('logs/stats');
            if (!response.ok) {
                throw new Error(`HTTP error! status: ${response.status}`);
            }
            const data = await response.json();
            return data.buffer_stats || {};
        } catch (error) {
            console.error('[LoggingManager] Error fetching stats:', error);
            throw error;
        }
    }

    /**
     * Clear logs
     */
    async clearLogs() {
        try {
            const response = await fetch('logs/clear', { method: 'POST' });
            if (!response.ok) {
                throw new Error(`HTTP error! status: ${response.status}`);
            }
            const data = await response.json();
            this.logs = [];
            return data;
        } catch (error) {
            console.error('[LoggingManager] Error clearing logs:', error);
            throw error;
        }
    }

    /**
     * Clear alerts
     */
    async clearAlerts() {
        try {
            const response = await fetch('logs/alerts/clear', { method: 'POST' });
            if (!response.ok) {
                throw new Error(`HTTP error! status: ${response.status}`);
            }
            const data = await response.json();
            this.alerts = [];
            return data;
        } catch (error) {
            console.error('[LoggingManager] Error clearing alerts:', error);
            throw error;
        }
    }

    /**
     * Format log entry for display
     */
    formatLogEntry(log) {
        // Create timezone-aware timestamp display
        const logDate = new Date(log.timestamp);
        const timestamp = logDate.toLocaleString();

        // Debug: Log the original timestamp and parsed date for troubleshooting
        if (this.logs.length === 1) { // Only log for first entry to avoid spam
            console.log('[LoggingManager] Timestamp debug - Original:', log.timestamp, 'Parsed:', logDate.toString(), 'Locale:', timestamp);
        }

        const levelColors = {
            'DEBUG': '#6c757d',
            'INFO': '#17a2b8',
            'WARNING': '#ffc107',
            'ERROR': '#dc3545',
            'CRITICAL': '#721c24'
        };
        const color = levelColors[log.level] || '#6c757d';

        log = this.formatLogMessage(log); // Format message for links and highlights

        return `
            <div style="margin-bottom: 8px; padding: 8px; border-left: 3px solid ${color}; background-color: rgba(0,0,0,0.3); border-radius: 4px; font-family: monospace; font-size: 0.85em; text-align: left;">
                <div style="display: flex; justify-content: space-between; margin-bottom: 4px;">
                    <span style="color: ${color}; font-weight: bold;">${log.level}</span>
                    <span style="color: #999; font-size: 0.9em;">${timestamp}</span>
                </div>
                <div style="color: #ddd; text-align: left; word-wrap: break-word; font-size: 1.1em;">${log.message}</div>
                ${log.logger ? `<div style="color: #888; font-size: 0.8em; margin-top: 4px; text-align: left;">[${log.logger}]</div>` : ''}
            </div>
        `;
    }

    /**
     * Format log message to highlight [Main] and convert URLs to clickable links
     */

    formatLogMessage(log) {
        // Highlight [Main] and the whole line if present
        const mainLineRegex = /\[Main\].*/g;
        if (mainLineRegex.test(log.message)) {
            log.message = log.message.replace(mainLineRegex, match =>
                `<span style="color: lightgreen;">${match}</span>`
            );
        }
        const urlRegex = /(https?:\/\/[^\s]+)/g;
        log.message = log.message.replace(urlRegex, '<a href="$1" style="color: darkgray;" target="_blank">$1</a>');
        return log;
    }

    /**
     * Create compact buffer statistics display for header
     */
    createCompactStatsDisplay(stats) {
        if (!stats.main_buffer || !stats.alert_buffer) {
            return '<span style="color: #888; font-size: 0.8em;">Stats unavailable</span>';
        }

        const mainBuffer = stats.main_buffer;
        const alertBuffer = stats.alert_buffer;

        // Color coding for usage levels
        const getUsageColor = (percent) => {
            if (percent < 60) return '#28a745'; // Green
            if (percent < 80) return '#ffc107'; // Yellow
            if (percent < 99) return '#dc3545'; // Red
            return '#007bff'; // Blue

        };

        const mainColor = getUsageColor(mainBuffer.usage_percent);
        const alertColor = getUsageColor(alertBuffer.usage_percent);

        const mainBufferTitle = (mainBuffer.current_size >= 99) ? `Main Buffer: ring buffer full overwriting oldest entry: ${mainBuffer.current_size}/${mainBuffer.max_size} (${mainBuffer.usage_percent}%)` : '';
        const alertBufferTitle = (alertBuffer.current_size >= 99) ? `Alert Buffer: ring buffer full overwriting oldest entry: ${alertBuffer.current_size}/${alertBuffer.max_size} (${alertBuffer.usage_percent}%)` : '';

        return `
            <div id="buffer-stats" style="display: flex; align-items: center; gap: 12px; font-size: 0.8em;">
                <!-- Main Buffer Indicator -->
                <div style="display: flex; align-items: center; gap: 6px;" title="${mainBufferTitle}">
                    <span style="color: #ddd;">Logs:</span>
                    <div style="width: 40px; height: 8px; background-color: #444; border-radius: 4px; overflow: hidden;">
                        <div style="background-color: ${mainColor}; height: 100%; width: ${mainBuffer.usage_percent}%; transition: all 0.3s ease;"></div>
                    </div>
                    <span style="color: ${mainColor}; font-weight: bold; min-width: 35px;">${mainBuffer.usage_percent}%</span>
                </div>
                
                <!-- Alert Buffer Indicator -->
                <div style="display: flex; align-items: center; gap: 6px;" title="${alertBufferTitle}">
                    <span style="color: #ddd;">Alerts:</span>
                    <div style="width: 40px; height: 8px; background-color: #444; border-radius: 4px; overflow: hidden;">
                        <div style="background-color: ${alertColor}; height: 100%; width: ${alertBuffer.usage_percent}%; transition: all 0.3s ease;"></div>
                    </div>
                    <span style="color: ${alertColor}; font-weight: bold; min-width: 35px;">${alertBuffer.usage_percent}%</span>
                </div>
            </div>
        `;
    }

    /**
     * Show logging panel in overlay
     */
    async showLogsPanel(levelFilter = null) {
        try {
            await this.fetchLogs(levelFilter);

            // Fetch stats for compact header display
            const stats = await this.fetchStats();
            const compactStats = this.createCompactStatsDisplay(stats);

            // Responsive header layout
            const isMobile = window.innerWidth <= 768;

            const header = `
                <div style="display: flex; flex-direction: ${isMobile ? 'column' : 'row'}; ${isMobile ? 'gap: 10px;' : 'justify-content: space-between; align-items: center;'}">
                    <div style="display: flex; align-items: center; gap: ${isMobile ? '8px' : '15px'}; padding-right: ${isMobile ? '0' : '15px'}; ${isMobile ? 'flex-wrap: wrap;' : ''}">
                        <i class="fa-solid fa-list-ul" style="color: #cccccc;"></i>
                        <span style="font-size: ${isMobile ? '0.9em' : '1em'}; font-weight: bold;">Logs</span>
                    </div>
                    <div style="display: flex; gap: ${isMobile ? '6px' : '10px'}; font-size: ${isMobile ? '0.75em' : '0.8em'}; align-items: center; ${isMobile ? 'flex-wrap: wrap;' : ''}">
                        <select id="log-level-filter" onchange="console.log('Level changed to:', this.value); loggingManager.filterLogs(this.value)" style="padding: ${isMobile ? '3px 6px' : '4px 8px'}; background-color: #444; color: white; border: 1px solid #666; border-radius: 4px; cursor: pointer; ${isMobile ? 'font-size: 0.85em;' : ''}">
                            <option value="">All Levels</option>
                            <option value="DEBUG" ${levelFilter === 'DEBUG' ? 'selected' : ''}>Debug</option>
                            <option value="INFO" ${levelFilter === 'INFO' ? 'selected' : ''}>Info</option>
                            <option value="WARNING" ${levelFilter === 'WARNING' ? 'selected' : ''}>Warning</option>
                            <option value="ERROR" ${levelFilter === 'ERROR' ? 'selected' : ''}>Error</option>
                            <option value="CRITICAL" ${levelFilter === 'CRITICAL' ? 'selected' : ''}>Critical</option>
                        </select>
                        ${this.createComponentFilterDropdown(isMobile)}
                        <button id="auto-refresh-toggle" onclick="loggingManager.toggleAutoRefresh()" style="padding: ${isMobile ? '3px 6px' : '4px 8px'}; background-color: #666; color: white; border: none; border-radius: 4px; cursor: pointer; ${isMobile ? 'font-size: 0.85em;' : ''}" title="Auto-refresh is ON - Click to pause"><i class="fas fa-pause"></i></button>
                        <button id="refresh-logs-btn" onclick="loggingManager.refreshLogs()" style="padding: ${isMobile ? '3px 6px' : '4px 8px'}; background-color: #666; color: white; border: none; border-radius: 4px; cursor: pointer; ${isMobile ? 'font-size: 0.85em;' : ''}" title="Manual refresh"><i class="fas fa-sync-alt"></i></button>
                        <a id="download-logs-btn" href="logs/download" download style="padding: ${isMobile ? '3px 6px' : '4px 8px'}; background-color: #666; color: white; border: none; border-radius: 4px; cursor: pointer; text-decoration: none; ${isMobile ? 'font-size: 0.85em;' : ''}" title="Download the full log" aria-label="Download the full log"><i class="fas fa-download"></i></a>
                        <button onclick="loggingManager.clearLogsWithConfirm()" style="padding: ${isMobile ? '3px 6px' : '4px 8px'}; background-color: #666; color: white; border: none; border-radius: 4px; cursor: pointer; ${isMobile ? 'font-size: 0.85em;' : ''}" title="Clear all logs"><i class="fas fa-trash"></i></button>
                        ${compactStats}
                    </div>
                </div>
            `;

            let content;
            if (this.logs.length === 0) {
                const filterText = levelFilter ? ` for level "${levelFilter}"` : '';
                content = `<div style="text-align: center; color: #888; padding: 20px;">No logs available${filterText}</div>`;
            } else {
                const logEntries = this.logs.map(log => this.formatLogEntry(log)).join('');
                const filterText = levelFilter ? ` (${levelFilter} level)` : '';
                const componentText = this.currentComponentFilters.size > 0 ? ` [${Array.from(this.currentComponentFilters).join(', ')}]` : '';
                const textFilterText = this.currentTextFilter ? ` matching "${this.currentTextFilter}"` : '';
                const allFiltersText = `${filterText}${componentText}${textFilterText}`;
                content = `
                    <div style="height: calc(100% - 20px); overflow-y: auto; margin-top: 10px; text-align: left; display: flex; flex-direction: column;">
                        <div style="display: flex; align-items: center; gap: 10px; margin-bottom: 10px; flex-shrink: 0; ${isMobile ? 'flex-direction: column; align-items: stretch;' : ''}">
                            <input type="text" id="text-filter-input" placeholder="Filter logs..." value="${this.currentTextFilter}" 
                                   style="padding: ${isMobile ? '6px 8px' : '4px 8px'}; background-color: #444; color: white; border: 1px solid #666; border-radius: 4px; font-size: 0.8em; box-sizing: border-box; ${isMobile ? 'width: 100%;' : 'min-width: 150px; max-width: 200px;'}" 
                                   oninput="loggingManager.filterByText(this.value)" />
                            <div style="color: #888; font-size: 0.85em; ${isMobile ? 'text-align: center;' : ''}">Showing ${this.logs.length} log entries${allFiltersText}</div>

                        </div>
                        <div id="log-entries-container" style="flex: 1; overflow-y: auto;">${logEntries}</div>
                    </div>
                `;
            }

            showFullScreenOverlay(header, content);

            // Reset user scroll tracking for new panel
            this.userHasScrolled = false;

            // Initialize log tracking for incremental updates
            this.initializeLogTracking();

            // Auto-scroll to bottom to show newest entries
            setTimeout(() => {
                const container = document.getElementById('log-entries-container');
                if (container) {
                    container.scrollTop = container.scrollHeight;

                    // Add scroll listener to track user interaction
                    this.setupScrollListener(container);
                }
            }, 100);

            // Start auto-refresh by default
            this.startAutoRefresh();

            // Update button states after DOM is ready
            setTimeout(() => {
                this.updateAutoRefreshButton();
            }, 100);
        } catch (error) {
            showFullScreenOverlay("Logs Error", `<div style="color: #dc3545;">Failed to load logs: ${error.message}</div>`);
        }
    }

    /**
     * Show alerts dashboard with statistics and categorized alerts
     */
    async showAlertsPanel() {
        try {
            await this.fetchAlerts();

            // Generate alert statistics and categorized content
            const alertStats = this.generateAlertStatistics();
            const categorizedAlerts = this.categorizeAlerts();

            categorizedAlerts.errors = categorizedAlerts.errors.map(alert => this.formatLogMessage(alert)); // Format alert messages for links and highlights
            categorizedAlerts.warnings = categorizedAlerts.warnings.map(alert => this.formatLogMessage(alert));

            const header = `
                <div style="display: flex; justify-content: space-between; align-items: center;">
                    <div style="display: flex; align-items: center; gap: 15px;">
                        <i class="fa-solid fa-triangle-exclamation" style="color: #cccccc;"></i>
                        <span>System Alerts</span>
                    </div>
                    <div style="display: flex; padding-left: 10px; font-size: 0.8em; align-items: center;">
                        <button onclick="loggingManager.clearAlertsWithConfirm()" style="padding: 4px 8px; background-color: #666; color: white; border: none; border-radius: 4px; cursor: pointer;" title="Clear all alerts"><i class="fas fa-trash"></i></button>
                    </div>
                </div>
            `;

            const content = `
                <div style="height: calc(100% - 20px); overflow-y: auto; margin-top: 15px; display: flex; flex-direction: column; gap: 20px;">
                    <!-- Alert Statistics Section -->
                    <div style="background-color: rgba(0,0,0,0.3); border-radius: 8px; padding: 20px; border-left: 4px solid #17a2b8;">
                        <h3 style="margin: 0 0 15px 0; color: #17a2b8; font-size: 1.1em;"><i class="fas fa-chart-bar" style="margin-right: 8px;"></i>Alert Statistics</h3>
                        ${alertStats}
                    </div>
                    
                    <!-- Critical/Error Alerts Section -->
                    <div style="background-color: rgba(0,0,0,0.3); border-radius: 8px; padding: 20px; border-left: 4px solid #dc3545;">
                        <h3 style="margin: 0 0 15px 0; color: #dc3545; font-size: 1.1em;"><i class="fas fa-exclamation-triangle" style="margin-right: 8px;"></i>Critical & Error Alerts (${categorizedAlerts.errors.length})</h3>
                        <div id="error-alerts-container" style="max-height: 400px; overflow-y: auto;">
                            ${categorizedAlerts.errors.length > 0 ? categorizedAlerts.errors.map(alert => this.formatAlertEntry(alert)).join('') : '<div style="color: #888; font-style: italic; padding: 10px;">No critical or error alerts</div>'}
                        </div>
                    </div>
                    
                    <!-- Warning Alerts Section -->
                    <div style="background-color: rgba(0,0,0,0.3); border-radius: 8px; padding: 20px; border-left: 4px solid #ffc107;">
                        <h3 style="margin: 0 0 15px 0; color: #ffc107; font-size: 1.1em;"><i class="fas fa-exclamation-circle" style="margin-right: 8px;"></i>Warning Alerts (${categorizedAlerts.warnings.length})</h3>
                        <div id="warning-alerts-container" style="max-height: 400px; overflow-y: auto;">
                            ${categorizedAlerts.warnings.length > 0 ? categorizedAlerts.warnings.map(alert => this.formatAlertEntry(alert)).join('') : '<div style="color: #888; font-style: italic; padding: 10px;">No warning alerts</div>'}
                        </div>
                    </div>
                </div>
            `;

            showFullScreenOverlay(header, content);

            // Auto-scroll to bottom to show newest entries
            setTimeout(() => {
                const container = document.getElementById('alert-entries-container');
                if (container) {
                    container.scrollTop = container.scrollHeight;
                }
            }, 100);

            // Start auto-refresh for alerts (always on)
            this.startAlertsAutoRefresh();
        } catch (error) {
            showFullScreenOverlay("Alerts Error", `<div style="color: #dc3545;">Failed to load alerts: ${error.message}</div>`);
        }
    }

    /**
     * Filter logs by level with smooth transition
     */
    async filterLogs(level) {
        try {
            console.log(`[LoggingManager] filterLogs called with: "${level}"`);
            this.currentFilter = level === '' ? null : level;

            // Apply all filters (level + components)
            await this.applyAllFilters();

        } catch (error) {
            console.error('[LoggingManager] Error filtering logs:', error);
        }
    }

    /**
     * Filter logs by text content with instant response
     */
    async filterByText(searchText) {
        try {
            console.log(`[LoggingManager] filterByText called with: "${searchText}"`);
            this.currentTextFilter = searchText.trim();

            // Apply all filters (level + components + text)
            await this.applyAllFilters();

        } catch (error) {
            console.error('[LoggingManager] Error filtering by text:', error);
        }
    }

    /**
     * Refresh logs and update display (maintains current filter) - INCREMENTAL ONLY
     * This is the public method for manual refresh - blocks when auto-refresh is active
     */
    async refreshLogs() {
        // Don't allow manual refresh when auto-refresh is active
        if (this.isAutoRefreshEnabled) {
            console.log('[LoggingManager] Manual refresh disabled - auto-refresh is active');
            return;
        }

        // Delegate to internal refresh method
        await this._doRefreshLogs();
    }

    /**
     * Internal refresh method used by both manual and auto-refresh
     */
    async _doRefreshLogs() {
        if (this.isRefreshing) {
            console.log('[LoggingManager] Refresh already in progress, skipping...');
            return;
        }

        try {
            this.isRefreshing = true;
            const filterSelect = document.getElementById('log-level-filter');
            const currentFilter = filterSelect ? (filterSelect.value === '' ? null : filterSelect.value) : null;

            // Store current filter for comparison
            this.currentFilter = currentFilter;

            // For filtered views or component filters or text filters, do a combined refresh
            if (currentFilter || this.currentComponentFilters.size > 0 || this.currentTextFilter) {
                console.log(`[LoggingManager] Filters active, doing combined refresh`);
                await this.applyAllFilters();
                return;
            }

            // For unfiltered view, do a full refresh to avoid duplicates/out-of-order logs
            const container = document.getElementById('log-entries-container');
            if (!container) {
                console.log('[LoggingManager] No container found, skipping refresh');
                return;
            }

            // Store current scroll position
            const wasAtBottom = Math.abs(container.scrollTop - (container.scrollHeight - container.clientHeight)) < 10;

            // Fetch new logs
            await this.fetchLogs(null); // Always fetch unfiltered for incremental

            // Sort logs by timestamp ascending
            this.logs.sort((a, b) => new Date(a.timestamp) - new Date(b.timestamp));

            // Replace all log entries in the container
            container.innerHTML = this.logs.map(log => this.formatLogEntry(log)).join('');

            // Update count display
            const countDisplay = container.parentElement.querySelector('div[style*="color: #888"]');
            if (countDisplay) {
                countDisplay.textContent = `Showing ${this.logs.length} log entries`;
            }

            // Smart scroll: only if user was at bottom and hasn't manually scrolled
            if (wasAtBottom && !this.userHasScrolled) {
                setTimeout(() => {
                    container.scrollTop = container.scrollHeight;
                }, 10);
            }

            // Always update stats (lightweight)
            const stats = await this.fetchStats();
            this.updateStatsDisplay(stats);

        } catch (error) {
            console.error('[LoggingManager] Error refreshing logs:', error);
        } finally {
            this.isRefreshing = false;
        }
    }

    /**
     * Refresh logs with active filter (incremental)
     */
    async refreshFilteredLogs(filter) {
        const container = document.getElementById('log-entries-container');
        if (!container) {
            console.log('[LoggingManager] No container found for filtered refresh');
            return;
        }

        // Store current scroll state
        const wasAtBottom = Math.abs(container.scrollTop - (container.scrollHeight - container.clientHeight)) < 10;

        // Fetch filtered logs
        await this.fetchLogs(filter);

        // Find new filtered logs
        const newFilteredLogs = this.logs.filter(log => {
            const logId = `${log.timestamp}_${log.level}_${log.message.substring(0, 50)}`;
            return !this.filteredLogIds.has(logId);
        });

        if (newFilteredLogs.length > 0) {
            console.log(`[LoggingManager] Adding ${newFilteredLogs.length} new filtered entries (${filter})`);

            // Add to tracking
            newFilteredLogs.forEach(log => {
                const logId = `${log.timestamp}_${log.level}_${log.message.substring(0, 50)}`;
                this.filteredLogIds.add(logId);
            });

            // Append new entries
            const newEntriesHtml = newFilteredLogs.map(log => this.formatLogEntry(log)).join('');
            container.insertAdjacentHTML('beforeend', newEntriesHtml);

            // Update count
            const countDisplay = container.parentElement.querySelector('div[style*="color: #888"]');
            if (countDisplay) {
                countDisplay.textContent = `Showing ${this.logs.length} log entries (${filter} level)`;
            }

            // Smart scroll for filtered view too
            if (wasAtBottom && !this.userHasScrolled) {
                setTimeout(() => {
                    container.scrollTop = container.scrollHeight;
                }, 10);
            }
        }

        // Update stats
        const stats = await this.fetchStats();
        this.updateStatsDisplay(stats);
    }

    /**
     * Refresh alerts and update display  
     * This is the public method for manual refresh - blocks when auto-refresh is active
     */
    async refreshAlerts() {
        // Don't allow manual refresh when auto-refresh is active
        if (this.isAutoRefreshEnabled) {
            console.log('[LoggingManager] Manual alerts refresh disabled - auto-refresh is active');
            return;
        }

        // Delegate to internal refresh method
        await this._doRefreshAlerts();
    }

    /**
     * Internal refresh method used by both manual and auto-refresh
     */
    async _doRefreshAlerts() {
        if (this.isRefreshing) {
            console.log('[LoggingManager] Refresh already in progress, skipping...');
            return;
        }

        try {
            this.isRefreshing = true;
            // Just fetch and update content, don't restart auto-refresh
            await this.fetchAlerts();
            this.updateAlertsContent();
        } catch (error) {
            console.error('[LoggingManager] Error refreshing alerts:', error);
        } finally {
            this.isRefreshing = false;
        }
    }

    /**
     * Clear logs with confirmation
     */
    async clearLogsWithConfirm() {
        const confirmed = await confirmDialog({
            title: 'Clear logs',
            message: 'All logs are removed. This cannot be undone.',
            confirmLabel: 'Clear logs',
            confirmIcon: 'fas fa-trash',
            variant: 'danger',
        });
        if (!confirmed) return;
        try {
            await this.clearLogs();
            await this.showLogsPanel(); // Refresh display
        } catch (error) {
            showDialog({
                title: 'Clear logs',
                body: `<p>Failed to clear logs: ${escapeHtml(String(error.message))}</p>`,
                actions: [{ label: 'OK', variant: 'primary' }],
            });
        }
    }

    /**
     * Clear alerts with confirmation
     */
    async clearAlertsWithConfirm() {
        const confirmed = await confirmDialog({
            title: 'Clear alerts',
            message: 'All alerts are removed. This cannot be undone.',
            confirmLabel: 'Clear alerts',
            confirmIcon: 'fas fa-trash',
            variant: 'danger',
        });
        if (!confirmed) return;
        try {
            await this.clearAlerts();
            await this.showAlertsPanel(); // Refresh display
        } catch (error) {
            showDialog({
                title: 'Clear alerts',
                body: `<p>Failed to clear alerts: ${escapeHtml(String(error.message))}</p>`,
                actions: [{ label: 'OK', variant: 'primary' }],
            });
        }
    }

    /**
     * Update filtered content with smooth transition
     */
    async updateFilteredContent(filterValue, preservedScrollState) {
        // Fetch logs with filter
        await this.fetchLogs(filterValue);
        const stats = await this.fetchStats();

        // Get container before updating
        const container = document.getElementById('log-entries-container');
        if (!container) {
            console.log('[LoggingManager] No container found for filter update');
            return;
        }

        // Create new content
        let content;
        if (this.logs.length === 0) {
            const filterText = filterValue ? ` for level "${filterValue}"` : '';
            content = `<div style="text-align: center; color: #888; padding: 20px;">No logs available${filterText}</div>`;
        } else {
            const logEntries = this.logs.map(log => this.formatLogEntry(log)).join('');
            const filterText = filterValue ? ` (${filterValue} level)` : '';
            content = `
                <div style="color: #888; font-size: 0.85em; margin-bottom: 10px; text-align: left; flex-shrink: 0;">Showing ${this.logs.length} log entries${filterText}</div>
                ${logEntries}
            `;
        }

        // Update only the container content, not the entire structure
        const parentDiv = container.parentElement;
        const infoDiv = parentDiv.querySelector('div[style*="color: #888"]');

        // Smoothly replace content
        container.innerHTML = '';
        if (this.logs.length > 0) {
            const logEntries = this.logs.map(log => this.formatLogEntry(log)).join('');
            container.innerHTML = logEntries;

            // Update info text
            const filterText = filterValue ? ` (${filterValue} level)` : '';
            if (infoDiv) {
                infoDiv.textContent = `Showing ${this.logs.length} log entries${filterText}`;
            }
        } else {
            const filterText = filterValue ? ` for level "${filterValue}"` : '';
            container.innerHTML = `<div style="text-align: center; color: #888; padding: 20px;">No logs available${filterText}</div>`;
        }

        // Restore scroll state intelligently
        setTimeout(() => {
            if (preservedScrollState) {
                if (preservedScrollState.wasAtBottom || !preservedScrollState.userHasScrolled) {
                    // User was at bottom or hadn't scrolled - go to new bottom
                    container.scrollTop = container.scrollHeight;
                    this.userHasScrolled = false; // Reset scroll tracking
                } else {
                    // Try to preserve relative position
                    const newHeight = container.scrollHeight;
                    if (newHeight > 0) {
                        const relativePosition = preservedScrollState.scrollTop / preservedScrollState.scrollHeight;
                        container.scrollTop = Math.max(0, newHeight * relativePosition);
                        this.userHasScrolled = preservedScrollState.userHasScrolled;
                    }
                }
            } else {
                // No preserved state - go to bottom
                container.scrollTop = container.scrollHeight;
                this.userHasScrolled = false;
            }

            // Reattach scroll listener (it may have been lost)
            this.setupScrollListener(container);

            console.log(`[LoggingManager] Filter applied: ${filterValue || 'none'}, scroll restored`);
        }, 50);

        // Update tracking for new filter
        this.initializeLogTracking();

        // Update stats
        this.updateStatsDisplay(stats);
    }

    /**
     * Initialize log tracking when panel opens
     */
    initializeLogTracking() {
        this.lastLogIds.clear();
        this.filteredLogIds.clear();

        // Add current logs to tracking
        this.logs.forEach(log => {
            const logId = `${log.timestamp}_${log.level}_${log.message.substring(0, 50)}`;
            this.lastLogIds.add(logId);
            if (this.currentFilter) {
                this.filteredLogIds.add(logId);
            }
        });
        console.log(`[LoggingManager] Initialized tracking for ${this.lastLogIds.size} existing logs (filter: ${this.currentFilter || 'none'})`);
    }

    /**
     * Update only the stats display without touching log content
     */
    updateStatsDisplay(stats) {
        if (!stats) return;

        const compactStats = this.createCompactStatsDisplay(stats);
        const headerElement = document.getElementById('full_screen_header');
        if (headerElement) {
            // Find and update just the stats part
            // const statsContainer = headerElement.querySelector('div[style*="gap: 15px"] > span:nth-child(2)');
            const statsContainer = document.getElementById('buffer-stats');
            if (statsContainer) {
                statsContainer.outerHTML = compactStats;
            }
        }
    }

    /**
     * Setup scroll listener to track user interaction
     */
    setupScrollListener(container) {
        let scrollTimeout;

        container.addEventListener('scroll', () => {
            // Clear previous timeout
            if (scrollTimeout) {
                clearTimeout(scrollTimeout);
            }

            // Set timeout to detect when user stops scrolling
            scrollTimeout = setTimeout(() => {
                const isAtBottom = Math.abs(container.scrollTop - (container.scrollHeight - container.clientHeight)) < 10;

                if (isAtBottom) {
                    // User scrolled back to bottom - resume auto-scrolling
                    this.userHasScrolled = false;
                    console.log('[LoggingManager] User returned to bottom - auto-scroll resumed');
                } else {
                    // User scrolled away from bottom - stop auto-scrolling
                    this.userHasScrolled = true;
                    console.log('[LoggingManager] User scrolled away from bottom - auto-scroll paused');
                }
            }, 150); // Wait 150ms after scroll stops
        });
    }

    /**
     * Update alerts content without restarting auto-refresh
     */
    updateAlertsContent() {
        const header = `
            <div style="display: flex; justify-content: space-between; align-items: center;">
                <span>System Alerts</span>
                <div style="display: flex; gap: 10px; font-size: 0.8em;">
                    <button id="auto-refresh-toggle" onclick="loggingManager.toggleAutoRefresh()" style="padding: 4px 8px; background-color: #28a745; color: white; border: none; border-radius: 4px; cursor: pointer;" title="Auto-refresh is ON - Click to pause">⏸️</button>
                    <button id="refresh-alerts-btn" onclick="loggingManager.refreshAlerts()" style="padding: 4px 8px; background-color: #17a2b8; color: white; border: none; border-radius: 4px; cursor: pointer;" title="Manual refresh">🔄</button>
                    <button onclick="loggingManager.clearAlertsWithConfirm()" style="padding: 4px 8px; background-color: #dc3545; color: white; border: none; border-radius: 4px; cursor: pointer;" title="Clear all alerts">🗑️</button>
                </div>
            </div>
        `;

        let content;
        if (this.alerts.length === 0) {
            content = '<div style="text-align: center; color: #888; padding: 20px;">No alerts available</div>';
        } else {
            const alertEntries = this.alerts.map(alert => this.formatLogEntry(alert)).join('');
            content = `
                <div style="height: calc(100% - 20px); overflow-y: auto; margin-top: 10px; text-align: left; display: flex; flex-direction: column;">
                    <div style="color: #888; font-size: 0.85em; margin-bottom: 10px; text-align: left; flex-shrink: 0;">Showing ${this.alerts.length} alert entries</div>
                    <div id="alert-entries-container" style="flex: 1; overflow-y: auto;">${alertEntries}</div>
                </div>
            `;
        }

        // Update overlay content
        const headerElement = document.getElementById('full_screen_header');
        const contentElement = document.getElementById('full_screen_content');
        if (headerElement && contentElement) {
            headerElement.innerHTML = header + '<button class="fs-overlay-close" onclick="closeFullScreenOverlay()" aria-label="Close">×</button>';
            contentElement.innerHTML = content;

            // Update button states after DOM is updated
            setTimeout(() => {
                this.updateAutoRefreshButton();
            }, 10);
        }
    }

    /**
     * Start auto-refresh specifically for alerts dashboard (always on)
     */
    startAlertsAutoRefresh() {
        // Stop any existing alerts refresh interval
        if (this.alertsAutoRefreshInterval) {
            clearInterval(this.alertsAutoRefreshInterval);
        }

        this.alertsAutoRefreshInterval = setInterval(async () => {
            try {
                // Only refresh if alerts overlay is visible
                const overlay = document.getElementById('full_screen_overlay');
                const alertContainer = document.getElementById('error-alerts-container');

                if (!overlay || overlay.style.display === 'none' || !alertContainer) {
                    console.log('[LoggingManager] Alerts overlay not visible, stopping alerts auto-refresh');
                    clearInterval(this.alertsAutoRefreshInterval);
                    this.alertsAutoRefreshInterval = null;
                    return;
                }

                // Refresh alerts dashboard
                await this.refreshAlertsDashboard();

            } catch (error) {
                console.error('[LoggingManager] Alerts auto-refresh error:', error);
            }
        }, 5000); // Refresh every 5 seconds for alerts

        console.log('[LoggingManager] Alerts auto-refresh started with 5s interval');
    }

    /**
     * Refresh alerts dashboard content
     */
    async refreshAlertsDashboard() {
        await this.fetchAlerts();

        // Regenerate statistics and content
        const alertStats = this.generateAlertStatistics();
        const categorizedAlerts = this.categorizeAlerts();

        // Update statistics section - replace everything after the h3 header
        const statsContainer = document.querySelector('div[style*="border-left: 4px solid #17a2b8"]');
        if (statsContainer) {
            const header = statsContainer.querySelector('h3');
            if (header) {
                // Remove all content after the header and replace with new statistics
                const headerHTML = header.outerHTML;
                statsContainer.innerHTML = headerHTML + alertStats;
            }
        }

        // Update error alerts
        const errorContainer = document.getElementById('error-alerts-container');
        if (errorContainer) {
            const errorHeader = errorContainer.previousElementSibling;
            errorHeader.innerHTML = `<i class="fas fa-exclamation-triangle" style="margin-right: 8px;"></i>Critical & Error Alerts (${categorizedAlerts.errors.length})`;
            errorContainer.innerHTML = categorizedAlerts.errors.length > 0
                ? categorizedAlerts.errors.map(alert => this.formatAlertEntry(alert)).join('')
                : '<div style="color: #888; font-style: italic; padding: 10px;">No critical or error alerts</div>';
        }

        // Update warning alerts
        const warningContainer = document.getElementById('warning-alerts-container');
        if (warningContainer) {
            const warningHeader = warningContainer.previousElementSibling;
            warningHeader.innerHTML = `<i class="fas fa-exclamation-circle" style="margin-right: 8px;"></i>Warning Alerts (${categorizedAlerts.warnings.length})`;
            warningContainer.innerHTML = categorizedAlerts.warnings.length > 0
                ? categorizedAlerts.warnings.map(alert => this.formatAlertEntry(alert)).join('')
                : '<div style="color: #888; font-style: italic; padding: 10px;">No warning alerts</div>';
        }

        // Notification status is handled by dedicated monitoring interval
    }

    /**
     * Start auto-refresh with current settings
     */
    startAutoRefresh() {
        // Prevent multiple intervals
        if (this.autoRefreshInterval) {
            return;
        }

        this.isAutoRefreshEnabled = true;
        this.updateAutoRefreshButton();

        this.autoRefreshInterval = setInterval(async () => {
            try {
                // Skip if already refreshing
                if (this.isRefreshing) {
                    console.log('[LoggingManager] Auto-refresh skipped - already refreshing');
                    return;
                }

                // Only refresh if the overlay is still visible
                const overlay = document.getElementById('full_screen_overlay');
                if (!overlay || overlay.style.display === 'none') {
                    console.log('[LoggingManager] Overlay not visible, stopping auto-refresh');
                    this.stopAutoRefresh();
                    return;
                }

                // Determine which panel is currently active and refresh accordingly
                const logContainer = document.getElementById('log-entries-container');
                const alertContainer = document.getElementById('alert-entries-container');

                if (logContainer) {
                    // Use internal method to bypass manual refresh check
                    await this._doRefreshLogs();
                } else if (alertContainer) {
                    const currentScrollPos = alertContainer.scrollTop;
                    const maxScrollPos = alertContainer.scrollHeight - alertContainer.clientHeight;
                    const isAtBottom = Math.abs(currentScrollPos - maxScrollPos) < 10;

                    await this._doRefreshAlerts();

                    if (isAtBottom) {
                        setTimeout(() => {
                            const container = document.getElementById('alert-entries-container');
                            if (container) {
                                container.scrollTop = container.scrollHeight;
                            }
                        }, 50);
                    }
                }
            } catch (error) {
                console.error('[LoggingManager] Auto-refresh error:', error);
            }
        }, this.autoRefreshDelay);

        console.log(`[LoggingManager] Auto-refresh started with ${this.autoRefreshDelay / 1000}s interval`);
    }

    /**
     * Stop auto-refresh
     */
    stopAutoRefresh() {
        if (this.autoRefreshInterval) {
            clearInterval(this.autoRefreshInterval);
            this.autoRefreshInterval = null;
        }
        this.isAutoRefreshEnabled = false;
        this.updateAutoRefreshButton();
    }

    /**
     * Toggle auto-refresh on/off
     */
    toggleAutoRefresh() {
        if (this.isAutoRefreshEnabled) {
            this.stopAutoRefresh();
        } else {
            this.startAutoRefresh();
        }
    }

    /**
     * Update auto-refresh and refresh button appearances
     */
    updateAutoRefreshButton() {
        const autoRefreshButton = document.getElementById('auto-refresh-toggle');
        const refreshButton = document.getElementById('refresh-logs-btn');

        if (autoRefreshButton) {
            if (this.isAutoRefreshEnabled) {
                autoRefreshButton.innerHTML = '<i class="fas fa-pause"></i>';
                autoRefreshButton.style.backgroundColor = '#666';
                autoRefreshButton.style.color = 'white';
                autoRefreshButton.title = 'Auto-refresh is ON - Click to pause';
            } else {
                autoRefreshButton.innerHTML = '<i class="fas fa-play"></i>';
                autoRefreshButton.style.backgroundColor = '#333';
                autoRefreshButton.style.color = '#ccc';
                autoRefreshButton.title = 'Auto-refresh is OFF - Click to start';
            }
        }

        // Manage refresh button states (both logs and alerts)
        const refreshButtons = [refreshButton, document.getElementById('refresh-alerts-btn')];

        refreshButtons.forEach(btn => {
            if (btn) {
                const icon = btn.querySelector('i');
                if (this.isAutoRefreshEnabled) {
                    // Auto-refresh is ON - disable manual refresh button with spinning animation
                    const originalBg = btn.style.backgroundColor;
                    btn.style.backgroundColor = '#444';
                    btn.style.cursor = 'not-allowed';
                    btn.title = 'Auto-refresh is active - updates every 2 seconds';
                    btn.disabled = true;
                    // Store original color for restoration
                    btn.setAttribute('data-original-bg', originalBg || '#666');

                    // Add spinning animation and color transition to icon
                    if (icon) {
                        icon.style.animation = 'refresh-spin 3s linear infinite, refresh-color 3s ease-in-out infinite';
                        // Inject CSS animation if not already present
                        this.injectRefreshAnimationCSS();
                    }
                } else {
                    // Auto-refresh is OFF - enable manual refresh button
                    const originalBg = btn.getAttribute('data-original-bg') || '#666';
                    btn.style.backgroundColor = originalBg;
                    btn.style.color = 'white';
                    btn.style.cursor = 'pointer';
                    btn.title = 'Manual refresh';
                    btn.disabled = false;

                    // Remove spinning animation from icon
                    if (icon) {
                        icon.style.animation = '';
                    }
                }
            }
        });
    }

    /**
     * Generate alert statistics for dashboard
     */
    generateAlertStatistics() {
        if (this.alerts.length === 0) {
            return `
                <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(min(110px, 100%), 1fr)); gap: 15px; margin-bottom: 15px;">
                    <div style="text-align: center; padding: 15px; background-color: rgba(255,255,255,0.05); border-radius: 6px;">
                        <div style="font-size: 2em; font-weight: bold; color: #17a2b8;">0</div>
                        <div style="color: #ddd; font-size: 0.9em;">Total Alerts</div>
                    </div>
                    <div style="text-align: center; padding: 15px; background-color: rgba(255,255,255,0.05); border-radius: 6px;">
                        <div style="font-size: 2em; font-weight: bold; color: #28a745;">0%</div>
                        <div style="color: #ddd; font-size: 0.9em;">Buffer Fill Level</div>
                    </div>
                    <div style="text-align: center; padding: 15px; background-color: rgba(255,255,255,0.05); border-radius: 6px;">
                        <div style="font-size: 2em; font-weight: bold; color: #dc3545;">0</div>
                        <div style="color: #ddd; font-size: 0.9em;">Critical/Errors</div>
                    </div>
                    <div style="text-align: center; padding: 15px; background-color: rgba(255,255,255,0.05); border-radius: 6px;">
                        <div style="font-size: 2em; font-weight: bold; color: #ffc107;">0</div>
                        <div style="color: #ddd; font-size: 0.9em;">Warnings</div>
                    </div>
                </div>
                <div style="text-align: center; color: #888; font-style: italic; padding: 20px;">No alerts to analyze</div>
            `;
        }

        // Calculate statistics
        const totalAlerts = this.alerts.length;
        const errorCount = this.alerts.filter(alert => ['ERROR', 'CRITICAL'].includes(alert.level)).length;
        const warningCount = this.alerts.filter(alert => alert.level === 'WARNING').length;

        // Find oldest and newest alerts
        const sortedAlerts = [...this.alerts].sort((a, b) => new Date(a.timestamp) - new Date(b.timestamp));
        const oldestAlert = sortedAlerts[0];
        const newestAlert = sortedAlerts[sortedAlerts.length - 1];

        // Extract components from alerts
        const components = new Set();
        this.alerts.forEach(alert => {
            const componentMatch = `${alert.logger || ''} ${alert.message || ''}`.match(/\[([A-Z][A-Za-z0-9_\-]*)\]/);
            if (componentMatch) {
                components.add(componentMatch[1]);
            }
        });

        // Calculate fill level (assuming buffer stats are available)
        const fillPercentage = Math.round((totalAlerts / 1000) * 100); // Assuming 1000 max capacity
        const fillColor = fillPercentage < 60 ? '#28a745' : fillPercentage < 80 ? '#ffc107' : '#dc3545';

        return `
            <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(min(110px, 100%), 1fr)); gap: 15px; margin-bottom: 15px;">
                <div style="text-align: center; padding: 15px; background-color: rgba(255,255,255,0.05); border-radius: 6px;">
                    <div style="font-size: 2em; font-weight: bold; color: #17a2b8;">${totalAlerts}</div>
                    <div style="color: #ddd; font-size: 0.9em;">Total Alerts</div>
                </div>
                <div style="text-align: center; padding: 15px; background-color: rgba(255,255,255,0.05); border-radius: 6px;">
                    <div style="font-size: 2em; font-weight: bold; color: ${fillColor};">${fillPercentage}%</div>
                    <div style="color: #ddd; font-size: 0.9em;">Buffer Fill Level</div>
                </div>
                <div style="text-align: center; padding: 15px; background-color: rgba(255,255,255,0.05); border-radius: 6px;">
                    <div style="font-size: 2em; font-weight: bold; color: #dc3545;">${errorCount}</div>
                    <div style="color: #ddd; font-size: 0.9em;">Critical/Errors</div>
                </div>
                <div style="text-align: center; padding: 15px; background-color: rgba(255,255,255,0.05); border-radius: 6px;">
                    <div style="font-size: 2em; font-weight: bold; color: #ffc107;">${warningCount}</div>
                    <div style="color: #ddd; font-size: 0.9em;">Warnings</div>
                </div>
            </div>
            
            <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(min(220px, 100%), 1fr)); gap: 15px; margin-top: 15px;">
                <div style="background-color: rgba(255,255,255,0.05); padding: 15px; border-radius: 6px; min-width: 0;">
                    <h4 style="margin: 0 0 10px 0; color: #8e44ad; font-size: 0.95em;"><i class="fas fa-clock" style="margin-right: 6px;"></i>Oldest Alert</h4>
                    <div style="color: #ddd; font-size: 0.85em; margin-bottom: 5px;">${new Date(oldestAlert.timestamp).toLocaleString()}</div>
                    <div style="color: #ccc; font-size: 0.8em;">${this.extractComponent(oldestAlert)} - ${oldestAlert.level}</div>
                    <div style="color: #aaa; font-size: 0.75em; margin-top: 5px; max-height: 40px; overflow: hidden; overflow-wrap: anywhere;">${oldestAlert.message.substring(0, 80)}${oldestAlert.message.length > 80 ? '...' : ''}</div>
                </div>
                
                <div style="background-color: rgba(255,255,255,0.05); padding: 15px; border-radius: 6px; min-width: 0;">
                    <h4 style="margin: 0 0 10px 0; color: #20c997; font-size: 0.95em;"><i class="fas fa-clock" style="margin-right: 6px;"></i>Newest Alert</h4>
                    <div style="color: #ddd; font-size: 0.85em; margin-bottom: 5px;">${new Date(newestAlert.timestamp).toLocaleString()}</div>
                    <div style="color: #ccc; font-size: 0.8em;">${this.extractComponent(newestAlert)} - ${newestAlert.level}</div>
                    <div style="color: #aaa; font-size: 0.75em; margin-top: 5px; max-height: 40px; overflow: hidden; overflow-wrap: anywhere;">${newestAlert.message.substring(0, 80)}${newestAlert.message.length > 80 ? '...' : ''}</div>
                </div>
            </div>
            
            <div style="margin-top: 15px; padding: 10px; background-color: rgba(255,255,255,0.05); border-radius: 6px;">
                <h4 style="margin: 0 0 8px 0; color: #17a2b8; font-size: 0.9em;"><i class="fas fa-puzzle-piece" style="margin-right: 6px;"></i>Active Components (${components.size})</h4>
                <div style="display: flex; flex-wrap: wrap; gap: 5px;">
                    ${Array.from(components).map(comp => `<span style="background-color: #444; color: #ddd; padding: 3px 8px; border-radius: 12px; font-size: 0.75em;">${comp}</span>`).join('')}
                </div>
            </div>
        `;
    }

    /**
     * Extract component name from alert
     */
    extractComponent(alert) {
        const componentMatch = `${alert.logger || ''} ${alert.message || ''}`.match(/\[([A-Z][A-Za-z0-9_\-]*)\]/);
        return componentMatch ? `[${componentMatch[1]}]` : '[Unknown]';
    }

    /**
     * Categorize alerts by severity
     */
    categorizeAlerts() {
        const errors = this.alerts.filter(alert => ['ERROR', 'CRITICAL'].includes(alert.level))
            .sort((a, b) => new Date(b.timestamp) - new Date(a.timestamp));
        const warnings = this.alerts.filter(alert => alert.level === 'WARNING')
            .sort((a, b) => new Date(b.timestamp) - new Date(a.timestamp));

        return { errors, warnings };
    }

    /**
     * Format alert entry for categorized display
     */
    formatAlertEntry(alert) {
        const timestamp = new Date(alert.timestamp).toLocaleString();
        const levelColors = {
            'WARNING': '#ffc107',
            'ERROR': '#dc3545',
            'CRITICAL': '#721c24'
        };
        const color = levelColors[alert.level] || '#dc3545';

        return `
            <div style="margin-bottom: 12px; padding: 12px; border-left: 3px solid ${color}; background-color: rgba(0,0,0,0.2); border-radius: 4px; font-family: monospace; font-size: 0.85em;">
                <div style="display: flex; flex-wrap: wrap; gap: 4px 8px; justify-content: space-between; align-items: center; margin-bottom: 6px;">
                    <span style="color: ${color}; font-weight: bold; font-size: 0.9em;">${alert.level}</span>
                    <span style="color: #999; font-size: 0.8em;">${timestamp}</span>
                </div>
                <div style="color: #ddd; overflow-wrap: anywhere; line-height: 1.4;">${alert.message}</div>
                ${alert.logger ? `<div style="color: #888; font-size: 0.75em; margin-top: 6px;">${this.extractComponent(alert)}</div>` : ''}
            </div>
        `;
    }

    /**
     * Check current status for notifications (errors vs warnings)
     * Only checks alerts buffer, not regular logs
     */
    async checkNotificationStatus() {
        try {
            // Only fetch alerts for notifications (not regular logs)
            await this.fetchAlerts();

            // Only check alerts for notification status
            const hasErrors = this.alerts.some(entry => ['ERROR', 'CRITICAL'].includes(entry.level));
            const hasWarnings = this.alerts.some(entry => entry.level === 'WARNING');

            let color = null;
            if (hasErrors) {
                color = 'red';
            } else if (hasWarnings) {
                color = 'orange';
            }

            // console.log(`[LoggingManager] Notification check: ${this.alerts.length} alerts, hasErrors: ${hasErrors}, hasWarnings: ${hasWarnings}, requesting: ${color}`);

            // Always send the current request to MenuNotifications
            this.updateMenuNotifications(color);

        } catch (error) {
            console.error('[LoggingManager] Error checking notification status:', error);
            // On error, clear any notification
            this.updateMenuNotifications(null);
        }
    }

    /**
     * Update menu notifications using simple centralized system
     * Only affects logging-related colors (red/orange)
     */
    updateMenuNotifications(color) {
        if (typeof MenuNotifications !== 'undefined') {
            if (color === null) {
                // Use clearLoggingDot to avoid removing blue update dots
                MenuNotifications.clearLoggingDot();
            } else {
                // Show red/orange dots (will override blue due to priority)
                MenuNotifications.showDot(color);
            }
        }
    }

    /**
     * Start notification monitoring
     */
    startNotificationMonitoring() {
        // Initial check after a short delay to ensure system is ready
        setTimeout(() => {
            this.checkNotificationStatus();
        }, 2000);

        // Check every 5 seconds for status changes
        this.notificationInterval = setInterval(() => {
            this.checkNotificationStatus();
        }, 5000);

        console.log('[LoggingManager] Started notification monitoring (5-second intervals)');
    }

    /**
     * Inject CSS animations for refresh button auto-refresh indicator
     */
    injectRefreshAnimationCSS() {
        // Check if animation CSS is already injected
        if (document.getElementById('refresh-animation-styles')) {
            return;
        }

        const style = document.createElement('style');
        style.id = 'refresh-animation-styles';
        style.textContent = `
            @keyframes refresh-spin {
                0% { transform: rotate(0deg); }
                100% { transform: rotate(360deg); }
            }
            
            @keyframes refresh-color {
                0% { color: #ffffff; }
                50% { color: #888888; }
                100% { color: #ffffff; }
            }
        `;
        document.head.appendChild(style);
    }

    /**
     * Update log display (legacy compatibility)
     */
    updateLogDisplay() {
        // This method is kept for legacy compatibility
    }
}

// Legacy compatibility functions
function initializeLogging() {
    if (loggingManager) {
        loggingManager.init();
    }
}

function updateLogDisplay() {
    if (loggingManager) {
        loggingManager.updateLogDisplay();
    }
}

// Auto-initialize logging manager when page loads
if (typeof document !== 'undefined') {
    document.addEventListener('DOMContentLoaded', function () {
        console.log('[LoggingManager] DOM loaded, checking logging manager');
        // Additional backup initialization
        setTimeout(() => {
            if (typeof loggingManager !== 'undefined' && !loggingManager.notificationInterval) {
                console.log('[LoggingManager] Backup initialization - starting notification monitoring');
                loggingManager.startNotificationMonitoring();
            }
        }, 5000);
    });
}

// Auto-initialize logging manager when page loads
if (typeof document !== 'undefined') {
    document.addEventListener('DOMContentLoaded', function () {
        console.log('[LoggingManager] DOM loaded, initializing logging manager');
        if (typeof loggingManager !== 'undefined') {
            loggingManager.init();
        }
    });

    // Also initialize after a delay to handle dynamic content
    setTimeout(() => {
        if (typeof loggingManager !== 'undefined' && !loggingManager.notificationInterval) {
            console.log('[LoggingManager] Backup initialization - starting notification monitoring');
            loggingManager.startNotificationMonitoring();
        }
    }, 3000);
}