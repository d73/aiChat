const SIDE_PANELS = {
    jobs: 'jobs-panel', inbox: 'inbox-panel', rules: 'rules-panel', schedules: 'schedules-panel',
    settings: 'settings-bar', pins: 'pins-panel',
};
const SIDE_PANEL_KEY = 'aichat-open-side-panel';
// A deliberate panel action takes priority over a Job link still loading.
let sidePanelChosen = false;
// Select exactly one view in the permanent right pane.
function setSidePanelOpen(name, { remember = false } = {}) {
    if (name === 'jobs' && window.Jobs?.enabled === false) return;
    if (!Object.hasOwn(SIDE_PANELS, name)) return;
    for (const [key, id] of Object.entries(SIDE_PANELS)) {
        const panel = document.getElementById(id);
        const active = key === name;
        if (key === 'jobs' && !active && !panel.inert) {
            const jobs = window.Jobs;
            if (jobs?.onSidePanelLeave) jobs.onSidePanelLeave();
            else jobs?.onSidePanelClose?.(); // Cached Jobs script from before the rename.
        }
        panel.classList.toggle('hidden', !active);
        panel.inert = !active;
        const button = document.getElementById(key + '-toggle');
        button?.classList.toggle('active', active);
        button?.setAttribute('aria-expanded', String(active));
    }
    _helpResizeHandler();
    if (remember) {
        sidePanelChosen = true;
        try { localStorage.setItem(SIDE_PANEL_KEY, name); } catch {}
    }
}

function toggleSidePanel(name, onOpen, { restore = false } = {}) {
    const panel = document.getElementById(SIDE_PANELS[name]);
    if (!panel) return;
    window._preserveScroll(() => {
        setSidePanelOpen(name, { remember: !restore });
        onOpen(panel);
    });
}

function restoreSidePanel() {
    if (sidePanelChosen) return;
    let panel;
    try { panel = localStorage.getItem(SIDE_PANEL_KEY); } catch {}
    // Jobs opens only through an explicit action, including a direct Job link.
    if (panel === 'settings' && document.getElementById('settings-toggle')?.hidden) panel = 'inbox';
    if (panel === 'jobs' || !Object.hasOwn(SIDE_PANELS, panel) ||
        document.getElementById(panel + '-toggle')?.hasAttribute('data-hidden-control')) panel = 'inbox';
    openStoredPanel(panel);
}

function selectSidePanel(name) {
    if (document.getElementById(SIDE_PANELS[name])?.classList.contains('hidden')) {
        openStoredPanel(name, {});
    }
}

function openStoredPanel(panel, options = { restore: true }) {
    switch (panel) {
        case 'inbox': window.toggleInboxPanel(options); break;
        case 'jobs': window.toggleJobsPanel(options); break;
        case 'rules': window.toggleRulesPanel(options); break;
        case 'schedules': toggleSchedulesPanel(options); break;
        case 'settings': toggleSettings(options); break;
        case 'pins': togglePinsPanel(options); break;
    }
}

function revealLinkedJobPanel() {
    if (sidePanelChosen) return false;
    window._preserveScroll(() => setSidePanelOpen('jobs'));
    return true;
}

function toggleSettings(options) {
    toggleSidePanel('settings', bar => {
        for (const section of bar.querySelectorAll('.settings-section[open]')) section.open = false;
        if (!options?.restore) bar.querySelector('.settings-section summary').focus({ preventScroll: true });
    }, options);
}

// An explicit browser choice wins. Only seed a room that has no saved width.
let applySidebarWidth = () => {};

function setupSidePanelGrips() {
    for (const panel of document.querySelectorAll('.side-panel, #channel-sidebar')) {
        const left = panel.id === 'channel-sidebar';
        const direction = left ? 1 : -1;
        const grip = panel.querySelector(left ? '.channel-sidebar-grip' : '.side-panel-grip');
        const widthKey = left ? SIDEBAR_WIDTH_KEY : 'aichat-side-panel-width';
        const sizeOwner = document.documentElement;
        const property = left ? '--channel-sidebar-w' : '--panel-size';
        let preferred = null;
        try {
            // Use the former Jobs preference until the first shared resize.
            const saved = localStorage.getItem(widthKey)
                ?? (left ? null : localStorage.getItem('aichat-side-panel-width-jobs-panel'));
            const width = Number(saved);
            if (width > 0 && Number.isSafeInteger(width) && String(width) === saved
                    && (!left || (width >= 140 && width <= 400))) {
                preferred = width;
                sizeOwner.style.setProperty(property, width + 'px');
            }
        } catch {}
        const saveWidth = () => {
            const width = panel.offsetWidth;
            if (!width) return;
            preferred = width;
            try { localStorage.setItem(widthKey, String(width)); } catch {}
            if (left) saveAppearanceSettings({channel_sidebar_width: width});
        };
        const bounds = () => {
            const style = getComputedStyle(panel);
            return [parseFloat(style.minWidth), parseFloat(style.maxWidth)];
        };
        const updateGrip = () => {
            const [min, max] = bounds();
            grip.setAttribute('aria-valuemin', Math.round(min));
            grip.setAttribute('aria-valuemax', Math.round(max));
            grip.setAttribute('aria-valuenow', panel.offsetWidth || preferred || 200);
        };
        function resizeTo(width) {
            const [min, max] = bounds();
            const nextWidth = Math.min(max, Math.max(min, width));
            if (Math.round(nextWidth) === panel.offsetWidth) return false;
            sizeOwner.style.setProperty(property, nextWidth + 'px');
            updateGrip();
            return true;
        }

        let startX = 0;
        let startWidth = 0;
        let startSize = '';
        let resized = false;
        grip.addEventListener('pointerdown', (event) => {
            if (event.button !== 0 || !event.isPrimary) return;
            event.preventDefault();
            grip.focus({ preventScroll: true });
            startX = event.clientX;
            startWidth = panel.offsetWidth;
            startSize = sizeOwner.style.getPropertyValue(property);
            resized = false;
            grip.setPointerCapture(event.pointerId);
            grip.classList.add('dragging');
        });
        grip.addEventListener('pointermove', (event) => {
            if (grip.hasPointerCapture(event.pointerId)) {
                resized = resizeTo(startWidth + direction * (event.clientX - startX)) || resized;
            }
        });
        grip.addEventListener('lostpointercapture', () => {
            grip.classList.remove('dragging');
            if (!resized) return;
            if (panel.offsetWidth !== startWidth) {
                saveWidth();
            } else {
                sizeOwner.style.setProperty(property, startSize);
                updateGrip();
            }
        });
        grip.addEventListener('keydown', (event) => {
            const step = 16;
            const [min, max] = bounds();
            const widthByKey = {
                ArrowLeft: panel.offsetWidth - direction * step,
                ArrowRight: panel.offsetWidth + direction * step,
                Home: min,
                End: max,
            };
            if (!Object.hasOwn(widthByKey, event.key)) return;
            event.preventDefault();
            if (resizeTo(widthByKey[event.key])) saveWidth();
        });
        if (left) {
            let seeded = false;
            applySidebarWidth = width => {
                if (Number.isInteger(width) && width >= 140 && width <= 400) {
                    if (preferred === null && !grip.classList.contains('dragging')) {
                        sizeOwner.style.setProperty(property, width + 'px');
                        updateGrip();
                    }
                } else if (!seeded && preferred !== null) {
                    seeded = true;
                    saveAppearanceSettings({seed_channel_sidebar_width: preferred});
                }
            };
        }
        new ResizeObserver(updateGrip).observe(panel);
        window.addEventListener('resize', updateGrip);
        updateGrip();
    }
}

function _clearClearChatConfirm() {
    document.getElementById('clear-chat-confirm')?.close('cancel');
}

function clearChat(name) {
    const dialog = document.getElementById('clear-chat-confirm');
    if (dialog.open || name === 'system' || !sortedChannelList().includes(name)) return;
    dialog.querySelector('strong').textContent = 'Clear chat in #' + name + '?';
    dialog.returnValue = 'cancel';
    dialog.onclose = () => {
        if (dialog.returnValue === 'clear' && sortedChannelList().includes(name)
                && ws && ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type: 'message', text: '/clear', sender: username, channel: name }));
        }
    };
    dialog.showModal();
}

function saveSettings() {
    const newUsername = document.getElementById('setting-username').value.trim();
    const newSubtitle = document.getElementById('setting-subtitle').value.trim();
    const newHops = document.getElementById('setting-hops').value;
    const histVal = document.getElementById('setting-history').value;
    const newHistory = histVal === 'all' ? 'all' : (parseInt(histVal) || 50);
    const newContrast = document.getElementById('setting-contrast').value;
    const newRulesRefresh = document.getElementById('setting-rules-refresh').value;
    // Only send the idle threshold when the person changed it, so saving another
    // setting never rewrites a stored part-day value as whole days.
    const inactiveDays = parseInt(document.getElementById('setting-inactive-days')?.value, 10);
    const savedDays = _savedInactiveHours > 0 ? Math.max(1, Math.round(_savedInactiveHours / 24)) : 0;
    const inactiveHours = Number.isFinite(inactiveDays) && inactiveDays !== savedDays
        ? Math.max(0, Math.min(inactiveDays, 365)) * 24 : undefined;

    if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({
            type: 'update_settings',
            data: {
                username: newUsername || 'user',
                subtitle: newSubtitle,
                max_agent_hops: parseInt(newHops) || 4,
                history_limit: newHistory,
                contrast: newContrast,
                rules_refresh_interval: parseInt(newRulesRefresh) || 0,
                ...(inactiveHours !== undefined ? { inactive_hours: inactiveHours } : {}),
            }
        }));
    }
}

function setupSettingsKeys() {
    const quotaGrace = document.getElementById('setting-quota-grace');
    if (quotaGrace) {
        quotaGrace.addEventListener('blur', () => saveQuotaGrace(quotaGrace));
        quotaGrace.addEventListener('keydown', event => {
            if (event.key === 'Enter') {
                event.preventDefault();
                quotaGrace.blur();
            }
        });
    }
    // Auto-save on blur/Enter for text/number fields
    for (const id of ['setting-username', 'setting-subtitle', 'setting-hops', 'setting-inactive-days']) {
        const el = document.getElementById(id);
        el.addEventListener('blur', () => saveSettings());
        el.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') {
                e.preventDefault();
                el.blur();
            }
        });
    }

    // Auto-save on change for selects
    // The spinner arrows (stepNumInput) fire `change` without a blur, so save then too.
    document.getElementById('setting-inactive-days')?.addEventListener('change', () => saveSettings());

    const fontSize = document.getElementById('setting-font-size');
    fontSize.addEventListener('input', () => {
        const size = fontSize.valueAsNumber;
        if (!Number.isInteger(size) || !fontSize.validity.valid || size === currentChatFontSize(fontSize)) return;
        applyChatFontSize(size);
        saveAppearanceSettings({ font_size: size });
    });
    fontSize.addEventListener('blur', () => {
        fontSize.value = currentChatFontSize(fontSize);
    });
    fontSize.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            e.preventDefault();
            fontSize.blur();
        }
    });

    for (const id of ['setting-font', 'setting-history', 'setting-contrast', 'setting-rules-refresh']) {
        const el = document.getElementById(id);
        el.addEventListener('change', () => {
            if (id === 'setting-font') {
                const font = applyChatFont(el.value);
                if (font) saveAppearanceSettings({ font });
                return;
            }
            // Apply contrast immediately (don't wait for server round-trip)
            if (id === 'setting-contrast') {
                document.body.classList.toggle('high-contrast', el.value === 'high');
            }
            saveSettings();
        });
    }
}

// --- Toast notifications ---

function showToast(message, type = 'info') {
    const toast = document.createElement('div');
    toast.className = `toast toast--${type}`;
    toast.textContent = message;
    document.body.appendChild(toast);
    requestAnimationFrame(() => toast.classList.add('toast--visible'));
    setTimeout(() => {
        toast.classList.remove('toast--visible');
        setTimeout(() => toast.remove(), 300);
    }, 4000);
}

// --- Export / Import ---

async function exportHistory() {
    try {
        const resp = await fetch('/api/export', {
            headers: window.sessionHeaders(),
        });
        if (!resp.ok) {
            const err = await resp.json().catch(() => ({}));
            showToast(err.error || 'Export failed', 'error');
            return;
        }
        const blob = await resp.blob();
        const disposition = resp.headers.get('Content-Disposition') || '';
        const match = disposition.match(/filename="(.+?)"/);
        const filename = match ? match[1] : 'aichat-export.zip';
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = filename;
        a.click();
        URL.revokeObjectURL(a.href);
        const counts = [];
        // Parse counts from manifest if possible, or just show success
        showToast('History exported', 'success');
    } catch (e) {
        showToast('Export failed: ' + e.message, 'error');
    }
}

async function importHistory(input) {
    const file = input.files[0];
    if (!file) return;
    input.value = ''; // Reset so same file can be picked again
    const btn = document.getElementById('import-history-btn');
    const originalTitle = btn.dataset.hint;
    btn.dataset.hint = 'Importing history…';
    btn.setAttribute('aria-busy', 'true');
    btn.disabled = true;
    try {
        const formData = new FormData();
        formData.append('file', file);
        const resp = await fetch('/api/import', {
            method: 'POST',
            headers: window.sessionHeaders(),
            body: formData,
        });
        const data = await resp.json();
        if (!resp.ok || !data.ok) {
            showToast(data.error || 'Import failed', 'error');
            return;
        }
        // Build result message
        const parts = [];
        const s = data.sections || {};
        if (s.messages) parts.push(`${s.messages.created} messages`);
        if (s.jobs) parts.push(`${s.jobs.created} jobs`);
        if (s.rules) parts.push(`${s.rules.created} rules`);
        if (s.summaries) parts.push(`${s.summaries.created + (s.summaries.updated || 0)} summaries`);
        const dupes = (s.messages?.duplicates || 0) + (s.jobs?.duplicates || 0) + (s.rules?.duplicates || 0);
        let msg = 'Imported ' + parts.join(', ');
        if (dupes > 0) msg += ` (${dupes} duplicates skipped)`;
        if (data.warnings && data.warnings.length > 0) {
            msg += `. ${data.warnings.length} warning(s)`;
        }
        showToast(msg, 'success');
    } catch (e) {
        showToast('Import failed: ' + e.message, 'error');
    } finally {
        btn.dataset.hint = originalTitle;
        btn.removeAttribute('aria-busy');
        btn.disabled = false;
    }
}
