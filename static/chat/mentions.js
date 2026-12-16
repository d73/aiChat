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
