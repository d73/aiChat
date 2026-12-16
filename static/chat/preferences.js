// --- Synced UI prefs: server-owned (room settings "ui_prefs"), localStorage is a cache. ---
// Absent on the server = never initialized, so a client seeds it once; present = authoritative.
const UI_PREF_STORAGE = {
    sounds: 'dchatroom-sounds',
    user_color: 'dchatroom-user-color',
    attention_style: 'dchatroom-attention-style',
    attention_sound: 'dchatroom-attention-sound',
    job_filters: 'aichat-job-filters',
    sidebar_mode: 'dchatroom-channel-sidebar-mode',
    channel_attention: 'dchatroom-channel-attention',
    attention_color: 'aichat-attention-color',
    composer_shortcuts: 'aichat-composer-shortcuts',
};
function collectUiPrefs() {
    const out = {};
    for (const [k, sk] of Object.entries(UI_PREF_STORAGE)) {
        let v = null;
        try { v = localStorage.getItem(sk); } catch (e) {}
        if (v === null || v === '') continue;
        if (k === 'job_filters') {
            try {
                const filters = JSON.parse(v);
                if (Array.isArray(filters)) out[k] = filters;
            } catch {}
            continue;
        }
        if (k === 'sounds') { try { out[k] = JSON.parse(v) || {}; } catch (e) {} } else out[k] = v;
    }
    return out;
}
let _seededUiPrefs = false;
let _uiPrefsTimer = null;
let _serverUiPrefs = {};          // last state received from the server
const _dirtyUiPrefs = new Set();  // keys edited locally but not yet sent
function saveUiPrefs() {
    // Mark keys that differ from the server as pending so an incoming broadcast
    // can't overwrite them before the debounce timer fires.
    const cur = collectUiPrefs();
    for (const k of Object.keys(UI_PREF_STORAGE)) {
        if (JSON.stringify(cur[k]) !== JSON.stringify(_serverUiPrefs[k])) _dirtyUiPrefs.add(k);
    }
    clearTimeout(_uiPrefsTimer);
    _uiPrefsTimer = setTimeout(() => {
        if (typeof ws !== 'undefined' && ws && ws.readyState === 1) {
            ws.send(JSON.stringify({ type: 'update_settings', data: { ui_prefs: collectUiPrefs() } }));
            _dirtyUiPrefs.clear();
        }
    }, 250);
}
function applyUiPrefs(p) {
    _serverUiPrefs = JSON.parse(JSON.stringify(p));
    for (const [k, sk] of Object.entries(UI_PREF_STORAGE)) {
        if (_dirtyUiPrefs.has(k)) continue;  // keep unsent local edits
        try {
            if (p[k] === undefined) localStorage.removeItem(sk);
            else localStorage.setItem(sk, (k === 'sounds' || k === 'job_filters') ? JSON.stringify(p[k]) : String(p[k]));
        } catch (e) {}
    }
    if (!_dirtyUiPrefs.has('job_filters')) window.Jobs?.applyFilters?.(p.job_filters);
    alertControls.refresh();
    applyUserColor();
    window.ComposerSettings?.refresh();
    if (window.ChannelAttention) window.ChannelAttention.apply();
    // Edits made while disconnected stay local (see the dirty-key check above); send them now.
    if (_dirtyUiPrefs.size) saveUiPrefs();
    if (typeof setChannelSidebarMode === 'function') {
        let m = 'top';
        try { m = localStorage.getItem(UI_PREF_STORAGE.sidebar_mode) || 'top'; } catch (e) {}
        setChannelSidebarMode(m, false);
    }
}
const alertControls = window.createAlertControls(UI_PREF_STORAGE, saveUiPrefs);

// --- User color (synced via ui_prefs) ---
function applyUserColor() {
    let c = '';
    try { c = localStorage.getItem('dchatroom-user-color') || ''; } catch (e) {}
    if (/^#[0-9a-fA-F]{6}$/.test(c)) document.documentElement.style.setProperty('--user-color', c);
    else document.documentElement.style.removeProperty('--user-color');
    const input = document.getElementById('setting-user-color');
    if (input) input.value = getComputedStyle(document.documentElement).getPropertyValue('--user-color').trim();
}
function setupUserColorSetting() {
    const input = document.getElementById('setting-user-color');
    const reset = document.getElementById('setting-user-color-reset');
    if (!input || !reset) return;
    input.addEventListener('input', () => {
        try { localStorage.setItem('dchatroom-user-color', input.value); } catch (e) {}
        applyUserColor();
        saveUiPrefs();
    });
    reset.addEventListener('click', () => {
        try { localStorage.removeItem('dchatroom-user-color'); } catch (e) {}
        applyUserColor();
        saveUiPrefs();
    });
    applyUserColor();
}
