// All right-hand slide-out panels are mutually exclusive: opening one closes the others.
const SIDE_PANELS = {
    jobs: 'jobs-panel', inbox: 'inbox-panel', rules: 'rules-panel', schedules: 'schedules-panel',
    settings: 'settings-bar', pins: 'pins-panel',
};
const SIDE_PANEL_KEY = 'aichat-open-side-panel';
// A deliberate panel action takes priority over a Job link still loading.
let sidePanelChosen = false;
const dockedPanel = matchMedia('(min-width: 701px)');

function defaultSidePanel() {
    return document.getElementById('jobs-toggle')?.hasAttribute('data-hidden-control') ? 'settings' : 'jobs';
}

dockedPanel.addEventListener('change', () => {
    if (dockedPanel.matches && !document.querySelector('.side-panel:not(.hidden)')) {
        openStoredPanel(defaultSidePanel());
    }
});

function setSidePanelOpen(name, opening, { remember = false, switching = false } = {}) {
    if (!Object.hasOwn(SIDE_PANELS, name)) return;
    const panel = document.getElementById(SIDE_PANELS[name]);
    if (!panel) return;
    const wasOpen = !panel.classList.contains('hidden');
    if (!opening && wasOpen && !switching && dockedPanel.matches) {
        const next = defaultSidePanel();
        if (next !== name) openStoredPanel(next, { forceOpen: true });
        return;
    }
    if (opening) closeSidePanels(name);
    if (!opening && name === 'jobs' && wasOpen) {
        window.Jobs?.onSidePanelClose();
    }
    panel.classList.toggle('hidden', !opening);
    panel.inert = !opening;
    if (wasOpen !== opening) _helpResizeHandler();
    const button = document.getElementById(name + '-toggle');
    button?.classList.toggle('active', opening);
    button?.setAttribute('aria-expanded', String(opening));
    if (remember && (opening || wasOpen)) {
        sidePanelChosen = true;
        try {
            if (opening) localStorage.setItem(SIDE_PANEL_KEY, name);
            else localStorage.removeItem(SIDE_PANEL_KEY);
        } catch {}
    }
}

function closeSidePanels(except) {
    for (const name of Object.keys(SIDE_PANELS)) {
        if (name !== except) setSidePanelOpen(name, false, { switching: !!except });
    }
}
window.closeSidePanels = closeSidePanels;

function closeSidePanel(name) {
    window._preserveScroll(() => {
        setSidePanelOpen(name, false, { remember: true });
        const button = document.getElementById(name + '-toggle');
        const target = button?.hasAttribute('data-hidden-control') ? document.getElementById('room-menu-button') : button;
        target?.focus();
    });
}

function closeHiddenPanels(ids) {
    for (const [name, panelId] of Object.entries(SIDE_PANELS)) {
        if (name === 'settings' || !ids.includes(name + '-toggle')) continue;
        const panel = document.getElementById(panelId);
        if (panel.classList.contains('hidden')) continue;
        if (panel.contains(document.activeElement)) document.getElementById('room-menu-button').focus();
        setSidePanelOpen(name, false, { remember: true });
    }
}

function openSettingsFromRoomMenu() {
    const bar = document.getElementById('settings-bar');
    if (bar.classList.contains('hidden')) toggleSettings();
    else bar.querySelector('.settings-section summary').focus({ preventScroll: true });
}

function toggleSidePanel(name, onOpen, { restore = false, forceOpen } = {}) {
    const panel = document.getElementById(SIDE_PANELS[name]);
    if (!panel) return;
    const opening = restore || (forceOpen ?? panel.classList.contains('hidden'));
    if (!opening) {
        closeSidePanel(name);
        return;
    }
    window._preserveScroll(() => {
        setSidePanelOpen(name, true, { remember: !restore });
        onOpen(panel);
    });
}

function restoreSidePanel() {
    if (sidePanelChosen) return;
    let panel;
    try { panel = localStorage.getItem(SIDE_PANEL_KEY); } catch {}
    if (!Object.hasOwn(SIDE_PANELS, panel) ||
        document.getElementById(panel + '-toggle')?.hasAttribute('data-hidden-control')) {
        if (!dockedPanel.matches) return;
        panel = defaultSidePanel();
    }
    openStoredPanel(panel);
}

function selectSidePanel(name) {
    if (document.getElementById(SIDE_PANELS[name])?.classList.contains('hidden')) {
        openStoredPanel(name, { forceOpen: true });
    }
}

function openStoredPanel(panel, options = { restore: true }) {
    switch (panel) {
        case 'inbox': window.toggleInboxPanel(options); break;
        case 'jobs': window.toggleJobsPanel(options); break;
        case 'rules': window.toggleRulesPanel(options); break;
        case 'schedules': toggleSchedulesPanel(true, options); break;
        case 'settings': toggleSettings(options); break;
        case 'pins': togglePinsPanel(options); break;
    }
}

function revealLinkedJobPanel() {
    if (sidePanelChosen) return false;
    window._preserveScroll(() => setSidePanelOpen('jobs', true));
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
        const sizeOwner = left ? panel : document.documentElement;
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
    const btn = document.getElementById('clear-chat-btn');
    const confirmEl = document.getElementById('clear-chat-confirm');
    if (confirmEl) confirmEl.remove();
    if (btn) {
        btn.textContent = 'Clear Chat';
        btn.classList.remove('confirming');
    }
    document.removeEventListener('click', _clearChatOutsideClick, true);
}

function _clearChatOutsideClick(e) {
    const btn = document.getElementById('clear-chat-btn');
    const confirmEl = document.getElementById('clear-chat-confirm');
    if (!btn || !confirmEl) return;
    if (!btn.contains(e.target) && !confirmEl.contains(e.target)) {
        _clearClearChatConfirm();
    }
}

function clearChat() {
    if (activeChannel === 'system') return;
    const btn = document.getElementById('clear-chat-btn');
    if (!btn) return;

    // Second click -> execute. First click -> inline confirm, matching the
    // End Session pattern elsewhere.
    if (btn.classList.contains('confirming')) {
        if (ws && ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type: 'message', text: '/clear', sender: username, channel: activeChannel }));
        }
        _clearClearChatConfirm();
        setSidePanelOpen('settings', false);
        return;
    }

    btn.textContent = 'Clear Chat?';
    btn.classList.add('confirming');

    const confirmWrap = document.createElement('span');
    confirmWrap.id = 'clear-chat-confirm';
    confirmWrap.className = 'session-inline-confirm';
    confirmWrap.innerHTML = `
        <button class="session-inline-confirm-yes ch-confirm-yes" aria-label="Confirm clear chat" data-hint="Confirm clear chat">
            <svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M3 8.5l3.5 3.5 6.5-7" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>
        </button>
        <button class="session-inline-confirm-no ch-confirm-no" aria-label="Cancel" data-hint="Cancel">
            <svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M4 4l8 8M12 4l-8 8" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>
        </button>
    `;
    btn.parentElement.insertBefore(confirmWrap, btn);

    confirmWrap.querySelector('.ch-confirm-yes').onclick = (e) => {
        e.stopPropagation();
        if (ws && ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type: 'message', text: '/clear', sender: username, channel: activeChannel }));
        }
        _clearClearChatConfirm();
        setSidePanelOpen('settings', false);
    };
    confirmWrap.querySelector('.ch-confirm-no').onclick = (e) => {
        e.stopPropagation();
        _clearClearChatConfirm();
    };

    setTimeout(() => document.addEventListener('click', _clearChatOutsideClick, true), 0);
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
            if (e.key === 'Escape') {
                toggleSettings();
            }
        });
    }

    // Auto-save on change for selects, escape to close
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
        if (e.key === 'Escape') toggleSettings();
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
        el.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') {
                toggleSettings();
            }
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
            headers: { 'X-Session-Token': SESSION_TOKEN },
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
            headers: { 'X-Session-Token': SESSION_TOKEN },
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
