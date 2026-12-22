/* aiChat — WebSocket client */

// Session token injected by the server into the HTML page.
// Sent with every API call and WebSocket connection to authenticate.
const SESSION_TOKEN = window.__SESSION_TOKEN__ || "";

let ws = null;
let composer;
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
try { activeChannel = localStorage.getItem('aichat-channel') || activeChannel; } catch {}

// A workspace can open a room without changing other windows' saved selection.
const workspaceRoom = new URLSearchParams(window.location?.search).get('room');
if (workspaceRoom && /^[A-Za-z0-9._-]{1,100}$/.test(workspaceRoom)) activeChannel = workspaceRoom;

let channelList = ['general'];
let _savedInactiveHours = null;   // last idle threshold (hours) received from the server
let channelUnread = Object.create(null);  // { channelName: count }
let agentHats = {};  // { agent_name: svg_string }
window.customRoles = [];  // saved custom roles from settings
let configuredRoleTitles = null;
const COLOR_CACHE_KEY = 'aichat-color-overrides';
const COLOR_CHANGES_KEY = 'aichat-agent-color-changes';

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
