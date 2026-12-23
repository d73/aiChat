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
        window.suitePacks?.pageReady?.();
    }
}
