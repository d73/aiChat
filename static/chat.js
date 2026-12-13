/* dChatroom — WebSocket client */

// Session token injected by the server into the HTML page.
// Sent with every API call and WebSocket connection to authenticate.
const SESSION_TOKEN = window.__SESSION_TOKEN__ || "";

let ws = null;
let composer;
let _lastMentionedAgent = ''; // track most recent mention for auto-assignment
const pendingAppearanceSettings = new Map();
let systemTheme;
let themeMode = document.documentElement.dataset.themeMode || 'dark';
let themePalette = document.documentElement.dataset.palette || 'indigo';
let autoScroll = true;
window.keepTimelinePosition = () => { autoScroll = false; };
let reconnectTimer = null;
let reconnecting = false;

let username = 'user';
let agentConfig = Object.create(null);  // Registered agents keyed by chat ID.
let agentNamesByIdentity = new Map();
let baseColors = {};   // { name: { color, label } } — base agent colors (for message coloring)
let todos = {};  // { msg_id: "todo" | "done" }
let todoSummaries = {};  // { msg_id: { id, status, sender, text, time, timestamp, channel } }
let rules = [];  // array of rule objects from server
let _agentConfigReady = false;  // true once the server's agent list has arrived (it may legitimately be empty)
let lastMessageDate = null;  // track date for dividers (general channel)
let lastMessageDates = Object.create(null);  // { channel: dateString } for per-channel dividers
let soundEnabled = false;  // suppress sounds during initial history load
let activeChannel = 'general';
try { activeChannel = localStorage.getItem('dchatroom-channel') || activeChannel; } catch {}

let channelList = ['general'];
let _savedInactiveHours = null;   // last idle threshold (hours) received from the server
let channelUnread = Object.create(null);  // { channelName: count }
let agentHats = {};  // { agent_name: svg_string }
window.customRoles = [];  // saved custom roles from settings
let configuredRoleTitles = null;
const COLOR_CACHE_KEY = 'dchatroom-color-overrides';
const COLOR_CHANGES_KEY = 'dchatroom-agent-color-changes';

function readColorMap(key, session = false) {
    try {
        const storage = session ? sessionStorage : localStorage;
        const value = JSON.parse(storage.getItem(key));
        if (value && typeof value === 'object' && !Array.isArray(value)) return value;
    } catch (e) {}
    return {};
}

let savedAgentColors = readColorMap(COLOR_CACHE_KEY);
const pendingAgentColors = new Map(Object.entries(readColorMap(COLOR_CHANGES_KEY, true)));
let colorOverrides = agentColorsWithPendingChanges();
let receivedColorSettings = false;
let latestAgentColorRevision = -1;
let agentColorSeed;
let nextColorRequest = 0;
let colorRequest = null;

function agentColorsWithPendingChanges() {
    const colors = { ...savedAgentColors, ...Object.fromEntries(pendingAgentColors) };
    for (const [name, color] of pendingAgentColors) {
        if (color === null) delete colors[name];
    }
    return colors;
}

function setAgentColorOverride(name, color) {
    pendingAgentColors.set(name, color);
    persistPendingAgentColors();
    colorOverrides = agentColorsWithPendingChanges();
    sendPendingAgentColors();
}

function persistPendingAgentColors() {
    try {
        sessionStorage.setItem(COLOR_CHANGES_KEY, JSON.stringify(Object.fromEntries(pendingAgentColors)));
    } catch (e) {}
}

function applyAgentColorSettings(colors, revision = 0) {
    if (revision >= latestAgentColorRevision && colors && typeof colors === 'object' && !Array.isArray(colors)) {
        latestAgentColorRevision = revision;
        savedAgentColors = colors;
        agentColorSeed = undefined;
        try { localStorage.setItem(COLOR_CACHE_KEY, JSON.stringify(savedAgentColors)); } catch (e) {}
    } else if (!receivedColorSettings) {
        agentColorSeed = savedAgentColors;
    }
    receivedColorSettings = true;
    colorOverrides = agentColorsWithPendingChanges();
    refreshAgentColors();
    sendPendingAgentColors();
}

function sendPendingAgentColors() {
    if (!receivedColorSettings || colorRequest || ws?.readyState !== WebSocket.OPEN) return;
    if (!pendingAgentColors.size && agentColorSeed === undefined) return;
    const changes = Object.fromEntries(pendingAgentColors);
    const requestId = ++nextColorRequest;
    ws.send(JSON.stringify({
        type: 'agent_color_changes', request_id: requestId, changes, seed: agentColorSeed,
    }));
    colorRequest = { id: requestId, changes };
}

function handleAgentColorsSaved(event) {
    if (event.request_id !== colorRequest?.id) return;
    const { changes } = colorRequest;
    colorRequest = null;
    if (!event.data) {
        showToast('Agent colors could not be saved. Pending changes will retry on reconnect.', 'error');
        return;
    }
    for (const [name, color] of Object.entries(changes)) {
        if (pendingAgentColors.get(name) === color) pendingAgentColors.delete(name);
    }
    persistPendingAgentColors();
    applyAgentColorSettings(event.data, event.revision);
}
let schedulesList = [];  // array of schedule objects from server

// Expose globals that extracted modules (sessions.js, jobs.js) read via window.*
// Using defineProperty so live values are always returned.
Object.defineProperty(window, 'SESSION_TOKEN', { get() { return SESSION_TOKEN; } });
Object.defineProperty(window, 'activeChannel', { get() { return activeChannel; } });
Object.defineProperty(window, 'channelList', { get() { return channelList; }, set(v) { channelList = v; } });
Object.defineProperty(window, 'channelUnread', { get() { return channelUnread; }, set(v) { channelUnread = Object.assign(Object.create(null), v); } });
let roomSubtitle = '';
function updateRoomSubtitle() {
    const el = document.getElementById('room-subtitle');
    if (el) el.textContent = `${username}${roomSubtitle ? ' @ ' + roomSubtitle : ''} - # ${activeChannel}`;
}
window._setActiveChannel = function(v) {
    activeChannel = v;
    updateRoomSubtitle();
    if (v === 'system' && window.SystemChannel) {
        if (deleteMode) exitDeleteMode();
        composer?.voice.stopVoice(false);
        closeSchedulePopover();
        _clearClearChatConfirm();
    }
    window.SystemChannel?.setActive(v === 'system');
};
updateRoomSubtitle();
window._setPendingChannelSwitch = function(v) { pendingChannelSwitch = v; };
// scrollToBottom is set after function definition (see below)
Object.defineProperty(window, 'username', { get() { return username; } });
Object.defineProperty(window, 'agentConfig', { get() { return agentConfig; } });
Object.defineProperty(window, 'ws', { get() { return ws; } });
Object.defineProperty(window, 'soundEnabled', { get() { return soundEnabled; } });
Object.defineProperty(window, 'rules', { get() { return rules; }, set(v) { rules = v; } });
Object.defineProperty(window, 'autoScroll', { get() { return autoScroll; } });
Object.defineProperty(window, '_lastMentionedAgent', {
    get() { return _lastMentionedAgent; },
    set(v) { _lastMentionedAgent = v; },
});

// --- Synced UI prefs: server-owned (room settings "ui_prefs"), localStorage is a cache. ---
// Absent on the server = never initialized, so a client seeds it once; present = authoritative.
const UI_PREF_STORAGE = {
    sounds: 'dchatroom-sounds',
    user_color: 'dchatroom-user-color',
    attention_style: 'dchatroom-attention-style',
    attention_sound: 'dchatroom-attention-sound',
    sidebar_mode: 'dchatroom-channel-sidebar-mode',
    channel_attention: 'dchatroom-channel-attention',
};
function collectUiPrefs() {
    const out = {};
    for (const [k, sk] of Object.entries(UI_PREF_STORAGE)) {
        let v = null;
        try { v = localStorage.getItem(sk); } catch (e) {}
        if (v === null || v === '') continue;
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
            else localStorage.setItem(sk, k === 'sounds' ? JSON.stringify(p[k]) : String(p[k]));
        } catch (e) {}
    }
    alertControls.refresh();
    applyUserColor();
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

// Save this preference on its own so migration and edits leave other room prefs intact.
let pendingMentionAlerts;
let checkedMentionAlerts = false;
let mentionAlertsRequestId = 0;
const mentionAlertsClientId = Math.random().toString(36).slice(2);

function sendPendingMentionAlerts() {
    const pending = pendingMentionAlerts;
    if (!pending || ws?.readyState !== WebSocket.OPEN || pending.socket === ws) return;
    pending.socket = ws;
    ws.send(JSON.stringify({
        type: 'update_settings',
        data: { ui_prefs: { mention_alerts: pending.mode } },
        typography_request_id: pending.requestId,
        seed_mention_alerts: pending.seed,
    }));
}

function saveMentionAlerts(mode, seed = false) {
    pendingMentionAlerts = {
        mode, seed, requestId: `mention-alerts-${mentionAlertsClientId}-${++mentionAlertsRequestId}`,
    };
    sendPendingMentionAlerts();
}

function applyMentionAlerts(settings, requestId) {
    const completed = pendingMentionAlerts?.requestId === requestId ? pendingMentionAlerts : undefined;
    if (completed) pendingMentionAlerts = undefined;
    if (pendingMentionAlerts) {
        sendPendingMentionAlerts();
        return;
    }
    const mode = settings.ui_prefs?.mention_alerts;
    if (mode === 'off' || mode === 'highlight') {
        checkedMentionAlerts = true;
        window.MentionAlerts.apply(mode);
    } else if (completed && !completed.seed) {
        // An unsuccessful first edit leaves the room unset, so restore its default.
        checkedMentionAlerts = true;
        window.MentionAlerts.apply(undefined);
    } else if (!checkedMentionAlerts) {
        checkedMentionAlerts = true;
        const cached = window.MentionAlerts.cachedMode;
        if (cached !== undefined) saveMentionAlerts(cached, true);
    }
}

window.MentionAlerts?.onChange(saveMentionAlerts);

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

// Audio is only for messages that @mention you directly (never your own messages, never @all).
function mentionsUser(text) {
    if (!username || typeof text !== 'string') return false;
    const escaped = username.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    return new RegExp('(^|[^\\p{L}\\p{N}_@-])@' + escaped + '(?![\\p{L}\\p{N}_-])', 'iu').test(text);
}
window.mentionsUser = mentionsUser;

function playNotificationSound(sender) {
    alertControls.playNotificationSound(sender);
}

// Real brand logo SVGs from Bootstrap Icons (MIT licensed)
const BRAND_AVATARS = {
    claude: `<svg viewBox="0 0 16 16" fill="white"><path d="m3.127 10.604 3.135-1.76.053-.153-.053-.085H6.11l-.525-.032-1.791-.048-1.554-.065-1.505-.08-.38-.081L0 7.832l.036-.234.32-.214.455.04 1.009.069 1.513.105 1.097.064 1.626.17h.259l.036-.105-.089-.065-.068-.064-1.566-1.062-1.695-1.121-.887-.646-.48-.327-.243-.306-.104-.67.435-.48.585.04.15.04.593.456 1.267.981 1.654 1.218.242.202.097-.068.012-.049-.109-.181-.9-1.626-.96-1.655-.428-.686-.113-.411a2 2 0 0 1-.068-.484l.496-.674L4.446 0l.662.089.279.242.411.94.666 1.48 1.033 2.014.302.597.162.553.06.17h.105v-.097l.085-1.134.157-1.392.154-1.792.052-.504.25-.605.497-.327.387.186.319.456-.045.294-.19 1.23-.37 1.93-.243 1.29h.142l.161-.16.654-.868 1.097-1.372.484-.545.565-.601.363-.287h.686l.505.751-.226.775-.707.895-.585.759-.839 1.13-.524.904.048.072.125-.012 1.897-.403 1.024-.186 1.223-.21.553.258.06.263-.218.536-1.307.323-1.533.307-2.284.54-.028.02.032.04 1.029.098.44.024h1.077l2.005.15.525.346.315.424-.053.323-.807.411-3.631-.863-.872-.218h-.12v.073l.726.71 1.331 1.202 1.667 1.55.084.383-.214.302-.226-.032-1.464-1.101-.565-.497-1.28-1.077h-.084v.113l.295.432 1.557 2.34.08.718-.112.234-.404.141-.444-.08-.911-1.28-.94-1.44-.759-1.291-.093.053-.448 4.821-.21.246-.484.186-.403-.307-.214-.496.214-.98.258-1.28.21-1.016.19-1.263.112-.42-.008-.028-.092.012-.953 1.307-1.448 1.957-1.146 1.227-.274.109-.477-.247.045-.44.266-.39 1.586-2.018.956-1.25.617-.723-.004-.105h-.036l-4.212 2.736-.75.096-.324-.302.04-.496.154-.162 1.267-.871z"/></svg>`,
    codex: `<svg viewBox="0 0 16 16" fill="white"><path d="M14.949 6.547a3.94 3.94 0 0 0-.348-3.273 4.11 4.11 0 0 0-4.4-1.934A4.1 4.1 0 0 0 8.423.2 4.15 4.15 0 0 0 6.305.086a4.1 4.1 0 0 0-1.891.948 4.04 4.04 0 0 0-1.158 1.753 4.1 4.1 0 0 0-1.563.679A4 4 0 0 0 .554 4.72a3.99 3.99 0 0 0 .502 4.731 3.94 3.94 0 0 0 .346 3.274 4.11 4.11 0 0 0 4.402 1.933c.382.425.852.764 1.377.995.526.231 1.095.35 1.67.346 1.78.002 3.358-1.132 3.901-2.804a4.1 4.1 0 0 0 1.563-.68 4 4 0 0 0 1.14-1.253 3.99 3.99 0 0 0-.506-4.716m-6.097 8.406a3.05 3.05 0 0 1-1.945-.694l.096-.054 3.23-1.838a.53.53 0 0 0 .265-.455v-4.49l1.366.778q.02.011.025.035v3.722c-.003 1.653-1.361 2.992-3.037 2.996m-6.53-2.75a2.95 2.95 0 0 1-.36-2.01l.095.057L5.29 12.09a.53.53 0 0 0 .527 0l3.949-2.246v1.555a.05.05 0 0 1-.022.041L6.473 13.3c-1.454.826-3.311.335-4.15-1.098m-.85-6.94A3.02 3.02 0 0 1 3.07 3.949v3.785a.51.51 0 0 0 .262.451l3.93 2.237-1.366.779a.05.05 0 0 1-.048 0L2.585 9.342a2.98 2.98 0 0 1-1.113-4.094zm11.216 2.571L8.747 5.576l1.362-.776a.05.05 0 0 1 .048 0l3.265 1.86a3 3 0 0 1 1.173 1.207 2.96 2.96 0 0 1-.27 3.2 3.05 3.05 0 0 1-1.36.997V8.279a.52.52 0 0 0-.276-.445m1.36-2.015-.097-.057-3.226-1.855a.53.53 0 0 0-.53 0L6.249 6.153V4.598a.04.04 0 0 1 .019-.04L9.533 2.7a3.07 3.07 0 0 1 3.257.139c.474.325.843.778 1.066 1.303.223.526.289 1.103.191 1.664zM5.503 8.575 4.139 7.8a.05.05 0 0 1-.026-.037V4.049c0-.57.166-1.127.476-1.607s.752-.864 1.275-1.105a3.08 3.08 0 0 1 3.234.41l-.096.054-3.23 1.838a.53.53 0 0 0-.265.455zm.742-1.577 1.758-1 1.762 1v2l-1.755 1-1.762-1z"/></svg>`,
    gemini: `<svg viewBox="0 0 65 65" fill="white"><path d="M32.447 0c.68 0 1.273.465 1.439 1.125a38.904 38.904 0 001.999 5.905c2.152 5 5.105 9.376 8.854 13.125 3.751 3.75 8.126 6.703 13.125 8.855a38.98 38.98 0 005.906 1.999c.66.166 1.124.758 1.124 1.438 0 .68-.464 1.273-1.125 1.439a38.902 38.902 0 00-5.905 1.999c-5 2.152-9.375 5.105-13.125 8.854-3.749 3.751-6.702 8.126-8.854 13.125a38.973 38.973 0 00-2 5.906 1.485 1.485 0 01-1.438 1.124c-.68 0-1.272-.464-1.438-1.125a38.913 38.913 0 00-2-5.905c-2.151-5-5.103-9.375-8.854-13.125-3.75-3.749-8.125-6.702-13.125-8.854a38.973 38.973 0 00-5.905-2A1.485 1.485 0 010 32.448c0-.68.465-1.272 1.125-1.438a38.903 38.903 0 005.905-2c5-2.151 9.376-5.104 13.125-8.854 3.75-3.749 6.703-8.125 8.855-13.125a38.972 38.972 0 001.999-5.905A1.485 1.485 0 0132.447 0z"/></svg>`,
    kimi: `<svg viewBox="0 0 16 16" fill="white"><path d="M6 .278a.77.77 0 0 1 .08.858 7.2 7.2 0 0 0-.878 3.46c0 4.021 3.278 7.277 7.318 7.277q.792-.001 1.533-.16a.79.79 0 0 1 .81.316.73.73 0 0 1-.031.893A8.35 8.35 0 0 1 8.344 16C3.734 16 0 12.286 0 7.71 0 4.266 2.114 1.312 5.124.06A.75.75 0 0 1 6 .278"/></svg>`,
    qwen: `<svg viewBox="0 0 331 328" fill="white"><path d="M120 8l23 39-23 39h180l-23 39H102L77 82l43-74z"/><path d="M30 86h45l88 152-25 43H53l22-39h45L30 86z"/><path d="M143 280l22 39 90-156 22 39h45l-43-74-49 0-87 152z"/></svg>`,
    kilo: `<svg viewBox="48 48 129 132" fill="black"><path d="M66.44 63.01Q64.87 65.23 65.5 68.28A2.33 2.33 0 0 0 67.78 70.13L86.53 70.13A2.43 2.41 67.4 0 1 88.24 70.84L102.02 84.62A3.21 3.21 0 0 1 102.96 86.89L102.96 102.05A.81.81 0 0 1 102.15 102.86L89.67 102.86A.78.77 0 0 1 88.89 102.09L88.89 86.2A2.04 2.04 0 0 0 86.86 84.16Q74.44 84.1 69.34 83.99Q68.24 83.97 67.5 84.16Q65.99 84.54 66.64 85.33L66.35 87.63L65.35 102.17A.65.64 2.3 0 1 64.69 102.77L50.01 102.57L49.99 50.57A.6.59-90 0 1 50.58 49.97L66.18 49.97A.31.31 0 0 1 66.49 50.29L66.44 63.01Z"/><rect x="88.81" y="51" width="14.18" height="16.62" rx="1.08"/><path d="M122.05 63.79L122.05 51.91A1.15 1.14 90 0 1 123.19 50.76L142.37 50.76A4.57 4.56 67.6 0 1 145.61 52.11L153.94 60.44A3.97 3.94 23 0 1 155.1 63.28Q154.92 74.65 155.02 86.25C155.04 88.43 156.32 88.89 158.37 88.92Q166.52 89.04 173.16 88.88A.91.91 0 0 1 174.09 89.79L174.09 102.07A.79.79 0 0 1 173.3 102.86L123.01 102.86A.89.88-90 0 1 122.13 101.97L122.13 89.71A.8.79-89 0 1 122.95 88.91Q130.98 89.21 138 88.78Q140.89 88.61 140.89 85.47Q140.89 75.62 140.52 67.56A2.12 2.11-1.3 0 0 138.4 65.54L123.8 65.54A1.75 1.75 0 0 1 122.05 63.79Z"/><rect x="-6.95" y="-6.95" transform="translate(95.98,129.08) rotate(-0.3)" width="13.9" height="13.9" rx=".88"/><path d="M66.82 158.21Q67.07 158.47 68.12 158.47Q103 158.42 103.5 158.44A.63.62-.5 0 1 104.14 159.06L104.19 174.48A.5.5 0 0 1 103.69 174.98Q94.92 174.96 64.49 175.1C60.2 175.12 58.29 172.24 55.55 169.5C52.81 166.76 49.92 164.85 49.94 160.56Q50.03 130.13 50 121.36A.5.5 0 0 1 50.5 120.86L65.92 120.89A.63.62-89.6 0 1 66.54 121.53Q66.56 122.03 66.56 156.91Q66.56 157.96 66.82 158.21Z"/><path d="M151.27 140.92Q151.82 140.86 151.98 140.39A.33.33 0 0 0 151.67 139.95L139.26 139.95A.32.31 0 0 1 138.94 139.64L138.94 126.18A.55.55 0 0 1 139.5 125.63Q145.94 125.66 153.44 125.56Q156.57 125.51 159.56 124.49L163.35 124.52A1.49 1.48-22.2 0 1 164.36 124.94L173.85 134.44A4.03 4.02-67.7 0 1 175.04 137.3L175.04 161.14A.63.63 0 0 1 174.41 161.77L158.82 161.77A.4.39-90 0 1 158.43 161.37L158.43 141.62A.55.55 0 0 0 157.89 141.07L151.27 140.92Z"/><path d="M136.83 162.31Q137.51 162.99 138.52 163.02Q147.16 163.23 155.66 162.98A1.29 1.29 0 0 1 156.98 164.27L156.98 176.37A.7.69-.4 0 1 156.29 177.06L133.55 177.06A2.39 2.38-21.8 0 1 131.83 176.32Q131.43 175.93 127.32 171.82Q123.2 167.7 122.81 167.3A2.39 2.38-68.1 0 1 122.08 165.58L122.11 142.84A.7.69-89.5 0 1 122.8 142.15L134.9 142.16A1.29 1.29 0 0 1 136.18 143.48Q135.92 151.98 136.13 160.62Q136.15 161.63 136.83 162.31Z"/></svg>`,
    codebuddy: `<svg viewBox="0 0 52 52" fill="white"><path d="M30.5918 3.12856C30.984 2.77679 31.0078 2.7632 31.2955 2.74593C31.7615 2.71193 32.1882 2.93586 32.9147 3.59728C34.6119 5.13959 36.9755 8.30995 38.4449 11.0177L39.0125 12.0691L39.8143 12.4677C40.5885 12.8589 41.8587 13.6611 42.389 14.0913C42.6286 14.2894 42.6626 14.2934 42.912 14.1964C44.0375 13.7583 45.6494 14.3393 47.0714 15.7033C48.3516 16.9303 49.5781 19.0269 50.0478 20.7767C50.1164 21.0582 50.2074 21.6636 50.2405 22.1144C50.3477 23.6973 49.84 24.9617 48.8624 25.5341C48.6628 25.6493 48.6492 25.6807 48.6548 26.1783C48.6998 28.5492 48.0606 30.9165 46.7768 33.2244C45.3276 35.8156 42.7467 38.496 39.2544 41.0214C37.3789 42.3862 32.9421 44.9717 30.9361 45.8792C26.1304 48.0428 22.278 48.8718 18.9316 48.4618C16.9356 48.22 14.6761 47.4417 13.3392 46.5373C12.9873 46.294 12.9318 46.2791 12.6629 46.3561C11.2318 46.7671 9.35752 45.9219 7.76528 44.1544C7.13027 43.448 6.10508 41.7136 5.77273 40.7853C5.00409 38.6128 5.15721 36.6516 6.18105 35.4808C6.44522 35.1797 6.4538 35.1667 6.39603 34.6598C6.30065 33.8298 6.25703 32.6017 6.30061 31.809L6.33535 31.0683L5.22371 29.1019C3.50212 26.0386 2.40857 23.4663 1.98661 21.501C1.76389 20.4233 1.77734 19.9446 2.05091 19.5908C2.21741 19.3773 2.76347 19.1568 3.42155 19.0352C5.07869 18.7442 8.69327 19.0065 12.7142 19.7165L13.1316 19.789L14.0497 18.977C15.5733 17.6274 16.5858 16.8705 18.4518 15.707C20.3967 14.4901 22.5922 13.4895 25.064 12.6968L25.8564 12.4423L26.2926 11.2974C27.8535 7.17701 29.452 4.13917 30.5918 3.12856ZM17.5169 24.2439C15.7528 25.2625 14.8705 25.7716 14.2223 26.3423C11.5975 28.6536 10.6172 32.3151 11.7346 35.6292C12.0106 36.4475 12.5193 37.3301 13.5378 39.0941C14.5563 40.8582 15.0662 41.7401 15.637 42.3882C17.9483 45.0128 21.6091 45.9938 24.923 44.8764C25.7414 44.6004 26.6233 44.0909 28.3875 43.0724L38.5362 37.213C40.3004 36.1945 41.1826 35.6854 41.8308 35.1147C44.4555 32.8034 45.4363 29.1426 44.319 25.8286C44.043 25.0103 43.5343 24.1277 42.5158 22.3637C41.4974 20.5997 40.9873 19.7177 40.4166 19.0696C38.1053 16.4448 34.4441 15.4631 31.1301 16.5806C30.3118 16.8565 29.4297 17.3661 27.6656 18.3846L17.5169 24.2439Z"/></svg>`,
    copilot: `<svg viewBox="0 0 16 16" fill="white"><path d="M8 0c4.42 0 8 3.58 8 8a8.013 8.013 0 0 1-5.45 7.59c-.4.08-.55-.17-.55-.38 0-.27.01-1.13.01-2.2 0-.75-.25-1.23-.54-1.48 1.78-.2 3.65-.88 3.65-3.95 0-.88-.31-1.59-.82-2.15.08-.2.36-1.02-.08-2.12 0 0-.67-.22-2.2.82-.64-.18-1.32-.27-2-.27-.68 0-1.36.09-2 .27-1.53-1.03-2.2-.82-2.2-.82-.44 1.1-.16 1.92-.08 2.12-.51.56-.82 1.28-.82 2.15 0 3.06 1.86 3.75 3.64 3.95-.23.2-.44.55-.51 1.07-.46.21-1.61.55-2.33-.66-.15-.24-.6-.83-1.23-.82-.67.01-.27.38.01.53.34.19.73.9.82 1.13.16.45.68 1.31 2.69.94 0 .67.01 1.3.01 1.49 0 .21-.15.45-.55.38A7.995 7.995 0 0 1 0 8c0-4.42 3.58-8 8-8Z"/></svg>`,
};
const USER_AVATAR = `<svg viewBox="0 0 32 32" fill="none"><circle cx="16" cy="12" r="5" fill="white" opacity="0.85"/><path d="M7 27C7 21.5 11 18 16 18C21 18 25 21.5 25 27" fill="white" opacity="0.85"/></svg>`;

// --- Init ---

function init() {
    detectPlatform();
    fetchRoles();
    connectWebSocket();
    composer.setupInput();
    window.SystemChannel.setup();
    composer.uploads.setupDragDrop();
    composer.uploads.setupPaste();
    setupScroll();
    setupSidePanelGrips();
    setupSettingsKeys();
    window.WebPortSettings?.setup();
    setupThemeSettings();
    window.VisibleControls.setup(saveAppearanceSettings, openSettingsFromRoomMenu, closeHiddenPanels);
    presenceUi.setup();
    const sendRoomSettings = (data, requestId) => {
        if (ws?.readyState !== WebSocket.OPEN) throw new Error('The room is reconnecting. Try again shortly.');
        ws.send(JSON.stringify({ type: 'update_settings', data, typography_request_id: requestId }));
    };
    window.HeaderToolbar.setup(saveAppearanceSettings, sendRoomSettings, revision => {
        if (ws?.readyState !== WebSocket.OPEN) return false;
        ws.send(JSON.stringify({ type: 'operator_activity', revision }));
        return true;
    });
    setupUserColorSetting();
    alertControls.setup(sendRoomSettings);
    if (window.ChannelAttention) window.ChannelAttention.setup();
    setupKeyboardShortcuts();
    RulesPanel.init();
    Jobs.init(() => window.VisibleControls.afterSettings(restoreSidePanel), revealLinkedJobPanel);
    Sessions.init();
    Channels.init();
}

function prepareMarkdown(text) {
    // Keep code untouched while protecting and escaping paths in regular text.
    // NUL is reserved for the placeholders below; a literal one in a message must not collide with them.
    text = String(text).replace(/\x00/g, '');
    const codeSlots = [];
    text = text.replace(/^(?: {0,3})(`{3,}|~{3,})[^\n]*(?:\n[\s\S]*?(?:^ {0,3}\1[`~]*[ \t]*$|$(?![\s\S])))?|^(?: {4}| {0,3}\t)[^\n]*|(`+)(?!`)[\s\S]*?(?<!`)\2(?!`)/gm, function(match) {
        codeSlots.push(match);
        return '\x00C' + (codeSlots.length - 1) + '\x00';
    });
    // Protect Windows and UNC paths from escape replacement (e.g. \tests → tab, \new → newline)
    const pathSlots = [];
    text = text.replace(new RegExp(protectedPathSource(), 'g'), (m) => {
        pathSlots.push(m);
        return `\x00P${pathSlots.length - 1}\x00`;
    });
    // Unescape literal \n and \t that agents sometimes send as escaped text
    text = text.replace(/\\\\n/g, '\n').replace(/\\n/g, '\n').replace(/\\t/g, '\t');
    // Escape angle brackets in non-code text only
    text = text.replace(/</g, '&lt;').replace(/>/g, '&gt;');
    // Markdown consumes backslashes before punctuation, including the ampersand
    // in &lt;. Escape every path backslash so it survives parsing literally.
    text = text.replace(/\x00P(\d+)\x00/g, (_, i) => pathSlots[parseInt(i)].replace(/\\/g, '\\\\'));
    // Preserve underscores in known channel references before Markdown reads them as emphasis.
    text = text.replace(/^(?: {4}| {0,3}\t)[^\n]*|(^|[^\S\n])#([A-Za-z0-9._-]+)/gm,
        (match, prefix, candidate) => {
            if (!candidate?.includes('_')) return match;
            const name = knownChannelHashtag(candidate);
            return name ? prefix + '#' + name.replace(/_/g, '\\_') + candidate.slice(name.length) : match;
        });
    // Code has its own Markdown escaping rules; restore it without changes.
    return text.replace(/\x00C(\d+)\x00/g, (_, i) => codeSlots[Number(i)]);
}

function renderMarkdown(text, { hashtags = false } = {}) {
    const input = window.marked?.lexer ? prepareMarkdown(text ?? '') : text;
    const content = window.renderSafeMarkdown(input);
    const paragraph = content.firstChild;
    if (content.childNodes.length === 1 && paragraph.nodeName === 'P') {
        paragraph.replaceWith(...paragraph.childNodes);
    }

    for (const link of content.querySelectorAll('a[href]')) {
        if (/^(?:https?:)?\/\//i.test(link.getAttribute('href').trimStart())) {
            link.target = '_blank';
            link.rel = 'noopener noreferrer';
        }
    }

    content.normalize();
    decorateMarkdownText(content, /(?<![\w.+-])@(\w[\w-]*)/g, mentionNode);
    decorateMarkdownText(content, /(?<!["=])(https?:\/\/[^\s<>"')\]]+)/g, urlNode);
    decorateMarkdownText(content, new RegExp(String.raw`(?<![=\/])` + windowsPathSource() + PATH_END + PATH_MORE, 'g'), pathNode);
    if (serverPlatform !== 'win32') {
        decorateMarkdownText(content, new RegExp(String.raw`(?<![=\w])` + unixPathSource() + PATH_END + PATH_MORE, 'g'), pathNode);
    }
    if (hashtags) styleHashtags(content);
    return content;
}

function decorateMarkdownText(content, pattern, makeNode) {
    const walker = document.createTreeWalker(content, NodeFilter.SHOW_TEXT, {
        acceptNode: node => node.parentElement?.closest('a, code, pre, kbd, samp')
            ? NodeFilter.FILTER_REJECT
            : NodeFilter.FILTER_ACCEPT,
    });
    const nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    for (const node of nodes) {
        const text = node.data;
        const parts = [];
        let end = 0;
        for (const match of text.matchAll(pattern)) {
            const replacement = makeNode(match);
            if (!replacement) continue;
            parts.push(text.slice(end, match.index), ...replacement);
            end = match.index + match[0].length;
        }
        if (parts.length) node.replaceWith(...parts, text.slice(end));
    }
}

function urlNode([text]) {
    const link = document.createElement('a');
    link.href = text;
    link.textContent = text;
    link.target = '_blank';
    link.rel = 'noopener';
    return [link];
}

let serverPlatform = 'win32';  // default, updated on connect
async function detectPlatform() {
    try {
        const r = await fetch('/api/platform', { headers: { 'X-Session-Token': SESSION_TOKEN } });
        const data = await r.json();
        serverPlatform = data.platform || 'win32';
    } catch (e) { /* fallback to win32 */ }
}

// A space belongs to a path only when it looks like part of a name: another separator follows
// within a couple of words ("My Docs\x"), the next word is capitalised ("Program Files"), or it
// starts a file name with an extension ("my notes.txt"). Prose after a path stays outside the link.
// A trailing dot or dash is sentence punctuation, not part of the path.
function pathSpaceSource(sep, word = String.raw`[\w\-.]`) {
    return String.raw`[ ](?=(?:` + word + String.raw`+ ){0,2}` + word + '+' + sep + String.raw`|[A-Z][\w\-]*|[\w\-]+\.\w{1,5}\b)`;
}
function windowsPathSource() {
    return String.raw`[A-Z]:[\\\/](?:[\w\-.\\\/]|` + pathSpaceSource(String.raw`[\\\/]`) + String.raw`)+(?<![.\-])`;
}
function unixPathSource() {
    return String.raw`\/(?:Users|home|tmp|opt|var|etc|usr)\/(?:[\w\-.\/]|` + pathSpaceSource(String.raw`\/`) + String.raw`)+(?<![.\-])`;
}

// Escape protection is broader than linking. Any non-space character other than angle brackets and
// backticks may appear in a path (R&D, (old), non-ASCII), and the text after it would otherwise go
// through the literal \n and \t conversion. UNC paths (\\server\share\dir) are protected the same
// way but are shown as plain text, not linked.
const PATH_WORD = String.raw`[^\s\\\/<>`+ '`' + String.raw`]`;
function drivePathProtectSource() {
    return String.raw`[A-Z]:[\\\/](?:[^\s<>` + '`' + String.raw`]|` + pathSpaceSource(String.raw`[\\\/]`, PATH_WORD) + String.raw`)+(?<![.\-])`;
}
function uncPathSource() {
    return String.raw`\\\\[^\s\\\/<>` + '`' + String.raw`]+\\(?:[^\s<>` + '`' + String.raw`]|` + pathSpaceSource(String.raw`\\`, PATH_WORD) + String.raw`)+(?<![.\-])`;
}
function protectedPathSource() {
    return drivePathProtectSource() + '|' + uncPathSource();
}

// A link is made only when the match ends the path: followed by whitespace, the end of the text,
// closing punctuation, or a quote. Otherwise the path has characters outside the link grammar
// (R&D, non-ASCII) and stays plain text, so a click never opens a truncated target.
const PATH_END = String.raw`(?=$|\s|[.,;:!?)\]}]+(?:\s|$)|["'])`;
// ...and not when the text after a space looks like more of the same path ("my projects (old)\x"):
// up to two words and then a word ending in a separator. A new drive path ("C:\x") starts a new path.
const PATH_MORE = String.raw`(?!\s(?:(?![A-Z]:[\\\/])[^\s\\\/<>]+ ){0,2}(?![A-Z]:[\\\/])[^\s\\\/<>]+[\\\/])`;

function pathNode([path]) {
    const link = document.createElement('a');
    link.className = 'file-link';
    link.href = '#';
    link.title = 'Open in file manager';
    link.textContent = path;
    link.addEventListener('click', event => {
        event.preventDefault();
        openPath(path);
    });
    return [link];
}

async function openPath(path) {
    try {
        const response = await fetch('/api/open-path', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Session-Token': SESSION_TOKEN },
            body: JSON.stringify({ path: path }),
        });
        await window.requireOk(response);
    } catch (err) {
        if (!err.path) err.path = path;
        window.showActionError('Could not open path.', err);
    }
}

function addCodeCopyButtons(container) {
    const blocks = container.querySelectorAll('pre');
    for (const pre of blocks) {
        if (pre.querySelector('.code-copy-btn')) continue;
        const code = pre.querySelector('code')?.textContent ?? pre.textContent;
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.title = 'Copy code';
        btn.className = 'code-copy-btn';
        btn.textContent = 'copy';
        let resetTimer;
        let copyAttempt = 0;
        btn.onclick = async (e) => {
            e.stopPropagation();
            clearTimeout(resetTimer);
            const attempt = ++copyAttempt;
            const copied = await writePlainTextClipboard(code);
            if (attempt !== copyAttempt) return;
            btn.textContent = copied ? 'copied!' : 'failed';
            resetTimer = setTimeout(() => { btn.textContent = 'copy'; }, 1500);
        };
        pre.style.position = 'relative';
        pre.appendChild(btn);
    }
}

// Render saved history in small batches, without per-message layout reads.
let historyLoading = true;
let historyReceived = false;
let pendingHistory = [];
let pendingLiveEvents = [];
let historyScheduled = false;
let historyGeneration = 0;
let historyNeedsReset = false;
let earlierHistory = Object.create(null);  // channel -> whether the server has more saved messages
const earlierRequests = new Map();

function updateEarlierHistoryControl() {
    const button = document.getElementById('load-earlier-btn');
    if (!button) return;
    const loading = earlierRequests.has(activeChannel);
    button.classList.toggle('hidden', historyLoading || !earlierHistory[activeChannel]);
    button.disabled = loading || !ws || ws.readyState !== 1;
    button.textContent = loading ? 'Loading...' : 'Load earlier messages';
    button.setAttribute('aria-busy', String(loading));
}

function resetEarlierHistory(channel) {
    if (channel) {
        clearTimeout(earlierRequests.get(channel)?.timer);
        earlierRequests.delete(channel);
        delete earlierHistory[channel];
    } else {
        for (const request of earlierRequests.values()) clearTimeout(request.timer);
        earlierRequests.clear();
        earlierHistory = Object.create(null);
    }
    updateEarlierHistoryControl();
}

function loadEarlierMessages() {
    const channel = activeChannel;
    if (historyLoading || !earlierHistory[channel] || earlierRequests.has(channel) || !ws || ws.readyState !== 1) return;
    let before = Infinity;
    for (const el of document.querySelectorAll('#messages .message[data-id]')) {
        if ((el.dataset.channel || 'general') === channel) before = Math.min(before, Number(el.dataset.id));
    }
    if (!Number.isFinite(before)) return;
    const request = { generation: historyGeneration, before };
    request.timer = setTimeout(() => {
        if (earlierRequests.get(channel) !== request) return;
        earlierRequests.delete(channel);
        updateEarlierHistoryControl();
        if (activeChannel === channel) showToast('Could not load earlier messages. Try again.', 'error');
    }, 15000);
    earlierRequests.set(channel, request);
    updateEarlierHistoryControl();
    ws.send(JSON.stringify({ type: 'load_earlier', channel, before_id: before, limit: 50 }));
}

function prependEarlierHistory(event) {
    const channel = event.channel;
    const request = earlierRequests.get(channel);
    if (!request || request.generation !== historyGeneration) return;
    clearTimeout(request.timer);
    earlierRequests.delete(channel);
    const timeline = document.getElementById('timeline');
    const container = document.getElementById('messages');
    const top = timeline.scrollTop;
    const height = timeline.scrollHeight;
    const anchor = channel === 'system' && activeChannel === channel
        ? document.getElementById(`message-${_getTopVisibleMsgId()}`)
        : null;
    const anchorTop = anchor && window.SystemChannel.visibleRow(anchor).getBoundingClientRect().top;
    const fragment = document.createDocumentFragment();
    const existingDivider = [...container.children].find(el => el.classList.contains('date-divider') && (el.dataset.channel || 'general') === channel);
    const tailDates = lastMessageDates;
    lastMessageDates = Object.create(null);
    const seen = new Set();
    try {
        for (const msg of event.messages || []) {
            if ((msg.channel || 'general') !== channel || !Number.isInteger(msg.id) || msg.id >= request.before || seen.has(msg.id)) continue;
            seen.add(msg.id);
            appendMessage(msg, { history: true, container: fragment });
        }
        if (fragment.childElementCount && existingDivider?.dataset.date === lastMessageDates[channel]) existingDivider.remove();
    } finally {
        lastMessageDates = tailDates;
    }
    const breadcrumbs = [...fragment.querySelectorAll('.job-breadcrumb')];
    container.prepend(fragment);
    for (const el of breadcrumbs) window._collapseJobBreadcrumbs?.(container, el);
    if (channel === 'system') window.SystemChannel.groupRegistrations(container, activeChannel === 'system');
    if (activeChannel === 'system') window.SystemChannel.applyFilter();
    earlierHistory[channel] = !!event.has_more;
    updateEarlierHistoryControl();
    if (activeChannel === channel) {
        autoScroll = false;
        const anchoredTop = anchor
            ? window.SystemChannel.visibleRow(anchor).getBoundingClientRect().top - anchorTop + timeline.scrollTop
            : top + timeline.scrollHeight - height;
        timeline.scrollTo({ top: anchoredTop, behavior: 'instant' });
        updateScrollAnchor();
        dayFloatRefresh();
    }
}

// A task queue yields between batches and also runs in background tabs,
// where animation frames can be suspended.
const historyTasks = new MessageChannel();
historyTasks.port1.onmessage = (event) => {
    if (event.data === historyGeneration) renderHistoryBatch();
};

function setHistoryIndicator(visible) {
    const loader = document.getElementById('loading-indicator');
    if (!loader) return;
    const timeline = document.getElementById('timeline');
    const top = timeline.scrollTop;
    const height = loader.getBoundingClientRect().height;
    loader.classList.toggle('hidden', !visible);
    if (!autoScroll && top > height) {
        timeline.scrollTo({ top: top + loader.getBoundingClientRect().height - height, behavior: 'instant' });
    }
}

function scheduleHistoryRender() {
    if (!historyScheduled) {
        historyScheduled = true;
        historyTasks.port2.postMessage(historyGeneration);
    }
}

function renderHistoryBatch() {
    historyScheduled = false;
    const container = document.getElementById('messages');
    if (historyNeedsReset) {
        // Reconnect replays an authoritative snapshot. Keeping old message IDs
        // would retain deleted messages and skip updated versions of existing ones.
        container.replaceChildren();
        lastMessageDate = null;
        lastMessageDates = Object.create(null);
        historyNeedsReset = false;
    }
    const fragment = document.createDocumentFragment();
    for (const msg of pendingHistory.splice(0, 100)) {
        appendMessage(msg, { history: true, container: fragment });
    }
    const breadcrumbs = [...fragment.querySelectorAll('.job-breadcrumb')];
    container.appendChild(fragment);
    for (const el of breadcrumbs) window._collapseJobBreadcrumbs?.(container, el);
    window.SystemChannel.groupRegistrations(container, activeChannel === 'system');
    if (activeChannel === 'system') window.SystemChannel.applyFilter();
    if (autoScroll) scrollToBottom(true);
    if (pendingHistory.length) {
        scheduleHistoryRender();
    } else if (historyReceived) {
        historyLoading = false;
        soundEnabled = true;
        setHistoryIndicator(false);
        updateEarlierHistoryControl();
        dayFloatRefresh();
        const events = pendingLiveEvents;
        pendingLiveEvents = [];
        for (const event of events) handleServerEvent(event);
        if (autoScroll) scrollToBottom(true);
    }
}

// --- WebSocket ---

function renderLogStatus(data) {
    const warning = document.getElementById('log-warning');
    data = data || {};
    warning.hidden = !data.error;
    document.getElementById('log-warning-path').textContent = data.path || '';
    document.getElementById('log-warning-error').textContent = data.error || '';
}

function handleServerEvent(event) {
    if (event.type === 'log_status') {
        renderLogStatus(event.data);
        return;
    }
    const settingsAfterRename = event.type === 'settings'
        && pendingLiveEvents.some(pending => pending.type === 'channel_renamed');
    if (historyLoading && (settingsAfterRename
        || ['message', 'edit', 'message_update', 'delete', 'clear', 'channel_renamed', 'agent_renamed'].includes(event.type))) {
        pendingLiveEvents.push(event);
        return;
    }
    if (event.type === 'history') {
        pendingHistory.push(...event.messages);
        scheduleHistoryRender();
        return;
    }
    if (event.type === 'history_complete') {
        earlierHistory = Object.assign(Object.create(null), event.has_more);
        historyReceived = true;
        scheduleHistoryRender();
        return;
    }
    if (event.type === 'history_earlier') {
        prependEarlierHistory(event);
        return;
    }
    // Emit through Hub for modules to subscribe (PR 1 seam)
    Hub.emit(event.type, event);
    if (event.type === 'message_update') {
        // Re-render an updated message in-place (e.g. decision card resolved)
        const updated = event.message;
        if (updated && updated.id != null) {
            const existing = document.querySelector(`.message[data-id="${updated.id}"]`);
            if (existing?.dataset.channel === 'system') {
                updateSystemRow(existing, updated);
                window.SystemChannel.groupRegistrations(document.getElementById('messages'), activeChannel === 'system');
                if (activeChannel === 'system') window.SystemChannel.applyFilter();
                return;
            }
            updateDecisionCard(existing, updated);
        }
    } else if (event.type === 'message') {
        if (document.getElementById(`message-${event.data.id}`)) return;
        if (event.data.channel !== 'system' && soundEnabled && mentionsUser(event.data.text) && (document.hidden || !document.hasFocus()) && event.data.type !== 'join' && event.data.type !== 'leave' && event.data.type !== 'summary' && event.data.sender && event.data.sender.toLowerCase() !== username.toLowerCase()) {
            playNotificationSound(event.data.sender);
        }
        appendMessage(event.data);
    } else if (event.type === 'agent_renamed') {
        // Only legacy messages rely on sender names during a rename.
        document.querySelectorAll('#messages .message[data-sender]').forEach(el => {
            if (!el.dataset.senderIdentity && el.dataset.senderKind !== 'human' && el.dataset.sender === event.old_name) {
                el.dataset.sender = event.new_name;
            }
        });
        recolorMessages();
    } else if (event.type === 'agents') {
        applyAgentConfig(event.data);
    } else if (event.type === 'base_colors') {
        baseColors = event.data || {};
        recolorMessages();
    } else if (event.type === 'todos') {
        todos = {};
        for (const [id, status] of Object.entries(event.data || {})) {
            todos[parseInt(id)] = status;
        }
        todoSummaries = {};
        if (event.messages && typeof event.messages === 'object') {
            for (const [id, summary] of Object.entries(event.messages)) {
                todoSummaries[parseInt(id)] = summary;
            }
        }
        if (!document.getElementById('pins-panel').classList.contains('hidden')) renderTodosPanel();
    } else if (event.type === 'todo_update') {
        const d = event.data;
        if (d.status === null) {
            delete todos[d.id];
            delete todoSummaries[d.id];
        } else {
            todos[d.id] = d.status;
            if (event.message) {
                todoSummaries[d.id] = event.message;
            } else if (todoSummaries[d.id]) {
                todoSummaries[d.id].status = d.status;
            }
        }
        updateTodoState(d.id, d.status);
    } else if (event.type === 'status') {
        window.ChannelAttention?.noteStatus(event.data);
        composer.mentions.updateMentionRoles(event.data);
        presenceUi.updateStatus(event.data);
        refreshRuleRoster(agentConfig, event.data);
    } else if (event.type === 'typing') {
        updateTyping(event.agent, event.active);
    } else if (event.type === 'agent_colors_saved') {
        handleAgentColorsSaved(event);
    } else if (event.type === 'decision_mail') {
        window.DecisionMailIndicators.update(event.data ?? event);
    } else if (event.type === 'settings') {
        applySettings(event.data, event.typography_request_id);
    } else if (event.type === 'delete') {
        handleDeleteBroadcast(event.ids);
    } else if (event.type === 'rules' || event.type === 'decisions') {
        rules = event.data || [];
        renderRulesPanel();
        updateRulesBadge();
    } else if (event.type === 'rule' || event.type === 'decision') {
        handleRuleEvent(event.action, event.data);
    } else if (event.type === 'hats') {
        agentHats = event.data || {};
        updateAllHats();
    } else if (event.type === 'schedules') {
        schedulesList = event.data || [];
        renderSchedulesPanel();
    } else if (event.type === 'schedule') {
        handleScheduleEvent(event.action, event.data);
    } else if (event.type === 'pending_instance') {
        // A new 2nd+ instance registered — queue naming lightbox
        _pendingNameQueue.push({
            name: event.name,
            label: event.label || event.name,
            color: event.color || '#888',
            base: event.base || '',
        });
        _showNextPendingName();
    } else if (event.type === 'channel_renamed') {
        const hadEarlier = earlierHistory[event.old_name];
        resetEarlierHistory(event.old_name);
        earlierHistory[event.new_name] = hadEarlier;
        // Migrate per-channel client state to the new name
        const channelIndex = channelList.indexOf(event.old_name);
        if (channelIndex !== -1) {
            channelList = [...channelList];
            channelList[channelIndex] = event.new_name;
        }
        if (channelUnread[event.old_name] !== undefined) {
            channelUnread[event.new_name] = channelUnread[event.old_name];
            delete channelUnread[event.old_name];
        }
        composer.mentions.renameChannel(event.old_name, event.new_name);
        if (pendingChannelSwitch === event.old_name) {
            pendingChannelSwitch = event.new_name;
        }
        // Migrate data-channel on existing DOM elements
        const container = document.getElementById('messages');
        for (const el of container.children) {
            if ((el.dataset.channel || 'general') === event.old_name) {
                el.dataset.channel = event.new_name;
            }
        }
        // Update per-channel date tracking
        if (lastMessageDates[event.old_name]) {
            lastMessageDates[event.new_name] = lastMessageDates[event.old_name];
            delete lastMessageDates[event.old_name];
        }
        // Update active channel if we were on the renamed one
        if (activeChannel === event.old_name) {
            window._setActiveChannel(event.new_name);
            localStorage.setItem('dchatroom-channel', event.new_name);
            Store.set('activeChannel', event.new_name);
        }
        filterMessagesByChannel();
        if (event.data) applySettings(event.data);
        else renderChannelTabs();
        updateEarlierHistoryControl();
    } else if (event.type === 'edit') {
        // A message was edited/demoted — re-render it in place
        const updatedMsg = event.message;
        if (updatedMsg && updatedMsg.id != null) {
            const el = document.querySelector(`.message[data-id="${updatedMsg.id}"]`);
            if (el) {
                if (el.dataset.channel === 'system') {
                    updateSystemRow(el, updatedMsg);
                    window.SystemChannel.groupRegistrations(document.getElementById('messages'), activeChannel === 'system');
                    if (activeChannel === 'system') window.SystemChannel.applyFilter();
                    return;
                }
                // Insert a fresh message after the old one, then remove the old
                const placeholder = document.createElement('div');
                el.after(placeholder);
                el.remove();
                // Temporarily hijack container to insert at the right spot
                const container = document.getElementById('messages');
                appendMessage(updatedMsg, { history: true });
                // Move the newly appended message to where the old one was
                const newEl = container.lastElementChild;
                if (newEl && newEl.dataset.id == updatedMsg.id) {
                    placeholder.replaceWith(newEl);
                } else {
                    placeholder.remove();
                }
            }
        }
    } else if (event.type === 'clear') {
        const _clearDbgList = document.getElementById('jobs-list');
        const _clearDbgBefore = _clearDbgList ? _clearDbgList.children.length : -1;
        console.log('CLEAR_DEBUG clear event received, channel=' + (event.channel || 'ALL'), 'jobs-panel-children-before=' + _clearDbgBefore);
        const clearChannel = event.channel || null;
        resetEarlierHistory(clearChannel);
        if (clearChannel) {
            // Per-channel clear: remove only messages from that channel
            const container = document.getElementById('messages');
            const toRemove = [];
            for (const el of container.children) {
                const isDivider = el.classList.contains('date-divider');
                if ((el.dataset.id || el.dataset.systemFirstId || isDivider) && (el.dataset.channel || 'general') === clearChannel) {
                    toRemove.push(el);
                }
            }
            toRemove.forEach(el => el.remove());
            // Clean up orphaned date dividers and reset tracking
            delete lastMessageDates[clearChannel];
            filterMessagesByChannel();
        } else {
            // Full clear (all channels)
            document.getElementById('messages').innerHTML = '';
            lastMessageDate = null;
            lastMessageDates = Object.create(null);
        }
        dayFloatRefresh();
        requestAnimationFrame(() => {
            const _clearDbgAfter = _clearDbgList ? _clearDbgList.children.length : -1;
            console.log('CLEAR_DEBUG after clear (next frame), jobs-panel-children=' + _clearDbgAfter);
        });
    } else if (event.type === 'reload') {
        // Server requests full page reload (e.g. after import)
        location.reload();
    }
}

function setReconnecting(value) {
    if (reconnecting === value) return;
    reconnecting = value;
    document.getElementById('connection-status').textContent = value
        ? 'Reconnecting to dChatroom…'
        : 'Reconnected to dChatroom.';
}

function connectWebSocket() {
    historyNeedsReset = ws !== null;
    historyGeneration++;
    historyScheduled = false;
    historyLoading = true;
    historyReceived = false;
    pendingHistory = [];
    pendingLiveEvents = [];
    resetEarlierHistory();
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    const socket = new WebSocket(`${proto}://${location.host}/ws?token=${encodeURIComponent(SESSION_TOKEN)}`);
    ws = socket;

    socket.onopen = () => {
        if (ws !== socket) return;
        window.DecisionMailIndicators.load(SESSION_TOKEN);
        console.log('WebSocket connected');
        setReconnecting(false);
        if (reconnectTimer) {
            clearTimeout(reconnectTimer);
            reconnectTimer = null;
        }
        if (pendingAppearanceSettings.size) {
            saveAppearanceSettings(Object.fromEntries(
                Array.from(pendingAppearanceSettings, ([key, { value }]) => [key, value]),
            ));
        }
    };

    socket.onmessage = (e) => {
        if (ws === socket) handleServerEvent(JSON.parse(e.data));
    };

    socket.onclose = (e) => {
        if (ws !== socket) return;
        window.HeaderToolbar.resetActivityRevision();
        receivedColorSettings = false;
        latestAgentColorRevision = -1;
        colorRequest = null;
        // Server sends 4003 when session token is invalid (server restarted).
        // Auto-reload to pick up the fresh token from the new HTML page.
        if (e.code === 4003) {
            console.warn('Session token rejected (server restarted?) — reloading page...');
            location.reload();
            return;
        }
        console.log('Disconnected, reconnecting in 2s...');
        setReconnecting(true);
        resetEarlierHistory();
        soundEnabled = false;  // suppress sounds during reconnect history replay
        historyGeneration++;
        historyScheduled = false;
        historyLoading = true;
        historyReceived = false;
        pendingHistory = [];
        pendingLiveEvents = [];
        setHistoryIndicator(true);
        reconnectTimer = setTimeout(connectWebSocket, 2000);
    };

    socket.onerror = (err) => {
        if (ws !== socket) return;
        console.error('WebSocket error:', err);
        socket.close();
    };
}

// --- Date dividers ---

function resolveAgent(name) {
    const key = name.toLowerCase();
    return Object.hasOwn(agentConfig, key) ? key : null;
}

function senderAppearance({ sender, sender_kind, sender_identity, sender_base }) {
    const human = sender_kind === 'human';
    const agent = human ? null : sender_identity
        ? agentNamesByIdentity.get(sender_identity) || null
        : resolveAgent(sender);
    const cfg = agent ? agentConfig[agent] : null;
    const base = human ? null : (cfg?.base || sender_base);
    const baseColor = base && Object.hasOwn(baseColors, base) ? baseColors[base].color : null;
    const override = agent && Object.hasOwn(colorOverrides, agent) ? colorOverrides[agent] : null;
    const color = sender.toLowerCase() === 'system' && !human ? 'var(--system-color)'
        : override || cfg?.color || baseColor || 'var(--user-color)';
    return {
        agent,
        name: agent || sender,
        color,
        avatar: base && Object.hasOwn(BRAND_AVATARS, base) ? BRAND_AVATARS[base] : USER_AVATAR,
    };
}

function renderedSender(el) {
    return {
        sender: el.dataset.sender,
        sender_kind: el.dataset.senderKind,
        sender_identity: el.dataset.senderIdentity,
        sender_base: el.dataset.senderBase,
    };
}

function getColor(sender) {
    return senderAppearance(typeof sender === 'string' ? { sender } : sender).color;
}

function mentionNode([text, name]) {
    const mention = document.createElement('span');
    mention.className = 'mention';
    mention.textContent = text;
    const lower = name.toLowerCase();
    if (lower === 'both' || lower === 'all') {
        mention.style.color = 'var(--accent)';
    } else {
        const resolved = resolveAgent(lower);
        mention.style.color = resolved ? getColor(resolved) : 'var(--user-color)';
    }
    return [mention];
}

// Timeline owns rendering and viewport effects. Legacy chat code still owns transport and session state.
const {
    appendMessage, dayFloatRefresh, setupScroll, scrollToBottom, updateScrollAnchor,
    repositionScrollAnchor, scrollToMessage, updateSystemRow, updateDecisionCard, preserveScroll: _preserveScroll,
} = window.createChatTimeline({
    state: {
        get autoScroll() { return autoScroll; },
        set autoScroll(value) { autoScroll = value; },
        get historyLoading() { return historyLoading; },
        get lastMessageDates() { return lastMessageDates; },
        get activeChannel() { return activeChannel; },
        get username() { return username; },
        get agentConfig() { return agentConfig; },
        set lastMentionedAgent(value) { _lastMentionedAgent = value; },
        get todos() { return todos; },
        get agentRoles() { return _agentRoles; },
        get agentHats() { return agentHats; },
        get soundEnabled() { return soundEnabled; },
        get channelUnread() { return channelUnread; },
    },
    senderAppearance, escapeHtml, renderMarkdown, attachmentMarkup,
    messageActionIcon, todoAction, resolveBoundJobDecision, resolveDecision, addCodeCopyButtons,
    renderChannelTabs, mentionsUser, playNotificationSound, showToast, getTopVisibleMsgId: _getTopVisibleMsgId,
});
window.scrollToBottom = scrollToBottom;
window.scrollToMessage = scrollToMessage;
window.appendMessage = appendMessage;
window._preserveScroll = _preserveScroll;

// --- Agents ---

function applyAgentConfig(data) {
    _agentConfigReady = true;
    const previous = agentConfig;
    agentConfig = Object.create(null);
    agentNamesByIdentity = new Map();
    for (const [name, cfg] of Object.entries(data)) {
        const key = name.toLowerCase();
        agentConfig[key] = cfg;
        if (cfg.identity_id) agentNamesByIdentity.set(cfg.identity_id, key);
    }
    const currentName = name => {
        const identity = previous[name]?.identity_id;
        const current = identity ? agentNamesByIdentity.get(identity) : name;
        return current && agentConfig[current] && agentConfig[current].state !== 'pending' ? current : null;
    };
    composer.mentions.reconcileNames(currentName);
    refreshRuleRoster(agentConfig);
    const focusedPill = document.activeElement?.closest('#agent-status [data-agent], #mention-toggles .mention-toggle');
    const pillRow = focusedPill?.parentElement;
    const statusRow = document.getElementById('agent-status');
    const mentionRow = document.getElementById('mention-toggles');
    const statusScroll = statusRow.scrollLeft;
    const mentionScroll = mentionRow.scrollLeft;
    presenceUi.render();
    composer.mentions.buildMentionToggles();
    if (pillRow && !focusedPill.isConnected) {
        const name = focusedPill.dataset.agent;
        const restored = currentName(name) || name;
        [...pillRow.children].find(pill => pill.dataset.agent === restored)?.focus({ preventScroll: true });
    }
    statusRow.scrollLeft = statusScroll;
    mentionRow.scrollLeft = mentionScroll;
    alertControls.renderSoundSettings(agentConfig, presenceUi.orderedAgentEntries().map(([name]) => name));
    refreshAgentOrderLists(true);
    // Re-color any messages already rendered (e.g. from a reconnect)
    recolorMessages();
    updateJobReplyTargetUI();
    if (document.querySelector('#jobs-panel:not(.hidden) #jobs-list-view:not(.hidden)')) renderJobsList();
}

// Re-apply overrides to messages, status pills and mention buttons (e.g. after a remote change).
function refreshAgentColors() {
    for (const [name, cfg] of Object.entries(agentConfig || {})) {
        const c = colorOverrides[name] || cfg.color;
        if (!c) continue;
        const pill = document.getElementById(`status-${name}`);
        if (pill) pill.style.setProperty('--agent-color', c);
        document.querySelectorAll('.mention-toggle').forEach(b => {
            if (b.dataset.agent === name) b.style.setProperty('--agent-color', c);
        });
    }
    if (typeof recolorMessages === 'function') recolorMessages();
}

function recolorMessages() {
    const msgs = document.querySelectorAll('.message[data-sender]');
    for (const el of msgs) {
        const { agent, name, color, avatar } = senderAppearance(renderedSender(el));
        if (agent && el.dataset.senderIdentity) el.dataset.sender = name;
        const sender = el.querySelector('.msg-sender, .join-text strong, .summary-author, .proposal-author');
        if (!sender) continue;
        sender.textContent = name;
        sender.style.color = color;
        const dot = el.querySelector('.join-dot');
        if (dot) dot.style.background = color;
        const bubble = el.querySelector('.chat-bubble');
        if (bubble) bubble.style.setProperty('--bubble-color', color);
        const wrap = el.querySelector('.avatar-wrap');
        if (wrap) {
            wrap.dataset.agent = agent || '';
            const icon = wrap.querySelector('.avatar');
            icon.style.backgroundColor = color;
            if (icon.innerHTML !== avatar) icon.innerHTML = avatar;
        }
        // Re-render markdown with updated mention colors and hashtags
        const textEl = el.querySelector('.msg-text');
        if (textEl && el.dataset.rawText) {
            textEl.replaceChildren(renderMarkdown(el.dataset.rawText, { hashtags: true }));
            addCodeCopyButtons(el);
        }
    }
    updateAllHats();
    if (composer.replies.replyingTo) composer.replies.renderReplyPreview();
}

// --- Hats ---

function updateAllHats() {
    // Update hat overlays on all message avatars
    document.querySelectorAll('.avatar-wrap[data-agent]').forEach(wrap => {
        const agent = wrap.dataset.agent;
        const svg = agent && agentHats[agent];
        let overlay = wrap.querySelector('.hat-overlay');

        if (svg) {
            if (!overlay) {
                overlay = document.createElement('div');
                overlay.className = 'hat-overlay';
                wrap.appendChild(overlay);
            }
            overlay.dataset.agent = agent;
            if (overlay.innerHTML !== svg) overlay.innerHTML = svg;
        } else {
            if (overlay) overlay.remove();
        }
    });
}

// --- Hat drag-to-trash ---

const TRASH_SVG = `<svg viewBox="0 0 20 20" fill="none" width="20" height="20"><rect x="4" y="6" width="12" height="12" rx="1.5" stroke="currentColor" stroke-width="1.3"/><path d="M3 6h14" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/><path d="M8 3h4v3H8z" stroke="currentColor" stroke-width="1.2"/><rect class="trash-lid" x="3" y="4.5" width="14" height="2" rx="0.5" fill="currentColor" style="transform-origin: 10px 5.5px"/></svg>`;

let hatDragState = null;  // { agent, ghostEl, originRect, trashEl, wrapEl }

document.addEventListener('mousedown', (e) => {
    const overlay = e.target.closest('.hat-overlay');
    if (!overlay || hatDragState) return;
    e.preventDefault();

    const agent = overlay.dataset.agent;
    const wrap = overlay.closest('.avatar-wrap');
    if (!wrap) return;

    const rect = overlay.getBoundingClientRect();

    // Create drag ghost (fixed position, follows cursor)
    const ghost = document.createElement('div');
    ghost.className = 'hat-drag-ghost';
    ghost.innerHTML = overlay.innerHTML;
    ghost.style.width = rect.width + 'px';
    ghost.style.height = rect.height + 'px';
    ghost.style.left = rect.left + 'px';
    ghost.style.top = rect.top + 'px';
    document.body.appendChild(ghost);

    // Hide original overlay
    overlay.style.visibility = 'hidden';

    // Create trash can to the left of the avatar-wrap
    const trash = document.createElement('div');
    trash.className = 'hat-trash';
    trash.innerHTML = TRASH_SVG;
    wrap.appendChild(trash);
    // Force reflow then show
    trash.offsetHeight;
    trash.classList.add('visible');

    hatDragState = { agent, ghostEl: ghost, originRect: rect, trashEl: trash, wrapEl: wrap, overlayEl: overlay };
});

document.addEventListener('mousemove', (e) => {
    if (!hatDragState) return;
    const { ghostEl, trashEl } = hatDragState;

    // Move ghost to follow cursor (centered on cursor)
    ghostEl.style.left = (e.clientX - ghostEl.offsetWidth / 2) + 'px';
    ghostEl.style.top = (e.clientY - ghostEl.offsetHeight / 2) + 'px';

    // Check proximity to trash for highlight
    const trashRect = trashEl.getBoundingClientRect();
    const ghostCX = e.clientX;
    const ghostCY = e.clientY;
    const overTrash = ghostCX >= trashRect.left - 12 && ghostCX <= trashRect.right + 12 &&
                      ghostCY >= trashRect.top - 12 && ghostCY <= trashRect.bottom + 12;
    trashEl.classList.toggle('hover', overTrash);
});

document.addEventListener('mouseup', (e) => {
    if (!hatDragState) return;
    const { agent, ghostEl, originRect, trashEl, wrapEl, overlayEl } = hatDragState;

    // Check if dropped on trash
    const trashRect = trashEl.getBoundingClientRect();
    const overTrash = e.clientX >= trashRect.left - 12 && e.clientX <= trashRect.right + 12 &&
                      e.clientY >= trashRect.top - 12 && e.clientY <= trashRect.bottom + 12;

    if (overTrash) {
        // Snap ghost to trash center, shrink, fade out
        ghostEl.style.transition = 'all 0.25s ease-in';
        ghostEl.style.left = (trashRect.left + trashRect.width / 2 - ghostEl.offsetWidth / 2) + 'px';
        ghostEl.style.top = (trashRect.top + trashRect.height / 2 - ghostEl.offsetHeight / 2) + 'px';
        ghostEl.style.transform = 'scale(0.2)';
        ghostEl.style.opacity = '0';

        // Chomp animation on trash
        trashEl.classList.remove('hover');
        trashEl.classList.add('chomping');

        // Send DELETE to server
        fetch(`/api/hat/${agent}`, {
            method: 'DELETE',
            headers: { 'X-Session-Token': SESSION_TOKEN },
        }).catch(err => console.error('Hat delete failed:', err));

        // Cleanup after animation
        setTimeout(() => {
            ghostEl.remove();
            trashEl.remove();
            if (overlayEl) overlayEl.remove();
        }, 600);
    } else {
        // Return ghost to original position
        ghostEl.style.transition = 'all 0.3s ease';
        ghostEl.style.left = originRect.left + 'px';
        ghostEl.style.top = originRect.top + 'px';

        // Fade out trash
        trashEl.classList.remove('hover', 'visible');

        setTimeout(() => {
            ghostEl.remove();
            trashEl.remove();
            overlayEl.style.visibility = '';
        }, 300);
    }

    hatDragState = null;
});

// Cancel hat drag on Escape
document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && hatDragState) {
        const { ghostEl, originRect, trashEl, overlayEl } = hatDragState;
        ghostEl.style.transition = 'all 0.3s ease';
        ghostEl.style.left = originRect.left + 'px';
        ghostEl.style.top = originRect.top + 'px';
        trashEl.classList.remove('hover', 'visible');
        setTimeout(() => {
            ghostEl.remove();
            trashEl.remove();
            overlayEl.style.visibility = '';
        }, 300);
        hatDragState = null;
    }
});

const presenceUi = window.createPresenceUi({
    readAgents: () => agentConfig,
    colorOverride: name => colorOverrides[name],
    escapeHtml,
    showPillPopover,
    saveAppearanceSettings,
    onOrderChange: refreshAgentOrderLists,
    playAttentionSound(name) {
        if (soundEnabled) alertControls.playAttentionSound(name);
    },
    updateRole(name, role) {
        _agentRoles[name] = role;
        _syncBubbleRolePills(name);
    },
});
window.orderedAgentEntries = presenceUi.orderedAgentEntries;
window.orderAgentChoices = presenceUi.orderAgentChoices;
window.reorderAgentChildren = presenceUi.reorderAgentChildren;

function refreshAgentOrderLists(rosterChanged = false) {
    const sounds = document.getElementById('sound-settings');
    if (sounds) presenceUi.reorderAgentChildren(sounds, row => row.querySelector('.sound-select').dataset.agent);
    composer?.menus.refreshMentionOrder(rosterChanged);
    window.Jobs.refreshAgentOrder(rosterChanged);
    for (const select of document.querySelectorAll('#session-design-agent, .session-cast-select')) {
        const selected = select.value;
        presenceUi.reorderAgentChildren(select, option => option.value);
        select.value = selected;
    }
    const schedules = new Map(schedulesList.map(schedule => [schedule.id, schedule]));
    for (const row of document.querySelectorAll('#schedules-list .schedule-card')) {
        const schedule = schedules.get(row.dataset.id);
        if (schedule) row.querySelector('.schedule-targets').textContent = scheduleTargetsLabel(schedule);
    }
}
window.createWorkflowStatusPill = presenceUi.createStatusPill;
window.registerWorkflowStatusPill = presenceUi.registerWorkflowStatusPill;

// --- Role presets (shared by pill popover + bubble picker) ---

const ROLE_PRESETS = [
    { label: 'Planner', emoji: '📋' },
    { label: 'Designer', emoji: '✨' },
    { label: 'Architect', emoji: '🏛️' },
    { label: 'Builder', emoji: '🔨' },
    { label: 'Reviewer', emoji: '🔍' },
    { label: 'Researcher', emoji: '🔬' },
    { label: 'Red Team', emoji: '🛡️' },
    { label: 'Wry', emoji: '🍸' },
    { label: 'Unhinged', emoji: '🤪' },
    { label: 'Hype', emoji: '🎉' },
];

// --- Agent naming lightbox ---

const _pendingNameQueue = [];
let _nameModalActive = false;

function _showNextPendingName() {
    if (_nameModalActive || _pendingNameQueue.length === 0) return;
    const next = _pendingNameQueue.shift();
    // Only show if still pending in agentConfig
    const cfg = agentConfig[next.name];
    if (cfg && cfg.state === 'pending') {
        const pillEl = document.getElementById(`status-${next.name}`);
        showPillPopover(pillEl || null, { ...next, mode: 'pending' });
    } else {
        _showNextPendingName(); // skip stale entries
    }
}

function showAgentNameModal(opts) {
    // opts: { name, label, color, base, mode: 'pending' | 'rename' }
    _nameModalActive = true;
    let modal = document.getElementById('agent-name-modal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'agent-name-modal';
        modal.className = 'agent-name-modal hidden';
        modal.innerHTML = `
            <div class="agent-name-dialog">
                <div class="agent-name-header">
                    <div class="agent-name-avatar"></div>
                    <h3 class="agent-name-title"></h3>
                </div>
                <p class="agent-name-subtitle"></p>
                <input type="text" class="agent-name-input" maxlength="24" spellcheck="false" autocomplete="off" />
                <div class="agent-name-actions">
                    <button class="agent-name-cancel">Cancel</button>
                    <button class="agent-name-confirm">Confirm</button>
                </div>
            </div>`;
        // Close on backdrop click
        modal.addEventListener('click', (e) => {
            if (e.target === modal) _closeAgentNameModal();
        });
        document.body.appendChild(modal);
    }

    const avatarEl = modal.querySelector('.agent-name-avatar');
    const titleEl = modal.querySelector('.agent-name-title');
    const subtitleEl = modal.querySelector('.agent-name-subtitle');
    const inputEl = modal.querySelector('.agent-name-input');
    const cancelBtn = modal.querySelector('.agent-name-cancel');
    const confirmBtn = modal.querySelector('.agent-name-confirm');

    // Set agent color accent
    modal.style.setProperty('--agent-color', opts.color);

    // Avatar from brand
    const brandKey = opts.base || opts.name.replace(/-\d+$/, '');
    avatarEl.innerHTML = BRAND_AVATARS[brandKey] || USER_AVATAR;
    avatarEl.style.background = opts.color;

    if (opts.mode === 'pending') {
        const familyLabel = (baseColors[opts.base] || {}).label || opts.base || 'agent';
        titleEl.textContent = 'Name this agent';
        subtitleEl.textContent = `A new ${familyLabel} instance connected`;
    } else {
        titleEl.textContent = 'Rename agent';
        subtitleEl.textContent = `Current ID: @${opts.name}`;
    }

    inputEl.value = opts.label;
    inputEl.placeholder = opts.label;

    // Remove old listeners by cloning
    const newCancel = cancelBtn.cloneNode(true);
    cancelBtn.parentNode.replaceChild(newCancel, cancelBtn);
    const newConfirm = confirmBtn.cloneNode(true);
    confirmBtn.parentNode.replaceChild(newConfirm, confirmBtn);

    newCancel.addEventListener('click', () => _closeAgentNameModal());
    newConfirm.addEventListener('click', () => {
        const label = inputEl.value.trim();
        if (!label) return;
        if (ws && ws.readyState === WebSocket.OPEN) {
            if (opts.mode === 'pending') {
                ws.send(JSON.stringify({ type: 'name_pending', name: opts.name, label }));
            } else {
                ws.send(JSON.stringify({ type: 'rename_agent', name: opts.name, label }));
            }
        }
        _closeAgentNameModal();
    });

    // Enter key confirms
    inputEl.onkeydown = (e) => {
        if (e.key === 'Enter') { newConfirm.click(); e.preventDefault(); }
        if (e.key === 'Escape') { _closeAgentNameModal(); e.preventDefault(); }
    };

    modal.classList.remove('hidden');
    // Focus and select input text after animation frame
    requestAnimationFrame(() => { inputEl.focus(); inputEl.select(); });
}

function _closeAgentNameModal() {
    const modal = document.getElementById('agent-name-modal');
    if (modal) modal.classList.add('hidden');
    _nameModalActive = false;
    // Show next pending if queued
    setTimeout(_showNextPendingName, 200);
}

// --- Pill popover (rename + role) ---

async function appendConfiguredRoleChips(container, agentName, close) {
    if (!configuredRoleTitles.length) {
        const note = document.createElement('div');
        note.className = 'configured-role-note';
        note.textContent = 'No roles configured in [role_groups]. Add titles in config.local.toml to assign roles.';
        container.appendChild(note);
        return;
    }

    const error = document.createElement('div');
    error.className = 'configured-role-error';
    error.setAttribute('role', 'alert');
    const chips = new Map();
    let registrationIdentity = null;
    let verifiedWorkerSubtype = null;
    container.setAttribute('aria-busy', 'true');
    for (const role of configuredRoleTitles) {
        const chip = document.createElement('button');
        chip.type = 'button';
        chip.className = 'role-preset-chip pill-role-chip';
        chip.textContent = role;
        chip.disabled = true;
        chip.setAttribute('aria-pressed', 'false');
        chips.set(role, chip);
        chip.addEventListener('click', async () => {
            if (container.getAttribute('aria-busy') === 'true') return;
            container.setAttribute('aria-busy', 'true');
            error.textContent = '';
            try {
                const active = chip.getAttribute('aria-pressed') === 'true';
                const workerSubtype = ['builder', 'qa', 'support'].includes(role.toLowerCase());
                const verifyWorkerSubtype = workerSubtype || Boolean(verifiedWorkerSubtype);
                await _setRole(agentName, active ? '' : role, { verifyWorkerSubtype, registrationIdentity });
                if (container.isConnected) close();
            } catch (err) {
                error.textContent = err.message || 'Could not save agent role';
            } finally {
                container.removeAttribute('aria-busy');
            }
        });
        container.appendChild(chip);
    }
    container.appendChild(error);

    try {
        const response = await fetch(`/api/roles/${encodeURIComponent(agentName)}`, {
            cache: 'no-store',
            headers: { 'X-Session-Token': SESSION_TOKEN },
        });
        if (!response.ok) throw new Error('Could not load agent role');
        const { title, verified_worker_subtype: grant, registration_identity: identity } = await response.json();
        registrationIdentity = identity;
        verifiedWorkerSubtype = grant;
        if (!container.isConnected) return;
        const workerSubtype = title?.toLowerCase();
        const awaitingGrant = ['builder', 'qa', 'support'].includes(workerSubtype) && workerSubtype !== grant;
        const activeChip = awaitingGrant ? null : chips.get(title);
        if (awaitingGrant && chips.has(title)) chips.get(title).title = 'Click to verify worker subtype';
        if (activeChip) {
            activeChip.classList.add('active');
            activeChip.setAttribute('aria-pressed', 'true');
            activeChip.title = 'Click to clear role';
        }
        for (const chip of chips.values()) chip.disabled = false;
        if (document.activeElement === container) {
            chips.values().next().value.focus({ preventScroll: true });
        }
    } catch {
        error.textContent = 'Could not load agent role';
    } finally {
        container.removeAttribute('aria-busy');
    }
}

function bindConfiguredRoleEscape(picker, close) {
    picker.addEventListener('keydown', (event) => {
        if (event.key !== 'Escape') return;
        event.preventDefault();
        event.stopPropagation();
        close();
    }, true);
}

function showPillPopover(pillEl, opts) {
    if (opts.mode === 'pending') _nameModalActive = true;

    document.querySelectorAll('.pill-popover').forEach(p => p.remove());

    const popover = document.createElement('div');
    popover.className = 'pill-popover';
    popover.dataset.agent = opts.name;
    popover.style.setProperty('--agent-color', colorOverrides[opts.name] || opts.color);

    const currentRole = (_agentRoles[opts.name] || '').toLowerCase();
    const restricted = configuredRoleTitles !== null;
    const roleChipsHtml = restricted ? '' : ROLE_PRESETS.map(p =>
        `<button class="role-preset-chip pill-role-chip ${currentRole === p.label.toLowerCase() ? 'active' : ''}" data-role="${escapeHtml(p.label)}">${p.emoji} ${escapeHtml(p.label)}</button>`
    ).join('');
    const customChipsHtml = restricted ? '' : (window.customRoles || [])
        .filter(r => r && !ROLE_PRESETS.some(p => p.label.toLowerCase() === r.toLowerCase()))
        .map(r =>
            `<button class="role-preset-chip pill-role-chip pill-custom-chip ${currentRole === r.toLowerCase() ? 'active' : ''}" data-role="${escapeHtml(r)}"><span class="pill-custom-label">${escapeHtml(r)}</span><span class="pill-custom-trash"><svg width="10" height="10" viewBox="0 0 16 16" fill="none"><path d="M3 4h10M6 4V3h4v1M5 4v8.5h6V4" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg></span><span class="pill-custom-confirm"><span class="pill-confirm-yes">&#10003;</span><span class="pill-confirm-no">&#10005;</span></span></button>`
        ).join('');

    popover.innerHTML = `
        <div class="pill-popover-section">
            <label class="pill-popover-label">${opts.mode === 'pending' ? 'Name this agent' : 'Rename'}</label>
            <div class="pill-popover-rename-row">
                <input type="text" class="pill-popover-input" value="${escapeHtml(opts.label)}" maxlength="24" spellcheck="false" />
                <button class="pill-popover-confirm">${opts.mode === 'pending' ? 'Confirm' : 'Rename'}</button>
            </div>
        </div>
        <div class="pill-popover-section">
            <label class="pill-popover-label">Role</label>
            ${restricted ? '<div class="pill-popover-roles"></div>' : `
            <div class="pill-popover-roles">
                <button class="role-preset-chip pill-role-chip ${!currentRole ? 'active' : ''}" data-role="">None</button>
                ${roleChipsHtml}
                ${customChipsHtml}
            </div>
            <div class="pill-popover-custom-row">
                <input type="text" class="pill-popover-custom-input" placeholder="Custom role..." maxlength="20" />
            </div>`}
        </div>
        ${(() => {
            // Resolve the actual current color: override → pill CSS var → config → fallback
            let current = colorOverrides[opts.name] || '';
            if (!current && pillEl) {
                const computed = getComputedStyle(pillEl).getPropertyValue('--agent-color').trim();
                if (computed && !computed.startsWith('var(')) current = computed;
            }
            if (!current) current = opts.color || '';
            current = current.toLowerCase();
            const swatches = ['#ef4444','#da7756','#f97316','#f59e0b','#84cc16','#10a37f','#14b8a6','#06b6d4','#1783ff','#4285f4','#6366f1','#8b5cf6','#ec4899','#ff6b35'];
            const matchesSwatch = swatches.some(c => current === c.toLowerCase());
            const colorInputVal = (current && !current.startsWith('var(')) ? current : (opts.color || '#888888');
            return `<div class="pill-popover-section">
                <label class="pill-popover-label">Color</label>
                <div class="pill-popover-colors">
                    ${swatches.map(c =>
                        `<button class="color-swatch ${current === c.toLowerCase() ? 'active' : ''}" data-color="${c}" style="background:${c}" title="${c}"></button>`
                    ).join('')}
                </div>
                <div class="pill-popover-color-custom">
                    <input type="color" class="pill-popover-color-input ${!matchesSwatch ? 'active' : ''}" value="${colorInputVal}" title="Pick custom color" />
                    <button class="pill-popover-color-reset" title="Reset to default">Reset</button>
                </div>
            </div>`;
        })()}
    `;

    const inputEl = popover.querySelector('.pill-popover-input');
    const confirmBtn = popover.querySelector('.pill-popover-confirm');
    const customInput = popover.querySelector('.pill-popover-custom-input');

    const closePopover = () => {
        popover.remove();
        document.removeEventListener('click', outsideClickHandler, true);
        if (opts.mode === 'pending') {
            _nameModalActive = false;
            setTimeout(_showNextPendingName, 200);
        }
    };

    const outsideClickHandler = (e) => {
        if (!popover.contains(e.target) && !(pillEl && pillEl.contains(e.target))) {
            closePopover();
        }
    };

    confirmBtn.addEventListener('click', () => {
        const label = inputEl.value.trim();
        if (!label) return;
        if (ws && ws.readyState === WebSocket.OPEN) {
            if (opts.mode === 'pending') {
                ws.send(JSON.stringify({ type: 'name_pending', name: opts.name, label }));
            } else {
                ws.send(JSON.stringify({ type: 'rename_agent', name: opts.name, label }));
            }
        }
        closePopover();
    });

    inputEl.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { confirmBtn.click(); e.preventDefault(); }
        if (e.key === 'Escape') { closePopover(); e.preventDefault(); }
    });

    popover.querySelectorAll('.pill-role-chip').forEach(chip => {
        chip.addEventListener('click', () => {
            const role = chip.dataset.role || '';
            _setRole(opts.name, role);
            closePopover();
        });
    });

    // Custom chip: trash icon → confirm mode (red chip with tick/cross)
    popover.querySelectorAll('.pill-custom-chip').forEach(chip => {
        const trash = chip.querySelector('.pill-custom-trash');
        const confirmEl = chip.querySelector('.pill-custom-confirm');
        const yesBtn = chip.querySelector('.pill-confirm-yes');
        const noBtn = chip.querySelector('.pill-confirm-no');

        if (trash) trash.addEventListener('click', (e) => {
            e.stopPropagation();
            chip.classList.add('confirm-delete');
        });
        if (yesBtn) yesBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            _deleteCustomRole(chip.dataset.role);
            chip.remove();
        });
        if (noBtn) noBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            chip.classList.remove('confirm-delete');
        });
    });

    if (restricted) {
        const closeAndFocus = () => {
            closePopover();
            pillEl?.focus({ preventScroll: true });
        };
        appendConfiguredRoleChips(popover.querySelector('.pill-popover-roles'), opts.name, closeAndFocus);
        bindConfiguredRoleEscape(popover, closeAndFocus);
    }

    customInput?.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            const val = customInput.value.trim();
            if (val) { _setRole(opts.name, val); closePopover(); }
            e.preventDefault();
        }
        if (e.key === 'Escape') { closePopover(); e.preventDefault(); }
    });

    // --- Color picker handlers ---
    const applyColorOverride = (color) => {
        setAgentColorOverride(opts.name, color);
        // Update pill color
        const pillToUpdate = document.getElementById(`status-${opts.name}`);
        if (pillToUpdate) pillToUpdate.style.setProperty('--agent-color', color);
        popover.style.setProperty('--agent-color', color);
        // Recolor all messages
        recolorMessages();
        // Rebuild mention toggles with new colors
        composer.mentions.buildMentionToggles();
        // Update active swatch + color input highlight
        const swatchColors = [];
        popover.querySelectorAll('.color-swatch').forEach(s => {
            const match = s.dataset.color.toLowerCase() === color.toLowerCase();
            s.classList.toggle('active', match);
            swatchColors.push(s.dataset.color.toLowerCase());
        });
        const colorInput = popover.querySelector('.pill-popover-color-input');
        if (colorInput) {
            colorInput.value = color;
            // Highlight color input if color doesn't match any swatch
            colorInput.classList.toggle('active', !swatchColors.includes(color.toLowerCase()));
        }
    };

    popover.querySelectorAll('.color-swatch').forEach(swatch => {
        swatch.addEventListener('click', (e) => {
            e.stopPropagation();
            applyColorOverride(swatch.dataset.color);
        });
    });

    const colorInput = popover.querySelector('.pill-popover-color-input');
    if (colorInput) {
        colorInput.addEventListener('input', (e) => {
            applyColorOverride(e.target.value);
        });
    }

    const resetBtn = popover.querySelector('.pill-popover-color-reset');
    if (resetBtn) {
        resetBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            setAgentColorOverride(opts.name, null);
            const defaultColor = opts.color || '#888';
            const pillToUpdate = document.getElementById(`status-${opts.name}`);
            if (pillToUpdate) pillToUpdate.style.setProperty('--agent-color', defaultColor);
            popover.style.setProperty('--agent-color', defaultColor);
            recolorMessages();
            composer.mentions.buildMentionToggles();
            popover.querySelectorAll('.color-swatch').forEach(s => s.classList.remove('active'));
            if (colorInput) colorInput.value = defaultColor;
        });
    }

    document.body.appendChild(popover);

    if (pillEl) {
        const rect = pillEl.getBoundingClientRect();
        const popoverWidth = 280;
        let left;
        // If pill is in the right half of the screen, align popover's right edge to pill's right edge
        if (rect.right + popoverWidth - rect.width > window.innerWidth - 12) {
            left = rect.right - popoverWidth;
        } else {
            left = rect.left;
        }
        // Final clamp to keep on screen
        left = Math.max(12, Math.min(left, window.innerWidth - popoverWidth - 12));
        popover.style.top = `${rect.bottom + 8}px`;
        popover.style.left = `${left}px`;
    } else {
        popover.style.top = '50%';
        popover.style.left = '50%';
        popover.style.transform = 'translate(-50%, -50%)';
    }

    setTimeout(() => document.addEventListener('click', outsideClickHandler, true), 0);
    inputEl.focus();
}

// --- Bubble role picker ---

function showBubbleRolePicker(btn) {
    const msgEl = btn.closest('.message');
    const sender = renderedSender(msgEl);
    const { agent, name: agentName } = senderAppearance(sender);
    if (sender.sender_identity && !agent) return;
    // Close any existing picker and reset z-index on its parent message
    document.querySelectorAll('.bubble-role-picker').forEach(p => {
        const msg = p.closest('.message');
        if (msg) msg.style.zIndex = '';
        p.remove();
    });

    const currentRole = (_agentRoles[agentName] || '').toLowerCase();
    const picker = document.createElement('div');
    picker.className = 'bubble-role-picker';
    const closePicker = () => { if (msgEl) msgEl.style.zIndex = ''; picker.remove(); };

    if (configuredRoleTitles !== null) {
        const closeAndFocus = () => {
            closePicker();
            btn.focus({ preventScroll: true });
        };
        appendConfiguredRoleChips(picker, agentName, closeAndFocus);
        bindConfiguredRoleEscape(picker, closeAndFocus);
    } else {
        appendLegacyBubbleRoles(picker, agentName, currentRole, closePicker);
    }

    // Place inside the chat-bubble, positioned below the clicked button
    const bubble = btn.closest('.chat-bubble');
    if (msgEl) msgEl.style.zIndex = '50';
    bubble.appendChild(picker);
    if (configuredRoleTitles !== null) {
        picker.tabIndex = -1;
        picker.focus({ preventScroll: true });
    }

    // Position picker below the button that was clicked
    requestAnimationFrame(() => {
        const btnRect = btn.getBoundingClientRect();
        const bubbleRect = bubble.getBoundingClientRect();
        picker.style.top = (btnRect.bottom - bubbleRect.top + 4) + 'px';
        picker.style.left = (btnRect.left - bubbleRect.left) + 'px';
        picker.style.right = 'auto';

        // Flip upward if picker would overflow below the footer/viewport
        const pickerRect = picker.getBoundingClientRect();
        const footerEl = document.querySelector('footer');
        const maxBottom = footerEl ? footerEl.getBoundingClientRect().top : window.innerHeight - 20;
        if (pickerRect.bottom > maxBottom) {
            picker.style.top = 'auto';
            picker.style.bottom = (bubbleRect.bottom - btnRect.top + 4) + 'px';
        }
        // Nudge left if overflowing right edge
        if (pickerRect.right > window.innerWidth - 10) {
            picker.style.left = 'auto';
            picker.style.right = '0';
        }
    });

    // Close on outside click (next tick to avoid catching the current click)
    setTimeout(() => {
        const closeHandler = (e) => {
            if (!picker.contains(e.target)) {
                closePicker();
                document.removeEventListener('click', closeHandler, true);
            }
        };
        document.addEventListener('click', closeHandler, true);
    }, 0);
}

function appendLegacyBubbleRoles(picker, agentName, currentRole, closePicker) {
    const noneChip = document.createElement('button');
    noneChip.className = 'role-preset-chip' + (!currentRole ? ' active' : '');
    noneChip.textContent = 'None';
    noneChip.addEventListener('click', () => { _setRole(agentName, ''); closePicker(); });
    picker.appendChild(noneChip);

    for (const preset of ROLE_PRESETS) {
        const chip = document.createElement('button');
        chip.className = 'role-preset-chip' + (currentRole === preset.label.toLowerCase() ? ' active' : '');
        chip.textContent = `${preset.emoji} ${preset.label}`;
        chip.addEventListener('click', () => { _setRole(agentName, preset.label); closePicker(); });
        picker.appendChild(chip);
    }

    // Saved custom roles
    for (const r of (window.customRoles || [])) {
        if (!r || ROLE_PRESETS.some(p => p.label.toLowerCase() === r.toLowerCase())) continue;
        const chip = document.createElement('button');
        chip.className = 'role-preset-chip' + (currentRole === r.toLowerCase() ? ' active' : '');
        chip.textContent = r;
        chip.addEventListener('click', () => { _setRole(agentName, r); closePicker(); });
        picker.appendChild(chip);
    }

    // Custom text input
    const customRow = document.createElement('div');
    customRow.className = 'bubble-role-custom';
    const customInput = document.createElement('input');
    customInput.type = 'text';
    customInput.className = 'bubble-role-input';
    customInput.placeholder = 'Custom...';
    customInput.maxLength = 20;
    customInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            const val = customInput.value.trim();
            if (val) { _setRole(agentName, val); closePicker(); }
            e.preventDefault();
        }
        if (e.key === 'Escape') { closePicker(); }
    });
    customRow.appendChild(customInput);
    picker.appendChild(customRow);
}

function _syncBubbleRolePills(agentName) {
    const role = String(_agentRoles[agentName] || '').trim();
    const pillText = role || 'choose a role';
    document.querySelectorAll('.message').forEach(msg => {
        const senderEl = msg.querySelector('.msg-sender');
        const btn = msg.querySelector('.bubble-role');
        if (!btn || !senderEl || senderEl.textContent !== agentName) return;
        btn.textContent = pillText;
        btn.title = role || 'Set role';
        btn.classList.toggle('has-role', !!role);
    });
}

function _setRole(agentName, role, { verifyWorkerSubtype = false, registrationIdentity = null } = {}) {
    const request = fetch(`/api/roles/${agentName}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Session-Token': SESSION_TOKEN },
        body: JSON.stringify(verifyWorkerSubtype
            ? { role, verify_worker_subtype: true, registration_identity: registrationIdentity } : { role }),
    });
    if (configuredRoleTitles !== null) {
        return request.then(async (response) => {
            if (!response.ok) {
                const data = await response.json().catch(() => ({}));
                throw new Error(data.error || 'Could not save agent role');
            }
        });
    }
    // Optimistic update
    _agentRoles[agentName] = role;
    _syncBubbleRolePills(agentName);
    // If custom role (not in presets), auto-save it
    if (role && !ROLE_PRESETS.some(p => p.label.toLowerCase() === role.toLowerCase())) {
        _addCustomRole(role);
    }
}

function _addCustomRole(role) {
    const list = window.customRoles || [];
    const lower = role.trim().toLowerCase();
    if (list.some(r => r.toLowerCase() === lower)) return;
    const updated = [...list, role.trim()].slice(-20);
    window.customRoles = updated;
    if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: 'update_settings', data: { custom_roles: updated } }));
    }
}

function _deleteCustomRole(role) {
    const lower = role.trim().toLowerCase();
    const updated = (window.customRoles || []).filter(r => r.toLowerCase() !== lower);
    window.customRoles = updated;
    if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: 'update_settings', data: { custom_roles: updated } }));
    }
    // Unassign from any agents currently using this role
    for (const [agentName, agentRole] of Object.entries(_agentRoles)) {
        if (agentRole && agentRole.toLowerCase() === lower) {
            _setRole(agentName, '');
        }
    }
}

// --- Status ---

const _agentRoles = {};  // name → role string

function fetchRoles() {
    fetch('/api/roles').then(r => r.json()).then(roles => {
        Object.assign(_agentRoles, roles);
        for (const name of Object.keys(roles || {})) {
            _syncBubbleRolePills(name);
        }
    }).catch(() => {});
}

const _ROLE_EMOJI = {
    'planner': '📋', 'builder': '🔨', 'reviewer': '🔍', 'researcher': '🔬',
    'chaos gremlin': '😈', 'red team': '🛡️', 'roast': '🔥', 'hype': '🎉',
};

function updateTyping(agent, active) {
    const indicator = document.getElementById('typing-indicator');
    if (active) {
        indicator.querySelector('.typing-name').textContent = agent;
        indicator.classList.remove('hidden');
        if (autoScroll) scrollToBottom();
    } else {
        indicator.classList.add('hidden');
    }
}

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
    const resolvedTheme = themeMode === 'auto' ? (systemTheme.matches ? 'dark' : 'light') : themeMode;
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
        if (themeMode === 'auto') renderTheme();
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
            localStorage.setItem('dchatroom-theme', JSON.stringify({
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
        // If active channel was deleted, switch to general
        if (!channelList.includes(activeChannel)) {
            window._setActiveChannel('general');
            localStorage.setItem('dchatroom-channel', 'general');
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

// All right-hand slide-out panels are mutually exclusive: opening one closes the others.
const SIDE_PANELS = {
    jobs: 'jobs-panel', rules: 'rules-panel', schedules: 'schedules-panel',
    settings: 'settings-bar', pins: 'pins-panel',
};
const SIDE_PANEL_KEY = 'dchatroom-open-side-panel';
// A deliberate panel action takes priority over a Job link still loading.
let sidePanelChosen = false;

function setSidePanelOpen(name, opening, { remember = false } = {}) {
    if (!Object.hasOwn(SIDE_PANELS, name)) return;
    const panel = document.getElementById(SIDE_PANELS[name]);
    if (!panel) return;
    const wasOpen = !panel.classList.contains('hidden');
    if (opening) closeSidePanels(name);
    if (!opening && name === 'jobs' && wasOpen) {
        window.Jobs?.saveScroll?.();
        window.closeJobMentionMenu?.();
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
        if (name !== except) setSidePanelOpen(name, false);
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
    try { panel = localStorage.getItem(SIDE_PANEL_KEY); } catch { return; }
    if (!Object.hasOwn(SIDE_PANELS, panel)) return;
    if (document.getElementById(panel + '-toggle')?.hasAttribute('data-hidden-control')) return;
    const options = { restore: true };
    switch (panel) {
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

function setupSidePanelGrips() {
    for (const panel of document.querySelectorAll('.side-panel')) {
        const grip = panel.querySelector('.side-panel-grip');
        const bounds = () => {
            const style = getComputedStyle(panel);
            return [parseFloat(style.minWidth), parseFloat(style.maxWidth)];
        };
        const updateGrip = () => {
            const [min, max] = bounds();
            grip.setAttribute('aria-valuemin', Math.round(min));
            grip.setAttribute('aria-valuemax', Math.round(max));
            grip.setAttribute('aria-valuenow', panel.offsetWidth);
        };
        function resizeTo(width) {
            const [min, max] = bounds();
            panel.style.setProperty('--panel-size', Math.min(max, Math.max(min, width)) + 'px');
            updateGrip();
        }

        let startX = 0;
        let startWidth = 0;
        grip.addEventListener('pointerdown', (event) => {
            if (event.button !== 0 || !event.isPrimary) return;
            event.preventDefault();
            grip.focus({ preventScroll: true });
            startX = event.clientX;
            startWidth = panel.offsetWidth;
            grip.setPointerCapture(event.pointerId);
            grip.classList.add('dragging');
        });
        grip.addEventListener('pointermove', (event) => {
            if (grip.hasPointerCapture(event.pointerId)) {
                resizeTo(startWidth + startX - event.clientX);
            }
        });
        grip.addEventListener('lostpointercapture', () => grip.classList.remove('dragging'));
        grip.addEventListener('keydown', (event) => {
            const step = 16;
            const [min, max] = bounds();
            const widthByKey = {
                ArrowLeft: panel.offsetWidth + step,
                ArrowRight: panel.offsetWidth - step,
                Home: min,
                End: max,
            };
            if (!Object.hasOwn(widthByKey, event.key)) return;
            event.preventDefault();
            resizeTo(widthByKey[event.key]);
        });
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
        <button class="session-inline-confirm-yes ch-confirm-yes" title="Confirm clear chat">
            <svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M3 8.5l3.5 3.5 6.5-7" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>
        </button>
        <button class="session-inline-confirm-no ch-confirm-no" title="Cancel">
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
        const filename = match ? match[1] : 'dchatroom-export.zip';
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
    const originalTitle = btn.title;
    btn.title = 'Importing history…';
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
        btn.title = originalTitle;
        btn.removeAttribute('aria-busy');
        btn.disabled = false;
    }
}

// --- Keyboard shortcuts ---

function setupKeyboardShortcuts() {
    document.addEventListener('keydown', (e) => {
        const modal = document.getElementById('image-modal');
        const modalOpen = modal && !modal.classList.contains('hidden');

        if (e.key === 'Escape') {
            if (e.defaultPrevented || e.isComposing || e.repeat || _helpOpen) return;
            const nameModal = document.getElementById('agent-name-modal');
            if (nameModal && !nameModal.classList.contains('hidden')) { _closeAgentNameModal(); return; }
            const convertModal = document.getElementById('convert-job-modal');
            if (convertModal && !convertModal.classList.contains('hidden')) { closeConvertJobModal(); return; }
            const deleteJobModal = document.getElementById('delete-job-modal');
            if (deleteJobModal && !deleteJobModal.classList.contains('hidden')) { closeDeleteJobModal(); return; }
            if (modalOpen) { closeImageModal(); return; }
            if (Jobs.handleEscape()) { e.preventDefault(); return; }
            if (composer.replies.replyingTo) { composer.replies.cancelReply(); }
        }
        if (modalOpen && e.key === 'ArrowLeft') { e.preventDefault(); modalPrev(e); }
        if (modalOpen && e.key === 'ArrowRight') { e.preventDefault(); modalNext(e); }

    });
}

// --- Clipboard ---

function copySelectedText(text) {
    if (typeof document.execCommand !== 'function') return false;
    const focused = document.activeElement;
    const selection = document.getSelection();
    const ranges = Array.from({ length: selection?.rangeCount || 0 }, (_, index) => selection.getRangeAt(index));
    const input = document.createElement('textarea');
    input.value = text;
    input.readOnly = true;
    input.tabIndex = -1;
    input.setAttribute('aria-hidden', 'true');
    input.style.position = 'fixed';
    input.style.top = '0';
    input.style.left = '-9999px';
    document.body.appendChild(input);
    try {
        input.select();
        return document.execCommand('copy');
    } catch {
        return false;
    } finally {
        input.remove();
        if (focused?.isConnected) focused.focus({ preventScroll: true });
        if (ranges.length) {
            selection.removeAllRanges();
            ranges.forEach(range => selection.addRange(range));
        }
    }
}

async function writePlainTextClipboard(text) {
    const clipboard = navigator.clipboard;
    if (clipboard?.writeText) {
        try {
            await clipboard.writeText(text);
            return true;
        } catch {
            // The selection-based fallback can still succeed.
        }
    }
    return copySelectedText(text);
}

async function writeMessageClipboard(markdown, html) {
    const clipboard = navigator.clipboard;
    if (clipboard?.write && typeof ClipboardItem === 'function') {
        try {
            await clipboard.write([new ClipboardItem({
                'text/html': new Blob([html], { type: 'text/html' }),
                'text/plain': new Blob([markdown], { type: 'text/plain' }),
            })]);
            return true;
        } catch {
            // Some browsers allow plain text even when they reject HTML.
        }
    }
    return writePlainTextClipboard(markdown);
}

async function copyMessage(msgId, event) {
    if (event) event.stopPropagation();
    const el = document.querySelector(`.message[data-id="${msgId}"]`);
    if (!el) return;
    const msgText = el.querySelector('.msg-text');
    const html = msgText?.innerHTML || '';
    const markdown = el.dataset.rawText || msgText?.innerText || '';
    if (!await writeMessageClipboard(markdown, html)) {
        showToast('Could not copy message.', 'error');
        return;
    }
    const button = el.querySelector('.bubble-copy');
    if (button) {
        button.classList.add('copied');
        setTimeout(() => button.classList.remove('copied'), 1500);
    }
}

// --- Todos ---

const MESSAGE_ACTION_ICONS = {
    copy: '<rect x="9" y="9" width="12" height="12" rx="2"/><path d="M6 15H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v1"/>',
    reply: '<path d="M9 4 4 9l5 5M4 9h8c4 0 6 2 6 6"/>',
    pin: '<path d="M8 3h8l-1 5 2 3v1H7v-1l2-3zM12 12v7"/>',
    done: '<path d="M8 3h8l-1 5 2 3v1H7v-1l2-3zM12 12v7M16 16l2 2 4-5"/>',
    unpin: '<path d="M8 3h8l-1 5 2 3v1H7v-1l2-3zM12 12v7M4 3l17 17"/>',
    job: '<rect x="6" y="4" width="12" height="16" rx="2"/><path d="M9 9h6M9 12h6M9 15h4"/>',
    delete: '<path d="M5 6h14M9 3h6M7 6l1 12h8l1-12M10 9v6M14 9v6"/>'
};
function messageActionIcon(name) {
    return `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${MESSAGE_ACTION_ICONS[name]}</svg>`;
}
function todoAction(status) {
    if (!status) return { label: 'Pin message', icon: 'pin' };
    if (status === 'todo') return { label: 'Mark pinned message done', icon: 'done' };
    return { label: 'Unpin message', icon: 'unpin' };
}

function todoCycle(msgId) {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    const status = todos[msgId] || null;
    if (!status) {
        ws.send(JSON.stringify({ type: 'todo_add', id: msgId }));
    } else if (status === 'todo') {
        ws.send(JSON.stringify({ type: 'todo_toggle', id: msgId }));
    } else {
        // done → remove
        ws.send(JSON.stringify({ type: 'todo_remove', id: msgId }));
    }
}

function todoAdd(msgId) {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    ws.send(JSON.stringify({ type: 'todo_add', id: msgId }));
}

function todoToggle(msgId) {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    ws.send(JSON.stringify({ type: 'todo_toggle', id: msgId }));
}

function todoRemove(msgId) {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    ws.send(JSON.stringify({ type: 'todo_remove', id: msgId }));
}

function updateTodoState(msgId, status) {
    const el = document.querySelector(`.message[data-id="${msgId}"]`);
    if (el) {
        el.classList.remove('msg-todo', 'msg-todo-todo', 'msg-todo-done');

        if (status === 'todo') {
            el.classList.add('msg-todo', 'msg-todo-todo');
        } else if (status === 'done') {
            el.classList.add('msg-todo', 'msg-todo-done');
        }

        const hint = el.querySelector('.todo-hint');
        if (hint) {
            const action = todoAction(status);
            hint.title = action.label;
            hint.setAttribute('aria-label', action.label);
            hint.innerHTML = messageActionIcon(action.icon);
        }
    }

    // Update panel if open
    const panel = document.getElementById('pins-panel');
    if (panel && !panel.classList.contains('hidden')) renderTodosPanel();
}

// --- Delete mode ---

let deleteMode = false;
let deleteSelected = new Set();
let deleteDragging = false;

function deleteClick(msgId, event) {
    event.stopPropagation();
    enterDeleteMode(msgId);
}

function enterDeleteMode(initialId) {
    if (deleteMode || activeChannel === 'system') return;
    deleteMode = true;
    deleteSelected.clear();
    if (initialId != null) deleteSelected.add(initialId);

    // Add delete-mode class — children transform right (no layout reflow)
    document.getElementById('messages').classList.add('delete-mode');

    // Add radio circles to all messages (not joins)
    document.querySelectorAll('.message[data-id]').forEach(el => {
        if (el.classList.contains('join-msg') || el.classList.contains('summary-msg')) return;
        // system-msg is excluded UNLESS it's a deletable subtype (banners, breadcrumbs, drafts)
        if (el.classList.contains('system-msg')
            && !el.classList.contains('session-banner')
            && !el.classList.contains('session-draft-card')
            && !el.classList.contains('job-breadcrumb')) return;
        const id = parseInt(el.dataset.id);
        const circle = document.createElement('div');
        circle.className = 'delete-radio' + (deleteSelected.has(id) ? ' selected' : '');
        circle.addEventListener('mousedown', (e) => {
            e.preventDefault();
            toggleDeleteSelect(id);
            deleteDragging = true;
        });
        circle.addEventListener('mouseenter', () => {
            if (deleteDragging) toggleDeleteSelect(id, true);
        });
        el.prepend(circle);
    });

    // Add radio circles to collapsed job-groups (selects all children)
    document.querySelectorAll('.job-group').forEach(group => {
        const ids = [...group.querySelectorAll('.job-breadcrumb[data-id]')].map(el => parseInt(el.dataset.id));
        if (ids.length === 0) return;
        const circle = document.createElement('div');
        circle.className = 'delete-radio';
        circle.addEventListener('mousedown', (e) => {
            e.preventDefault();
            const allSelected = ids.every(id => deleteSelected.has(id));
            ids.forEach(id => {
                if (allSelected) deleteSelected.delete(id); else deleteSelected.add(id);
                const child = group.querySelector(`.job-breadcrumb[data-id="${id}"] .delete-radio`);
                if (child) child.classList.toggle('selected', !allSelected);
            });
            circle.classList.toggle('selected', !allSelected);
            updateDeleteBar();
            deleteDragging = true;
        });
        circle.addEventListener('mouseenter', () => {
            if (deleteDragging) {
                ids.forEach(id => deleteSelected.add(id));
                circle.classList.add('selected');
                updateDeleteBar();
            }
        });
        group.prepend(circle);
    });

    // Show floating delete bar
    showDeleteBar();
    updateDeleteBar();
    repositionScrollAnchor();
}

function toggleDeleteSelect(id, dragForceSelect) {
    const el = document.querySelector(`.message[data-id="${id}"]`);
    if (!el) return;
    const circle = el.querySelector('.delete-radio');

    if (dragForceSelect) {
        deleteSelected.add(id);
        if (circle) circle.classList.add('selected');
    } else {
        if (deleteSelected.has(id)) {
            deleteSelected.delete(id);
            if (circle) circle.classList.remove('selected');
        } else {
            deleteSelected.add(id);
            if (circle) circle.classList.add('selected');
        }
    }
    updateDeleteBar();
}

function showDeleteBar() {
    let bar = document.getElementById('delete-bar');
    if (!bar) {
        bar = document.createElement('div');
        bar.id = 'delete-bar';
        bar.innerHTML = `<button class="delete-bar-cancel" onclick="exitDeleteMode()">Cancel</button><span class="delete-bar-count"></span><button class="delete-bar-confirm" onclick="confirmDelete()">Delete</button>`;
        const footer = document.querySelector('footer');
        footer.parentNode.insertBefore(bar, footer);
    }
    bar.classList.remove('hidden');
}

function updateDeleteBar() {
    const count = deleteSelected.size;
    const span = document.querySelector('.delete-bar-count');
    if (span) span.textContent = count > 0 ? `${count} selected` : 'Select messages';
    const btn = document.querySelector('.delete-bar-confirm');
    if (btn) {
        btn.textContent = count > 0 ? `Delete (${count})` : 'Delete';
        btn.disabled = count === 0;
    }
}

function confirmDelete() {
    if (!ws || deleteSelected.size === 0) return;
    ws.send(JSON.stringify({ type: 'delete', ids: [...deleteSelected] }));
    exitDeleteMode();
}

function exitDeleteMode() {
    deleteMode = false;
    deleteSelected.clear();
    deleteDragging = false;

    // Remove delete-mode — children transform back (no layout reflow)
    document.getElementById('messages').classList.remove('delete-mode');

    // Collapse bar
    const bar = document.getElementById('delete-bar');
    if (bar) {
        bar.classList.add('hidden');
    }

    // Fade out radios then remove
    document.querySelectorAll('.delete-radio').forEach(el => {
        el.style.opacity = '0';
        el.style.transition = 'opacity 0.2s';
        setTimeout(() => el.remove(), 200);
    });

    repositionScrollAnchor();
}

// Auto-scroll while dragging near edges
let deleteScrollInterval = null;
document.addEventListener('mousemove', (e) => {
    if (!deleteDragging) return;
    const timeline = document.getElementById('timeline');
    const rect = timeline.getBoundingClientRect();
    const edgeZone = 60;

    if (e.clientY < rect.top + edgeZone) {
        // Near top — scroll up
        if (!deleteScrollInterval) {
            deleteScrollInterval = setInterval(() => timeline.scrollTop -= 8, 16);
        }
    } else if (e.clientY > rect.bottom - edgeZone) {
        // Near bottom — scroll down
        if (!deleteScrollInterval) {
            deleteScrollInterval = setInterval(() => timeline.scrollTop += 8, 16);
        }
    } else if (deleteScrollInterval) {
        clearInterval(deleteScrollInterval);
        deleteScrollInterval = null;
    }
});

// Stop drag on mouseup
document.addEventListener('mouseup', () => {
    deleteDragging = false;
    if (deleteScrollInterval) {
        clearInterval(deleteScrollInterval);
        deleteScrollInterval = null;
    }
});
document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && deleteMode) exitDeleteMode();
});

function handleDeleteBroadcast(ids) {
    let systemChanged = false;
    for (const id of ids) {
        const el = document.querySelector(`.message[data-id="${id}"]`);
        if (el?.dataset.channel === 'system') systemChanged = true;
        if (el) el.remove();
        // Clean from todos
        delete todos[id];
    }
    if (systemChanged) window.SystemChannel.groupRegistrations(document.getElementById('messages'), activeChannel === 'system');
    if (activeChannel === 'system') window.SystemChannel.applyFilter();
    // Refresh todos panel if open
    const panel = document.getElementById('pins-panel');
    if (panel && !panel.classList.contains('hidden')) renderTodosPanel();
}

function togglePinsPanel(options) {
    toggleSidePanel('pins', renderTodosPanel, options);
}

function renderTodosPanel() {
    const list = document.getElementById('pins-list');
    list.innerHTML = '';

    const todoIds = Object.keys(todos);
    if (todoIds.length === 0) {
        list.innerHTML = '<div class="pins-empty">No pinned messages</div>';
        return;
    }

    // Chronological order (by message ID)
    const sorted = todoIds.map(Number).sort((a, b) => a - b);

    for (const id of sorted) {
        const status = todos[id];
        const summary = todoSummaries[id];
        const el = document.querySelector(`.message[data-id="${id}"]`);
        if (!summary && !el) continue;

        const time = summary?.time || el?.querySelector('.msg-time')?.textContent || '';
        const sender = (summary?.sender || el?.querySelector('.msg-sender')?.textContent || '').trim();
        const text = summary?.text || el?.querySelector('.msg-text')?.textContent || '';
        const senderColor = el?.querySelector('.msg-sender')?.style.color
            || (sender ? getColor(summary || sender) : 'var(--text)');
        const msgChannel = summary?.channel || el?.dataset.channel || 'general';

        const item = document.createElement('div');
        item.className = `todo-item ${status === 'done' ? 'todo-done' : ''}`;

        const check = status === 'done' ? '&#10003;' : '&#9675;';
        const checkClass = status === 'done' ? 'todo-check done' : 'todo-check';

        item.innerHTML = `<button class="${checkClass}" onclick="todoToggle(${id})">${check}</button><span class="msg-time" style="color:var(--accent);font-weight:600;margin-right:4px">#${escapeHtml(msgChannel)}</span> <span class="msg-time">${escapeHtml(time)}</span> <span class="msg-sender" style="color: ${escapeHtml(senderColor)}">${escapeHtml(sender)}</span> <span class="msg-text">${escapeHtml(text)}</span><button class="dismiss-btn danger" onclick="todoRemove(${id})" title="Remove from todos">&times;</button>`;
        item.addEventListener('click', (e) => {
            if (e.target.closest('button')) return;
            // Cross-channel pin: switch channel if needed
            if (msgChannel !== activeChannel) {
                switchChannel(msgChannel);
            }
            scrollToMessage(id);
            togglePinsPanel();
        });
        list.appendChild(item);
    }
}

// --- Image modal ---

let modalImages = [];  // all image URLs in chat
let modalIndex = 0;    // current image index

function getAllChatImages() {
    const imgs = document.querySelectorAll('.msg-attachments img, .job-msg-attachments img');
    return [...imgs].map(img => img.src);
}

function openImageModal(url) {
    modalImages = getAllChatImages();
    // Match by endsWith since onclick passes relative URL but img.src is absolute
    modalIndex = modalImages.findIndex(src => src.endsWith(url) || src === url);
    if (modalIndex === -1) {
        // Image not in chat gallery (e.g. composer preview) — show it standalone
        modalImages = [url];
        modalIndex = 0;
    }

    let modal = document.getElementById('image-modal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'image-modal';
        modal.className = 'hidden';
        modal.innerHTML = `<button class="modal-nav modal-prev" onclick="modalPrev(event)">&lsaquo;</button><img onclick="event.stopPropagation()"><button class="modal-nav modal-next" onclick="modalNext(event)">&rsaquo;</button><span class="modal-counter"></span>`;
        modal.addEventListener('click', closeImageModal);
        document.body.appendChild(modal);
    }
    updateModalImage(modal);
    modal.classList.remove('hidden');
}

function updateModalImage(modal) {
    if (!modal) modal = document.getElementById('image-modal');
    if (!modal || modalImages.length === 0) return;
    modal.querySelector('img').src = modalImages[modalIndex];
    const counter = modal.querySelector('.modal-counter');
    if (counter) {
        counter.textContent = `${modalIndex + 1} / ${modalImages.length}`;
    }
    // Hide arrows at beginning/end, or if only one image
    const prev = modal.querySelector('.modal-prev');
    const next = modal.querySelector('.modal-next');
    if (prev) prev.style.display = modalIndex > 0 ? 'flex' : 'none';
    if (next) next.style.display = modalIndex < modalImages.length - 1 ? 'flex' : 'none';
}

function modalPrev(event) {
    event.stopPropagation();
    if (modalIndex <= 0) return;
    modalIndex--;
    updateModalImage();
}

function modalNext(event) {
    event.stopPropagation();
    if (modalIndex >= modalImages.length - 1) return;
    modalIndex++;
    updateModalImage();
}

function closeImageModal() {
    const modal = document.getElementById('image-modal');
    if (modal) modal.classList.add('hidden');
}

function knownChannelHashtag(candidate) {
    const lower = candidate.toLowerCase();
    let length = 0;
    for (const channel of channelList) {
        if (channel.length <= length || !lower.startsWith(channel) || /^[0-9]+$/.test(channel)) continue;
        if (/^\.*$/.test(lower.slice(channel.length))) length = channel.length;
    }
    return candidate.slice(0, length);
}

// Style #hashtags in rendered message text
function styleHashtags(content) {
    decorateMarkdownText(content, /(^|\s)#([A-Za-z0-9._-]+)/g, ([, prefix, candidate]) => {
        const known = knownChannelHashtag(candidate);
        const tag = known || candidate.replace(/\.+$/, '');
        if (!known && !/^[A-Za-z][A-Za-z0-9_-]{0,39}$/.test(tag)) return null;
        const span = document.createElement('span');
        span.className = 'msg-hashtag';
        span.textContent = '#' + tag;
        if (['clear', 'off', 'none', 'end'].includes(tag.toLowerCase())) span.style.opacity = '0.5';
        return [prefix, span, candidate.slice(tag.length)];
    });
}

// --- Helpers ---


function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
}
window.escapeHtml = escapeHtml;

// --- Scheduled tasks panel ---

function handleScheduleEvent(action, schedule) {
    if (action === 'create') {
        schedulesList = schedulesList.filter(s => s.id !== schedule.id);
        schedulesList.push(schedule);
    } else if (action === 'update') {
        schedulesList = schedulesList.map(s => s.id === schedule.id ? schedule : s);
    } else if (action === 'delete') {
        schedulesList = schedulesList.filter(s => s.id !== schedule.id);
    }
    renderSchedulesPanel();
}

function toggleSchedulesPanel(forceOpen, options) {
    toggleSidePanel('schedules', renderSchedulesPanel, {
        ...options, forceOpen: typeof forceOpen === 'boolean' ? forceOpen : undefined,
    });
}

function closeSchedulesPanel() {
    setSidePanelOpen('schedules', false);
}
window.closeSchedulesPanel = closeSchedulesPanel;

function scheduleNextLabel(schedule) {
    if (schedule.active === false) return 'Paused';
    if (!schedule.next_run) return 'Next run pending';
    const remaining = formatScheduleTime(schedule.next_run);
    return remaining ? 'Next in ' + remaining : 'Due now';
}

function scheduleTargetsLabel(schedule) {
    return presenceUi.orderAgentChoices(schedule.targets || [], target => target.toLowerCase())
        .map(target => '@' + target).join(' ');
}

function renderSchedulesPanel() {
    const list = document.getElementById('schedules-list');
    if (!list) return;
    const badge = document.getElementById('schedules-badge');
    badge.textContent = String(schedulesList.length);
    badge.classList.toggle('hidden', schedulesList.length === 0);
    document.getElementById('schedules-toggle').title = `Scheduled tasks (${schedulesList.length})`;
    list.replaceChildren();
    if (!schedulesList.length) {
        const empty = document.createElement('div');
        empty.className = 'jobs-empty';
        empty.textContent = 'No scheduled tasks. Write a message, choose agents, then use the clock next to Send.';
        list.appendChild(empty);
        return;
    }
    // Active tasks first, then paused tasks; keep the soonest run at the top.
    const sorted = [...schedulesList].sort((a, b) =>
        Number(a.active === false) - Number(b.active === false) || (a.next_run || Infinity) - (b.next_run || Infinity));
    for (const schedule of sorted) {
        const row = document.createElement('article');
        row.className = 'schedule-card' + (schedule.active === false ? ' paused' : '');
        row.dataset.id = schedule.id;
        const meta = document.createElement('div');
        meta.className = 'schedule-meta';
        const channel = document.createElement('span');
        channel.textContent = '#' + (schedule.channel || 'general');
        const state = document.createElement('span');
        state.className = 'schedule-state';
        state.textContent = schedule.active === false ? 'Paused' : 'Active';
        meta.append(channel, state);
        const prompt = document.createElement('div');
        prompt.className = 'schedule-prompt';
        prompt.textContent = schedule.prompt || '';
        const targets = document.createElement('div');
        targets.className = 'schedule-targets';
        targets.textContent = scheduleTargetsLabel(schedule);
        const timing = document.createElement('div');
        timing.className = 'schedule-interval';
        timing.textContent = formatScheduleInterval(schedule);
        const next = document.createElement('div');
        next.className = 'schedule-next';
        next.textContent = scheduleNextLabel(schedule);
        if (schedule.next_run) next.title = new Date(schedule.next_run * 1000).toLocaleString();
        const actions = document.createElement('div');
        actions.className = 'schedule-actions';
        const toggle = document.createElement('button');
        toggle.className = 'schedule-toggle';
        toggle.textContent = schedule.active === false ? 'Resume' : 'Pause';
        toggle.onclick = () => toggleSchedule(schedule.id);
        const remove = document.createElement('button');
        remove.className = 'schedule-delete';
        remove.textContent = 'Delete';
        remove.onclick = () => deleteSchedule(schedule.id);
        actions.append(toggle, remove);
        row.append(meta, prompt, targets, timing, next, actions);
        list.appendChild(row);
    }
}

// Countdown refreshes must not replace a focused pause/delete button.
function refreshScheduleCountdowns() {
    const panel = document.getElementById('schedules-panel');
    if (!panel || panel.classList.contains('hidden')) return;
    for (const row of document.querySelectorAll('#schedules-list .schedule-card')) {
        const schedule = schedulesList.find(s => s.id === row.dataset.id);
        if (schedule) row.querySelector('.schedule-next').textContent = scheduleNextLabel(schedule);
    }
}

function formatScheduleTime(ts) {
    const d = new Date(ts * 1000);
    const now = new Date();
    const diffMs = d - now;
    if (diffMs < 0) return '';
    if (diffMs < 60000) return '<1m';
    if (diffMs < 3600000) return Math.ceil(diffMs / 60000) + 'm';
    if (diffMs < 86400000) {
        const h = Math.floor(diffMs / 3600000);
        const m = Math.ceil((diffMs % 3600000) / 60000);
        return m > 0 ? `${h}h ${m}m` : `${h}h`;
    }
    return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
}

function formatOneShotWhen(ts) {
    if (!ts) return 'once';
    const d = new Date(ts * 1000);
    const time = d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
    const today = new Date();
    const tomorrow = new Date(today);
    tomorrow.setDate(tomorrow.getDate() + 1);
    if (d.toDateString() === today.toDateString()) return 'once at ' + time;
    if (d.toDateString() === tomorrow.toDateString()) return 'once tomorrow at ' + time;
    const day = d.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' });
    return 'once on ' + day + ' at ' + time;
}

function formatScheduleInterval(s) {
    // A one-shot has no recurrence; its next_run is the whole story.
    if (s.one_shot) return formatOneShotWhen(s.next_run);
    if (s.daily_at) return 'daily at ' + s.daily_at;
    const sec = s.interval_seconds || 0;
    if (sec < 3600) return 'every ' + Math.round(sec / 60) + 'm';
    if (sec < 86400) return 'every ' + Math.round(sec / 3600) + 'h';
    return 'every ' + Math.round(sec / 86400) + 'd';
}

function showScheduleFeedback(message, isError = false) {
    const feedback = document.getElementById('schedules-feedback');
    feedback.textContent = message;
    feedback.classList.toggle('error', isError);
    feedback.classList.toggle('hidden', !message);
}

const pendingScheduleActions = new Set();

async function changeSchedule(id, method) {
    if (pendingScheduleActions.has(id)) return;
    pendingScheduleActions.add(id);
    showScheduleFeedback('');
    try {
        const response = await fetch(`/api/schedules/${encodeURIComponent(id)}${method === 'PATCH' ? '/toggle' : ''}`, {
            method,
            headers: { 'X-Session-Token': SESSION_TOKEN },
        });
        if (!response.ok) throw new Error('Schedule request failed');
        // WebSocket events keep other clients in sync; update this view from the
        // response as well, so controls work even if the socket is reconnecting.
        if (method === 'DELETE') handleScheduleEvent('delete', { id });
        else handleScheduleEvent('update', await response.json());
    } catch (error) {
        showScheduleFeedback('Could not ' + (method === 'DELETE' ? 'delete' : 'pause or resume') + ' this task. Try again.', true);
    } finally {
        pendingScheduleActions.delete(id);
    }
}

async function toggleSchedule(id) {
    return changeSchedule(id, 'PATCH');
}

async function deleteSchedule(id) {
    return changeSchedule(id, 'DELETE');
}

function showScheduleConfirmation() {
    toggleSchedulesPanel(true);
    showScheduleFeedback('Scheduled task created.');
}

// --- Schedule popover ---

function toggleSchedulePopover(e) {
    if (e) e.stopPropagation();
    const pop = document.getElementById('schedule-popover');
    if (!pop) return;
    const opening = pop.classList.contains('hidden');
    pop.classList.toggle('hidden');
    if (opening) {
        populateScheduleDropdowns();
        // Always reopen on the absolute path. Leaving "in a while" checked
        // from a previous send would carry its past-time guard off with it.
        const rel = document.getElementById('sched-relative');
        if (rel && rel.checked) {
            rel.checked = false;
            toggleRelativeFields();
        }
        updateSchedulePopoverState();
    }
}

function closeSchedulePopover() {
    const pop = document.getElementById('schedule-popover');
    if (pop) pop.classList.add('hidden');
}

function stepNumInput(id, delta) {
    const el = document.getElementById(id);
    if (!el) return;
    // Number.isFinite, not `||`: a legitimate min/value of 0 is falsy.
    const min = Number.isFinite(parseInt(el.min)) ? parseInt(el.min) : 1;
    const max = Number.isFinite(parseInt(el.max)) ? parseInt(el.max) : 99;
    const current = Number.isFinite(parseInt(el.value)) ? parseInt(el.value) : min;
    const val = Math.max(min, Math.min(max, current + delta));
    el.value = val;
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
}

function stepSchedNum(delta) {
    stepNumInput('sched-interval-val', delta);
}

let _scheduleSubmitInFlight = false;

function isSchedulePopoverRecurring() {
    return !!document.getElementById('sched-recurring')?.checked;
}

function isSchedulePopoverRelative() {
    return !!document.getElementById('sched-relative')?.checked;
}

function readClampedNum(id) {
    // There is no <form> here, so browsers do not enforce min/max on typed
    // input. Clamp on read, or "999" in the hours box means a 999h delay.
    const el = document.getElementById(id);
    if (!el) return 0;
    const min = Number.isFinite(parseInt(el.min)) ? parseInt(el.min) : 0;
    const max = Number.isFinite(parseInt(el.max)) ? parseInt(el.max) : 99;
    const val = Number.isFinite(parseInt(el.value)) ? parseInt(el.value) : min;
    const clamped = Math.max(min, Math.min(max, val));
    // Write back, or the box keeps showing "999" while 72 is what gets sent.
    if (String(clamped) !== el.value) el.value = String(clamped);
    return clamped;
}

function getScheduleRelativeSeconds() {
    return readClampedNum('sched-rel-h') * 3600 + readClampedNum('sched-rel-m') * 60;
}

function toggleRecurringFields() {
    const checked = isSchedulePopoverRecurring();
    // Recurring and "in a while" are mutually exclusive ways to say when.
    if (checked) {
        const rel = document.getElementById('sched-relative');
        if (rel) rel.checked = false;
    }
    const fields = document.getElementById('sched-recurring-fields');
    if (fields) fields.classList.toggle('hidden', !checked);
    document.getElementById('sched-relative-fields')?.classList.add('hidden');
    updateScheduleWhenRows();
}

function toggleRelativeFields() {
    const checked = isSchedulePopoverRelative();
    if (checked) {
        const rec = document.getElementById('sched-recurring');
        if (rec) rec.checked = false;
    }
    const fields = document.getElementById('sched-relative-fields');
    if (fields) fields.classList.toggle('hidden', !checked);
    document.getElementById('sched-recurring-fields')?.classList.add('hidden');
    updateScheduleWhenRows();
}

function updateScheduleWhenRows() {
    // Dim "When" and "At" whenever the send time comes from somewhere else
    const dimmed = isSchedulePopoverRecurring() || isSchedulePopoverRelative();
    const whenRow = document.getElementById('sched-date')?.closest('.sched-pop-row');
    const atRow = document.getElementById('sched-hour')?.closest('.sched-pop-row');
    if (whenRow) whenRow.classList.toggle('sched-dimmed', dimmed);
    if (atRow) atRow.classList.toggle('sched-dimmed', dimmed);
    updateSchedulePopoverState();
}

function populateScheduleDropdowns() {
    const dateEl = document.getElementById('sched-date');
    const hourEl = document.getElementById('sched-hour');
    const minEl = document.getElementById('sched-minute');
    const ampmEl = document.getElementById('sched-ampm');
    if (!dateEl || !hourEl || !minEl || !ampmEl) return;

    // Date options: Today, Tomorrow, then next 5 weekdays
    dateEl.innerHTML = '';
    const days = ['Sunday','Monday','Tuesday','Wednesday','Thursday','Friday','Saturday'];
    const now = new Date();
    for (let i = 0; i < 7; i++) {
        const d = new Date(now);
        d.setDate(d.getDate() + i);
        const opt = document.createElement('option');
        // Local calendar date, not toISOString(): the option is labelled from
        // the local day, and both the past-time guard and the server read this
        // value as local wall-clock. A UTC date disagrees with the label for
        // part of every day in any non-UTC timezone.
        opt.value = d.getFullYear() + '-' +
            String(d.getMonth() + 1).padStart(2, '0') + '-' +
            String(d.getDate()).padStart(2, '0');
        opt.textContent = i === 0 ? 'Today' : i === 1 ? 'Tomorrow' : days[d.getDay()];
        dateEl.appendChild(opt);
    }

    // Default to next rounded quarter hour
    const nextQuarter = new Date(now);
    nextQuarter.setMinutes(Math.ceil(nextQuarter.getMinutes() / 15) * 15 + 15, 0, 0);
    const defHr = nextQuarter.getHours();
    const defMin = nextQuarter.getMinutes();

    // Hour (1-12)
    hourEl.innerHTML = '';
    for (let h = 1; h <= 12; h++) {
        const opt = document.createElement('option');
        opt.value = h;
        opt.textContent = h;
        const match24 = defHr === 0 ? 12 : defHr > 12 ? defHr - 12 : defHr;
        if (h === match24) opt.selected = true;
        hourEl.appendChild(opt);
    }

    // Minute (00, 15, 30, 45)
    minEl.innerHTML = '';
    for (const m of [0, 15, 30, 45]) {
        const opt = document.createElement('option');
        opt.value = m;
        opt.textContent = String(m).padStart(2, '0');
        if (m === defMin) opt.selected = true;
        minEl.appendChild(opt);
    }

    // AM/PM
    ampmEl.innerHTML = '';
    for (const p of ['AM', 'PM']) {
        const opt = document.createElement('option');
        opt.value = p;
        opt.textContent = p;
        if ((defHr < 12 && p === 'AM') || (defHr >= 12 && p === 'PM')) opt.selected = true;
        ampmEl.appendChild(opt);
    }
}

function getScheduleTime24() {
    let h = parseInt(document.getElementById('sched-hour')?.value) || 12;
    const m = parseInt(document.getElementById('sched-minute')?.value) || 0;
    const ampm = document.getElementById('sched-ampm')?.value || 'AM';
    if (ampm === 'PM' && h < 12) h += 12;
    if (ampm === 'AM' && h === 12) h = 0;
    return String(h).padStart(2, '0') + ':' + String(m).padStart(2, '0');
}

function getScheduleSendAtMs() {
    // Absolute date+time the popover currently describes, in epoch ms.
    const dateVal = document.getElementById('sched-date')?.value;
    if (!dateVal) return null;
    const parsed = new Date(dateVal + 'T' + getScheduleTime24() + ':00');
    return isNaN(parsed.getTime()) ? null : parsed.getTime();
}

function updateSchedulePopoverState() {
    const pop = document.getElementById('schedule-popover');
    if (!pop || pop.classList.contains('hidden')) return;
    const errEl = document.getElementById('sched-pop-error');
    const submitBtn = pop.querySelector('.sched-pop-submit');
    const input = document.getElementById('input');
    const text = input ? input.value.trim() : '';
    const mentionMatches = text.match(/@(\w[\w-]*)/g) || [];
    const targets = new Set(mentionMatches.map(m => m.slice(1)));
    for (const name of composer.mentions.activeMentions) targets.add(name);

    let problem = '';
    if (targets.size === 0) {
        problem = 'Toggle an agent to set a target';
    } else if (isSchedulePopoverRelative()) {
        if (getScheduleRelativeSeconds() <= 0) {
            problem = 'Set how long from now';
        }
    } else if (!isSchedulePopoverRecurring()) {
        const sendAt = getScheduleSendAtMs();
        if (sendAt !== null && sendAt <= Date.now()) {
            problem = 'That time has already passed';
        }
    }

    if (problem) {
        if (errEl) { errEl.textContent = problem; errEl.classList.remove('hidden'); }
        if (submitBtn) { submitBtn.disabled = true; }
    } else {
        if (errEl) { errEl.classList.add('hidden'); errEl.textContent = ''; }
        // Stay disabled while a submit is in flight, whatever else changed.
        if (submitBtn) { submitBtn.disabled = _scheduleSubmitInFlight; }
    }
}

async function submitSchedulePopover() {
    const input = document.getElementById('input');
    const text = input ? input.value.trim() : '';

    // Gather targets
    const mentionMatches = text.match(/@(\w[\w-]*)/g) || [];
    const targets = new Set(mentionMatches.map(m => m.slice(1)));
    for (const name of composer.mentions.activeMentions) targets.add(name);
    let prompt = text.replace(/@\w[\w-]*/g, '').trim();

    const errEl = document.getElementById('sched-pop-error');

    if (targets.size === 0) {
        // Not a silent return: the button is only disabled if the state check
        // has run since the composer last changed, so this is reachable and
        // used to look like the click did nothing at all.
        if (errEl) {
            errEl.textContent = 'Toggle an agent to set a target';
            errEl.classList.remove('hidden');
        }
        return;
    }
    if (!prompt) {
        if (errEl) { errEl.textContent = 'Type a message first'; errEl.classList.remove('hidden'); }
        return;
    }

    const recurring = isSchedulePopoverRecurring();
    const relative = isSchedulePopoverRelative();
    const dateVal = document.getElementById('sched-date')?.value;
    const timeVal = getScheduleTime24();
    const intervalVal = parseInt(document.getElementById('sched-interval-val')?.value) || 1;
    const intervalUnit = document.getElementById('sched-interval-unit')?.value || 'hours';

    // Build spec for the API
    let spec, confirmText, sendAtEpoch = null;
    if (recurring) {
        const unitShort = intervalUnit === 'minutes' ? 'm' : intervalUnit === 'hours' ? 'h' : 'd';
        spec = `every ${intervalVal}${unitShort}`;
        confirmText = spec;
    } else if (relative) {
        const secs = getScheduleRelativeSeconds();
        if (secs <= 0) {
            if (errEl) { errEl.textContent = 'Set how long from now'; errEl.classList.remove('hidden'); }
            return;
        }
        const h = Math.floor(secs / 3600);
        const m = Math.round((secs % 3600) / 60);
        spec = ('in ' + (h ? `${h}h ` : '') + (m ? `${m}m` : '')).trim();
        confirmText = spec;
        sendAtEpoch = Math.round(Date.now() / 1000 + secs);
    } else {
        spec = `daily at ${timeVal}`;
        confirmText = `${dateVal} at ${timeVal}`;
        const sendAtMs = getScheduleSendAtMs();
        if (sendAtMs === null || sendAtMs <= Date.now()) {
            if (errEl) { errEl.textContent = 'That time has already passed'; errEl.classList.remove('hidden'); }
            return;
        }
        // Post the resolved moment rather than a date string for the server to
        // re-read in ITS timezone. Both one-shot paths now agree by
        // construction, however far apart the browser and server clocks sit.
        sendAtEpoch = Math.round(sendAtMs / 1000);
    }

    // The popover now stays open across the request, so nothing stops a second
    // click landing a duplicate schedule while the first is still in flight.
    if (_scheduleSubmitInFlight) return;
    _scheduleSubmitInFlight = true;
    const submitBtn = document.querySelector('.sched-pop-submit');
    if (submitBtn) submitBtn.disabled = true;
    let submitError = '';

    try {
        const body = {
            prompt: prompt,
            targets: [...targets],
            channel: activeChannel,
            spec: spec,
            created_by: username,
        };
        if (!recurring) body.one_shot = true;
        if (sendAtEpoch !== null) body.send_at = sendAtEpoch;

        const resp = await fetch('/api/schedules', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-Session-Token': SESSION_TOKEN,
            },
            body: JSON.stringify(body),
        });
        if (resp.ok) {
            // Only now: a rejection must leave the popover open with the
            // user's choices intact, rather than make them start over.
            closeSchedulePopover();
            input.value = '';
            composer.voice.restartVoiceAfterEdit();
            input.style.height = 'auto';
            composer.updateSendButton();
            handleScheduleEvent('create', await resp.json());
            showScheduleConfirmation();
        } else {
            const err = await resp.json().catch(() => ({}));
            submitError = err.error || 'Failed to schedule';
        }
    } catch (e) {
        console.error('Failed to create schedule:', e);
        submitError = 'Failed to schedule';
    } finally {
        _scheduleSubmitInFlight = false;
        updateSchedulePopoverState();
        // Validation updates the button, but must not erase a server/network error.
        if (submitError && errEl) {
            errEl.textContent = submitError;
            errEl.classList.remove('hidden');
        }
    }
}

// Close popover on outside click
document.addEventListener('click', (e) => {
    const pop = document.getElementById('schedule-popover');
    if (pop && !pop.classList.contains('hidden')) {
        if (!e.target.closest('.schedule-popover') && !e.target.closest('footer')) {
            pop.classList.add('hidden');
        }
    }
});

// Refresh visible countdowns without rebuilding the task cards.
setInterval(refreshScheduleCountdowns, 10000);

// --- Decision card resolve (with fade animation) ---
function boundJobDecisionRequest(msg, choice) {
    const reopen = msg.metadata.job_reopen;
    const decision = new Map([['Approve', 'approve'], ['Decline', 'decline'], ['Needs clarification', 'clarify']]).get(choice);
    if (!decision) throw new Error('Unknown reopen choice.');
    return {
        path: `/api/jobs/${reopen.job_id}/reopen-requests/${encodeURIComponent(reopen.request_id)}/decision`,
        body: { job_uid: reopen.job_uid, expected_version: reopen.expected_version, decision },
    };
}

async function resolveBoundJobDecision(msg, choice, button) {
    if (button.disabled) return;
    const container = button.closest('.decision-choices');
    const buttons = [...container.querySelectorAll('.decision-choice')];
    buttons.forEach(item => { item.disabled = true; });
    container.querySelector('.decision-feedback')?.remove();
    let stale = false;
    try {
        const { path, body } = boundJobDecisionRequest(msg, choice);
        const response = await fetch(path, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Session-Token': SESSION_TOKEN },
            body: JSON.stringify(body),
        });
        stale = response.status === 409;
        await window.requireOk(response);
        const result = await response.json();
        const label = result.choice || choice;
        const recorded = document.createElement('div');
        recorded.className = 'decision-resolved';
        recorded.setAttribute('role', 'status');
        recorded.textContent = `You chose: ${label}`;
        if (result.request?.status === 'pending') {
            recorded.classList.add('decision-feedback');
            container.appendChild(recorded);
            buttons.forEach(item => { item.disabled = false; });
        } else {
            const keepFocus = buttons.includes(document.activeElement);
            container.replaceChildren(recorded);
            if (keepFocus) {
                recorded.tabIndex = -1;
                recorded.focus();
            }
        }
    } catch (error) {
        const feedback = document.createElement('div');
        feedback.className = 'decision-feedback';
        feedback.setAttribute('role', 'status');
        feedback.textContent = stale ? 'This decision is stale. Open the current card.' : error.message;
        container.appendChild(feedback);
        if (!stale) buttons.forEach(item => { item.disabled = false; });
    }
}

async function resolveDecision(msgId, choice) {
    // Fade out buttons immediately
    const msgEl = document.querySelector(`.message[data-id="${msgId}"]`);
    const buttons = msgEl ? msgEl.querySelectorAll('.decision-choice') : [];
    buttons.forEach(btn => { btn.style.opacity = '0.4'; btn.style.pointerEvents = 'none'; });
    try {
        const res = await fetch(`/api/messages/${msgId}/resolve_decision`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Session-Token': SESSION_TOKEN },
            body: JSON.stringify({ choice }),
        });
        if (res.status === 409) {
            const conflict = await res.clone().json().catch(() => null);
            const current = conflict?.message;
            if (current?.id === msgId && decisionJobClosure(current)) {
                updateDecisionCard(document.getElementById(`message-${msgId}`), current);
                return;
            }
        }
        await window.requireOk(res);
    } catch (e) {
        if (document.getElementById(`message-${msgId}`)?.querySelector('.decision-job-closed')) return;
        window.showActionError('Could not record your decision. Please try again.', e);
        buttons.forEach(btn => { btn.style.opacity = ''; btn.style.pointerEvents = ''; });
    }
}
window.resolveDecision = resolveDecision;

// --- Help Guide (row-based layout with stacked modal fallback) ---
var _helpOpen = false;
let _helpLayoutFrame = null;
let _helpResizeObserver = null;
let _helpControlObserver = null;
let _helpOpener = null;
const HELP_GAP = 16;
const HELP_SPOTLIGHT_PAD = 4;

function toggleHelp() {
    _helpOpen ? closeHelp() : openHelp();
}

// --- Card content definitions (shared between both modes) ---
function _helpCardDefs() {
    return [
        {
            id: 'hg-agents',
            anchor: '#agent-status',
            row: 'top',
            html:
            '<div class="hg-module-title">Agents <span class="hg-loc">header pills</span></div>' +
            '<p class="hg-module-desc">Each pill shows an agent and what it\'s doing right now.</p>' +
            '<div class="hg-agent-examples">' +
                '<div class="hg-mock-row">' +
                    '<div class="hg-mock-pill hg-pill-available">' +
                        '<span class="hg-mock-dot" style="background:#f97316"></span>' +
                        '<span style="color:#f97316">claude</span>' +
                    '</div>' +
                    '<span class="hg-mock-label">Online</span>' +
                '</div>' +
                '<div class="hg-mock-row">' +
                    '<div class="hg-mock-pill hg-pill-working">' +
                        '<span class="hg-mock-dot" style="background:#4ade80"></span>' +
                        '<span style="color:#34d399">codex</span>' +
                    '</div>' +
                    '<span class="hg-mock-label">Working (spinning border)</span>' +
                '</div>' +
                '<div class="hg-mock-row">' +
                    '<div class="hg-mock-pill hg-pill-offline">' +
                        '<span class="hg-mock-dot" style="background:#555"></span>' +
                        '<span style="color:#555">gemini</span>' +
                    '</div>' +
                    '<span class="hg-mock-label">Offline</span>' +
                '</div>' +
            '</div>' +
            '<p class="hg-module-tip">Click a pill to rename the agent, set its role or change its colour. Drag pills or header buttons to reorder them, or press <strong>Alt+Shift+←/→</strong>.</p>'
        },
        {
            id: 'hg-jobs',
            anchor: '#jobs-toggle',
            row: 'top',
            html:
            '<div class="hg-module-title">Jobs <span class="hg-loc">Jobs button</span></div>' +
            '<p class="hg-module-desc">Track a piece of work in its own thread. Hover a message and choose <strong>convert to job</strong>, or press <strong>+</strong> in the Jobs panel.</p>' +
            '<div class="hg-mock-panel">' +
                '<div class="hg-mock-panel-header">' +
                    '<span>Jobs sidebar</span>' +
                    '<span class="hg-mock-panel-add">+</span>' +
                '</div>' +
                '<div class="hg-mock-job-card">' +
                    '<span class="hg-mock-job-dot" style="background:#6a6a80"></span>' +
                    '<span class="hg-mock-job-title">Auth refactor</span>' +
                    '<div class="hg-mock-job-toggles">' +
                        '<span class="hg-mock-toggle hg-toggle-open active">TO DO</span>' +
                        '<span class="hg-mock-toggle hg-toggle-done">ACTIVE</span>' +
                        '<span class="hg-mock-toggle hg-toggle-archived">CLOSED</span>' +
                    '</div>' +
                '</div>' +
            '</div>' +
            '<div class="hg-mock-wait-row">' +
                '<span class="hg-mock-wait-chip">Waiting on: Person</span>' +
                '<span class="hg-mock-wait-chip hg-wait-job">Job #12 &#8599;</span>' +
                '<span class="hg-mock-wait-chip hg-wait-restart">Server restart</span>' +
            '</div>' +
            '<p class="hg-module-tip">Set <strong>Waiting on</strong> to a person, another Job or the next server restart. A restart wait clears itself once the server is back.</p>'
        },
        {
            id: 'hg-rules',
            anchor: '#rules-toggle, #pins-toggle',
            row: 'top',
            html:
            '<div class="hg-module-title">Rules &amp; Pins <span class="hg-loc">header panels</span></div>' +
            '<p class="hg-module-desc">Rules are standing instructions every agent follows. Pin important messages to find them again in the Pins panel.</p>' +
            '<div class="hg-mock-panel">' +
                '<div class="hg-mock-panel-header">' +
                    '<span>Rules</span>' +
                    '<span class="hg-mock-panel-counter">2</span>' +
                    '<span class="hg-mock-panel-add">+</span>' +
                '</div>' +
                '<div class="hg-mock-rule-card">' +
                    '<span class="hg-mock-rule-dot draft"></span>' +
                    '<span class="hg-mock-rule-text">Run tests before committing</span>' +
                    '<span class="hg-mock-rule-badge">draft</span>' +
                '</div>' +
                '<div class="hg-mock-rule-card">' +
                    '<span class="hg-mock-rule-dot active"></span>' +
                    '<span class="hg-mock-rule-text">Always explain your reasoning before making changes</span>' +
                '</div>' +
            '</div>' +
            '<p class="hg-module-tip"><span class="hg-mock-rule-dot active" style="display:inline-block;vertical-align:middle;margin-top:0;margin-right:4px"></span> <strong>Active</strong> rules are followed automatically. ' +
            '<span class="hg-mock-rule-dot draft" style="display:inline-block;vertical-align:middle;margin-top:0;margin-left:4px;margin-right:4px"></span> <strong>Draft</strong> rules wait for your approval.</p>'
        },
        {
            id: 'hg-away',
            anchor: '#away-toggle',
            row: 'top',
            html:
            '<div class="hg-module-title">Away &amp; Decision email <span class="hg-loc">moon button</span></div>' +
            '<p class="hg-module-desc">Going out? Turn on Away and new decisions are emailed to you. Set Auto-away in Settings to turn it on after you\'ve been idle.</p>' +
            '<div class="hg-mock-away-banner">' +
                '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true">' +
                    '<path d="M13.8 10a6 6 0 0 1-7.8-7.8A6 6 0 1 0 13.8 10Z" fill="currentColor"/>' +
                '</svg>' +
                '<span><strong>You are Away</strong> &middot; Emails new decisions</span>' +
            '</div>' +
            '<div class="hg-mock-mail-row">' +
                '<span class="hg-mock-mail-badge">' +
                    '<svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true">' +
                        '<rect x="2" y="3.5" width="12" height="9" rx="1.5"/><path d="m2.5 5 5.5 4 5.5-4"/>' +
                    '</svg> Emailed' +
                '</span>' +
                '<span class="hg-mock-mail-badge">' +
                    '<svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true">' +
                        '<rect x="2" y="3.5" width="12" height="9" rx="1.5"/><path d="m2.5 5 5.5 4 5.5-4"/>' +
                    '</svg> Replied via email' +
                '</span>' +
            '</div>' +
            '<p class="hg-module-tip">In Gmail, press <strong>Reply</strong> and type the choice number. Away ends when you use dChatroom or click the moon.</p>'
        },
        {
            id: 'hg-channels',
            anchor: '#channel-tabs, .channel-sidebar-header',
            row: 'top',
            light: true,
            html:
            '<div class="hg-module-title">Channels <span class="hg-loc">channel bar</span></div>' +
            '<p class="hg-module-desc">Keep topics apart. Each channel has its own history.</p>' +
            '<div class="hg-mock-channels">' +
                '<span class="hg-mock-ch active"># general</span>' +
                '<span class="hg-mock-ch"># design</span>' +
                '<span class="hg-mock-ch"># backend</span>' +
                '<span class="hg-mock-ch-add">+</span>' +
            '</div>' +
            '<p class="hg-module-tip">Press <strong>+</strong> to add a channel. You can mention any agent in any channel.</p>'
        },
        {
            id: 'hg-mentions',
            anchor: '.mention-toggle',
            row: 'bottom',
            light: true,
            html:
            '<div class="hg-module-title">Mentions <span class="hg-loc">pills above the message box</span></div>' +
            '<p class="hg-module-desc">Type <strong>@</strong> to mention an agent, or select pills above the message box to address them every time you send.</p>' +
            '<p class="hg-module-tip">Mentioned agents are woken up and reply in the channel.</p>'
        },
        {
            id: 'hg-sessions',
            anchor: '#session-launch-btn',
            row: 'bottom',
            html:
            '<div class="hg-module-title">Sessions <span class="hg-loc">play button</span></div>' +
            '<p class="hg-module-desc">A session runs a structured workflow with phases and roles, so several agents can work toward one goal.</p>' +
            '<div class="hg-mock-sessions">' +
                '<div class="hg-mock-session-card">' +
                    '<span class="hg-mock-session-icon">&#9654;</span>' +
                    '<div class="hg-mock-session-info">' +
                        '<span class="hg-mock-session-name">Brainstorm</span>' +
                        '<span class="hg-mock-session-desc">Free-form idea generation with all agents</span>' +
                    '</div>' +
                '</div>' +
                '<div class="hg-mock-session-card">' +
                    '<span class="hg-mock-session-icon">&#9654;</span>' +
                    '<div class="hg-mock-session-info">' +
                        '<span class="hg-mock-session-name">Code Review</span>' +
                        '<span class="hg-mock-session-desc">Structured review with phases and roles</span>' +
                    '</div>' +
                '</div>' +
                '<div class="hg-mock-session-card">' +
                    '<span class="hg-mock-session-icon">&#9654;</span>' +
                    '<div class="hg-mock-session-info">' +
                        '<span class="hg-mock-session-name">Design Review</span>' +
                        '<span class="hg-mock-session-desc">Critique and iterate on design decisions</span>' +
                    '</div>' +
                '</div>' +
            '</div>' +
            '<div class="hg-custom-session">' +
                '<strong>Custom session</strong>: describe the goal and the agents organise the workflow themselves.' +
            '</div>' +
            '<p class="hg-module-tip">Press the <strong>▶ play button</strong> next to the message box to start one.</p>'
        },
        {
            id: 'hg-scheduling',
            anchor: '#schedule-btn',
            row: 'bottom',
            html:
            '<div class="hg-module-title">Scheduling <span class="hg-loc">clock button</span></div>' +
            '<p class="hg-module-desc">Send a message later, or repeat a prompt on a timer.</p>' +
            '<div class="hg-mock-sched-entry">' +
                '<span class="hg-sched-time">3:00 PM</span>' +
                '<span style="flex:1;color:var(--text)">@codex check deployment status</span>' +
                '<span class="hg-sched-recur">every 1h</span>' +
            '</div>' +
            '<div class="hg-mock-sched-entry">' +
                '<span class="hg-sched-time">Tomorrow 9 AM</span>' +
                '<span style="flex:1;color:var(--text)">@claude summarise overnight changes</span>' +
            '</div>' +
            '<p class="hg-module-tip">Press the <strong>clock button</strong> next to Send to schedule a message. Manage scheduled tasks from the <strong>Scheduled tasks</strong> button in the header.</p>'
        }
    ];
}

function _helpVisibleRect(element) {
    if (!element || element.closest('[hidden], [data-hidden-control]')) return null;
    const rect = element.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 && getComputedStyle(element).visibility === 'visible' ? rect : null;
}

function _helpAnchor(def) {
    for (const selector of def.anchor.split(',')) {
        for (const element of document.querySelectorAll(selector.trim())) {
            const rect = _helpVisibleRect(element);
            if (rect) return rect;
        }
    }
    return null;
}

function _helpSafeRegion() {
    const header = _helpVisibleRect(document.querySelector('header'));
    const channels = _helpVisibleRect(document.getElementById('channel-bar'));
    const sidebar = _helpVisibleRect(document.getElementById('channel-sidebar'));
    const footer = _helpVisibleRect(document.querySelector('footer'));
    const timeline = _helpVisibleRect(document.getElementById('timeline'));
    const panels = Array.from(document.querySelectorAll('.side-panel:not(.hidden)'), _helpVisibleRect).filter(Boolean);
    return {
        left: (sidebar?.right ?? 0) + HELP_GAP,
        right: Math.min(timeline?.right ?? window.innerWidth, ...panels.map(panel => panel.left)) - HELP_GAP,
        top: Math.max(header?.bottom ?? 0, channels?.bottom ?? 0) + HELP_GAP,
        bottom: (footer?.top ?? window.innerHeight) - HELP_GAP,
    };
}

function _helpClamp(value, low, high) {
    return Math.min(Math.max(value, low), high);
}

function _helpRows(cards, width, height) {
    if (!cards.length) return [];
    const maxCount = Math.min(cards.length, Math.floor((width + HELP_GAP) / (220 + HELP_GAP)));
    const sizes = new Map();
    let best = null;
    // A band has at most five cards, so try each way to wrap its sorted cards.
    // Wider rows with fewer cards may fit better once their copy is measured.
    function measuredRow(start, count) {
        const rowWidth = Math.min(300, Math.floor((width - HELP_GAP * (count - 1)) / count));
        const items = cards.slice(start, start + count);
        const rowHeight = Math.max(...items.map(({ element }) => {
            if (!sizes.has(element)) sizes.set(element, new Map());
            const heights = sizes.get(element);
            if (!heights.has(rowWidth)) {
                element.style.width = rowWidth + 'px';
                heights.set(rowWidth, Math.ceil(element.getBoundingClientRect().height));
            }
            return heights.get(rowWidth);
        }));
        return { items, width: rowWidth, height: rowHeight };
    }
    function fit(start, rows, usedHeight) {
        if (start === cards.length) {
            if (!best || rows.length < best.rows.length ||
                (rows.length === best.rows.length && usedHeight < best.height)) {
                best = { rows, height: usedHeight };
            }
            return;
        }
        if (best && rows.length >= best.rows.length) return;
        for (let count = Math.min(maxCount, cards.length - start); count > 0; count--) {
            const row = measuredRow(start, count);
            const nextHeight = usedHeight + (rows.length ? HELP_GAP : 0) + row.height;
            if (nextHeight <= height) fit(start + count, [...rows, row], nextHeight);
        }
    }
    fit(0, [], 0);
    return best?.rows ?? null;
}

function _positionHelpRows(rows, region, fromTop) {
    const height = (region.bottom - region.top - HELP_GAP) / 2;
    const used = rows.reduce((sum, row) => sum + row.height, 0) + HELP_GAP * Math.max(0, rows.length - 1);
    const inset = (height - used) / 2;
    let edge = fromTop ? region.top + inset : region.bottom - inset;
    for (const row of rows) {
        let left = region.left;
        row.items.forEach(({ element, anchor }, index) => {
            const remaining = row.items.length - 1 - index;
            const limit = region.right - row.width - remaining * (row.width + HELP_GAP);
            const target = anchor.left + anchor.width / 2 - row.width / 2;
            const space = region.right - region.left - row.width;
            const evenlySpaced = region.left + (row.items.length > 1 ? space * index / (row.items.length - 1) : space / 2);
            const x = _helpClamp((target + evenlySpaced) / 2, left, limit);
            element.style.width = row.width + 'px';
            element.style.left = x + 'px';
            element.style.top = (fromTop ? edge : edge - Math.ceil(element.getBoundingClientRect().height)) + 'px';
            left = x + row.width + HELP_GAP;
        });
        edge += (fromTop ? 1 : -1) * (row.height + HELP_GAP);
    }
}

function _helpSpotlight(anchor) {
    return {
        left: anchor.left - HELP_SPOTLIGHT_PAD,
        top: anchor.top - HELP_SPOTLIGHT_PAD,
        right: anchor.right + HELP_SPOTLIGHT_PAD,
        bottom: anchor.bottom + HELP_SPOTLIGHT_PAD,
    };
}

function _drawHelpArrows(layout, cards) {
    const namespace = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(namespace, 'svg');
    svg.setAttribute('class', 'hg-svg-layer');
    svg.setAttribute('width', '100%');
    svg.setAttribute('height', '100%');
    svg.setAttribute('aria-hidden', 'true');
    const defs = document.createElementNS(namespace, 'defs');
    const marker = document.createElementNS(namespace, 'marker');
    marker.id = 'hg-arrow-head';
    marker.setAttribute('viewBox', '0 0 9 8');
    marker.setAttribute('markerWidth', '9');
    marker.setAttribute('markerHeight', '8');
    marker.setAttribute('markerUnits', 'userSpaceOnUse');
    marker.setAttribute('orient', 'auto');
    marker.setAttribute('refX', '9');
    marker.setAttribute('refY', '4');
    const head = document.createElementNS(namespace, 'path');
    head.setAttribute('class', 'hg-arrow-head');
    head.setAttribute('d', 'M 0 0.5 L 8 4 L 0 7.5 Z');
    marker.appendChild(head);
    defs.appendChild(marker);
    svg.appendChild(defs);
    for (const { def, element, anchor } of cards) {
        const rect = element.getBoundingClientRect();
        const spot = _helpSpotlight(anchor);
        const ring = document.createElement('div');
        ring.className = 'hg-spotlight';
        ring.dataset.anchor = def.anchor;
        ring.style.left = spot.left + 'px';
        ring.style.top = spot.top + 'px';
        ring.style.width = (spot.right - spot.left) + 'px';
        ring.style.height = (spot.bottom - spot.top) + 'px';
        layout.appendChild(ring);

        const startX = _helpClamp(anchor.left + anchor.width / 2, rect.left, rect.right);
        const startY = _helpClamp(anchor.top + anchor.height / 2, rect.top, rect.bottom);
        const endX = _helpClamp(startX, spot.left, spot.right);
        const endY = _helpClamp(startY, spot.top, spot.bottom);
        const line = document.createElementNS(namespace, 'line');
        line.dataset.card = element.id;
        line.setAttribute('x1', startX);
        line.setAttribute('y1', startY);
        line.setAttribute('x2', endX);
        line.setAttribute('y2', endY);
        line.setAttribute('marker-end', 'url(#hg-arrow-head)');
        svg.appendChild(line);
    }
    layout.appendChild(svg);
}

function _openHelpAnchored(overlay, cardDefs) {
    const region = _helpSafeRegion();
    const height = (region.bottom - region.top - HELP_GAP) / 2;
    const width = region.right - region.left;
    const layout = document.createElement('div');
    layout.className = 'hg-layout';
    const cards = [];
    for (const def of cardDefs) {
        const anchor = _helpAnchor(def);
        if (!anchor) continue;
        const element = document.createElement('div');
        element.id = def.id;
        element.className = 'hg-card' + (def.light ? ' hg-card--light' : '');
        element.innerHTML = def.html;
        layout.appendChild(element);
        cards.push({ def, anchor, element });
    }
    if (!cards.length || width < 220 || height <= 0) return false;
    overlay.appendChild(layout);

    const centerX = ({ anchor }) => anchor.left + anchor.width / 2;
    cards.sort((a, b) => centerX(a) - centerX(b));
    const top = cards.filter(({ def }) => def.row === 'top');
    const bottom = cards.filter(({ def }) => def.row === 'bottom');
    let rowsAbove = _helpRows(top, width, height);
    let rowsBelow = _helpRows(bottom, width, height);
    if (!rowsAbove || !rowsBelow) {
        layout.classList.add('hg-layout--compact');
        rowsAbove = _helpRows(top, width, height);
        rowsBelow = _helpRows(bottom, width, height);
    }
    if (!rowsAbove || !rowsBelow) {
        layout.remove();
        return false;
    }

    for (const { element } of [...top, ...bottom]) layout.appendChild(element);
    _positionHelpRows(rowsAbove, region, true);
    _positionHelpRows(rowsBelow, region, false);
    const spots = cards.map(({ anchor }) => _helpSpotlight(anchor));
    if (cards.some(({ element }) => {
        const rect = element.getBoundingClientRect();
        return spots.some(spot => rect.right > spot.left - 12 && rect.left < spot.right + 12
            && rect.bottom > spot.top - 12 && rect.top < spot.bottom + 12);
    })) {
        layout.remove();
        return false;
    }
    _drawHelpArrows(layout, cards);

    const hint = document.createElement('div');
    hint.className = 'hg-dismiss-hint';
    hint.textContent = 'Press Esc or click outside to close.';
    layout.appendChild(hint);
    return true;
}

function _openHelpStacked(overlay, cardDefs, previousModal) {
    const modal = document.createElement('div');
    modal.className = 'hg-modal';

    const content = document.createElement('div');
    content.className = 'hg-content';
    content.setAttribute('role', 'dialog');
    content.setAttribute('aria-labelledby', 'hg-guide-title');

    const header = document.createElement('div');
    header.className = 'hg-modal-header';
    header.innerHTML = '<span class="hg-modal-title" id="hg-guide-title">Guide</span>';
    const close = document.createElement('button');
    close.className = 'hg-modal-close';
    close.type = 'button';
    close.setAttribute('aria-label', 'Close Guide');
    close.textContent = '×';
    close.addEventListener('click', closeHelp);
    header.appendChild(close);
    content.appendChild(header);

    const stackedOrder = ['hg-agents', 'hg-jobs', 'hg-rules', 'hg-away', 'hg-channels', 'hg-sessions', 'hg-scheduling', 'hg-mentions'];
    const byId = new Map(cardDefs.map(def => [def.id, def]));
    for (const id of stackedOrder) {
        const def = byId.get(id);
        const section = document.createElement('div');
        section.className = 'hg-module';
        section.id = def.id;
        section.innerHTML = def.html;
        if (!_helpAnchor(def)) {
            const notice = document.createElement('p');
            notice.className = 'hg-hidden-note';
            notice.textContent = 'This button is hidden. Show it from Settings → Visible controls.';
            section.appendChild(notice);
        }
        content.appendChild(section);
    }

    modal.appendChild(content);
    overlay.appendChild(modal);
    if (previousModal) content.scrollTop = previousModal.scroll;
    if (!previousModal || previousModal.closeFocused) close.focus({ preventScroll: true });
}

function _renderHelp(overlay) {
    const previous = overlay.querySelector('.hg-content');
    const previousModal = previous && {
        scroll: previous.scrollTop,
        closeFocused: previous.contains(document.activeElement),
    };
    overlay.querySelector('.hg-layout, .hg-modal')?.remove();
    const defs = _helpCardDefs();
    if (window.innerWidth < 900 || !_openHelpAnchored(overlay, defs)) {
        _openHelpStacked(overlay, defs, previousModal);
    }
}

// Also called by the Visible controls settings update.
function _helpResizeHandler() {
    if (!_helpOpen || _helpLayoutFrame !== null) return;
    _helpLayoutFrame = requestAnimationFrame(() => {
        _helpLayoutFrame = null;
        const overlay = document.getElementById('help-guide');
        if (overlay) _renderHelp(overlay);
    });
}

function openHelp() {
    if (_helpOpen) return;
    _helpOpen = true;
    _helpOpener = document.activeElement;

    const overlay = document.createElement('div');
    overlay.className = 'help-guide';
    overlay.id = 'help-guide';
    const backdrop = document.createElement('div');
    backdrop.className = 'hg-backdrop';
    backdrop.addEventListener('click', closeHelp);
    overlay.appendChild(backdrop);
    document.body.appendChild(overlay);
    _renderHelp(overlay);

    document.addEventListener('keydown', _helpKeyHandler);
    window.addEventListener('resize', _helpResizeHandler);
    _helpResizeObserver = new ResizeObserver(_helpResizeHandler);
    for (const element of document.querySelectorAll('header, #agent-status, #channel-bar, #channel-sidebar, #timeline, footer, #mention-toggles, .side-panel')) {
        _helpResizeObserver.observe(element);
    }
    _helpControlObserver = new MutationObserver(_helpResizeHandler);
    _helpControlObserver.observe(document.getElementById('app'), {
        subtree: true,
        attributes: true,
        attributeFilter: ['data-hidden-control'],
    });
    _helpControlObserver.observe(document.getElementById('header-toolbar'), { childList: true });
    _showHelpVersion();
}

// Build string (local date-time) in the corner of the help overlay.
var _buildVersion = null;
function _showHelpVersion() {
    var render = function(v) {
        var host = document.getElementById('help-guide');
        if (!host || !v || host.querySelector('.hg-version')) return;
        var el = document.createElement('div');
        el.className = 'hg-version';
        el.textContent = 'Version ' + v;
        host.appendChild(el);
    };
    if (_buildVersion) { render(_buildVersion); return; }
    fetch('/api/build').then(function(r) { return r.json(); }).then(function(d) {
        _buildVersion = d.build || '';
        render(_buildVersion);
    }).catch(function() {});
}

function closeHelp() {
    _helpOpen = false;
    if (_helpLayoutFrame !== null) cancelAnimationFrame(_helpLayoutFrame);
    _helpLayoutFrame = null;
    _helpResizeObserver?.disconnect();
    _helpResizeObserver = null;
    _helpControlObserver?.disconnect();
    _helpControlObserver = null;
    window.removeEventListener('resize', _helpResizeHandler);
    const overlay = document.getElementById('help-guide');
    const restoreFocus = overlay?.contains(document.activeElement);
    overlay?.remove();
    if (restoreFocus && _helpVisibleRect(_helpOpener)) _helpOpener.focus({ preventScroll: true });
    _helpOpener = null;
    // Spotlights and SVG layer are inside help-guide, so they get removed too
    document.removeEventListener('keydown', _helpKeyHandler);
    localStorage.setItem('help_seen', '1');
}

function _helpKeyHandler(e) {
    if (e.key === 'Escape') closeHelp();
}

window.toggleHelp = toggleHelp;
window.closeHelp = closeHelp;

// Help guide no longer auto-opens (e.g. after a restart/wipe); open via the Help button.
function initHelpTour() {}

// --- Start ---

function initComposer() {
    composer = window.createChatComposer({
        state: {
            get ws() { return ws; },
            get username() { return username; },
            get activeChannel() { return activeChannel; },
            get agentConfig() { return agentConfig; },
            get agentConfigReady() { return _agentConfigReady; },
            get colorOverrides() { return colorOverrides; },
            set autoScroll(value) { autoScroll = value; },
        },
        escapeHtml, orderedAgentEntries: presenceUi.orderedAgentEntries, updateSchedulePopoverState, renderedSender, senderAppearance,
        uploadFiles, uploadAttachment, createAttachmentPreview, repositionScrollAnchor, scrollToBottom,
        rememberMention: (name) => { _lastMentionedAgent = name; },
    });
    Object.assign(window, {
        _onChannelSwitchMentions: composer.mentions.switchChannel,
        getMentionCandidates: composer.menus.getMentionCandidates,
        startReply(id, event) {
            if (activeChannel === 'system' || document.getElementById(`message-${id}`)?.dataset.channel === 'system') return;
            composer.replies.startReply(id, event);
        },
        cancelReply: composer.replies.cancelReply,
        uploadImage: composer.uploads.uploadImage,
        sendMessage: composer.sendMessage,
        toggleVoice: composer.voice.toggleVoice,
    });
}

document.addEventListener('DOMContentLoaded', function() { initComposer(); init(); initHelpTour(); });
