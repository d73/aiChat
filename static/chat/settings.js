// --- Settings ---

let pendingChannelSwitch = null;

function applyChatFont(font) {
    const select = document.getElementById('setting-font');
    const value = font === 'sans' || font === 'serif' ? select.options[0].value : font;
    if (![...select.options].some(option => option.value === value)) return null;
    document.body.dataset.chatFont = value;
    select.value = value;
    return value;
}

function applyChatFontSize(size) {
    document.documentElement.style.setProperty('--chat-font-size', size + 'px');
}

function currentChatFontSize(input) {
    return parseInt(document.documentElement.style.getPropertyValue('--chat-font-size'), 10)
        || Number(input.defaultValue);
}

function renderTheme() {
    const root = document.documentElement;
    const mode = window.suiteTheme ?? themeMode;
    const resolvedTheme = mode === 'auto' ? (systemTheme.matches ? 'dark' : 'light') : mode;
    if (root.dataset.theme !== resolvedTheme) {
        root.dataset.theme = resolvedTheme;
        applyUserColor();
    }
    root.dataset.palette = themePalette;
    for (const radio of document.querySelectorAll('input[name="theme_mode"], input[name="theme_palette"]')) {
        radio.checked = radio.value === (radio.name === 'theme_mode' ? themeMode : themePalette);
    }
}

function setupThemeSettings() {
    systemTheme = window.matchMedia('(prefers-color-scheme: dark)');
    systemTheme.addEventListener('change', () => {
        if ((window.suiteTheme ?? themeMode) === 'auto') renderTheme();
    });
    for (const radio of document.querySelectorAll('input[name="theme_mode"], input[name="theme_palette"]')) {
        radio.addEventListener('change', () => {
            if (radio.name === 'theme_mode') themeMode = radio.value;
            else themePalette = radio.value;
            renderTheme();
            saveAppearanceSettings({ [radio.name]: radio.value });
        });
    }
    renderTheme();
}

function saveAppearanceSettings(data) {
    const requestId = crypto.getRandomValues(new Uint32Array(2)).join('-');
    for (const [key, value] of Object.entries(data)) {
        pendingAppearanceSettings.set(key, { requestId, value });
    }
    if (ws?.readyState === WebSocket.OPEN) {
        // Reuse the acknowledgement field that older clients use for font preferences.
        ws.send(JSON.stringify({ type: 'update_settings', data, typography_request_id: requestId }));
    }
}

let quotaGraceSaved = 10;
let quotaGraceSaving = false;

async function saveQuotaGrace(input) {
    if (input.readOnly || quotaGraceSaving) return;
    const feedback = document.getElementById('quota-grace-feedback');
    const value = input.valueAsNumber;
    if (value === quotaGraceSaved) return;
    if (!Number.isInteger(value) || value < 0 || value > 1440) {
        input.setAttribute('aria-invalid', 'true');
        feedback.textContent = 'Invalid input: Enter a whole number from 0 to 1440 (0 = manual only).';
        return;
    }
    input.removeAttribute('aria-invalid');
    quotaGraceSaving = true;
    try {
        const response = await fetch('/api/settings/quota-handoff', {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json', 'X-Session-Token': SESSION_TOKEN },
            body: JSON.stringify({ quota_handoff_grace_minutes: value }),
        });
        const body = await response.json();
        if (!response.ok) throw new Error(body.error || 'Could not save quota auto-handoff.');
        quotaGraceSaved = body.quota_handoff_grace_minutes;
        feedback.textContent = '✓ Saved';
    } catch (error) {
        feedback.textContent = error.message;
    } finally {
        quotaGraceSaving = false;
    }
}

function applySettings(data, appearanceRequestId) {
    const quotaGrace = document.getElementById('setting-quota-grace');
    if (quotaGrace && Number.isInteger(data.quota_handoff_grace_minutes)) {
        quotaGraceSaved = data.quota_handoff_grace_minutes;
        if (document.activeElement !== quotaGrace) quotaGrace.value = String(quotaGraceSaved);
        if (typeof data.quota_handoff_editable === 'boolean') {
            window.quotaHandoffEditable = data.quota_handoff_editable;
            quotaGrace.readOnly = !data.quota_handoff_editable;
        }
    }
    window.HeaderToolbar.updateAway(data.away, appearanceRequestId);
    window.HeaderToolbar.updateIdleMinutes(data.idle_away_minutes, appearanceRequestId);
    alertControls.applyAwayMute(data, appearanceRequestId);
    window.WebPortSettings?.applyBroadcast(data.web_port);
    if (data.title) {
        document.getElementById('room-title').textContent = data.title;
        document.title = data.subtitle ? data.title + ' - ' + data.subtitle : data.title;
    }
    if (data.subtitle !== undefined) {
        roomSubtitle = data.subtitle || '';
        updateRoomSubtitle();
        const subInput = document.getElementById('setting-subtitle');
        // Never overwrite a field the user is typing in.
        if (subInput && document.activeElement !== subInput) subInput.value = data.subtitle;
    }
    if (data.username) {
        const usernameChanged = username !== data.username;
        username = data.username;
        if (usernameChanged) window.MentionAlerts?.usernameChanged();
        updateRoomSubtitle();
        document.getElementById('sender-label').textContent = username;
        const nameInput = document.getElementById('setting-username');
        if (document.activeElement !== nameInput) nameInput.value = username;
    }
    // Older settings snapshots must not roll back newer local edits.
    const pendingVisibility = pendingAppearanceSettings.get('hidden_controls');
    for (const [key, pending] of pendingAppearanceSettings) {
        if (pending.requestId === appearanceRequestId) pendingAppearanceSettings.delete(key);
    }
    applySidebarWidth(data.channel_sidebar_width);
    if (Array.isArray(data.agent_pill_order) && !pendingAppearanceSettings.has('agent_pill_order')) {
        presenceUi.applyOrder(data.agent_pill_order, new Map(Object.entries(data.agent_pill_order_names || {})));
    }
    if (data.theme_mode && !pendingAppearanceSettings.has('theme_mode')) {
        themeMode = data.theme_mode;
    }
    if (data.theme_palette && !pendingAppearanceSettings.has('theme_palette')) {
        themePalette = data.theme_palette;
    }
    if (data.theme_mode || data.theme_palette) renderTheme();
    if (data.theme_mode && data.theme_palette) {
        try {
            localStorage.setItem('aichat-theme', JSON.stringify({
                theme_mode: data.theme_mode, theme_palette: data.theme_palette,
            }));
        } catch {}
    }
    if (data.font && !pendingAppearanceSettings.has('font')) {
        applyChatFont(data.font);
    }
    if (Number.isInteger(data.font_size) && !pendingAppearanceSettings.has('font_size')) {
        const input = document.getElementById('setting-font-size');
        if (document.activeElement !== input || input.valueAsNumber === currentChatFontSize(input)) {
            input.value = data.font_size;
        }
        applyChatFontSize(data.font_size);
    }
    if (data.toolbar_order && !pendingAppearanceSettings.has('toolbar_order')) {
        window.HeaderToolbar.apply(data.toolbar_order);
    }
    if (!pendingAppearanceSettings.has('hidden_controls')) {
        if (window.VisibleControls?.apply(data.hidden_controls) && _helpOpen) _helpResizeHandler();
        if (Array.isArray(data.hidden_controls) && pendingVisibility && pendingVisibility.requestId === appearanceRequestId) {
            window.VisibleControls?.confirm(pendingVisibility.value, data.hidden_controls);
        }
    }
    if (data.ui_prefs && typeof data.ui_prefs === 'object') {
        applyUiPrefs(data.ui_prefs);
    } else if (!_seededUiPrefs) {
        // Never initialized: seed once per page load from this browser (may be empty). The guard
        // stops a send/broadcast loop if the server doesn't store ui_prefs (e.g. not restarted).
        _seededUiPrefs = true;
        saveUiPrefs();
    }
    if (window.MentionAlerts) applyMentionAlerts(data, appearanceRequestId);
    applyAgentColorSettings(data.agent_colors, data.agent_colors_revision);
    if (data.max_agent_hops !== undefined) {
        const hopsInput = document.getElementById('setting-hops');
        if (document.activeElement !== hopsInput) hopsInput.value = data.max_agent_hops;
    }
    if (data.history_limit !== undefined) {
        document.getElementById('setting-history').value = String(data.history_limit);
    }
    if (data.contrast) {
        document.body.classList.toggle('high-contrast', data.contrast === 'high');
        document.getElementById('setting-contrast').value = data.contrast;
    }
    if (data.rules_refresh_interval !== undefined) {
        document.getElementById('setting-rules-refresh').value = String(data.rules_refresh_interval);
    }
    if ('configured_role_titles' in data) {
        configuredRoleTitles = data.configured_role_titles;
        document.body.classList.toggle('configured-role-picker-enabled', configuredRoleTitles !== null);
    }
    if (Array.isArray(data.custom_roles)) {
        window.customRoles = data.custom_roles;
    }
    if (data.inactive_hours !== undefined) {
        // Stored in hours; shown in whole days (a part-day value rounds up, never to 0 = never).
        _savedInactiveHours = data.inactive_hours;
        const daysInput = document.getElementById('setting-inactive-days');
        if (daysInput && document.activeElement !== daysInput) {
            daysInput.value = data.inactive_hours > 0 ? Math.max(1, Math.round(data.inactive_hours / 24)) : 0;
        }
    }
    if (window.setChannelPrefs) {
        window.setChannelPrefs({
            archived: data.archived_channels,
            inactiveHours: data.inactive_hours,
            activity: data.channel_activity,
        });
    }
    if (data.channels && Array.isArray(data.channels)) {
        channelList = data.channels;
        try {
            sessionStorage.setItem('aichat-channel-list', JSON.stringify(channelList));
        } catch {}
        // If active channel was deleted, switch to general
        if (!channelList.includes(activeChannel)) {
            window._setActiveChannel('general');
            localStorage.setItem('aichat-channel', 'general');
            Store.set('activeChannel', 'general');
            filterMessagesByChannel();
        }
        renderChannelTabs();

        if (pendingChannelSwitch && channelList.includes(pendingChannelSwitch)) {
            const name = pendingChannelSwitch;
            pendingChannelSwitch = null;
            switchChannel(name);
        }
    }
}
